"""Lignes de bus officielles (GTFS référencés par Transitland) : l'ordre exact des arrêts de chaque ligne, pour la Balade au terminus.

Usage : gtfs.py <sources.json> <dossier_sortie> <minutes_max> <fichier.poly> [<fichier.poly> ...]
  sources.json : liste [{"id", "url", "licence", "attribution"}, ...] des fichiers officiels du catalogue
  les fichiers .poly (Geofabrik) délimitent les pays du catalogue : on ne garde que les lignes qui y passent

Écrit <dossier_sortie>/gtfs/<zone>/<clé>.json :
  [{"h": destination affichée, "s": [[nom de l'arrêt, lat, lon], ...]}, ...]  un parcours par entrée (aller, retour, variantes)
  <zone> = carré d'un demi-degré « floor(lat*2)_floor(lon*2) », un parcours est rangé dans chaque zone où il a un arrêt
  <clé> = numéro de la ligne simplifié (minuscules, sans espaces, sans l'ancien numéro entre parenthèses), en hexadécimal
et <dossier_sortie>/gtfs/sources.json : les fichiers officiels réellement utilisés (pour la citation des sources).
Seuls les arrêts et leur ordre sont repris : couleurs et le reste des lignes restent ceux d'OpenStreetMap.
"""
import csv, io, json, math, os, subprocess, sys, tempfile, time, urllib.request, zipfile
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from PIL import Image, ImageDraw

csv.field_size_limit(1 << 30)
BUS = {"3", "11", "800"} | {str(i) for i in range(700, 800)}
PAS = 0.02   # finesse de la carte des pays (≈ 2 km)
MAXO = 900 << 20

def cle(ref):
    r = "".join((ref or "").lower().split()).split("(")[0]
    return "-".join("%x" % ord(c) for c in r)

def nom(s):
    return (s or "").split(";")[0].strip()

def zone(la, lo):
    return "%d_%d" % (math.floor(la * 2), math.floor(lo * 2))

class Pays:
    """Carte des pays du catalogue (dessinée à partir des .poly), pour savoir si un arrêt est dedans."""
    def __init__(self, polys):
        R = []
        for f in polys:
            cur = None; sign = 1
            for ln in open(f, encoding="utf-8", errors="replace"):
                t = ln.split()
                if not t: continue
                if t[0] == "END":
                    if cur is not None: R.append((sign, cur)); cur = None
                    continue
                if cur is None:
                    if len(t) == 1 and not _num(t[0]):
                        cur = []; sign = -1 if t[0].startswith("!") else 1
                    continue
                if len(t) >= 2 and _num(t[0]): cur.append((float(t[0]), float(t[1])))
        self.ok = bool(R)
        if not R: return
        xs = [p[0] for _, r in R for p in r]; ys = [p[1] for _, r in R for p in r]
        self.x0, self.y0 = min(xs) - PAS, min(ys) - PAS
        w = int((max(xs) - self.x0) / PAS) + 3; h = int((max(ys) - self.y0) / PAS) + 3
        self.img = Image.new("1", (w, h), 0); d = ImageDraw.Draw(self.img)
        for s, r in sorted(R, key=lambda x: -x[0]):
            if len(r) > 2: d.polygon([self._px(x, y) for x, y in r], fill=1 if s > 0 else 0, outline=1 if s > 0 else 0)
        self.w, self.h = w, h; self.px = self.img.load()
    def _px(self, x, y):
        return ((x - self.x0) / PAS, (y - self.y0) / PAS)
    def dedans(self, la, lo):
        if not self.ok: return True
        i = int((lo - self.x0) / PAS); j = int((la - self.y0) / PAS)
        return 0 <= i < self.w and 0 <= j < self.h and bool(self.px[i, j])

def _num(s):
    try: float(s); return True
    except ValueError: return False

def lire(z, f):
    n = next((x for x in z.namelist() if x.split("/")[-1] == f), None)
    if not n: return
    with z.open(n) as b:
        yield from csv.DictReader(io.TextIOWrapper(b, encoding="utf-8-sig", errors="replace"))

def telecharger(src, dossier):
    p = os.path.join(dossier, "%x.zip" % (hash(src["id"]) & 0xffffffff))
    try:
        rq = urllib.request.Request(src["url"], headers={"User-Agent": "Odyslo-catalogue/1.0 (+https://github.com/Admane96)"})
        with urllib.request.urlopen(rq, timeout=90) as r, open(p, "wb") as o:
            n = 0
            while True:
                b = r.read(1 << 20)
                if not b: break
                n += len(b)
                if n > MAXO: raise ValueError("trop gros")
                o.write(b)
        zipfile.ZipFile(p).close()
        return src, p, None
    except Exception as e:
        try: os.remove(p)
        except OSError: pass
        return src, None, str(e)[:80]

def traiter(src, p, pays, sortie):
    z = zipfile.ZipFile(p)
    R = {}
    for r in lire(z, "routes.txt"):
        if (r.get("route_type") or "").strip() in BUS:
            ref = (r.get("route_short_name") or "").strip() or (r.get("route_long_name") or "").strip()
            k = cle(ref) if ref else ""
            if k and len(k) <= 120: R[r.get("route_id", "")] = k   # les longs noms de ligne (pas un numéro) sont ignorés
    if not R: return 0
    T = {}
    for t in lire(z, "trips.txt"):
        if t.get("route_id", "") in R: T[t.get("trip_id", "")] = (R[t["route_id"]], nom(t.get("trip_headsign")))
    if not T: return 0
    S = {}
    for s in lire(z, "stops.txt"):
        try: S[s["stop_id"]] = (nom(s.get("stop_name")), round(float(s["stop_lat"]), 6), round(float(s["stop_lon"]), 6))
        except (KeyError, ValueError, TypeError): pass
    par = defaultdict(Counter)
    vus = set(); cur = None; L = []
    def fin():
        if cur is None or cur not in T or cur in vus: return
        vus.add(cur); L.sort(); ids = tuple(x[1] for x in L if x[1] in S)
        if len(ids) < 2: return
        k, h = T[cur]; par[k][(ids, h or S[ids[-1]][0])] += 1
    for st in lire(z, "stop_times.txt"):
        t = st.get("trip_id", "")
        if t != cur:
            fin(); cur = t; L = []
        if t in T:
            try: L.append((int(float(st.get("stop_sequence") or 0)), st.get("stop_id", "")))
            except ValueError: pass
    fin()
    n = 0
    for k, C in par.items():
        for (ids, h), nb in C.most_common(8):
            pts = [S[i] for i in ids]
            zs = sorted({zone(la, lo) for _, la, lo in pts if pays.dedans(la, lo)})
            if not zs: continue
            j = json.dumps({"h": h, "s": [list(x) for x in pts]}, ensure_ascii=False, separators=(",", ":"))
            for zz in zs: sortie.write("%s\t%s\t%09d\t%s\n" % (zz, k, 999999999 - min(nb, 999999999), j))
            n += 1
    return n

def main(srcf, outdir, minutes, *polys):
    fin_t = time.time() + float(minutes) * 60
    sources = json.load(open(srcf)); pays = Pays(polys)
    tmp = tempfile.mkdtemp(dir=os.path.dirname(os.path.abspath(outdir)) or "."); brut = os.path.join(tmp, "brut.tsv")
    ok = []; np_ = 0; rates = Counter()
    with open(brut, "w", encoding="utf-8") as sortie, ThreadPoolExecutor(6) as ex:
        it = iter(sources); en_cours = []
        def lancer():
            while len(en_cours) < 6 and time.time() < fin_t:
                s = next(it, None)
                if s is None: return
                en_cours.append(ex.submit(telecharger, s, tmp))
        lancer()
        while en_cours:
            f = en_cours.pop(0); src, p, err = f.result(); lancer()
            if not p: rates["téléchargement"] += 1; continue
            try:
                n = traiter(src, p, pays, sortie) if time.time() < fin_t else 0
                if n: ok.append({k: src.get(k, "") for k in ("id", "licence", "attribution")}); np_ += n
                else: rates["sans ligne de bus dans le pays"] += 1
            except Exception as e:
                rates["illisible"] += 1
            finally:
                os.remove(p)
    d = os.path.join(outdir, "gtfs"); os.makedirs(d, exist_ok=True)
    subprocess.run(["sort", "-t", "\t", "-k1,1", "-k2,2", "-k3,3", "-S", "1G", "-T", tmp, "-o", brut + ".s", brut], check=True, env={**os.environ, "LC_ALL": "C"})
    nf = 0; grp = None; lst = []
    def ecrire():
        nonlocal nf
        if not grp: return
        os.makedirs(os.path.join(d, grp[0]), exist_ok=True)
        with open(os.path.join(d, grp[0], grp[1] + ".json"), "w", encoding="utf-8") as o:
            o.write("[" + ",".join(lst[:30]) + "]")
        nf += 1
    for ln in open(brut + ".s", encoding="utf-8"):
        zz, k, _, j = ln.rstrip("\n").split("\t", 3)
        if (zz, k) != grp:
            ecrire(); grp = (zz, k); lst = []
        if j not in lst: lst.append(j)
    ecrire()
    json.dump(ok, open(os.path.join(d, "sources.json"), "w"), ensure_ascii=False, indent=0)
    subprocess.run(["rm", "-rf", tmp])
    print("GTFS : %d fichiers officiels utilisés sur %d, %d parcours de bus, %d fichiers écrits ; écartés : %s%s" % (
        len(ok), len(sources), np_, nf, dict(rates), " ; arrêté à l'heure limite" if time.time() >= fin_t else ""))

if __name__ == "__main__":
    main(*sys.argv[1:])
