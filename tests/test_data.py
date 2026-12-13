"""Checks on the generated web/data.json and web/adreces.json, so a rebuild cannot ship broken data.

Run: python3 -I -m unittest discover -s tests
"""
import importlib.util
import json
import math
import re
import unittest
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("build", ROOT / "pipeline" / "build.py")
build = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build)

D = json.loads((ROOT / "web" / "data.json").read_text(encoding="utf-8"))
A = json.loads((ROOT / "web" / "adreces.json").read_text(encoding="utf-8"))
K = D["meta"]["edgeStride"]
N = len(D["nodes"]) // 2
ORIGIN = D["meta"]["origin"]


def node_xy(i):
    return D["nodes"][2 * i], D["nodes"][2 * i + 1]


def nearest_node(x, y):
    return min(range(N), key=lambda i: (D["nodes"][2 * i] - x) ** 2 + (D["nodes"][2 * i + 1] - y) ** 2)


def at(lat, lon):
    """Node closest to a place given in degrees."""
    x, y = build.latlon_to_utm31(lat, lon)
    return nearest_node(x - ORIGIN[0], y - ORIGIN[1])


class Data(unittest.TestCase):
    def test_meta(self):
        m = D["meta"]
        self.assertRegex(m["generated"], r"^\d{4}-\d\d-\d\d \d\d:\d\d$")
        self.assertEqual(K, 6)  # daytime noise only
        self.assertEqual(m["noise"]["periods"], ["D"])
        self.assertNotIn("presets", D)
        self.assertEqual(m["noise"]["model"], "raster")
        self.assertGreaterEqual(int(m["noise"]["year"]), 2022)
        for key in ("graf", "arbrat_viari", "soroll", "fonts", "refugis", "lavabos", "jardins", "adreces", "elevacio"):
            self.assertTrue(m["sources"].get(key, "").startswith("https://"), key)
        self.assertTrue(m["forecast"]["live"].startswith("https://opendata-ajuntament.barcelona.cat/"))

    def test_graph_size_and_edges(self):
        self.assertGreater(N, 8000)
        self.assertEqual(len(D["edges"]) % K, 0)
        m = len(D["edges"]) // K
        self.assertGreater(m, 13000)
        names = len(D["names"])
        for e in range(m):
            a, b, length, shade, name, *noise = D["edges"][K * e:K * e + K]
            self.assertTrue(0 <= a < N and 0 <= b < N and a != b, e)
            self.assertGreater(length, 0, e)
            self.assertTrue(0 <= shade <= 100, e)
            self.assertTrue(0 <= name < names, e)
            for v in noise:  # dB x 10 + main source; parks at night model very low levels
                self.assertTrue(50 <= v < 950, (e, v))
                self.assertIn(v % 10, range(8), (e, v))

    def test_every_node_is_connected(self):
        deg = [0] * N
        for e in range(len(D["edges"]) // K):
            deg[D["edges"][K * e]] += 1
            deg[D["edges"][K * e + 1]] += 1
        self.assertEqual([i for i, d in enumerate(deg) if d == 0], [])

    def test_shade_and_noise_look_like_barcelona(self):
        m = len(D["edges"]) // K
        shade = sum(D["edges"][K * e + 3] for e in range(m)) / m
        day = sum(D["edges"][K * e + 5] // 10 for e in range(m)) / m
        self.assertTrue(35 < shade < 75, shade)
        self.assertTrue(50 < day < 70, day)

    def test_elevation(self):
        self.assertEqual(len(D["elev"]), N)
        z = [v / 10 for v in D["elev"]]
        self.assertTrue(-5 < min(z) and max(z) < 520, (min(z), max(z)))
        places = {  # (lat, lon): metres, from the ICGC terrain model
            "Pl. Catalunya": ((41.3870, 2.1701), 18),
            "Sagrada Família": ((41.4036, 2.1744), 31),
            "Park Güell": ((41.4135, 2.1530), 129),
            "Barceloneta": ((41.3800, 2.1893), 4),
        }
        for name, ((lat, lon), want) in places.items():
            self.assertAlmostEqual(z[at(lat, lon)], want, delta=8, msg=name)

    def test_points_of_interest(self):
        for kind, least in (("fonts", 1000), ("refugis", 200), ("lavabos", 50), ("jardins", 20)):
            pts = D[kind]
            self.assertGreater(len(pts), least, kind)
            for x, y, *_ in pts:
                self.assertTrue(-500 < x < 16000 and -500 < y < 18000, (kind, x, y))

    def test_refuges(self):
        names = [p[2] for p in D["refugis"]]
        self.assertGreater(len(names), 450)  # the 2026 network has more than 500, some share a building
        for n in names:
            self.assertTrue(n and n == n.strip() and "  " not in n and "*" not in n, n)
            self.assertNotRegex(n.lower(), r"refugi c[il]+m[àa]tic|tancat", n)
        self.assertEqual(len(set(map(tuple, (p[:2] for p in D["refugis"])))), len(names))
        joined = "\n".join(names)
        for place in ("Biblioteca El Clot - Josep Benet · Disseny Hub Barcelona", "Parròquia de Crist Rei",
                      "Supermercat Consum (Balmes)", "Plaça de la Farga"):
            self.assertIn(place, joined)


class Addresses(unittest.TestCase):
    streets = {s[0]: s for s in A["streets"]}

    def test_format(self):
        self.assertEqual(A["stride"], 4)
        self.assertEqual(len(A["origin"]), 2)
        self.assertGreater(len(A["streets"]), 4000)
        self.assertGreater(sum(s[2] for s in A["streets"]), 150000)
        for name, alt, count, runs in A["streets"]:
            self.assertTrue(name and count > 0 and runs, name)
            self.assertEqual(len(runs) % 4, 0, name)
            for i in range(0, len(runs), 4):
                a, b = runs[i], runs[i + 1]
                self.assertTrue(0 < a <= b < 9000, (name, a, b))

    def test_every_run_sits_on_a_crossing(self):
        # The page snaps each run to the nearest crossing; with this data.json that must be exact.
        sx, sy = A["origin"][0] - ORIGIN[0], A["origin"][1] - ORIGIN[1]
        grid = defaultdict(list)
        for i in range(N):
            x, y = node_xy(i)
            grid[(int(x // 50), int(y // 50))].append((x, y))
        far = []
        for name, _, _, runs in A["streets"]:
            for i in range(0, len(runs), 4):
                x, y = runs[i + 2] + sx, runs[i + 3] + sy
                cx, cy = int(x // 50), int(y // 50)
                d = min((math.hypot(nx - x, ny - y) for gx in (cx - 1, cx, cx + 1) for gy in (cy - 1, cy, cy + 1)
                         for nx, ny in grid.get((gx, gy), ())), default=99)
                if d > 1:
                    far.append((name, runs[i]))
        self.assertEqual(far[:5], [])

    def test_known_addresses(self):
        sagrada = build.latlon_to_utm31(41.4036, 2.1744)
        name, _, _, runs = self.streets["Carrer Mallorca"]
        hit = [runs[i:i + 4] for i in range(0, len(runs), 4) if runs[i] <= 401 <= runs[i + 1] and runs[i] % 2]
        self.assertEqual(len(hit), 1)
        x, y = hit[0][2] + A["origin"][0], hit[0][3] + A["origin"][1]
        self.assertLess(math.hypot(x - sagrada[0], y - sagrada[1]), 150)
        for street in ("Avinguda Diagonal", "Gran Via Corts Catalanes", "La Rambla", "Passeig Gràcia", "Avinguda Paral·lel"):
            self.assertIn(street, self.streets)

    def test_renamed_streets_keep_the_old_name_to_search(self):
        self.assertEqual(self.streets["Plaça Correus"][1], "Plaça Antonio López")
        self.assertNotIn("?", "".join(self.streets))


if __name__ == "__main__":
    unittest.main()
