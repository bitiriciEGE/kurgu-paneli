import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "kurgu-paneli" / "scripts"))
import kurgu


class KurguTest(unittest.TestCase):
    def test_kesim_nedenleri_korunur_ve_sahneler_kayar(self):
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            (d / "work").mkdir()
            kurgu.yaz(d / "work" / "plan.json", [{"ad": "1", "kaynak_ms": 0}, {"ad": "2", "kaynak_ms": 5000}])
            kurgu.kesim_yaz(d, [(0, 2000), (3000, 10000)], [(2000, 3000, "sessizlik")], 10000)
            kalan, eski, sure = kurgu.kesim(d)
            kurgu.kesim_yaz(d, [(0, 1500), (3000, 10000)], eski, sure)
            c = json.loads((d / "work" / "cut_map.json").read_text(encoding="utf-8"))
            self.assertEqual(c["cut"], [[1.5, 2.0, "Elle kesildi"], [2.0, 3.0, "sessizlik"]])
            s = json.loads((d / "work" / "sahneler.json").read_text(encoding="utf-8"))
            self.assertEqual([(x["bas"], x["son"]) for x in s], [(0, 3.5), (3.5, 8.5)])

    def test_zaman_ve_toplama(self):
        kalan = [[1000, 2000], [5000, 6000]]
        self.assertEqual([kurgu.kurguda(kalan, x) for x in (0, 1500, 3000, 5500, 9000)], [0, 500, 1000, 1500, 2000])
        self.assertEqual(eval(kurgu.topla([str(i) for i in range(1000)])), 499500)
        self.assertEqual(kurgu.zaman(3661230), "1:01:01.23")


if __name__ == "__main__":
    unittest.main()
