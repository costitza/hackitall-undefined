import json
import os
import sys
import tempfile
import time
import unittest

V9_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if V9_ROOT not in sys.path:
    sys.path.insert(0, V9_ROOT)

from unittest.mock import MagicMock

from bot.supply_manager import SupplyManager
from bot.world_state import WorldState, core_backend


def _build_world(state_file: str, balance: int = 80_000, tick: int = 20) -> WorldState:
    w = WorldState(state_file=state_file)
    w.team_name = "Benjamin"
    w.balance = balance
    w.tick = tick
    w.playing_ticks = 500
    w.playing_ticks_explicit = True
    w.wholesale_avg = 20.0
    w.lowest_supplier_price = 18
    w.reservation_price = 60.0
    w.suppliers = [
        {"id": 1, "pricePerUnit": 18, "capacityPerTick": 500, "usedCapacity": 0, "queuedQuantity": 0},
    ]
    w.zones = {
        1: {"id": 1, "name": "Z1", "population": 600, "storeIds": [1, 2]},
    }
    w.stores = {
        1: {
            "id": 1,
            "name": "Hub",
            "shelfCapacity": 400,
            "owner": "Benjamin",
            "rating": 3.0,
            "inventory": 100,
            "price": 35,
            "zoneNames": ["Z1"],
        },
        2: {
            "id": 2,
            "name": "RivalStore",
            "shelfCapacity": 400,
            "owner": "Rival",
            "rating": 3.0,
            "inventory": 100,
            "price": 0,
            "zoneNames": ["Z1"],
        },
    }
    return w


class TestVersion9Strategies(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.state_file = os.path.join(self._tmp.name, "v9_state.json")

    def tearDown(self):
        self._tmp.cleanup()

    def test_high_rating_monetization_uses_clearing_price(self):
        # Scenario 2: rating = 4.9 and maxDemand >> inventory -> choose higher p_clear instead of 0.5*R (=30)
        w = _build_world(self.state_file, balance=200_000, tick=50)
        w.zones[1]["population"] = 1000
        w.stores[1]["rating"] = 4.9
        w.stores[1]["inventory"] = 120  # maxDemand ~ 620*1.5 = 930 >> 120
        w.stores[2]["rating"] = 3.0
        w.latest_leaderboard = [("Benjamin", 200_000, 200_000, 0), ("Rival", 200_000, 200_000, 0)]
        w.run_spy_fusion()

        plan = json.loads(core_backend.solve_joint_plan_json(w.to_snapshot_json(), 150.0, 8, 24))
        chosen_p = plan["prices"][0]["price"]
        # Clearing price around 60*(1 - 120/930) ~ 52, strictly > 0.5*R (30)
        self.assertGreater(chosen_p, 38)

    def test_spy2_detects_empty_rival_and_monetizes_monopoly(self):
        # Scenario 3: Rival hits delta = -0.04 (empty shelf) -> Spy classifies Empty -> active_sellers == 1
        w = _build_world(self.state_file, balance=200_000, tick=10)
        w.stores[1]["inventory"] = 300
        w.stores[1]["rating"] = 3.5
        w.latest_leaderboard = [("Benjamin", 200_000, 200_000, 0), ("Rival", 100_000, 100_000, 0)]
        w.update_zone_stats([{"id": 1, "name": "Z1", "stores": [{"storeId": 1, "rating": 3.5}, {"storeId": 2, "rating": 3.0}]}])

        # Tick 11: Rival drops by -0.04 (empty shelf!) and buys a contract (non-cash assets jump with delta_rev=0)
        w.tick = 11
        w.latest_leaderboard = [("Benjamin", 205_000, 205_000, 5_000), ("Rival", 90_000, 98_000, 0)]
        w.update_zone_stats([{"id": 1, "name": "Z1", "stores": [{"storeId": 1, "rating": 3.504}, {"storeId": 2, "rating": 2.96}]}])

        activity_map = dict(w.spy_activity)
        self.assertEqual(activity_map.get(2), "Empty")
        self.assertEqual(w.spy_zones[0]["active_sellers_count"], 1)
        rival_info = [r for r in w.spy_rivals if r["team_name"] == "Rival"][0]
        self.assertTrue(len(rival_info["expiry_waves"]) >= 1)

        # With active_sellers_count == 1 (local monopoly), planner raises price above 0.5*R (=30)
        plan = json.loads(core_backend.solve_joint_plan_json(w.to_snapshot_json(), 150.0, 6, 24))
        self.assertGreaterEqual(plan["prices"][0]["price"], 34)

    def test_spy2_revenue_factorization(self):
        w = _build_world(self.state_file, balance=100_000, tick=5)
        w.zones = {1: {"id": 1, "name": "Z1", "population": 500, "storeIds": [2]}}
        w.stores = {2: w.stores[2]}
        w.latest_leaderboard = [("Rival", 100_000, 100_000, 0)]
        w.run_spy_fusion()

        w.tick = 6
        # Rival sells 41 units at price 37 -> delta_rev = 1517
        w.latest_leaderboard = [("Rival", 101_517, 101_517, 1517)]
        w.run_spy_fusion()
        rival_info = w.spy_rivals[0]
        self.assertIsNotNone(rival_info["inferred_price"])
        self.assertEqual(1517 % rival_info["inferred_price"], 0)

    def test_auction_mc_rival_cap_and_anti_dnq(self):
        w = _build_world(self.state_file, balance=100_000, tick=0)
        w.stores[1]["owner"] = None
        w.stores[2]["owner"] = None
        w.latest_leaderboard = [("Benjamin", 100_000, 100_000, 0), ("Rival", 38_000, 38_000, 0)]
        w.run_spy_fusion()

        now_ms = int(time.time() * 1000)
        open_auc = [
            {
                "round_id": 1,
                "store_id": 1,
                "store_name": "Hub",
                "shelf_capacity": 400,
                "current_high_bid": 35_000,
                "current_leader": "Rival",
                "ends_at_epoch_ms": now_ms + 80,
                "zone_ids": [1],
            }
        ]
        dec = json.loads(
            core_backend.solve_auction_mc_json(
                w.to_snapshot_json(), json.dumps(open_auc), 0.55, 2, 10.0, now_ms, 1.0
            )
        )
        self.assertTrue(dec["anti_dnq"])  # <= 6 unowned stores & 0 owned
        self.assertLessEqual(dec["max_bid"], 38_001)  # Rival cash cap
        self.assertTrue(dec["should_bid_now"])

    def test_auction_mc_skips_weak_early_slot1_lots(self):
        w = _build_world(self.state_file, balance=100_000, tick=0)
        # Create 15 unowned stores: 3 mega-hubs (cap=500), 12 weak stores (cap=120)
        w.zones = {1: {"id": 1, "name": "Z1", "population": 1500, "storeIds": list(range(1, 16))}}
        w.stores = {
            i: {
                "id": i,
                "name": f"S{i}",
                "shelfCapacity": 500 if i <= 3 else 120,
                "owner": None,
                "rating": 3.0,
                "inventory": 0,
                "price": 0,
                "zoneNames": ["Z1"],
            }
            for i in range(1, 16)
        }
        w.latest_leaderboard = [("Benjamin", 100_000, 100_000, 0)]
        w.run_spy_fusion()
        now_ms = int(time.time() * 1000)
        weak_lot = [
            {
                "round_id": 10,
                "store_id": 10,
                "store_name": "S10",
                "shelf_capacity": 120,
                "current_high_bid": 0,
                "current_leader": None,
                "ends_at_epoch_ms": now_ms + 100,
                "zone_ids": [1],
            }
        ]
        dec = json.loads(
            core_backend.solve_auction_mc_json(
                w.to_snapshot_json(), json.dumps(weak_lot), 0.55, 2, 10.0, now_ms, 1.0
            )
        )
        self.assertIsNone(dec)

    def test_empty_inventory_parks_at_ceil_r_not_below_cost(self):
        w = _build_world(self.state_file, balance=80_000, tick=1)
        w.stores[1]["inventory"] = 0
        w.contracts = {}
        w.latest_leaderboard = [("Benjamin", 80_000, 80_000, 0), ("Rival", 80_000, 80_000, 0)]
        w.run_spy_fusion()
        plan = json.loads(core_backend.solve_joint_plan_json(w.to_snapshot_json(), 150.0, 8, 24))
        self.assertEqual(plan["prices"][0]["price"], 60)  # ceil(R=60), zero stockout penalty!

    def test_supply_manager_fair_split_and_congestion_escalation(self):
        w = _build_world(self.state_file, balance=24_000, tick=1)
        # Give Benjamin two equal stores so budget must be split fairly between Store 1 and Store 2
        w.stores[2]["owner"] = "Benjamin"
        w.zones[1]["storeIds"] = [1, 2]
        w.suppliers = [
            {"id": 10, "pricePerUnit": 15, "capacityPerTick": 400, "usedCapacity": 0, "queuedQuantity": 0},
            {"id": 11, "pricePerUnit": 18, "capacityPerTick": 400, "usedCapacity": 0, "queuedQuantity": 0},
        ]
        api = MagicMock()
        api.get_suppliers.return_value = w.suppliers
        api.create_contract.return_value = (True, "")
        api.cancel_contract.return_value = True

        sm = SupplyManager(api, w)
        sm._duration_probed = True
        sm.step()

        ordered_stores = {call.args[1] for call in api.create_contract.call_args_list}
        self.assertEqual(ordered_stores, {1, 2})  # Both stores stocked, neither starved!

        # Simulate stuck QUEUED contract at sup=10 -> cancel escalates bump and blacklists sup=10 for 3 ticks
        api.create_contract.reset_mock()
        w.balance = 10_000
        w.tick = 4
        w.contracts = {
            999: {
                "id": 999,
                "storeId": 1,
                "supplierId": 10,
                "quantityPerTick": 50,
                "offeredPrice": 17,
                "durationTicks": 10,
                "endTick": 12,
                "status": "QUEUED",
            }
        }
        sm.step()
        api.cancel_contract.assert_called_once_with(999)
        self.assertGreaterEqual(sm.supplier_bump.get(10, 0), 1)
        self.assertGreater(sm.congested_until.get(10, 0), 4)
        # Replacement contract avoids congested supplier 10 and uses supplier 11!
        for call in api.create_contract.call_args_list:
            self.assertEqual(call.args[0], 11)

    def test_anytime_time_budget_adherence(self):
        # Scenario 4: Verify strict time_budget_ms adherence for both 500ms (175ms budget) and 2000ms (700ms budget)
        w = _build_world(self.state_file, balance=200_000, tick=30)
        w.latest_leaderboard = [("Benjamin", 200_000, 200_000, 0), ("Rival", 200_000, 200_000, 0)]
        w.run_spy_fusion()
        snap = w.to_snapshot_json()

        for budget_ms in (175.0, 700.0):
            t0 = time.perf_counter()
            plan = json.loads(core_backend.solve_joint_plan_json(snap, budget_ms, 12, 48))
            wall_ms = (time.perf_counter() - t0) * 1000.0
            # Should finish well within budget + small JSON overhead
            self.assertLess(wall_ms, budget_ms + 120.0)
            self.assertGreater(plan["nodes_evaluated"], 0)

    def test_v9_ghost_pruning_endgame_clearing_and_94k_hub_snipe(self):
        # 1. Ghost-store pruning on map switch (24 old LOBBY stores -> 40 new AUCTION stores)
        w = _build_world(self.state_file, balance=100_000, tick=0)
        api = MagicMock()
        old_gs = {
            "phase": "LOBBY", "tick": 0,
            "zones": [{"id": 1, "name": "OldZ", "population": 500, "storeIds": list(range(1, 25))}],
            "stores": [{"id": i, "name": f"Old-{i}", "shelfCapacity": 200, "owner": None} for i in range(1, 25)],
        }
        w.update_from_game_state(old_gs, api)
        self.assertEqual(len(w.stores), 24)
        new_gs = {
            "phase": "AUCTION", "tick": 0,
            "zones": [
                {"id": 10, "name": "Prime", "population": 2200, "storeIds": [25, 26]},
                {"id": 11, "name": "Weak", "population": 300, "storeIds": list(range(27, 65))},
            ],
            "stores": [
                {"id": 25, "name": "Hub-1", "shelfCapacity": 500, "owner": None},
                {"id": 26, "name": "Hub-2", "shelfCapacity": 500, "owner": None},
            ] + [{"id": i, "name": f"Weak-{i}", "shelfCapacity": 200, "owner": None} for i in range(27, 65)],
        }
        w.update_from_game_state(new_gs, api)
        self.assertEqual(len(w.stores), 40)
        self.assertNotIn(1, w.stores)

        # 2. Single firm snipe on top Hub: does NOT telegraph at 2500ms, fires >90k at 260ms
        w.latest_leaderboard = [("Benjamin", 100_000, 100_000, 0), ("Rival", 100_000, 100_000, 0)]
        w.run_spy_fusion()
        now_ms = int(time.time() * 1000)
        lot_early = [{
            "round_id": 1, "store_id": 25, "store_name": "Hub-1", "shelf_capacity": 500,
            "current_high_bid": 76_000, "current_leader": "Rival", "ends_at_epoch_ms": now_ms + 2500, "zone_ids": [10],
        }]
        dec_early = json.loads(core_backend.solve_auction_mc_json(w.to_snapshot_json(), json.dumps(lot_early), 0.55, 2, 20.0, now_ms, 1.0))
        self.assertFalse(dec_early["should_bid_now"], "Must not telegraph early at 2500ms")

        lot_snipe = [dict(lot_early[0], ends_at_epoch_ms=now_ms + 260)]
        dec_snipe = json.loads(core_backend.solve_auction_mc_json(w.to_snapshot_json(), json.dumps(lot_snipe), 0.55, 2, 20.0, now_ms, 1.0))
        self.assertTrue(dec_snipe["should_bid_now"])
        self.assertGreater(dec_snipe["offer_bid"], 90_000)
        self.assertLessEqual(dec_snipe["offer_bid"], 94_500)
        self.assertNotEqual(dec_snipe["offer_bid"] % 10, 0)

        # 3. Endgame liquidation clearing:
        #    - 4 ticks left with 280 units (max_dem~563): clears all 280 units at high price ~52
        #    - 1 tick left with 280 units: drops to ~30 to liquidate all 280 units instead of leaving them at wholesale!
        w2 = _build_world(self.state_file, balance=200_000, tick=496)
        w2.stores[1]["inventory"] = 280
        w2.stores[1]["rating"] = 5.0
        w2.latest_leaderboard = [("Benjamin", 200_000, 200_000, 0), ("Rival", 200_000, 200_000, 0)]
        w2.run_spy_fusion()
        plan_t4 = json.loads(core_backend.solve_joint_plan_json(w2.to_snapshot_json(), 150.0, 8, 24))
        self.assertGreaterEqual(plan_t4["prices"][0]["price"], 48)

        w2.tick = 499
        plan_t1 = json.loads(core_backend.solve_joint_plan_json(w2.to_snapshot_json(), 150.0, 8, 24))
        # Exact max of sold(p)*p + (inv-sold(p))*salvage is (R + salvage)/2 = (60 + 18)/2 = 39
        self.assertEqual(plan_t1["prices"][0]["price"], 39)
        self.assertLess(plan_t1["prices"][0]["price"], plan_t4["prices"][0]["price"])


if __name__ == "__main__":
    unittest.main()
