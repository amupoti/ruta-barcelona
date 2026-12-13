"""Unit tests for pipeline/build.py, on small inputs made here (no downloads).

Run: python3 -I -m unittest discover -s tests
"""
import csv
import importlib.util
import io
import math
import random
import sqlite3
import struct
import sys
import tempfile
import unittest
import zipfile
import zlib
from array import array
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("build", ROOT / "pipeline" / "build.py")
build = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build)


def pack_codes(codes):
    """(code, width) pairs -> bytes, most significant bit first, as TIFF LZW."""
    acc, n, out = 0, 0, bytearray()
    for code, width in codes:
        acc = (acc << width) | code
        n += width
        while n >= 8:
            n -= 8
            out.append((acc >> n) & 0xFF)
    if n:
        out.append((acc << (8 - n)) & 0xFF)
    return bytes(out)


def lzw_encode(data):
    """TIFF LZW encoder (early code-width change, clear when the table fills)."""
    table, width, size = {bytes([i]): i for i in range(256)}, 9, 258
    codes, w = [(256, 9)], b""
    for byte in data:
        c = bytes([byte])
        if w + c in table:
            w += c
            continue
        codes.append((table[w], width))
        if size >= 4093:
            codes.append((256, width))
            table, width, size = {bytes([i]): i for i in range(256)}, 9, 258
        else:
            table[w + c] = size
            size += 1
            if size >= (1 << width) and width < 12:
                width += 1
        w = c
    if w:
        codes.append((table[w], width))
    codes.append((257, width))
    return pack_codes(codes)


def make_tiff(values, width, height, compression=1, byteorder="<"):
    """A one-strip float32 TIFF like the tiles of the noise GeoPackages."""
    raw = array("f", values)
    if (byteorder == "<") != (sys.byteorder == "little"):
        raw.byteswap()
    data = raw.tobytes()
    if compression == 8:
        data = zlib.compress(data)
    elif compression == 5:
        data = lzw_encode(data)
    tags = [(256, 4, width), (257, 4, height), (258, 3, 32), (259, 3, compression), (273, 4, 0),
            (277, 3, 1), (279, 4, len(data)), (317, 3, 1), (339, 3, 3)]
    ifd_at = 8
    data_at = ifd_at + 2 + 12 * len(tags) + 4
    head = (b"II" if byteorder == "<" else b"MM") + struct.pack(byteorder + "HI", 42, ifd_at)
    ifd = struct.pack(byteorder + "H", len(tags))
    for tag, typ, val in tags:
        if tag == 273:
            val = data_at
        inline = struct.pack(byteorder + ("H2x" if typ == 3 else "I"), val)
        ifd += struct.pack(byteorder + "HHI", tag, typ, 1) + inline
    return head + ifd + b"\0\0\0\0" + data


class Refresh(unittest.TestCase):
    def test_keys(self):
        self.assertEqual(build.parse_refresh([]), set())
        self.assertEqual(build.parse_refresh(["--refresh=meteo, fonts"]), {"meteo", "fonts"})
        everything = build.parse_refresh(["--refresh"])
        self.assertTrue({"graf", "soroll", "elevacio", "adreces", "meteo"} <= everything)

    def test_unknown_key_stops(self):
        with self.assertRaises(SystemExit):
            build.parse_refresh(["--refresh=meteo,nope"])


class Coordinates(unittest.TestCase):
    def test_utm31_matches_the_city_address_list(self):
        # One entry of the city's address list, which gives both coordinate systems.
        x, y = build.latlon_to_utm31(41.4110185, 2.1747306)
        self.assertLess(math.hypot(x - 431026.228, y - 4584714.225), 1.0)

    def test_utm31_central_meridian(self):
        x, y = build.latlon_to_utm31(0.0, 3.0)
        self.assertAlmostEqual(x, 500000.0, delta=0.01)
        self.assertAlmostEqual(y, 0.0, delta=0.01)


class Text(unittest.TestCase):
    def test_fix_text_repairs_utf8_read_as_latin1(self):
        self.assertEqual(build.fix_text("PlaÃ§a"), "Plaça")
        self.assertEqual(build.fix_text("\ufeffCarrer "), "Carrer")  # BOM at the start of a CSV

    def test_plain(self):
        self.assertEqual(build.plain("Plaça de l'Àngel"), "placa de l angel")


class Lzw(unittest.TestCase):
    def test_tiff_spec_example(self):
        codes = [(c, 9) for c in (256, 7, 258, 8, 8, 258, 6, 6, 257)]
        self.assertEqual(build.lzw_decode(pack_codes(codes)), bytes([7, 7, 7, 8, 8, 7, 7, 6, 6]))

    def test_round_trip_with_wider_codes_and_a_clear(self):
        rnd = random.Random(7)
        data = bytes(rnd.choice(b"ab") for _ in range(3000)) + bytes(rnd.randrange(256) for _ in range(20000))
        self.assertEqual(build.lzw_decode(lzw_encode(data)), data)


class Tiff(unittest.TestCase):
    values = [55.5, 0.0, -3.4028234663852886e38, 72.25, 61.0, 49.75]

    def test_float32_tiles(self):
        for comp in (1, 5, 8):
            for bo in "<>":
                with self.subTest(compression=comp, byteorder=bo):
                    got = build.decode_tiff_tile(make_tiff(self.values, 3, 2, comp, bo))
                    self.assertEqual(list(got), list(array("f", self.values)))

    def test_rejects_other_sample_formats(self):
        blob = bytearray(make_tiff(self.values, 3, 2))
        blob[blob.index(struct.pack("<HHI", 339, 3, 1)) + 8] = 1  # sample format: unsigned int
        with self.assertRaises(ValueError):
            build.decode_tiff_tile(bytes(blob))


class NoiseRasterFile(unittest.TestCase):
    """A two-tile GeoPackage gridded coverage with 2 x 2 pixel tiles of 2 m."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "soroll.gpkg"
        db = sqlite3.connect(self.path)
        db.executescript("""
            CREATE TABLE gpkg_contents (table_name TEXT, data_type TEXT);
            CREATE TABLE gpkg_tile_matrix_set (table_name TEXT, min_x REAL, max_y REAL);
            CREATE TABLE gpkg_tile_matrix (table_name TEXT, zoom_level INT, pixel_x_size REAL,
                pixel_y_size REAL, tile_width INT, tile_height INT);
            CREATE TABLE gpkg_2d_gridded_coverage_ancillary (tile_matrix_set_name TEXT, scale REAL,
                offset REAL, data_null REAL);
            CREATE TABLE soroll (zoom_level INT, tile_column INT, tile_row INT, tile_data BLOB);
            INSERT INTO gpkg_contents VALUES ('soroll', '2d-gridded-coverage');
            INSERT INTO gpkg_tile_matrix_set VALUES ('soroll', 1000.0, 2000.0);
            INSERT INTO gpkg_tile_matrix VALUES ('soroll', 5, 4.0, 4.0, 2, 2);
            INSERT INTO gpkg_tile_matrix VALUES ('soroll', 6, 2.0, 2.0, 2, 2);
            INSERT INTO gpkg_2d_gridded_coverage_ancillary VALUES ('soroll', 1.0, 0.0, -1.0);
        """)
        db.execute("INSERT INTO soroll VALUES (6, 0, 0, ?)", (make_tiff([60, 0, -1, 70], 2, 2, 5),))
        db.execute("INSERT INTO soroll VALUES (6, 1, 0, ?)", (make_tiff([50, 51, 52, 53], 2, 2, 8),))
        db.commit()
        db.close()
        self.r = build.NoiseRaster(self.path)

    def tearDown(self):
        self.r.db.close()
        self.tmp.cleanup()

    def test_values_buildings_and_nulls(self):
        self.assertEqual(self.r.value(1001, 1999), 60)       # top-left pixel, finest zoom
        self.assertIsNone(self.r.value(1003, 1999))          # 0 = building
        self.assertIsNone(self.r.value(1001, 1997))          # data_null
        self.assertEqual(self.r.value(1003, 1997), 70)
        self.assertEqual(self.r.value(1005, 1997), 52)       # second tile
        self.assertIsNone(self.r.value(999, 1999))           # west of the map
        self.assertIsNone(self.r.value(1001, 1990))          # no tile there


class Noise(unittest.TestCase):
    def test_samples_skip_the_crossings_and_stay_near_the_axis(self):
        pts = build.noise_sample_points(0, 0, 60, 0)
        self.assertEqual(len(pts) % len(build.NOISE_OFFSETS), 0)
        xs = [x for x, _ in pts]
        self.assertGreaterEqual(min(xs), build.NOISE_TRIM)
        self.assertLessEqual(max(xs), 60 - build.NOISE_TRIM)
        self.assertLessEqual(max(abs(y) for _, y in pts), max(build.NOISE_OFFSETS))

    def test_tiny_segment_has_one_sample(self):
        self.assertEqual(build.noise_sample_points(5, 5, 5.2, 5), [(5.1, 5)])


class Shade(unittest.TestCase):
    nodes = {"a": (0.0, 0.0), "b": (100.0, 0.0)}
    edges = [("a", "b", 100.0, "Carrer Prova", "T1")]

    def shade(self, trees):
        return build.shade_per_edge(self.nodes, self.edges, trees)[0]

    def test_one_crown_covers_its_diameter(self):
        self.assertAlmostEqual(self.shade([(50, 3, 5.0)]), 0.10)

    def test_overlapping_crowns_count_once(self):
        self.assertAlmostEqual(self.shade([(50, 3, 5.0), (54, -3, 5.0)]), 0.14)

    def test_trees_too_far_from_the_axis_do_not_count(self):
        self.assertEqual(self.shade([(50, build.MAX_PERP + 1, 5.0)]), 0.0)

    def test_coverage_is_capped(self):
        self.assertEqual(self.shade([(x, 0, 6.0) for x in range(0, 101, 5)]), 1.0)


class Graph(unittest.TestCase):
    def test_largest_component(self):
        nodes = {k: (0.0, 0.0) for k in "abcdef"}
        edges = [("a", "b"), ("b", "c"), ("c", "a"), ("d", "e")]
        self.assertEqual(build.largest_component(nodes, edges), {"a", "b", "c"})


class Elevation(unittest.TestCase):
    """A 4 x 4 grid of 5 m cells at the corner of a 5 km tile, with z = 2 + x/10 + y/5."""

    x0, y0 = 430000, 4580000

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.raw_was, build.RAW = build.RAW, Path(self.tmp.name)
        self.fetch_was, build.fetch = build.fetch, self.no_network
        self.write_grid()

    def tearDown(self):
        build.RAW, build.fetch = self.raw_was, self.fetch_was
        self.tmp.cleanup()

    @staticmethod
    def no_network(url, *a, **k):
        raise AssertionError(f"tried to download {url}")

    @staticmethod
    def z(x, y):
        return 2 + x / 10 + y / 5

    def write_grid(self, holes=()):
        rows = []
        for j in range(4):  # top row first
            cy = (4 - j - 0.5) * 5
            rows.append(" ".join("-9999" if (i, j) in holes else f"{self.z((i + 0.5) * 5, cy):.4f}" for i in range(4)))
        text = (f"NCOLS 4\nNROWS 4\nXLLCORNER {self.x0}\nYLLCORNER {self.y0}\nCELLSIZE 5.0\n"
                f"NODATA_VALUE -9999.0\n" + "\n".join(rows) + "\n")
        (build.RAW / f"elevacio__met5_{self.x0}_{self.y0}.asc").write_text(text)

    def heights(self, pts):
        nodes = {i: (self.x0 + x, self.y0 + y) for i, (x, y) in enumerate(pts)}
        return build.elevation_per_node(nodes, list(nodes), refresh=False)

    def test_read_arcgrid(self):
        g = build.read_arcgrid((build.RAW / f"elevacio__met5_{self.x0}_{self.y0}.asc").read_text())
        self.assertEqual((g["ncols"], g["nrows"], g["cell"], g["x0"]), (4, 4, 5.0, self.x0))
        with self.assertRaises(ValueError):
            build.read_arcgrid("NCOLS 2\nNROWS 2\nXLLCORNER 0\nYLLCORNER 0\nCELLSIZE 5\nNODATA_VALUE -9999\n1 2 3\n")

    def test_bilinear_is_exact_on_a_plane(self):
        pts = [(4.0, 6.0), (11.3, 13.9), (7.5, 7.5)]
        for (x, y), z in zip(pts, self.heights(pts).values()):
            self.assertAlmostEqual(z, self.z(x, y), places=3)

    def test_missing_cells_are_left_out(self):
        self.write_grid(holes={(1, 2)})
        z = self.heights([(6.0, 6.0)])[0]
        self.assertIsNotNone(z)
        self.write_grid(holes={(0, 2), (1, 2), (0, 3), (1, 3)})
        self.assertIsNone(self.heights([(5.0, 5.0)])[0])

    def test_fill_missing_heights_from_neighbours(self):
        elev = {"a": 10.0, "b": None, "c": 20.0, "d": None}
        edges = [("a", "b"), ("b", "c")]
        self.assertEqual(build.fill_missing_heights(elev, edges), {"a": 10.0, "b": 15.0, "c": 20.0, "d": 0.0})


class Addresses(unittest.TestCase):
    """Street names from a tiny graph and house numbers from a tiny address list."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        cols = ["C_Tram", "C_Nus_I", "C_Nus_F", "LONGITUD", "CVia_D", "TVia_D", "NVia_D", "CVia_E", "TVia_E", "NVia_E"]
        trams = [
            ["T1", "N1", "N2", "100", "000001", "Carrer", "Carrer Vell Nom", "000001", "Carrer", "Carrer Vell Nom"],
            ["T2", "N2", "N3", "100", "191204", "Carrer", "Carrer Mallorca", "191204", "Carrer", "Carrer Mallorca"],
        ]
        buf = io.StringIO()
        w = csv.writer(buf, delimiter=";")
        w.writerow(cols)
        w.writerows(trams)
        self.graph = d / "graf.zip"
        with zipfile.ZipFile(self.graph, "w") as z:
            z.writestr("BCN_GrafVial_Trams_ETRS89_CSV.csv", buf.getvalue().encode("latin1"))
        self.nodes = {"N1": (1000.0, 2000.0), "N2": (1100.0, 2000.0), "N3": (1200.0, 2000.0)}
        rows = [  # code, current name, from, to, kind, x, y
            ("191204", "Mallorca", 1, 1, 1, 1101, 2003), ("191204", "Mallorca", 3, 5, 1, 1104, 2004),
            ("191204", "Mallorca", 7, 7, 1, 1190, 2004), ("191204", "Mallorca", 2, 2, 2, 1102, 1996),
            ("191204", "Mallorca", 4, 4, 2, 1105, 1996),
            ("191204", "Mallorca", 9999, 9999, 2, 1105, 1996),   # placeholder number
            ("191204", "Mallorca", 1400, 1400, 6, 1105, 1996),   # internal code
            ("191204", "Mallorca", 0, 0, 0, 1105, 1996),         # no number
            ("1", "Nou Nom", 10, 10, 2, 1001, 2001),               # renamed since the graph
            ("777", "Sense Graf", 1, 1, 1, 1199, 2001),            # not in the graph
            ("888", "", 5, 5, 1, 1199, 2001),                      # no name anywhere: skipped
        ]
        self.addr = d / "adreces.csv"
        with open(self.addr, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["codi_carrer", "nom_carrer", "numpost_i", "numpost_f", "tipusnum", "x_etrs89", "y_etrs89"])
            w.writerows(rows)

    def tearDown(self):
        self.tmp.cleanup()

    def run_it(self):
        names = build.street_names_by_code(self.graph)
        with redirect_stdout(io.StringIO()):
            return names, build.load_addresses(self.addr, self.nodes, ["N1", "N2", "N3"], names)

    def test_street_names_by_code(self):
        names, _ = self.run_it()
        self.assertEqual(names["191204"], ("Carrer", "Carrer Mallorca"))
        self.assertEqual(names["1"], ("Carrer", "Carrer Vell Nom"))

    def test_runs_per_side_with_coordinates(self):
        _, ((ox, oy), streets) = self.run_it()
        self.assertEqual((ox, oy), (1000, 2000))
        by = {s[0]: s for s in streets}
        name, alt, count, runs = by["Carrer Mallorca"]
        self.assertEqual((alt, count), ("", 5))
        # odd 1-5 and even 2-4 go to N2, 7 to N3; coordinates are metres from the origin
        self.assertEqual([runs[i:i + 4] for i in range(0, len(runs), 4)],
                         [[1, 5, 100, 0], [2, 4, 100, 0], [7, 7, 200, 0]])

    def test_renamed_and_unknown_streets(self):
        _, (_, streets) = self.run_it()
        by = {s[0]: s for s in streets}
        self.assertEqual(by["Carrer Nou Nom"][1], "Carrer Vell Nom")
        self.assertEqual(by["Carrer Nou Nom"][3], [10, 10, 0, 0])
        self.assertIn("Sense Graf", by)
        self.assertEqual(len(streets), 3)


class Refuges(unittest.TestCase):
    def test_names(self):
        cases = [
            (("Refugi climàtic", "Parròquia de Crist Rei"), "Parròquia de Crist Rei"),
            (("Refugi Cilmàtic", "Parròquia de Sant Vicenç de Sarrià"), "Parròquia de Sant Vicenç de Sarrià"),
            (("Refugi Climàtic Pati d'Escola Bressol", "Escola Bressol Municipal Pau"), "Escola Bressol Municipal Pau (pati)"),
            (("Refugi Climàtic de la Biblioteca", "Escola Mercè Rodoreda"), "Escola Mercè Rodoreda (Biblioteca)"),
            (("Piscina Descoberta", "Centre Esportiu Municipal Guinardó"), "Centre Esportiu Municipal Guinardó (Piscina Descoberta)"),
            (("Supermercat Consum *Balmes", ""), "Supermercat Consum (Balmes)"),
            (("Refugi Climàtic *Plaça de la Farga", ""), "Plaça de la Farga"),
            (("Espai Ajardinat Via Trajana *Refugi Climàtic", ""), "Espai Ajardinat Via Trajana"),
            (("Centre Cívic  Parc Sandaru ", ""), "Centre Cívic Parc Sandaru"),
        ]
        for (name, inst), want in cases:
            with self.subTest(name=name):
                self.assertEqual(build.refuge_name(name, inst)[1], want)

    def test_one_point_per_building_without_closed_ones(self):
        rows = [  # register, name, institution, x, y, street, number
            ("1", "Biblioteca El Clot", "", 100.2, 200.4, "Carrer A", "1"),
            ("2", "Disseny Hub Barcelona", "", 100.4, 200.2, "Carrer A", "1"),
            ("3", "Piscina Coberta", "CEM Nord", 300, 400, "Carrer B", "2"),
            ("4", "Piscina Descoberta", "CEM Nord", 300, 400, "Carrer B", "2"),
            ("5", "Ecos *Tancat per obres", "", 500, 600, "Carrer C", "3"),
            ("6", "Refugi climàtic", "", 700, 800, "Carrer de la Pau", "12"),
            ("6", "Refugi climàtic", "", 700, 800, "Carrer de la Pau", "12"),  # same register again
        ]
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "refugis.csv"
            with open(p, "w", newline="", encoding="utf-16") as f:
                w = csv.writer(f)
                w.writerow(["register_id", "name", "institution_name", "geo_epgs_25831_x", "geo_epgs_25831_y",
                            "addresses_road_name", "addresses_start_street_number"])
                w.writerows(rows)
            with redirect_stdout(io.StringIO()):
                pts = build.load_refuges(p)
        self.assertEqual(pts, [(100.2, 200.4, "Biblioteca El Clot · Disseny Hub Barcelona"), (300, 400, "CEM Nord"),
                               (700, 800, "Carrer de la Pau 12")])


class Forecast(unittest.TestCase):
    def test_reads_the_barcelones_block(self):
        xml = ('<prediccions datacreacio="2026-12-12T10:00"><prediccio idcomarca="11"><variable data="12-12-2026" '
               'tempmax="9" tempmin="1"/></prediccio><prediccio idcomarca="13"><variable data="12-12-2026" '
               'tempmax="16" tempmin="8"/><variable data="13-12-2026" tempmax="" tempmin="9"/></prediccio></prediccions>')
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "meteo.xml"
            p.write_text(xml, encoding="utf-8")
            f = build.load_forecast(p)
        self.assertEqual(f["created"], "2026-12-12T10:00")
        self.assertEqual(f["days"], [{"date": "12-12-2026", "tmax": 16.0, "tmin": 8.0},
                                     {"date": "13-12-2026", "tmax": None, "tmin": 9.0}])


if __name__ == "__main__":
    unittest.main()
