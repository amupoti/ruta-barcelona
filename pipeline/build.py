"""Ruta Barcelona: build the walking graph with shade and noise scores per street segment.

Downloads (and caches in data/raw/) open data from Open Data BCN, then writes
web/data.json for the web app.

    python3 -I pipeline/build.py                     # use cached downloads when present
    python3 -I pipeline/build.py --refresh           # download everything again
    python3 -I pipeline/build.py --refresh=meteo     # download only these sources again
                                                     # (keys of SOURCES, or soroll)

Standard library only. Coordinates stay in ETRS89 / UTM 31N (EPSG:25831), metres.

Shade model (v0): for each street segment, every tree within MAX_PERP metres of
the segment axis shades the stretch of the segment under its crown
(projection +/- crown radius). Shade = covered length / segment length, so
trees on either sidewalk count once (the walker can pick the shaded side).
Building shade is not modelled.

Noise model: the newest Strategic Noise Map rasters (2 m grid, dB(A) at 4 m
height) for the day, 7-21 h (the web app only plans daytime walks). For each street
segment we sample the total level every NOISE_STEP m along the axis and at
NOISE_OFFSETS across it (skipping NOISE_TRIM m at each end, where the cross
street leaks in), drop pixels inside buildings (value 0), and keep the
energetic mean. The loudest source comes from the per-source
rasters (road traffic, rail, industry, leisure). Rasters are GeoPackage
gridded coverages of float32 TIFF tiles, read here with sqlite3 and a small
LZW decoder.

Elevation: the ICGC 5x5 m terrain model (MET5), requested from the ICGC WCS as
ArcGrid tiles, sampled (bilinear) at every graph node. The web app adds up the
climbs and descents along each route.

Addresses: the city's list of building entrances (street code + house numbers +
door coordinates) becomes web/adreces.json, which maps each house number to the
nearest graph node so the page can route from "Mallorca 401".
"""

import csv
import io
import json
import math
import multiprocessing
import os
import re
import sqlite3
import struct
import sys
import time
import unicodedata
import zlib
from array import array
import urllib.parse
import urllib.request
import zipfile
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RAW = ROOT / "data" / "raw"
# Copies kept in the repository for files whose host refuses some networks
# (the street graph is served by CartoBCN, which answers 403 to GitHub Actions).
STATIC = ROOT / "data" / "static"
OUT = ROOT / "web" / "data.json"
ADDR_OUT = ROOT / "web" / "adreces.json"
API = "https://opendata-ajuntament.barcelona.cat/data/api/3/action/package_show?id="
UA = {"User-Agent": "ruta-barcelona/0.1"}

MAX_PERP = 20.0  # m from the street axis; wide avenues keep their side-walk trees
# categoria_arbrat ordered by size: PRIMERA holds the small species (orange
# trees, young trees), EXEMPLAR the big mature plane trees. Crown radius in m.
CROWN = {"PRIMERA": 2.0, "SEGONA": 3.0, "TERCERA": 4.5, "EXEMPLAR": 6.0}
CROWN_DEFAULT = 3.0
PALMS = ("phoenix", "washingtonia", "trachycarpus", "chamaerops", "livistona",
         "syagrus", "butia", "archontophoenix", "brahea", "cycas", "howea")
PALM_FACTOR = 0.4

SOURCES = {
    "graf": ("mapa-graf-viari-carrers-wms", lambda n: n == "graf_viari_csv.zip"),
    "arbrat_viari": ("arbrat-viari", lambda n: n == "OD_Arbrat_Viari_BCN.csv"),
    "arbrat_parcs": ("arbrat-parcs", lambda n: n == "OD_Arbrat_Parcs_BCN.csv"),
    "arbrat_zona": ("arbrat-zona", lambda n: n == "OD_Arbrat_Zona_BCN.csv"),
    "fonts": ("fonts", lambda n: re.fullmatch(r"\d{4}_Fonts_beure\.csv", n, re.I)),
    "refugis": ("xarxa-refugis-climatics", lambda n: n.lower().endswith(".csv")),
    "lavabos": ("lavabos-publics", lambda n: n.lower().endswith(".csv")),
    "meteo": ("prediccio-meteorologica-del-barcelones", lambda n: n.lower().endswith(".xml")),
    "jardins": ("np-jardins-interiors-illa", lambda n: n.lower().endswith(".csv")),
    "adreces": ("taula-segimon", lambda n: n == "llista_adreces_edificis.csv"),
}

NOISE_DATASET = "rasters-mapa-estrategic-soroll"
NOISE_RX = re.compile(r"(\d{4})_Raster_(Total|Transit_Viari|Ferrocarrils|Industria|Oci_Lleure)_"
                      r"(Dia|Vespre|Nit)_Mapa_Estrategic_Soroll_BCN\.gpkg")
NOISE_PERIODS = ["D"]  # the rasters also cover evening (E) and night (N)
NOISE_PERIOD_OF = {"Dia": "D", "Vespre": "E", "Nit": "N"}
# loudest-source codes stored as 1..7 (0 = none above 40 dB); the codes match
# the web app's labels, the 2022 rasters fill TRANSIT, FFCC, INDUST and OCI
NOISE_SOURCES = ["TRANSIT", "GI_TR", "FFCC", "INDUST", "OCI", "VIANANTS", "PATIS"]
NOISE_LAYER_SRC = {"Transit_Viari": 1, "Ferrocarrils": 3, "Industria": 4, "Oci_Lleure": 5}
NOISE_STEP = 3.0  # m between samples along a segment
NOISE_OFFSETS = (0.0, 4.0, -4.0, 8.0, -8.0)  # m across the axis
NOISE_TRIM = 6.0  # m skipped at each end of a segment
NOISE_DEFAULT = 55.0

# The ICGC WCS picks the 5 m model (met5) from COVERAGE=icc:met plus RESX=5.
ELEV_WCS = ("https://geoserveis.icgc.cat/icc_mdt/wcs/service?SERVICE=WCS&VERSION=1.0.0&REQUEST=GetCoverage"
            "&COVERAGE=icc:met&CRS=EPSG:25831&BBOX={x0},{y0},{x1},{y1}&RESX=5&RESY=5&FORMAT=ArcGrid")
ELEV_TILE = 5000  # m per requested tile: 1000 x 1000 cells, about 18 MB of text
ELEV_LINK = ("https://www.icgc.cat/en/Geoinformation-and-Maps/Data-and-products/Elevations/"
             "Territorial-elevations/Elevation-models")



def fetch(url, tries=5):
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=180) as r:
                return r.read()
        except Exception as e:  # the portal answers 503 when hit too fast
            if i == tries - 1:
                raise
            wait = 3 * (i + 1)
            print(f"  retry in {wait}s ({e})")
            time.sleep(wait)


RESOURCE_URLS = {}  # key -> download URL of the picked resource


def download(key, refresh):
    slug, pick = SOURCES[key]
    pkg = json.loads(fetch(API + urllib.parse.quote(slug)))["result"]
    res = sorted((r for r in pkg["resources"] if pick(r.get("name", ""))),
                 key=lambda r: r["name"], reverse=True)
    if not res:
        raise SystemExit(f"no resource matched for {slug}")
    r = res[0]
    RESOURCE_URLS[key] = r["url"]
    dest = RAW / f"{key}__{r['name']}"
    if refresh or not dest.exists():
        print(f"download {slug}: {r['name']}")
        try:
            dest.write_bytes(fetch(r["url"]))
        except Exception as e:
            static = STATIC / r["name"]
            if not static.exists():
                raise
            print(f"  download failed ({e}); using the copy in {static.relative_to(ROOT)}")
            dest.write_bytes(static.read_bytes())
    return dest, f"https://opendata-ajuntament.barcelona.cat/data/ca/dataset/{slug}"


def download_noise(refresh):
    """All noise rasters of the newest year: {(layer, period): path}."""
    pkg = json.loads(fetch(API + NOISE_DATASET))["result"]
    by_year = defaultdict(dict)
    for r in pkg["resources"]:
        m = NOISE_RX.fullmatch(r.get("name", ""))
        if m and NOISE_PERIOD_OF[m.group(3)] in NOISE_PERIODS:
            by_year[m.group(1)][(m.group(2), NOISE_PERIOD_OF[m.group(3)])] = r
    if not by_year:
        raise SystemExit(f"no noise raster found in {NOISE_DATASET}")
    year = max(by_year)
    missing = [p for p in NOISE_PERIODS if ("Total", p) not in by_year[year]]
    if missing:
        raise SystemExit(f"noise rasters {year}: no total for {missing}")
    paths = {}
    for key, r in sorted(by_year[year].items()):
        dest = RAW / f"soroll__{r['name']}"
        if refresh or not dest.exists():
            print(f"download {NOISE_DATASET}: {r['name']}")
            part = dest.with_name(dest.name + ".part")
            part.write_bytes(fetch(r["url"]))
            part.replace(dest)
        paths[key] = dest
    return year, paths, f"https://opendata-ajuntament.barcelona.cat/data/ca/dataset/{NOISE_DATASET}"


csv.field_size_limit(10 ** 9)


def fix_text(s):
    s = (s or "").strip().lstrip("﻿")
    if "Ã" in s or "Â" in s:  # utf-8 bytes read as latin-1
        try:
            s = s.encode("latin1").decode("utf-8")
        except UnicodeError:
            pass
    return s


def read_csv(path, delimiter=","):
    raw = path.read_bytes()
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        text = raw.decode("utf-16")
    else:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("latin1")
    return list(csv.DictReader(io.StringIO(text), delimiter=delimiter))


def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def latlon_to_utm31(lat, lon):
    """WGS84 -> UTM zone 31N (close enough to ETRS89 for snapping)."""
    a, f, k0 = 6378137.0, 1 / 298.257223563, 0.9996
    e2 = f * (2 - f)
    ep2 = e2 / (1 - e2)
    lat, lon = math.radians(lat), math.radians(lon)
    lon0 = math.radians(3.0)
    n = a / math.sqrt(1 - e2 * math.sin(lat) ** 2)
    t = math.tan(lat) ** 2
    c = ep2 * math.cos(lat) ** 2
    A = math.cos(lat) * (lon - lon0)
    m = a * ((1 - e2 / 4 - 3 * e2 ** 2 / 64 - 5 * e2 ** 3 / 256) * lat
             - (3 * e2 / 8 + 3 * e2 ** 2 / 32 + 45 * e2 ** 3 / 1024) * math.sin(2 * lat)
             + (15 * e2 ** 2 / 256 + 45 * e2 ** 3 / 1024) * math.sin(4 * lat)
             - (35 * e2 ** 3 / 3072) * math.sin(6 * lat))
    x = k0 * n * (A + (1 - t + c) * A ** 3 / 6 + (5 - 18 * t + t * t + 72 * c - 58 * ep2) * A ** 5 / 120) + 500000
    y = k0 * (m + n * math.tan(lat) * (A * A / 2 + (5 - t + 9 * c + 4 * c * c) * A ** 4 / 24
                                       + (61 - 58 * t + t * t + 600 * c - 330 * ep2) * A ** 6 / 720))
    return x, y


def load_graph(path):
    z = zipfile.ZipFile(path)
    names = z.namelist()
    nodes_name = next(n for n in names if "Nodes" in n)
    trams_name = next(n for n in names if "Trams" in n)
    nodes = {}
    for r in csv.DictReader(io.StringIO(z.read(nodes_name).decode("latin1")), delimiter=";"):
        nodes[r["C_Nus"]] = (float(r["Coord_X"]), float(r["Coord_Y"]))
    edges = []
    for r in csv.DictReader(io.StringIO(z.read(trams_name).decode("latin1")), delimiter=";"):
        a, b = r["C_Nus_I"], r["C_Nus_F"]
        if a == b or a not in nodes or b not in nodes:
            continue
        name = fix_text(r["NVia_D"]) or fix_text(r["NVia_E"])
        edges.append((a, b, float(r["LONGITUD"]), name, r["C_Tram"]))
    return nodes, edges


def largest_component(nodes, edges):
    parent = {n: n for n in nodes}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for a, b, *_ in edges:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb
    size = defaultdict(int)
    for n in nodes:
        size[find(n)] += 1
    big = max(size, key=size.get)
    keep = {n for n in nodes if find(n) == big}
    return keep


def load_trees(paths):
    trees = []
    for p in paths:
        for r in read_csv(p):
            x, y = num(r.get("x_etrs89")), num(r.get("y_etrs89"))
            if x is None or y is None:
                continue
            rad = CROWN.get((r.get("categoria_arbrat") or "").strip().upper(), CROWN_DEFAULT)
            sci = (r.get("cat_nom_cientific") or "").lower()
            if sci.startswith(PALMS):
                rad *= PALM_FACTOR
            trees.append((x, y, rad))
    return trees


def shade_per_edge(nodes, edges, trees, cell=40.0):
    grid = defaultdict(list)
    for t in trees:
        grid[(int(t[0] // cell), int(t[1] // cell))].append(t)
    out = []
    for a, b, *_ in edges:
        (ax, ay), (bx, by) = nodes[a], nodes[b]
        dx, dy = bx - ax, by - ay
        seg = math.hypot(dx, dy)
        if seg < 0.5:
            out.append(0.0)
            continue
        ux, uy = dx / seg, dy / seg
        pad = MAX_PERP + 7
        x0, x1 = int((min(ax, bx) - pad) // cell), int((max(ax, bx) + pad) // cell)
        y0, y1 = int((min(ay, by) - pad) // cell), int((max(ay, by) + pad) // cell)
        spans = []
        for gx in range(x0, x1 + 1):
            for gy in range(y0, y1 + 1):
                for tx, ty, rad in grid.get((gx, gy), ()):
                    px, py = tx - ax, ty - ay
                    along = px * ux + py * uy
                    if along < -rad or along > seg + rad:
                        continue
                    if abs(px * uy - py * ux) > MAX_PERP:
                        continue
                    spans.append((max(0.0, along - rad), min(seg, along + rad)))
        spans.sort()
        covered, cur_s, cur_e = 0.0, None, None
        for s, e in spans:
            if cur_e is None or s > cur_e:
                if cur_e is not None:
                    covered += cur_e - cur_s
                cur_s, cur_e = s, e
            else:
                cur_e = max(cur_e, e)
        if cur_e is not None:
            covered += cur_e - cur_s
        out.append(min(1.0, covered / seg))
    return out


def load_points(path, xcols, ycols, namecols):
    pts = []
    seen = set()
    for r in read_csv(path):
        r = {k.lstrip("﻿"): v for k, v in r.items() if k}
        x = next((num(r.get(c)) for c in xcols if num(r.get(c))), None)
        y = next((num(r.get(c)) for c in ycols if num(r.get(c))), None)
        if not x or not y:
            continue
        key = (round(x), round(y))
        if key in seen:  # NP-NASIA files repeat a row per attribute
            continue
        seen.add(key)
        name = " · ".join(dict.fromkeys(fix_text(r.get(c)) for c in namecols if fix_text(r.get(c))))
        pts.append((x, y, name))
    return pts


REFUGE_WORD = r"refugi\s+c[il]+m[àa]tic"


def refuge_name(name, inst):
    """(institution, readable name) of one row of the refuge list: no '*tags', no bare 'Refugi climàtic'."""
    name = re.sub(r"\s+", " ", fix_text(name)).strip()
    inst = re.sub(r"\s+", " ", fix_text(inst)).strip()
    name = re.sub(rf"\s*\*\s*{REFUGE_WORD}\s*$", "", name, flags=re.I)
    name = re.sub(rf"^{REFUGE_WORD}\s*", "", name, flags=re.I)
    name = re.sub(r"^(?:de la |del |de l')", "", name, flags=re.I).lstrip("* ")
    name = re.sub(r"^pati d'escola.*", "pati", name, flags=re.I)
    base, _, tag = name.partition("*")  # "Supermercat Consum *Balmes": the branch
    base, tag = base.strip(), tag.strip()
    if inst:
        return inst, f"{inst} ({base})" if base and base.lower() not in inst.lower() else inst
    return "", f"{base} ({tag})" if base and tag else base or tag


def load_refuges(path):
    """Climate refuges, one point per building, with readable names; closed ones left out."""
    spots, seen, closed = {}, set(), 0
    for r in read_csv(path):
        r = {k.lstrip("\ufeff"): (v or "").lstrip("\ufeff") for k, v in r.items() if k}
        x, y = num(r.get("geo_epgs_25831_x")), num(r.get("geo_epgs_25831_y"))
        rid = r.get("register_id") or (x, y, r.get("name"))
        if not x or not y or rid in seen:
            continue
        seen.add(rid)
        if re.search(r"\*\s*tancat", r.get("name", ""), re.I):  # "*Tancat per obres"
            closed += 1
            continue
        inst, label = refuge_name(r.get("name"), r.get("institution_name"))
        if not label:
            label = " ".join(filter(None, (fix_text(r.get("addresses_road_name")),
                                           r.get("addresses_start_street_number", "").strip())))
        spots.setdefault((round(x), round(y)), []).append((x, y, inst or label, label))
    pts = []
    for rows in spots.values():  # several refuges in one building: one point, every place named once
        name = rows[0][3] if len(rows) == 1 else " · ".join(dict.fromkeys(place for *_, place, _ in rows))
        pts.append((rows[0][0], rows[0][1], name))
    print(f"refugis: {len(seen)} in the list, {closed} closed -> {len(pts)} places")
    return pts


def lzw_decode(data):
    """TIFF flavour of LZW (MSB-first codes, early code-width change)."""
    out = bytearray()
    table = [bytes([i]) for i in range(256)] + [b"", b""]
    bits, pos, prev = 9, 0, None
    total = len(data) * 8
    padded = data + b"\0\0\0\0"
    while pos + bits <= total:
        chunk = int.from_bytes(padded[pos >> 3:(pos >> 3) + 4], "big")
        code = (chunk >> (32 - (pos & 7) - bits)) & ((1 << bits) - 1)
        pos += bits
        if code == 256:  # clear
            del table[258:]
            bits, prev = 9, None
            continue
        if code == 257:  # end of information
            break
        if prev is None:
            entry = table[code]
        elif code < len(table):
            entry = table[code]
            table.append(prev + entry[:1])
        else:
            entry = prev + prev[:1]
            table.append(entry)
        out += entry
        prev = entry
        if len(table) + 1 >= (1 << bits) and bits < 12:
            bits += 1
    return bytes(out)


def decode_tiff_tile(blob):
    """Single-band float32 TIFF tile -> array('f'), row-major."""
    bo = "<" if blob[:2] == b"II" else ">"
    (ifd,) = struct.unpack(bo + "I", blob[4:8])
    (count,) = struct.unpack(bo + "H", blob[ifd:ifd + 2])
    tags = {}
    for i in range(count):
        tag, typ, n, inline = struct.unpack(bo + "HHI4s", blob[ifd + 2 + 12 * i:ifd + 14 + 12 * i])
        size = {3: 2, 4: 4}.get(typ)
        if size is None:
            continue
        raw = inline if size * n <= 4 else blob[struct.unpack(bo + "I", inline)[0]:][:size * n]
        tags[tag] = struct.unpack(bo + ("H" if typ == 3 else "I") * n, raw[:size * n])
    comp = tags.get(259, (1,))[0]
    if tags.get(339, (1,))[0] != 3 or tags.get(258, (0,))[0] != 32 or tags.get(317, (1,))[0] != 1:
        raise ValueError("noise raster: expected float32 tiles without predictor")
    offsets, counts = tags.get(273) or tags.get(324), tags.get(279) or tags.get(325)
    parts = []
    for off, n in zip(offsets, counts):
        chunk = blob[off:off + n]
        if comp == 1:
            parts.append(chunk)
        elif comp == 5:
            parts.append(lzw_decode(chunk))
        elif comp in (8, 32946):
            parts.append(zlib.decompress(chunk))
        else:
            raise ValueError(f"noise raster: unsupported TIFF compression {comp}")
    raw = b"".join(parts)
    values = array("f")
    values.frombytes(raw[:len(raw) // 4 * 4])
    if (bo == "<") != (sys.byteorder == "little"):
        values.byteswap()
    return values


class NoiseRaster:
    """Point lookups in the finest zoom level of a GeoPackage gridded coverage."""

    def __init__(self, path):
        self.db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        (self.table,) = self.db.execute(
            "SELECT table_name FROM gpkg_contents WHERE data_type = '2d-gridded-coverage'").fetchone()
        if not re.fullmatch(r"[\w-]+", self.table):
            raise ValueError(f"noise raster: unexpected table name {self.table!r}")
        self.min_x, self.max_y = self.db.execute(
            "SELECT min_x, max_y FROM gpkg_tile_matrix_set WHERE table_name = ?", (self.table,)).fetchone()
        self.zoom, self.px, self.py, self.tw, self.th = self.db.execute(
            "SELECT zoom_level, pixel_x_size, pixel_y_size, tile_width, tile_height FROM gpkg_tile_matrix "
            "WHERE table_name = ? ORDER BY zoom_level DESC LIMIT 1", (self.table,)).fetchone()
        row = self.db.execute("SELECT scale, offset, data_null FROM gpkg_2d_gridded_coverage_ancillary "
                              "WHERE tile_matrix_set_name = ?", (self.table,)).fetchone()
        self.scale, self.offset, self.null = row if row else (1.0, 0.0, None)
        self.tiles = {}

    def _tile(self, col, row):
        key = (col, row)
        if key not in self.tiles:
            hit = self.db.execute(f'SELECT tile_data FROM "{self.table}" WHERE zoom_level = ? '
                                  "AND tile_column = ? AND tile_row = ?", (self.zoom, col, row)).fetchone()
            self.tiles[key] = decode_tiff_tile(hit[0]) if hit else None
        return self.tiles[key]

    def value(self, x, y):
        """dB at (x, y), or None outside the map and inside buildings (stored as 0)."""
        gx, gy = (x - self.min_x) / self.px, (self.max_y - y) / self.py
        if gx < 0 or gy < 0:
            return None
        ix, iy = int(gx), int(gy)
        tile = self._tile(ix // self.tw, iy // self.th)
        if tile is None:
            return None
        v = tile[(iy % self.th) * self.tw + ix % self.tw]
        if v != v or v < -1e30 or (self.null is not None and v == self.null):
            return None
        v = v * self.scale + self.offset
        return v if v > 0 else None


def noise_sample_points(ax, ay, bx, by):
    dx, dy = bx - ax, by - ay
    seg = math.hypot(dx, dy)
    if seg < 0.5:
        return [((ax + bx) / 2, (ay + by) / 2)]
    ux, uy = dx / seg, dy / seg
    trim = min(NOISE_TRIM, seg * 0.2)
    usable = seg - 2 * trim
    k = max(1, int(usable // NOISE_STEP) + 1)
    pts = []
    for i in range(k):
        t = trim + usable * (i + 0.5) / k
        px, py = ax + ux * t, ay + uy * t
        pts += [(px - uy * off, py + ux * off) for off in NOISE_OFFSETS]
    return pts


def sample_noise_raster(task):
    """Energetic mean dB per segment for one raster (None: no valid pixel)."""
    path, segs = task
    raster = NoiseRaster(path)
    out = []
    for seg in segs:
        vals = [v for v in (raster.value(x, y) for x, y in noise_sample_points(*seg)) if v is not None]
        out.append(10 * math.log10(sum(10 ** (v / 10) for v in vals) / len(vals)) if vals else None)
    return out


def noise_per_edge(nodes, edges, paths):
    segs = [(*nodes[a], *nodes[b]) for a, b, *_ in edges]
    keys = sorted(paths)
    workers = max(1, min(len(keys), os.cpu_count() or 1, 6))
    with multiprocessing.Pool(workers) as pool:
        results = dict(zip(keys, pool.map(sample_noise_raster, [(str(paths[k]), segs) for k in keys])))
    vals, matched = [], 0
    for i in range(len(edges)):
        per_vals = []
        for per in NOISE_PERIODS:
            total = results[("Total", per)][i]
            if total is None:
                break
            best, src = 40.0, 0
            for layer, code in NOISE_LAYER_SRC.items():
                v = results[(layer, per)][i] if (layer, per) in results else None
                if v is not None and v > best:
                    best, src = v, code
            per_vals.append((total, src))
        ok = len(per_vals) == len(NOISE_PERIODS)
        vals.append(per_vals if ok else None)
        matched += ok
    by_node = defaultdict(list)
    for i, (a, b, *_) in enumerate(edges):
        by_node[a].append(i)
        by_node[b].append(i)
    for _ in range(6):  # fill gaps (tunnels, edges off the map) from neighbouring segments
        filled = 0
        for i, (a, b, *_) in enumerate(edges):
            if vals[i] is not None:
                continue
            nb = [vals[j] for j in by_node[a] + by_node[b] if j != i and vals[j] is not None]
            if nb:
                vals[i] = [(sum(v[k][0] for v in nb) / len(nb), 0) for k in range(len(NOISE_PERIODS))]
                filled += 1
        if not filled:
            break
    vals = [v or [(NOISE_DEFAULT, 0)] * len(NOISE_PERIODS) for v in vals]
    return vals, matched


def read_arcgrid(text):
    lines = text.split("\n", 6)
    head = {}
    for line in lines[:6]:
        key, _, val = line.strip().partition(" ")
        head[key.lower()] = float(val)
    vals = array("f", map(float, lines[6].split()))
    ncols, nrows = int(head["ncols"]), int(head["nrows"])
    if len(vals) != ncols * nrows:
        raise ValueError(f"elevation grid: {len(vals)} values for {ncols}x{nrows}")
    return {"ncols": ncols, "nrows": nrows, "x0": head["xllcorner"], "y0": head["yllcorner"],
            "cell": head["cellsize"], "nodata": head.get("nodata_value", -9999.0), "z": vals}


def elevation_per_node(nodes, ids, refresh):
    """Terrain height (m) for each node id, from ICGC MET5 tiles cached in data/raw."""
    xs, ys = [nodes[n][0] for n in ids], [nodes[n][1] for n in ids]
    t = ELEV_TILE
    tx0, tx1 = int(min(xs) // t), int(max(xs) // t)
    ty0, ty1 = int(min(ys) // t), int(max(ys) // t)
    grids = {}
    for tx in range(tx0, tx1 + 1):
        for ty in range(ty0, ty1 + 1):
            dest = RAW / f"elevacio__met5_{tx * t}_{ty * t}.asc"
            if refresh or not dest.exists():
                print(f"download ICGC MET5 tile {tx * t},{ty * t}")
                body = fetch(ELEV_WCS.format(x0=tx * t, y0=ty * t, x1=(tx + 1) * t, y1=(ty + 1) * t))
                if not body.lstrip().upper().startswith(b"NCOLS"):
                    raise SystemExit(f"ICGC WCS did not return a grid: {body[:200]!r}")
                dest.write_bytes(body)
            grids[(tx, ty)] = read_arcgrid(dest.read_text(encoding="ascii"))

    def height(x, y):
        g = grids[(int(x // t), int(y // t))]
        nc, nr, c = g["ncols"], g["nrows"], g["cell"]
        # cell centres: column i at x0 + (i + 0.5) c, row j (top first) at y0 + (nr - j - 0.5) c
        fx = (x - g["x0"]) / c - 0.5
        fy = (g["y0"] + nr * c - y) / c - 0.5
        i0, j0 = max(0, min(nc - 2, int(math.floor(fx)))), max(0, min(nr - 2, int(math.floor(fy))))
        ax, ay = min(1.0, max(0.0, fx - i0)), min(1.0, max(0.0, fy - j0))
        z, nd = g["z"], g["nodata"]
        corners = [(z[j * nc + i], (1 - ax if i == i0 else ax) * (1 - ay if j == j0 else ay))
                   for j in (j0, j0 + 1) for i in (i0, i0 + 1)]
        good = [(v, w) for v, w in corners if v != nd and v > -1000]
        wsum = sum(w for _, w in good)
        if not good or wsum <= 0:
            return None
        return sum(v * w for v, w in good) / wsum

    return {n: height(*nodes[n]) for n in ids}


def fill_missing_heights(elev, edges):
    nbrs = defaultdict(list)
    for a, b, *_ in edges:
        nbrs[a].append(b)
        nbrs[b].append(a)
    for _ in range(10):
        missing = [n for n, z in elev.items() if z is None]
        if not missing:
            break
        for n in missing:
            known = [elev[m] for m in nbrs[n] if elev.get(m) is not None]
            if known:
                elev[n] = sum(known) / len(known)
    return {n: (0.0 if z is None else z) for n, z in elev.items()}


def street_names_by_code(path):
    """(type, full name) of each street in the 2019 graph, keyed by the city street code."""
    z = zipfile.ZipFile(path)
    trams = next(n for n in z.namelist() if "Trams" in n)
    seen = defaultdict(Counter)
    for r in csv.DictReader(io.StringIO(z.read(trams).decode("latin1")), delimiter=";"):
        for side in "DE":
            code, name = r[f"CVia_{side}"].strip().lstrip("0"), fix_text(r[f"NVia_{side}"])
            if code and name:
                seen[code][(fix_text(r[f"TVia_{side}"]), name)] += 1
    return {code: c.most_common(1)[0][0] for code, c in seen.items()}


def plain(s):
    s = unicodedata.normalize("NFD", s.lower())
    return re.sub(r"[^a-z0-9]+", " ", "".join(ch for ch in s if not unicodedata.combining(ch))).strip()


def load_addresses(path, nodes, ids, names_by_code):
    """Street -> runs of house numbers that share the nearest graph node.

    Returns (origin, [[name, alt_name, count, [from, to, x, y, from, to, x, y, ...]], ...]):
    each run holds numbers of one parity (one side of the street) and x, y are the metres from
    origin to that node. The page snaps x, y to its own graph, so this file never depends on
    node numbering and works with a data.json from another build (stale browser caches).
    """
    cell = 100.0
    grid = defaultdict(list)
    for i, n in enumerate(ids):
        x, y = nodes[n]
        grid[(int(x // cell), int(y // cell))].append(i)

    def nearest(x, y):
        cx, cy = int(x // cell), int(y // cell)
        best, bd = -1, float("inf")
        for r in range(0, 11):
            for gx in range(cx - r, cx + r + 1):
                for gy in range(cy - r, cy + r + 1):
                    if max(abs(gx - cx), abs(gy - cy)) != r:
                        continue
                    for i in grid.get((gx, gy), ()):
                        nx, ny = nodes[ids[i]]
                        d = (nx - x) ** 2 + (ny - y) ** 2
                        if d < bd:
                            best, bd = i, d
            if best >= 0 and bd <= (r * cell) ** 2:
                break
        return best

    streets = {}
    skipped = 0
    with open(path, encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            code = r["codi_carrer"].strip().lstrip("0")
            try:
                a = int(r["numpost_i"])
                b = int(r["numpost_f"] or a)
                x, y = float(r["x_etrs89"]), float(r["y_etrs89"])
            except (TypeError, ValueError):
                skipped += 1
                continue
            # tipusnum 1/2 = odd/even house numbers, 3 = building groups; 4-6 are ring-road points and
            # internal codes, and numbers from 9000 up are placeholders
            if not code or a <= 0 or a >= 9000 or r["tipusnum"].strip() not in ("1", "2", "3"):
                skipped += 1
                continue
            node = nearest(x, y)
            if node < 0:
                skipped += 1
                continue
            short = fix_text(r["nom_carrer"])
            kind, old = names_by_code.get(code, ("", ""))
            alt = ""
            if not old:
                name = short  # street not in the 2019 graph: no type known
            elif not short or (plain(old).endswith(plain(short)) and "?" not in old):
                name = old
            else:
                # renamed since 2019 (or the graph lost an accent): current name, graph's street type
                name = f"{kind} {short}" if kind and old.startswith(kind + " ") else short
                alt = old
            if not name:  # no name in the list and not in the graph: nothing to search it by
                skipped += 1
                continue
            st = streets.setdefault(name, {"alt": set(), "entries": []})
            if alt:
                st["alt"].add(alt)
            st["entries"].append((min(a, b), max(a, b), node))

    ox = math.floor(min(nodes[n][0] for n in ids))
    oy = math.floor(min(nodes[n][1] for n in ids))
    out, n_addr, n_runs = [], 0, 0
    for name in sorted(streets):
        st = streets[name]
        runs = []
        for parity in (1, 0):
            cur = None
            for a, b, node in sorted(e for e in st["entries"] if e[0] % 2 == parity):
                if cur and cur[2] == node:
                    cur[1] = max(cur[1], b)
                else:
                    cur = [a, b, node]
                    runs.append(cur)
        runs.sort()
        n_addr += len(st["entries"])
        n_runs += len(runs)
        flat = []
        for a, b, node in runs:
            nx, ny = nodes[ids[node]]
            flat += [a, b, round(nx - ox), round(ny - oy)]
        out.append([name, sorted(st["alt"])[0] if st["alt"] else "", len(st["entries"]), flat])
    print(f"addresses: {n_addr} entrances on {len(out)} streets -> {n_runs} runs ({skipped} skipped)")
    return (ox, oy), out


def load_forecast(path):
    xml = path.read_text(encoding="utf-8", errors="replace")
    created = re.search(r'datacreacio="([^"]+)"', xml)
    block = re.search(r'<prediccio idcomarca="13">(.*?)</prediccio>', xml, re.S)
    days = []
    if block:
        for m in re.finditer(r"<variable ([^>]*)/>", block.group(1)):
            attrs = dict(re.findall(r'(\w+)="([^"]*)"', m.group(1)))
            days.append({"date": attrs.get("data"), "tmax": num(attrs.get("tempmax")),
                         "tmin": num(attrs.get("tempmin"))})
    return {"created": created.group(1) if created else None, "comarca": "Barcelonès", "days": days}


def parse_refresh(argv):
    """Source keys to download again: --refresh (all) or --refresh=key1,key2."""
    valid = set(SOURCES) | {"soroll", "elevacio"}
    keys = set()
    for arg in argv:
        if arg == "--refresh":
            return valid
        if arg.startswith("--refresh="):
            keys |= {k.strip() for k in arg.split("=", 1)[1].split(",") if k.strip()}
    unknown = keys - valid
    if unknown:
        raise SystemExit(f"unknown --refresh keys {sorted(unknown)}; valid: {', '.join(sorted(valid))}")
    return keys


def main():
    refresh = parse_refresh(sys.argv[1:])
    RAW.mkdir(parents=True, exist_ok=True)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    files, links = {}, {}
    for key in SOURCES:
        files[key], links[key] = download(key, key in refresh)

    nodes, edges = load_graph(files["graf"])
    keep = largest_component(nodes, edges)
    edges = [e for e in edges if e[0] in keep]
    print(f"graph: {len(keep)} nodes, {len(edges)} edges (largest component)")

    trees = load_trees([files["arbrat_viari"], files["arbrat_parcs"], files["arbrat_zona"]])
    print(f"trees: {len(trees)}")
    t0 = time.time()
    shade = shade_per_edge(nodes, edges, trees)
    print(f"shade computed in {time.time() - t0:.1f}s; mean {sum(shade) / len(shade):.2f}")

    noise_year, noise_paths, links["soroll"] = download_noise("soroll" in refresh)
    t0 = time.time()
    noise, matched = noise_per_edge(nodes, edges, noise_paths)
    print(f"noise {noise_year}: {len(noise_paths)} rasters sampled in {time.time() - t0:.0f}s; "
          f"matched {matched}/{len(edges)} segments, rest filled from neighbours")

    t0 = time.time()
    elev = elevation_per_node(nodes, sorted(keep), "elevacio" in refresh)
    missing = sum(z is None for z in elev.values())
    elev = fill_missing_heights(elev, edges)
    links["elevacio"] = ELEV_LINK
    print(f"elevation: {len(elev)} nodes in {time.time() - t0:.0f}s ({missing} filled from neighbours); "
          f"{min(elev.values()):.0f}-{max(elev.values()):.0f} m")

    t0 = time.time()
    addr_origin, addresses = load_addresses(files["adreces"], nodes, sorted(keep),
                               street_names_by_code(files["graf"]))
    print(f"  addresses mapped in {time.time() - t0:.0f}s")

    fonts = load_points(files["fonts"], ["X_ETRS89"], ["Y_ETRS89"], ["NOM"])
    refugis = load_refuges(files["refugis"])
    lavabos = load_points(files["lavabos"], ["geo_epgs_25831_x"], ["geo_epgs_25831_y"], ["name"])
    lavabos = [(x, y, re.sub(r"^WC\s+P[úu]blic\s*\*?\s*", "", n, flags=re.I) or n) for x, y, n in lavabos]
    jardins = load_points(files["jardins"], ["geo_epgs_25831_x"], ["geo_epgs_25831_y"], ["name"])
    print(f"fonts {len(fonts)}, refugis {len(refugis)}, lavabos {len(lavabos)}, jardins {len(jardins)}")

    ids = sorted(keep)
    idx = {n: i for i, n in enumerate(ids)}
    ox = math.floor(min(nodes[n][0] for n in ids))
    oy = math.floor(min(nodes[n][1] for n in ids))
    flat_nodes = []
    for n in ids:
        flat_nodes += [round(nodes[n][0] - ox, 1), round(nodes[n][1] - oy, 1)]
    names, name_idx = [], {}
    flat_edges = []
    for (a, b, length, name, _), s, nz in zip(edges, shade, noise):
        if name not in name_idx:
            name_idx[name] = len(names)
            names.append(name)
        # daytime noise: dB (rounded) * 10 + loudest-source code
        flat_edges += [idx[a], idx[b], round(length, 1), round(s * 100), name_idx[name],
                       *(math.floor(db + 0.5) * 10 + src for db, src in nz)]

    def rel(pts):
        return [[round(x - ox), round(y - oy), n] for x, y, n in pts]

    data = {
        "meta": {
            "generated": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "crs": "EPSG:25831",
            "origin": [ox, oy],
            "trees": len(trees),
            "maxPerp": MAX_PERP,
            "crown": CROWN,
            "sources": links,
            # "live": the page reads the current forecast from there when it can
            "forecast": {**load_forecast(files["meteo"]), "live": RESOURCE_URLS.get("meteo")},
            "edgeStride": 5 + len(NOISE_PERIODS),
            "elevation": {"source": "ICGC MET5 (5 m)", "unit": "dm"},
            "noise": {"year": noise_year, "model": "raster", "periods": NOISE_PERIODS,
                      "sources": NOISE_SOURCES, "matched": matched},
        },
        "nodes": flat_nodes,
        "elev": [round(elev[n] * 10) for n in ids],  # decimetres, same order as nodes
        "edges": flat_edges,
        "names": names,
        "fonts": rel(fonts),
        "refugis": rel(refugis),
        "lavabos": rel(lavabos),
        "jardins": rel(jardins),
    }
    OUT.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"wrote {OUT} ({OUT.stat().st_size / 1024:.0f} KB)")
    ADDR_OUT.write_text(json.dumps({"generated": data["meta"]["generated"], "origin": addr_origin, "stride": 4,
                                    "streets": addresses}, ensure_ascii=False, separators=(",", ":")),
                        encoding="utf-8")
    print(f"wrote {ADDR_OUT} ({ADDR_OUT.stat().st_size / 1024:.0f} KB)")


if __name__ == "__main__":
    main()
