"""Formulele verificate pe exemplele din GAME_MANUAL.md + un meci offline complet."""
import unittest

import model as M
from sim.engine import World
from sim.maps import default_map


class ModelTest(unittest.TestCase):
    def test_allocate_manual_example(self):
        self.assertEqual(M.allocate_stock(7, [40, 60]), [3, 4])
        self.assertEqual(M.allocate_stock(30, [20, 40]), [10, 20])
        self.assertEqual(M.allocate_stock(0, [5, 5]), [0, 0])

    def test_java_round(self):
        self.assertEqual(M.jround(2.5), 3)
        self.assertEqual(M.jround(3.5), 4)
        self.assertEqual(M.jround(2.4999), 2)

    def test_shield_really_zero(self):
        res = 3 * (23 + 18 + 22 + 19 + 23 + 24 + 24) / 7          # harta Default: 65.57
        shield = M.shield_price(res)
        self.assertEqual(shield, 66)
        frac = max(0.0, 1 - shield / res)
        self.assertEqual(M.willing(168, frac), 0)
        # vechea idee R−1 (65) încă lasă clienți -> penalizare de stockout
        self.assertGreater(M.willing(168, max(0.0, 1 - 65 / res)), 0)

    def test_rating_worked_example(self):
        gp = M.GameParams(playing_ticks=10)
        stores = [{"name": "A", "shelfCapacity": 500}, {"name": "B", "shelfCapacity": 500}]
        zones = [{"name": "Z", "population": 200, "stores": ["A", "B"]}]
        sups = [{"name": "S", "pricePerUnit": 20, "capacityPerTick": 1000}]
        w = World.from_yaml_like(gp, stores, zones, sups)
        w.teams = {"a": {"balance": 0, "revenue": 0}, "b": {"balance": 0, "revenue": 0}}
        w.stores[1].update(owner="a", price=20, inv=80)
        w.stores[2].update(owner="b", price=40, inv=50)
        w.step()
        self.assertAlmostEqual(w.stores[1]["rating"], 3.013889, places=5)
        self.assertAlmostEqual(w.stores[2]["rating"], 2.981778, places=5)
        self.assertEqual(w.teams["a"]["revenue"], 1600)
        self.assertEqual(w.teams["b"]["revenue"], 2000)

    def test_refund_manual_example(self):
        # 10 unități × 50 × 5 ticks, activ la 11, anulat după tick 13 -> 1200
        self.assertEqual(M.contract_refund(50, 10, 5, "ACTIVE", 11, 15, 13, 20), 1200)
        self.assertEqual(M.contract_refund(50, 10, 5, "QUEUED", None, 15, 12, 20), 2000)

    def test_duration_end_game(self):
        T, cap = 50, 5
        self.assertEqual(M.best_duration(10, T, cap), 5)
        self.assertEqual(M.best_duration(47, T, cap), 4)   # se termină la T+1
        self.assertEqual(M.best_duration(48, T, cap), 3)
        self.assertEqual(M.best_duration(49, T, cap), 0)   # n-ar mai livra nimic
        # încă ACTIVE la final e mai ieftin pe unitate decât terminat fix la T
        overshoot = M.unit_cost(19, 47, 4, T, 20)
        exact = M.unit_cost(19, 47, 3, T, 20)
        self.assertLess(overshoot, exact)

    def test_offline_match_beats_naive(self):
        from sim.offline import run_match
        r = run_match(default_map(), ticks=30, dragons=1, naive=6, aggressive=0, seed=2)
        self.assertEqual(r["ranking"][0], "dragon0")
        self.assertLess(r["bot_ms_per_tick"], 400)


if __name__ == "__main__":
    unittest.main()
