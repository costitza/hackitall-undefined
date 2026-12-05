import os
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

V9_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if V9_DIR not in sys.path:
    sys.path.insert(0, V9_DIR)
STRAT_DIR = os.path.join(V9_DIR, "strategies")
if STRAT_DIR not in sys.path:
    sys.path.insert(0, STRAT_DIR)

from strategies import milp_supply
from strategies.beam_trading_strategy import BeamTradingStrategy
from strategies.milp_supply import RecedingHorizonSupplyPlanner
from world_state import WorldState


def _make_world(
    state_file: str,
    balance: int = 100_000,
    tick: int = 1,
    playing_ticks: int = 500,
) -> WorldState:
    w = WorldState(state_file=state_file)
    w.team_name = "Benjamin"
    w.balance = balance
    w.tick = tick
    w.playing_ticks = playing_ticks
    w.playing_ticks_explicit = True
    w.max_contract_fraction = 0.1
    w.demand_per_customer = 1.5
    w.elasticity_k = 3.0
    w.wholesale_avg = 20.0
    w.lowest_supplier_price = 18.0
    w.reservation_price = 60.0
    w.cancel_penalty_percent = 20.0
    return w


class TestMilpSupply(unittest.TestCase):
    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        self.state_file = os.path.join(self._tmp_dir.name, "v9_test_state.json")

    def tearDown(self):
        self._tmp_dir.cleanup()

    def test_1_two_stores_tight_budget_18k_allocates_by_demand_and_cash_nonnegative(self):
        """
        Test 1: 2 stores sharing a small 18,000 cash budget.
        MILP allocates goods preferentially to the higher-demand/margin store
        and respects cash[t] >= 0 across the entire planning horizon.
        """
        world = _make_world(self.state_file, balance=18_000, tick=1, playing_ticks=500)
        world.zones = {
            1: {"id": 1, "name": "RichHub", "population": 1200, "storeIds": [1, 10]},
            2: {"id": 2, "name": "SmallOutpost", "population": 120, "storeIds": [2, 11]},
        }
        world.stores = {
            1: {"id": 1, "name": "BigStore", "shelfCapacity": 500, "owner": "Benjamin", "rating": 3.5, "inventory": 0, "price": 38},
            2: {"id": 2, "name": "SmallStore", "shelfCapacity": 500, "owner": "Benjamin", "rating": 2.5, "inventory": 0, "price": 38},
            10: {"id": 10, "name": "Rival1", "shelfCapacity": 400, "owner": "RivalA", "rating": 2.5},
            11: {"id": 11, "name": "Rival2", "shelfCapacity": 400, "owner": "RivalB", "rating": 3.5},
        }
        world.suppliers = [
            {"id": 101, "pricePerUnit": 18, "capacityPerTick": 400, "usedCapacity": 0, "queuedQuantity": 0},
            {"id": 102, "pricePerUnit": 20, "capacityPerTick": 400, "usedCapacity": 0, "queuedQuantity": 0},
        ]

        planner = RecedingHorizonSupplyPlanner(time_limit=0.04, cash_floor=500.0)
        res = planner.plan(world)

        self.assertFalse(res.used_fallback)
        self.assertTrue(len(res.orders) >= 1)

        qty_by_store = {1: 0, 2: 0}
        t0_spend = 0
        for o in res.orders:
            self.assertGreaterEqual(o.quantity_per_tick, 2)
            self.assertGreaterEqual(o.duration_ticks, 2)
            qty_by_store[o.store_id] = qty_by_store.get(o.store_id, 0) + o.quantity_per_tick
            t0_spend += o.quantity_per_tick * o.offered_price * o.duration_ticks

        # High-demand store (1) must strictly receive more supply than low-demand store (2)
        self.assertGreater(qty_by_store[1], qty_by_store[2])
        # Initial spend must not exceed 18,000 cash (actually leaves >= cash_floor)
        self.assertLessEqual(t0_spend, 18_000)
        # Cash trajectory must be >= 0 on every tick of the horizon
        self.assertTrue(all(c >= 0.0 for c in res.planned_cash))

    def test_2_zero_overflow_never_exceeds_shelf_capacity(self):
        """
        Test 2: Zero overflow -> MILP never orders quantities that exceed shelfCapacity,
        accounting for existing inventory and existing deliveries.
        """
        world = _make_world(self.state_file, balance=200_000, tick=5, playing_ticks=500)
        world.zones = {
            1: {"id": 1, "name": "MegaZone", "population": 3000, "storeIds": [1]},
        }
        world.stores = {
            1: {"id": 1, "name": "TightShelf", "shelfCapacity": 100, "owner": "Benjamin", "rating": 4.0, "inventory": 70, "price": 40},
        }
        world.suppliers = [
            {"id": 101, "pricePerUnit": 18, "capacityPerTick": 1000, "usedCapacity": 0, "queuedQuantity": 0},
        ]
        # Existing active contract delivering 25/tick for ticks 6..10
        world.contracts = {
            1: {
                "id": 1,
                "storeId": 1,
                "supplierId": 101,
                "quantityPerTick": 25,
                "offeredPrice": 18,
                "durationTicks": 10,
                "startTick": 1,
                "endTick": 10,
                "status": "ACTIVE",
            }
        }

        planner = RecedingHorizonSupplyPlanner(time_limit=0.04)
        res = planner.plan(world)
        self.assertFalse(res.used_fallback)

        new_t0_qty = sum(o.quantity_per_tick for o in res.orders if o.store_id == 1)
        # At tick 7 (T+2), existing contract delivers 25; total deliveries cannot exceed shelfCapacity (100)
        self.assertLessEqual(25 + new_t0_qty, 100)
        for abs_t, deliv in res.planned_deliveries[1].items():
            self.assertLessEqual(deliv, 100, msg=f"Overflow planned at tick {abs_t}")

        # Also test already-full shelf with minimal demand -> orders 0 (or fits strictly)
        world.stores[1]["inventory"] = 100
        world.zones[1]["population"] = 10
        world.contracts = {}
        res_full = planner.plan(world)
        self.assertFalse(res_full.used_fallback)
        full_new_qty = sum(o.quantity_per_tick for o in res_full.orders)
        self.assertLessEqual(full_new_qty, 5)

    def test_3_end_of_game_ticks_left_10_no_losing_contracts_and_liquidation_aware(self):
        """
        Test 3: End of game (ticks_left = 10) -> does not sign losing contracts
        and accounts for the 80% cancel refund & inventory liquidation value.
        """
        # Case A: Store already holds excess stock relative to remaining 10 ticks -> buy 0
        world_excess = _make_world(self.state_file, balance=100_000, tick=490, playing_ticks=500)
        world_excess.zones = {1: {"id": 1, "name": "Z1", "population": 50, "storeIds": [1]}}
        world_excess.stores = {
            1: {"id": 1, "name": "Hub", "shelfCapacity": 500, "owner": "Benjamin", "rating": 3.0, "inventory": 300, "price": 40},
        }
        world_excess.suppliers = [
            {"id": 101, "pricePerUnit": 18, "capacityPerTick": 500, "usedCapacity": 0, "queuedQuantity": 0},
        ]
        planner = RecedingHorizonSupplyPlanner(time_limit=0.04)
        res_excess = planner.plan(world_excess)
        self.assertFalse(res_excess.used_fallback)
        self.assertEqual(res_excess.orders, [], "Should not buy more stock when existing inventory covers end-of-game")

        # Case B: Unprofitable high supplier price near end of game -> sign 0 losing contracts
        world_loss = _make_world(self.state_file, balance=100_000, tick=490, playing_ticks=500)
        world_loss.zones = {1: {"id": 1, "name": "Z1", "population": 400, "storeIds": [1]}}
        world_loss.stores = {
            1: {"id": 1, "name": "Hub", "shelfCapacity": 500, "owner": "Benjamin", "rating": 3.0, "inventory": 0, "price": 40},
        }
        # Price 47 with R=60 (max seg_price=51): dur=5 costs 47*5/4=58.75 > 51;
        # dur=15 with 80% refund costs (15 - 6*0.8)*47/9 = 53.27 > 51 -> strictly losing!
        world_loss.suppliers = [
            {"id": 101, "pricePerUnit": 47, "capacityPerTick": 500, "usedCapacity": 0, "queuedQuantity": 0},
        ]
        res_loss = planner.plan(world_loss)
        self.assertFalse(res_loss.used_fallback)
        self.assertEqual(res_loss.orders, [], "Must not sign loss-making contracts at end of game")

        # Case C: Profitable cheap supply at ticks_left=10 -> picks dur=15 (using 80% refund) over dur=50
        world_prof = _make_world(self.state_file, balance=100_000, tick=490, playing_ticks=500)
        world_prof.zones = {1: {"id": 1, "name": "Z1", "population": 400, "storeIds": [1]}}
        world_prof.stores = {
            1: {"id": 1, "name": "Hub", "shelfCapacity": 500, "owner": "Benjamin", "rating": 3.0, "inventory": 0, "price": 40},
        }
        world_prof.suppliers = [
            {"id": 101, "pricePerUnit": 18, "capacityPerTick": 500, "usedCapacity": 0, "queuedQuantity": 0},
        ]
        res_prof = planner.plan(world_prof)
        self.assertFalse(res_prof.used_fallback)
        self.assertTrue(len(res_prof.orders) >= 1)
        for o in res_prof.orders:
            # dur=15 has net cost (15 - 6*0.8)/9 = 1.133*P, beating dur=5 (1.25*P) and dur=50 (1.911*P)
            self.assertNotEqual(o.duration_ticks, 50)

    def test_4_execution_time_20_consecutive_calls_under_30ms_avg(self):
        """
        Test 4: 20 consecutive calls (2 stores, 30-tick horizon, 7 suppliers)
        run in under 30 ms / call on average.
        """
        world = _make_world(self.state_file, balance=90_000, tick=2, playing_ticks=500)
        world.zones = {
            1: {"id": 1, "name": "Z1", "population": 1000, "storeIds": [1, 3]},
            2: {"id": 2, "name": "Z2", "population": 700, "storeIds": [2, 4]},
        }
        world.stores = {
            1: {"id": 1, "name": "S1", "shelfCapacity": 500, "owner": "Benjamin", "rating": 3.2, "inventory": 40, "price": 38},
            2: {"id": 2, "name": "S2", "shelfCapacity": 400, "owner": "Benjamin", "rating": 2.9, "inventory": 20, "price": 38},
            3: {"id": 3, "name": "R1", "shelfCapacity": 400, "owner": "RivalA", "rating": 3.0},
            4: {"id": 4, "name": "R2", "shelfCapacity": 400, "owner": "RivalB", "rating": 3.0},
        }
        world.suppliers = [
            {"id": i, "pricePerUnit": 18 + (i % 7), "capacityPerTick": 350, "usedCapacity": 50, "queuedQuantity": 0}
            for i in range(1, 8)
        ]

        planner = RecedingHorizonSupplyPlanner(time_limit=0.04)
        # Warm-up call
        warm = planner.plan(world)
        self.assertFalse(warm.used_fallback)

        t0 = time.perf_counter()
        for step in range(20):
            world.tick = 2 + step
            res = planner.plan(world)
            self.assertFalse(res.used_fallback)
        total_ms = (time.perf_counter() - t0) * 1000.0
        avg_ms = total_ms / 20.0
        self.assertLess(avg_ms, 30.0, msg=f"Average MILP solve time {avg_ms:.2f} ms >= 30 ms")

    def test_5_clean_fallback_when_highspy_missing_or_infeasible(self):
        """
        Verify BeamTradingStrategy cleanly falls back to v8 supply logic when highspy
        is unavailable or when the solver fails to find an optimal solution.
        """
        api = MagicMock()
        api.create_contract.return_value = (True, "")
        api.set_price.return_value = True

        world = _make_world(self.state_file, balance=250_000, tick=0, playing_ticks=500)
        world.zones = {1: {"id": 1, "name": "Z1", "population": 1000, "storeIds": [1]}}
        world.stores = {
            1: {"id": 1, "name": "Hub", "shelfCapacity": 500, "owner": "Benjamin", "rating": 3.0, "inventory": 0, "price": 36},
        }
        world.suppliers = [
            {"id": 10, "pricePerUnit": 18, "capacityPerTick": 200, "usedCapacity": 0, "queuedQuantity": 0},
        ]
        api.get_suppliers.return_value = world.suppliers

        with patch.object(milp_supply, "_HIGHS_AVAILABLE", False):
            strat = BeamTradingStrategy(api, world)
            strat._duration_probed = True
            strat.decide_and_act()

        self.assertTrue(api.create_contract.called)
        _, _, qty, offered_price, dur = api.create_contract.call_args_list[0][0]
        self.assertGreaterEqual(qty, 1)
        self.assertGreater(offered_price, 18)  # v8 scarcity bump
        self.assertEqual(dur, 50)              # v8 max duration in scarcity

        # Also verify fallback when HiGHS returns kTimeLimit
        api.reset_mock()
        world.balance = 250_000
        world.suppliers[0]["usedCapacity"] = 0
        mock_h = MagicMock()
        mock_h.getModelStatus.return_value = milp_supply.highspy.HighsModelStatus.kTimeLimit
        planner = RecedingHorizonSupplyPlanner(time_limit=0.04)
        with patch.object(planner, "_create_highs", return_value=mock_h):
            strat2 = BeamTradingStrategy(api, world, supply_planner=planner)
            strat2._duration_probed = True
            strat2.decide_and_act()
        self.assertTrue(api.create_contract.called)

    def test_6_beam_trading_integration_passes_planned_deliveries_to_beam_search(self):
        """
        Verify BeamTradingStrategy calls RecedingHorizonSupplyPlanner first, submits t=0
        contracts, and passes planned_deliveries (including T+2) into _beam_search_price.
        """
        api = MagicMock()
        api.create_contract.return_value = (True, "")
        api.set_price.return_value = True

        world = _make_world(self.state_file, balance=100_000, tick=0, playing_ticks=500)
        world.zones = {1: {"id": 1, "name": "Z1", "population": 800, "storeIds": [1]}}
        world.stores = {
            1: {"id": 1, "name": "Hub", "shelfCapacity": 400, "owner": "Benjamin", "rating": 3.0, "inventory": 50, "price": 0},
        }
        world.suppliers = [
            {"id": 1, "pricePerUnit": 18, "capacityPerTick": 500, "usedCapacity": 0, "queuedQuantity": 0},
        ]
        api.get_suppliers.return_value = world.suppliers

        strat = BeamTradingStrategy(api, world)
        strat._duration_probed = True

        captured_plans = []
        orig_beam = strat._beam_search_price

        def spy_beam(*args, **kwargs):
            captured_plans.append(kwargs.get("planned_deliveries"))
            return orig_beam(*args, **kwargs)

        strat._beam_search_price = spy_beam
        strat.decide_and_act()

        self.assertTrue(api.create_contract.called)
        self.assertTrue(api.set_price.called)
        self.assertEqual(len(captured_plans), 1)
        plan_map = captured_plans[0]
        self.assertIsNotNone(plan_map)
        # Delivery at T+2 (= tick 2) must reflect the t=0 contract signed now
        self.assertGreater(plan_map.get(2, 0), 0)

    def test_7_supplier_capacity_expiry_and_bump_regimes(self):
        """
        Verify MILP sees supplier capacity released when existing ACTIVE contracts expire
        and applies +2/+3 bump at Tick 0-1 / scarcity vs 0 bump in abundance.
        """
        # Scarcity / Tick 0 -> positive bump
        world_sc = _make_world(self.state_file, balance=80_000, tick=0, playing_ticks=500)
        world_sc.zones = {1: {"id": 1, "name": "Z1", "population": 1000, "storeIds": [1]}}
        world_sc.stores = {
            1: {"id": 1, "name": "Hub", "shelfCapacity": 400, "owner": "Benjamin", "rating": 3.0, "inventory": 0, "price": 36},
        }
        world_sc.suppliers = [
            {"id": 1, "pricePerUnit": 18, "capacityPerTick": 200, "usedCapacity": 0, "queuedQuantity": 0},
        ]
        planner = RecedingHorizonSupplyPlanner(time_limit=0.04)
        res_sc = planner.plan(world_sc)
        self.assertFalse(res_sc.used_fallback)
        self.assertTrue(len(res_sc.orders) >= 1)
        self.assertIn(res_sc.orders[0].offered_price - 18, (2, 3))

        # Abundance at tick 10 -> bump == 0
        world_ab = _make_world(self.state_file, balance=80_000, tick=10, playing_ticks=500)
        world_ab.zones = {1: {"id": 1, "name": "Z1", "population": 200, "storeIds": [1]}}
        world_ab.stores = {
            1: {"id": 1, "name": "Hub", "shelfCapacity": 400, "owner": "Benjamin", "rating": 3.0, "inventory": 0, "price": 36},
        }
        world_ab.suppliers = [
            {"id": 1, "pricePerUnit": 18, "capacityPerTick": 2000, "usedCapacity": 0, "queuedQuantity": 0},
        ]
        res_ab = planner.plan(world_ab)
        self.assertFalse(res_ab.used_fallback)
        self.assertTrue(len(res_ab.orders) >= 1)
        self.assertEqual(res_ab.orders[0].offered_price, 18)

        # Active contract occupying 100% of supplier capacity until endTick=5 releases at tick 6
        world_exp = _make_world(self.state_file, balance=80_000, tick=2, playing_ticks=500)
        world_exp.zones = {1: {"id": 1, "name": "Z1", "population": 400, "storeIds": [1]}}
        world_exp.stores = {
            1: {"id": 1, "name": "Hub", "shelfCapacity": 400, "owner": "Benjamin", "rating": 3.0, "inventory": 0, "price": 36},
        }
        world_exp.suppliers = [
            {"id": 1, "pricePerUnit": 18, "capacityPerTick": 100, "usedCapacity": 100, "queuedQuantity": 0},
        ]
        world_exp.contracts = {
            1: {
                "id": 1,
                "storeId": 1,
                "supplierId": 1,
                "quantityPerTick": 100,
                "offeredPrice": 18,
                "durationTicks": 5,
                "startTick": 1,
                "endTick": 5,
                "status": "ACTIVE",
            }
        }
        res_exp = planner.plan(world_exp)
        self.assertFalse(res_exp.used_fallback)
        # Cannot sign at t=0 (capacity 0 until tick 5), but future ticks (e.g. tick 7+) get replenished
        self.assertEqual(res_exp.orders, [])
        self.assertGreater(res_exp.planned_deliveries[1].get(7, 0), 0)


if __name__ == "__main__":
    unittest.main()
