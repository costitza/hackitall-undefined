import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from unbiased_map_gen import ARCHETYPES, generate_unbiased_map, write_map_zip


class TestUnbiasedMapGen(unittest.TestCase):
    def test_all_archetypes_valid_and_diverse(self):
        metas = {}
        for idx, arch in enumerate(ARCHETYPES):
            files, meta = generate_unbiased_map(seed=100 + idx, archetype=arch, players=20, stores_per_player=2)
            metas[arch] = meta
            expected_files = {
                "map.yaml",
                "stores.yaml",
                "zones.yaml",
                "suppliers.yaml",
                "outline.json",
                "zones-geo.json",
                "stores-geo.json",
            }
            self.assertEqual(set(files.keys()), expected_files)

            stores_geo = json.loads(files["stores-geo.json"])
            zones_geo = json.loads(files["zones-geo.json"])
            self.assertEqual(len(stores_geo), 40)
            self.assertEqual(len(zones_geo), meta["zones"])
            for sg in stores_geo:
                self.assertGreaterEqual(len(sg["zones"]), 1)

        self.assertLess(metas["scarcity_bottleneck"]["supply_demand_ratio"], 0.80)
        self.assertGreater(metas["abundance_price_war"]["supply_demand_ratio"], 1.30)
        self.assertLessEqual(metas["isolated_archipelago"]["multi_zone_stores"], 3)

    def test_zip_export_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_zip = Path(tmp) / "test_map.zip"
            files, _ = generate_unbiased_map(seed=777, archetype="pareto_unequal", players=10, stores_per_player=2)
            write_map_zip(out_zip, files)
            self.assertTrue(out_zip.exists())
            with zipfile.ZipFile(out_zip, "r") as zf:
                self.assertIn("map.yaml", zf.namelist())
                self.assertIn("stores-geo.json", zf.namelist())


if __name__ == "__main__":
    unittest.main()
