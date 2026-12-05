import json
import os
import sys
import unittest

V9_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if V9_ROOT not in sys.path:
    sys.path.insert(0, V9_ROOT)

from bot import py_core
from bot.world_state import USING_RUST_CORE, core_backend


def _default_params() -> dict:
    return {
        "playing_ticks": 500,
        "max_contract_fraction": 0.1,
        "demand_per_customer": 1.5,
        "demand_elasticity_k": 3.0,
        "fulfillment_target": 0.8,
        "fulfillment_reward_scale": 0.02,
        "stockout_penalty_scale": 0.05,
        "rating_delta_scale": 0.05,
        "rating_floor": 0.5,
        "rating_ceiling": 5.0,
        "cancel_penalty_percent": 20.0,
        "wholesale_avg": 20.0,
        "lowest_supplier_price": 18,
        "reservation_price": 60.0,
    }


class TestExactSimParity(unittest.TestCase):
    def _run_manual_example(self, backend):
        # Worked example from GAME_MANUAL: 200 customers, 2 stores rated 3.0, R=60
        params = _default_params()
        zones = [{"id": 1, "name": "Z1", "population": 200, "store_ids": [1, 2]}]
        stores = [
            {
                "id": 1,
                "name": "Store A",
                "shelf_capacity": 500,
                "owner": "TeamA",
                "rating": 3.0,
                "inventory": 80,
                "price": 20,
                "zone_ids": [1],
            },
            {
                "id": 2,
                "name": "Store B",
                "shelf_capacity": 500,
                "owner": "TeamB",
                "rating": 3.0,
                "inventory": 50,
                "price": 40,
                "zone_ids": [1],
            },
        ]
        out = json.loads(
            backend.simulate_tick_json(
                0,
                json.dumps({"TeamA": 0, "TeamB": 0}),
                json.dumps(stores),
                json.dumps(zones),
                json.dumps([]),
                json.dumps([]),
                json.dumps(params),
            )
        )
        res_by_id = {r["store_id"]: r for r in out["results"]}
        self.assertEqual(res_by_id[1]["willing_demand"], 100)
        self.assertEqual(res_by_id[1]["sold"], 80)
        self.assertEqual(res_by_id[1]["revenue"], 1600)
        self.assertAlmostEqual(res_by_id[1]["new_rating"], 3.013889, places=6)

        self.assertEqual(res_by_id[2]["willing_demand"], 50)
        self.assertEqual(res_by_id[2]["sold"], 50)
        self.assertEqual(res_by_id[2]["revenue"], 2000)
        self.assertAlmostEqual(res_by_id[2]["new_rating"], 2.981778, places=6)

    def test_manual_worked_example_parity(self):
        self._run_manual_example(py_core)
        if USING_RUST_CORE:
            self._run_manual_example(core_backend)

    def test_multi_zone_stock_allocation_and_tiebreak(self):
        # 7 units split over 40 and 60 -> 2.8 and 4.2 -> 3 and 4
        alloc = py_core.allocate_stock_across_zones(7, [(1, 40), (2, 60)])
        self.assertEqual(alloc, {1: 3, 2: 4})
        # Exact tie 3.5 and 3.5 -> leftover goes to lower zone_id (1)
        alloc_tie = py_core.allocate_stock_across_zones(7, [(2, 50), (1, 50)])
        self.assertEqual(alloc_tie, {1: 4, 2: 3})

    def test_contract_lifecycle_and_cancel_refund(self):
        # Manual example: 10 u/tick @ 50 for 5 ticks at tick 10 -> endTick=15, active at 11 -> refund at 13 = 1200
        c = {
            "id": 1,
            "store_id": 1,
            "supplier_id": 1,
            "quantity_per_tick": 10,
            "offered_price": 50,
            "duration_ticks": 5,
            "start_tick": 11,
            "end_tick": 15,
            "status": "ACTIVE",
        }
        self.assertEqual(py_core.contract_cancel_value(c, current_tick=13, cancel_penalty_percent=20.0), 1200)

        # QUEUED activation by offered_price descending + overflow capping
        params = _default_params()
        zones = [{"id": 1, "name": "Z1", "population": 100, "store_ids": [1]}]
        stores = [
            {
                "id": 1,
                "name": "S1",
                "shelf_capacity": 20,
                "owner": "T1",
                "rating": 3.0,
                "inventory": 15,
                "price": 60,
                "zone_ids": [1],
            }
        ]
        suppliers = [{"id": 10, "price_per_unit": 18, "capacity_per_tick": 30, "used_capacity": 10, "queued_quantity": 0}]
        contracts = [
            {
                "id": 1,
                "store_id": 1,
                "supplier_id": 10,
                "quantity_per_tick": 10,
                "offered_price": 18,
                "duration_ticks": 5,
                "start_tick": 0,
                "end_tick": 5,
                "status": "ACTIVE",
            },
            {
                "id": 2,
                "store_id": 1,
                "supplier_id": 10,
                "quantity_per_tick": 15,
                "offered_price": 22,
                "duration_ticks": 5,
                "start_tick": None,
                "end_tick": 6,
                "status": "QUEUED",
            },
        ]
        out = json.loads(
            py_core.simulate_tick_json(
                0,
                json.dumps({"T1": 0}),
                json.dumps(stores),
                json.dumps(zones),
                json.dumps(suppliers),
                json.dumps(contracts),
                json.dumps(params),
            )
        )
        # 15 + 10 = 25 capped at shelf_capacity 20 (5 overflow discarded), price=60 -> 0 sold
        self.assertEqual(out["stores"][0]["inventory"], 20)
        c2 = [x for x in out["contracts"] if x["id"] == 2][0]
        self.assertEqual(c2["status"], "ACTIVE")
        self.assertEqual(c2["start_tick"], 1)


if __name__ == "__main__":
    unittest.main()
