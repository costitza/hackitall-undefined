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

    def test_8_v11_empty_shelf_shield_and_no_early_scarcity_cancel_and_wait_cost(self):
        """
        Verify v11 upgrades:
          1. Empty shelf + zero next delivery sets price == ceil(R) (zero stockout penalty).
          2. Scarcity tick-2 queued 10t contracts are NOT churn-cancelled even when balance < 12k.
          3. Early Slot 1 auction applies gentle wait_cost discount when >=2 comparable stores remain.
        """
        from strategies.auction_strategy import AuctionStrategy

        api = MagicMock()
        api.get_suppliers.return_value = [
            {"id": 1, "pricePerUnit": 18, "capacityPerTick": 200, "usedCapacity": 0, "queuedQuantity": 0}
        ]
        api.create_contract.return_value = (True, "")
        api.set_price.return_value = True

        w = _make_world(self.state_file, balance=6_000, tick=2, playing_ticks=500)
        w.reservation_price = 65.6
        w.zones = {1: {"id": 1, "name": "Z1", "population": 1000, "storeIds": [1]}}
        w.stores = {
            1: {"id": 1, "name": "Hub", "shelfCapacity": 400, "owner": "Benjamin", "rating": 3.0, "inventory": 0, "price": 40}
        }
        w.contracts = {
            99: {
                "id": 99,
                "storeId": 1,
                "supplierId": 1,
                "quantityPerTick": 40,
                "offeredPrice": 20,
                "durationTicks": 10,
                "endTick": 10,
                "status": "QUEUED",
            }
        }
        strat = BeamTradingStrategy(api, w)
        strat._duration_probed = True
        strat.decide_and_act()
        self.assertFalse(api.cancel_contract.called, "Must not cancel queued 10t contract at tick 2 in scarcity")
        self.assertTrue(api.set_price.called)
        self.assertEqual(api.set_price.call_args[0][1], 66, "Empty shelf must park at ceil(R)=66")

        # Early Slot 1 wait_cost check
        w_auc = _make_world(self.state_file, balance=100_000, tick=0, playing_ticks=500)
        w_auc.reservation_price = 65.6
        w_auc.zones = {i: {"id": i, "name": f"Z{i}", "population": 900, "storeIds": [i]} for i in range(1, 25)}
        w_auc.stores = {i: {"id": i, "name": f"S{i}", "shelfCapacity": 500, "owner": None} for i in range(1, 25)}
        w_auc.open_auctions = {
            1: {"roundId": 1, "storeId": 1, "storeName": "S1", "currentHighBid": 85_000, "currentLeader": "other", "endsAtEpochMs": int(time.time() * 1000) + 120}
        }
        api_auc = MagicMock()
        auc_strat = AuctionStrategy(api_auc, w_auc)
        auc_strat._rtt_p90_ms = 10.0
        auc_strat.decide_and_act()
        self.assertFalse(api_auc.bid.called, "Wait_cost discount should cap early Slot 1 below 85k when many equal hubs remain")

    def test_9_v11_stale_leaderboard_guard_and_insufficient_balance_sync(self):
        """
        Verify v11 protects local balance against stale leaderboard overwrites after spend
        and immediately refreshes balance from /teams/me on Insufficient balance without spamming.
        """
        api = MagicMock()
        api.get_suppliers.return_value = [
            {"id": 1, "pricePerUnit": 20, "capacityPerTick": 500, "usedCapacity": 0, "queuedQuantity": 0},
            {"id": 2, "pricePerUnit": 21, "capacityPerTick": 500, "usedCapacity": 0, "queuedQuantity": 0},
        ]
        api.create_contract.side_effect = [
            (False, '{"error":"Insufficient balance: need 40000"}'),
            (True, ""),
        ]
        api.get_me.return_value = {"balance": 4146}
        api.set_price.return_value = True

        w = _make_world(self.state_file, balance=76_000, tick=5, playing_ticks=500)
        w.phase = "PLAYING"
        w.zones = {1: {"id": 1, "name": "Z1", "population": 1000, "storeIds": [1]}}
        w.stores = {1: {"id": 1, "name": "Hub", "shelfCapacity": 600, "owner": "Benjamin", "rating": 3.0, "inventory": 50, "price": 40}}
        w.record_spend(71_854)
        self.assertEqual(w.balance, 4146)
        # Stale leaderboard snapshot from same tick must NOT overwrite 4146 back up to 76000
        w.update_leaderboard([{"teamName": "Benjamin", "balance": 76_000, "score": 76_000}])
        self.assertEqual(w.balance, 4146)

        # Simulate inflated balance triggering Insufficient balance -> breaks after 1 call & syncs
        w.balance = 80_000
        strat = BeamTradingStrategy(api, w)
        strat._duration_probed = True
        strat.decide_and_act()
        self.assertEqual(api.create_contract.call_count, 1)
        self.assertEqual(w.balance, 4146)
        # Once ticks advance past last_spend_tick + 1, leaderboard updates balance normally
        w.tick += 2
        w.update_leaderboard([{"teamName": "Benjamin", "balance": 12_500, "score": 12_500}])
        self.assertEqual(w.balance, 12_500)

    def test_10_v11_wifi_fast_tick_optimistic_contracts_and_nonblocking_lock(self):
        """
        Verify v11 Wi-Fi / 500ms-tick fixes:
          1. world_lock is NEVER held while executing HTTP calls (get_suppliers, create_contract, set_price).
          2. Successful create_contract immediately records optimistic/synthetic contract in world.contracts
             so rapid ticks do not double-order, and SSE reconcile replaces synthetic ID with real ID.
          3. Fast-tick mode (tick_interval_ms=500) guards balance across 2 rapid ticks after spend.
        """
        import threading

        lock = threading.Lock()
        lock_states_during_http: list[tuple[str, bool]] = []

        api = MagicMock()
        api.last_rtt_ms = 280.0
        api.last_status = 200
        api.last_created_contract = None

        def check_suppliers():
            lock_states_during_http.append(("get_suppliers", lock.locked()))
            return [{"id": 1, "pricePerUnit": 20, "capacityPerTick": 500, "usedCapacity": 0, "queuedQuantity": 0}]

        def check_create(*args):
            lock_states_during_http.append(("create_contract", lock.locked()))
            return (True, "")

        def check_price(*args):
            lock_states_during_http.append(("set_price", lock.locked()))
            return True

        api.get_suppliers.side_effect = check_suppliers
        api.create_contract.side_effect = check_create
        api.set_price.side_effect = check_price

        w = _make_world(self.state_file, balance=89_800, tick=1, playing_ticks=500)
        w.phase = "PLAYING"
        w.tick_interval_ms = 500.0
        w.zones = {1: {"id": 1, "name": "Z1", "population": 1000, "storeIds": [1]}}
        w.stores = {1: {"id": 1, "name": "Hub", "shelfCapacity": 600, "owner": "Benjamin", "rating": 3.0, "inventory": 50, "price": 35}}

        strat = BeamTradingStrategy(api, w, world_lock=lock)
        strat._duration_probed = True
        strat.decide_and_act()

        # Verify zero HTTP calls ran with world_lock held
        self.assertTrue(len(lock_states_during_http) >= 2)
        for name, was_locked in lock_states_during_http:
            self.assertFalse(was_locked, msg=f"world_lock was held during HTTP call {name}!")

        # Synthetic optimistic contract must exist in w.contracts immediately after signing
        syn_contracts = [c for cid, c in w.contracts.items() if isinstance(cid, int) and cid < 0]
        self.assertTrue(len(syn_contracts) >= 1)
        signed_qty = syn_contracts[0]["quantityPerTick"]

        # Fast-tick leaderboard from tick + 2 must still NOT overwrite spend
        w.tick += 2
        w.update_leaderboard([{"teamName": "Benjamin", "balance": 89_800, "score": 89_800}])
        self.assertLess(w.balance, 89_800)

        # SSE reconcile replaces synthetic contract cleanly with real server contract ID
        w.reconcile_contracts_from_sse(
            [{"id": 777, "storeId": 1, "supplierId": 1, "quantityPerTick": signed_qty, "offeredPrice": syn_contracts[0]["offeredPrice"], "durationTicks": syn_contracts[0]["durationTicks"], "endTick": w.tick + 10, "status": "QUEUED"}],
            [],
            [],
        )
        self.assertIn(777, w.contracts)
        self.assertEqual([k for k in w.contracts if isinstance(k, int) and k < 0], [])

    def test_11_finished_to_new_round_reset_tick_zero_and_wifi_auction_snipe(self):
        """Verify FINISHED->LOBBY/AUCTION/PLAYING resets tick to 0 and Wi-Fi snipe/anti-DNQ fires reliably."""
        from sse_listener import SSEListener
        from strategies.auction_strategy import AuctionStrategy

        api = MagicMock()
        api.last_server_offset_ms = 0.0
        api.last_rtt_ms = 240.0
        w = _make_world(self.state_file, balance=100_000, tick=500, playing_ticks=500)
        w.phase = "FINISHED"
        w.stores = {1: {"id": 1, "name": "Old", "shelfCapacity": 200, "owner": "Benjamin"}}
        auc = AuctionStrategy(api, w)
        auc._rtt_p90_ms = 240.0
        auc._seen_round_ids.update(range(1, 30))
        auc._probed_rounds.add(99)
        auc._total_auction_rounds_est = 36
        trad = MagicMock()
        listener = SSEListener(api, w, auc, trad)

        # Transition from FINISHED (tick=500) into LOBBY with tick=0 must clear old stores & set tick=0
        api.get_game_state.return_value = {"phase": "LOBBY", "tick": 0, "stores": [], "zones": []}
        api.get_me.return_value = {"teamName": "Benjamin", "balance": 100_000}
        api.get_suppliers.return_value = []
        done = listener._dispatch_event("tick", {"tick": 0, "phase": "LOBBY", "leaderboard": []})
        self.assertFalse(done)
        self.assertEqual(w.tick, 0)
        self.assertEqual(w.stores, {})
        self.assertEqual(auc._seen_round_ids, set())
        self.assertEqual(auc._probed_rounds, set())

        # Late 36-store auction with 0 stores owned triggers anti_dnq & Wi-Fi snipe window (~568ms)
        w.phase = "AUCTION"
        w.stores = {i: {"id": i, "name": f"Outpost-{i}", "shelfCapacity": 250, "owner": None if i > 14 else f"Rival{i}"} for i in range(1, 37)}
        w.zones = {1: {"id": 1, "name": "Z1", "population": 1000, "storeIds": list(range(1, 37))}}
        auc._total_auction_rounds_est = 36
        auc._seen_round_ids.update(range(1, 21))  # >55% rounds seen -> anti_dnq activates
        auc._probed_rounds.add(55)
        w.open_auctions = {
            55: {
                "roundId": 55,
                "storeId": 33,
                "storeName": "Outpost-33",
                "currentHighBid": 12_981,
                "currentLeader": "RivalX",
                "endsAtEpochMs": int(time.time() * 1000) + 480,
            }
        }
        auc.decide_and_act()
        self.assertTrue(api.bid.called, "Wi-Fi snipe must fire at ms_rem=480ms when RTT_p90=240ms and anti_dnq is active")
        self.assertEqual(api.bid.call_args[0][0], 55)
        self.assertGreater(api.bid.call_args[0][1], 12_981)

    def test_12_v11_clock_offset_sub600_integer_R_shield_and_queued_deadlock(self):
        """
        Verify v11 upgrades:
          1. Sub-600ms server clock skew (~+450ms) is captured from auction-open SSE events.
          2. Integer R=50.0 pre-prices and shields at 51 (>R), not 50 (<=R).
          3. Deadlocked 10t QUEUED contract is cancelled when inventory=0, active_flow=0, balance<8k.
          4. Tick-1 scarcity diversifies across multiple suppliers instead of putting 100% on one queue.
        """
        from sse_listener import SSEListener
        from strategies.auction_strategy import AuctionStrategy

        api = MagicMock()
        api.last_server_offset_ms = None
        api.bid.return_value = True
        api.set_price.return_value = True
        api.cancel_contract.return_value = True
        api.create_contract.return_value = (True, "")

        w = _make_world(self.state_file, balance=40_000, tick=1, playing_ticks=500)
        w.phase = "AUCTION"
        w.reservation_price = 50.0
        w.auction_settings = {"roundDurationSeconds": 10, "maxStoresPerTeam": 2, "bidCooldownMs": 500}
        w.zones = {1: {"id": 1, "name": "Z1", "population": 1000, "storeIds": [1]}}
        w.stores = {1: {"id": 1, "name": "S1", "shelfCapacity": 300, "owner": "Benjamin", "rating": 2.9, "inventory": 0, "price": 0}}
        auc = AuctionStrategy(api, w)
        auc._rtt_p90_ms = 20.0
        trad = MagicMock()
        listener = SSEListener(api, w, auc, trad)

        # 1. +450ms server clock offset captured on freshly opened round
        ends_ms = int((time.time() * 1000.0) + 10_450.0)
        listener._dispatch_event("auction", {"roundId": 701, "storeId": 1, "storeName": "S1", "currentHighBid": 0, "endsAtEpochMs": ends_ms})
        self.assertGreater(w.clock_offset_ms, 300.0)
        self.assertLess(w.clock_offset_ms, 600.0)

        # 2. Integer R=50.0 pre-prices at 51 (>R)
        listener._set_initial_auction_prices()
        self.assertEqual(w.stores[1]["price"], 51)

        # 3. Deadlocked 10t QUEUED contract cancelled at tick=3 with 0 inv, 0 active, balance=633
        w.phase = "PLAYING"
        w.tick = 3
        w.balance = 633
        w.suppliers = [
            {"id": 1, "pricePerUnit": 23, "capacityPerTick": 200, "usedCapacity": 0, "queuedQuantity": 0},
            {"id": 2, "pricePerUnit": 25, "capacityPerTick": 200, "usedCapacity": 0, "queuedQuantity": 0},
        ]
        api.get_suppliers.return_value = w.suppliers
        w.contracts = {
            8177: {"id": 8177, "storeId": 1, "supplierId": 1, "quantityPerTick": 100, "offeredPrice": 23, "durationTicks": 10, "endTick": 11, "status": "QUEUED"}
        }
        strat = BeamTradingStrategy(api, w)
        strat._duration_probed = True
        strat.decide_and_act()
        api.cancel_contract.assert_called_with(8177)

        # 4. Tick-1 scarcity diversifies across >=2 suppliers instead of 100% on cheapest
        w2 = _make_world(self.state_file, balance=60_000, tick=1, playing_ticks=500)
        w2.zones = {1: {"id": 1, "name": "Z1", "population": 2000, "storeIds": [1, 2]}}
        w2.stores = {
            1: {"id": 1, "name": "S1", "shelfCapacity": 300, "owner": "Benjamin", "rating": 3.0, "inventory": 0, "price": 35},
            2: {"id": 2, "name": "S2", "shelfCapacity": 300, "owner": "Benjamin", "rating": 3.0, "inventory": 0, "price": 35},
        }
        w2.suppliers = [
            {"id": 1, "pricePerUnit": 23, "capacityPerTick": 500, "usedCapacity": 0, "queuedQuantity": 0},
            {"id": 2, "pricePerUnit": 24, "capacityPerTick": 500, "usedCapacity": 0, "queuedQuantity": 0},
        ]
        planner = RecedingHorizonSupplyPlanner(time_limit=0.04)
        res = planner.plan(w2)
        sup_ids = {o.supplier_id for o in res.orders}
        self.assertGreaterEqual(len(sup_ids), 2, f"Expected multi-supplier split at tick 1 scarcity, got {sup_ids}")

    def test_13_v11_high_rating_harvest_endgame_clear_and_supply_aware_anti_dnq(self):
        """
        Verify:
          1. High rating (4.45) with stocked shelf monetizes ABOVE zone_avg (~40 -> >=44).
          2. Endgame (ticks_left=10) with bloated shelf (346/390) clears inventory cleanly.
          3. Supply-aware anti_dnq stays False when 19 unowned stores > rival open_slots=12.
        """
        from strategies.auction_strategy import AuctionStrategy
        from strategies.beam_trading_strategy import SimParams, SimStoreState, SimZone

        api = MagicMock()
        api.bid.return_value = True
        api.set_price.return_value = True
        w = _make_world(self.state_file, balance=400_000, tick=280, playing_ticks=500)
        w.lowest_supplier_price = 20
        w.reservation_price = 75.0
        w.zones = {1: {"id": 1, "name": "Z1", "population": 260, "storeIds": [1, 2]}}
        w.stores = {
            1: {"id": 1, "name": "MyHub", "shelfCapacity": 390, "owner": "Benjamin", "rating": 4.45, "inventory": 240, "price": 40},
            2: {"id": 2, "name": "Rival", "shelfCapacity": 350, "owner": "RivalA", "rating": 3.5},
        }
        w.zone_stats = {
            1: {
                "id": 1,
                "name": "Z1",
                "stores": [
                    {"id": 1, "owner": "Benjamin", "rating": 4.45},
                    {"id": 2, "owner": "RivalA", "rating": 3.5, "price": 40},
                ],
            }
        }
        w.suppliers = [{"id": 1, "pricePerUnit": 20, "capacityPerTick": 500, "usedCapacity": 0, "queuedQuantity": 0}]
        strat = BeamTradingStrategy(api, w)
        strat.observed_zone_avg[1] = 40.0
        params = SimParams(reservation_price=75.0, lowest_supplier_price=20.0, demand_per_customer=1.5)
        zones = [SimZone(zone_id=1, population=260, rival_rating_sum=3.5, rival_count=1, rival_avg_price=40.0)]
        state = SimStoreState(tick=280, cash=400_000, inventory=240, rating=4.45, shelf_capacity=390)
        harvest_p = strat._beam_search_price(state, zones, params, ticks_left=220)
        self.assertGreaterEqual(harvest_p, 44, f"Expected high-rating harvest price >=44 over zone_avg=40, got {harvest_p}")

        # 2. Endgame clearing at ticks_left=10 with 346/390 inventory
        state_end = SimStoreState(tick=490, cash=900_000, inventory=346, rating=3.9, shelf_capacity=390)
        end_p = strat._beam_search_price(state_end, zones, params, ticks_left=10)
        # Pool ~ 260*(3.9/7.4)*1.5 = 206 u/tick -> needs <=62 to clear 346 in 10 ticks, optimal rev around 48-60
        self.assertLessEqual(end_p, 62)
        self.assertGreaterEqual(end_p, 38)

        # 3. Supply-aware anti_dnq does NOT panic when 19 unowned stores exceed rival open_slots=12
        w_auc = _make_world(self.state_file, balance=100_000, tick=0, playing_ticks=500)
        w_auc.reservation_price = 75.0
        w_auc.zones = {1: {"id": 1, "name": "Z1", "population": 800, "storeIds": list(range(1, 41))}}
        w_auc.stores = {
            i: {"id": i, "name": f"Outpost-{i}", "shelfCapacity": 350, "owner": None if i <= 19 else f"T{((i - 20) % 10)}"}
            for i in range(1, 41)
        }
        # 12 rivals total: 6 already full (2 stores), 6 with 0 stores -> 12 open_slots < 19 unowned_count
        w_auc.rival_balances = {f"T{j}": 100_000 for j in range(12)}
        for i in range(20, 41):
            w_auc.stores[i]["owner"] = f"T{((i - 20) % 6)}"
        auc = AuctionStrategy(api, w_auc)
        auc._rtt_p90_ms = 20.0
        auc._total_auction_rounds_est = 40
        auc._seen_round_ids.update(range(1, 24))
        w_auc.open_auctions = {
            99: {
                "roundId": 99,
                "storeId": 19,
                "storeName": "Outpost-19",
                "currentHighBid": 26_000,
                "currentLeader": "T6",
                "endsAtEpochMs": int(time.time() * 1000) + 60,
            }
        }
        api.bid.reset_mock()
        auc.decide_and_act()
        if api.bid.called:
            self.assertLessEqual(api.bid.call_args[0][1], 32_000, "Should not panic anti_dnq bid up to 60k when surplus stores remain")


if __name__ == "__main__":
    unittest.main()
