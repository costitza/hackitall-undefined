import json
import os
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock

V11_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if V11_DIR not in sys.path:
    sys.path.insert(0, V11_DIR)
STRAT_DIR = os.path.join(V11_DIR, "strategies")
if STRAT_DIR not in sys.path:
    sys.path.insert(0, STRAT_DIR)

from api_client import GameAPI
from fast_sim import SimParams, SimStoreState, SimZone
from sse_listener import SSEListener
from strategies.auction_strategy import AuctionStrategy, compute_npv_caps
from strategies.beam_trading_strategy import BeamTradingStrategy, rating_terminal_value
from strategies.milp_supply import RecedingHorizonSupplyPlanner
from world_state import FeatureFlags, WorldState


def _make_world(state_file: str, flags: FeatureFlags | None = None) -> WorldState:
    w = WorldState(state_file=state_file, flags=flags or FeatureFlags())
    w.team_name = "Benjamin"
    w.balance = 100_000
    w.tick = 1
    w.playing_ticks = 500
    w.playing_ticks_explicit = True
    w.wholesale_avg = 20.0
    w.lowest_supplier_price = 18.0
    w.reservation_price = 60.0
    w.demand_per_customer = 1.5
    return w


class TestV11Tasks(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.state_file = os.path.join(self._tmp.name, "state.json")

    def tearDown(self):
        self._tmp.cleanup()

    def test_task1_1_real_npv_ranks_low_rival_high_shelf_first(self):
        zones = {
            1: {"id": 1, "name": "FewRivals", "population": 1200, "storeIds": [1, 2]},
            2: {"id": 2, "name": "Crowded", "population": 1200, "storeIds": [3, 4, 5, 6, 7, 8]},
        }
        stores = {
            1: {"id": 1, "name": "HubBig", "shelfCapacity": 500},
            2: {"id": 2, "name": "HubSmall", "shelfCapacity": 180},
            3: {"id": 3, "name": "CrowdBig", "shelfCapacity": 500},
            4: {"id": 4, "name": "CrowdSmall", "shelfCapacity": 200},
        }
        caps, npvs = compute_npv_caps(
            stores, zones, 20.0, 60.0, 100_000, playing_ticks=500, use_real_npv=True, use_hub_filler_plan=True
        )
        self.assertGreater(npvs[1], npvs[2])
        self.assertGreater(npvs[2], npvs[3])
        self.assertGreater(npvs[1], npvs[3])
        # Hub+filler reserves ~6k on 100k start -> top cap <= 94k (calibrated for live 91.5k-93.5k hubs)
        self.assertLessEqual(caps[1], 94_000)

    def test_task1_2_to_1_5_firm_bid_jitter_slot2_cap_and_probe_flag(self):
        w = _make_world(self.state_file)
        w.phase = "AUCTION"
        w.auction_settings = {"roundDurationSeconds": 10, "maxStoresPerTeam": 2, "bidCooldownMs": 500}
        w.zones = {
            1: {"id": 1, "name": "Prime", "population": 1500, "storeIds": [1, 2]},
            2: {"id": 2, "name": "Weak", "population": 300, "storeIds": list(range(3, 15))},
        }
        w.stores = {
            1: {"id": 1, "name": "Coral Outpost", "shelfCapacity": 450, "owner": None},
            2: {"id": 2, "name": "Prime2", "shelfCapacity": 450, "owner": None},
        }
        for i in range(3, 15):
            w.stores[i] = {"id": i, "name": f"Weak-{i}", "shelfCapacity": 200, "owner": None}

        api = MagicMock()
        api.bid.return_value = True
        auc = AuctionStrategy(api, w)
        auc._rtt_p90_ms = 20.0

        # 1.5 Probe OFF by default -> does not fire at 2500ms
        w.open_auctions = {
            1: {
                "roundId": 1,
                "storeId": 1,
                "storeName": "Coral Outpost",
                "currentHighBid": 23_000,
                "currentLeader": "RivalA",
                "endsAtEpochMs": int(time.time() * 1000) + 2500,
            }
        }
        auc.decide_and_act()
        self.assertFalse(api.bid.called, "Probe must not fire when auction_probe_enabled=False")

        # 1.3 + 1.4 Firm bid at 260ms: Coral Outpost cap ~86k vs high 23k -> bids decisively (>30k) & non-round
        w.open_auctions[1]["endsAtEpochMs"] = int(time.time() * 1000) + 260
        auc.decide_and_act()
        self.assertTrue(api.bid.called)
        bid_amt = api.bid.call_args[0][1]
        self.assertGreater(bid_amt, 30_000)
        self.assertLessEqual(bid_amt, 94_000)
        self.assertNotEqual(bid_amt % 10, 0, f"Jitter must avoid round multiple of 10, got {bid_amt}")

        # 1.2 Slot 2 filler cap <= 17k
        w.stores[1]["owner"] = "Benjamin"
        w.balance = 50_000
        api.bid.reset_mock()
        auc.last_bid_ts = 0.0
        w.open_auctions = {
            2: {
                "roundId": 2,
                "storeId": 2,
                "storeName": "Prime2",
                "currentHighBid": 18_000,
                "currentLeader": "RivalB",
                "endsAtEpochMs": int(time.time() * 1000) + 250,
            }
        }
        auc.decide_and_act()
        self.assertFalse(api.bid.called, "Slot 2 must not overpay above 17k ceiling")

    def test_task1_6_and_1_7_clock_median_and_rank_memory(self):
        w = _make_world(self.state_file)
        for s in [-420, -400, -412, -10647, -408, -415]:
            w.add_clock_offset_sample(s)
        self.assertAlmostEqual(w.clock_offset_ms, -412.0, delta=10.0)

        # 1.7 Inter-round rank memory persists by rank, not store name
        w.store_value_ranks = {1: 0, 2: 5}
        w.stores = {
            1: {"id": 1, "name": "Round1Name", "shelfCapacity": 400, "owner": "RivalX"},
            2: {"id": 2, "name": "Round1Other", "shelfCapacity": 300, "owner": "RivalY"},
        }
        w.record_auction_round_result({
            "storeId": 1, "currentLeader": "RivalX", "currentHighBid": 82_000, "_our_last_bid": 75_000, "_our_cap": 86_000
        })
        w.save_inter_round_memory()

        w2 = _make_world(self.state_file)
        self.assertIn(0, w2.rank_price_curve)
        self.assertAlmostEqual(w2.rank_price_curve[0], 82_000.0, delta=1.0)
        self.assertGreater(w2.close_loss_rate, 0.0)

    def test_task2_closed_loop_analytic_rv_and_slew(self):
        # 2.3 Analytic rating terminal value = 0 when capacity-bound
        tv_cap = rating_terminal_value(
            0.05, 50.0, 1.5, 10.0, ticks_left=300, current_rating=3.2, use_analytic=True, is_capacity_bound=True
        )
        self.assertEqual(tv_cap, 0.0)
        tv_dem = rating_terminal_value(
            0.05, 50.0, 1.5, 10.0, ticks_left=300, current_rating=3.2, use_analytic=True, is_capacity_bound=False
        )
        self.assertGreater(tv_dem, 0.0)

        # 2.4 Price slew limit +-2/tick
        w = _make_world(self.state_file)
        w.phase = "PLAYING"
        w.tick = 20
        w.zones = {1: {"id": 1, "name": "Z1", "population": 800, "storeIds": [1, 2]}}
        w.stores = {
            1: {"id": 1, "name": "Hub", "shelfCapacity": 400, "owner": "Benjamin", "rating": 3.2, "inventory": 150, "price": 45},
            2: {"id": 2, "name": "Rival", "shelfCapacity": 400, "owner": "RA", "rating": 3.0},
        }
        w.suppliers = [{"id": 1, "pricePerUnit": 18, "capacityPerTick": 2000, "usedCapacity": 0, "queuedQuantity": 0}]
        api = MagicMock()
        api.get_suppliers.return_value = w.suppliers
        api.create_contract.return_value = (True, "")
        api.set_price.return_value = True
        strat = BeamTradingStrategy(api, w)
        strat._duration_probed = True
        strat.zone_avg_eff[1] = 35.0
        strat.decide_and_act()
        self.assertTrue(api.set_price.called)
        new_p = api.set_price.call_args[0][1]
        self.assertLessEqual(abs(new_p - 45), 2, f"Price change exceeded +-2 slew limit: 45 -> {new_p}")

    def test_task3_abundance_zero_bump_and_adaptive_safety(self):
        w = _make_world(self.state_file)
        w.tick = 10
        w.zones = {1: {"id": 1, "name": "Z1", "population": 200, "storeIds": [1]}}
        w.stores = {
            1: {"id": 1, "name": "Hub", "shelfCapacity": 400, "owner": "Benjamin", "rating": 3.5, "inventory": 100, "price": 38}
        }
        w.suppliers = [
            {"id": 1, "pricePerUnit": 18, "capacityPerTick": 2000, "usedCapacity": 0, "queuedQuantity": 0}
        ]
        # Even with non-zero supplier_bump and stuck_rate, abundance after tick 2 must force bump == 0
        planner = RecedingHorizonSupplyPlanner()
        res = planner.plan(w, supplier_bump={1: 2}, stuck_rate={1: 0.6})
        self.assertFalse(res.used_fallback)
        self.assertTrue(len(res.orders) >= 1)
        self.assertEqual(res.orders[0].offered_price, 18)

    def test_ghost_stores_pruned_on_map_change_and_symmetric_hub_filler(self):
        # 1. Ghost store pruning: LOBBY had 24 old stores (1..24), AUCTION switches to 40 new stores (25..64)
        w = _make_world(self.state_file)
        w.phase = "LOBBY"
        api = MagicMock()
        api.get_me.return_value = {"teamName": "Benjamin", "balance": 100_000}
        api.get_suppliers.return_value = [{"id": 1, "pricePerUnit": 21, "capacityPerTick": 2000}]
        old_gs = {
            "phase": "LOBBY",
            "tick": 0,
            "zones": [{"id": 1, "name": "OldZ", "population": 500, "storeIds": list(range(1, 25))}],
            "stores": [{"id": i, "name": f"Old-{i}", "shelfCapacity": 200, "owner": None} for i in range(1, 25)],
        }
        w.update_from_game_state(old_gs, api)
        self.assertEqual(len(w.stores), 24)

        new_gs = {
            "phase": "AUCTION",
            "tick": 0,
            "zones": [
                {"id": 10, "name": "Prime", "population": 2000, "storeIds": [25, 26]},
                {"id": 11, "name": "Weak", "population": 300, "storeIds": list(range(27, 65))},
            ],
            "stores": [
                {"id": 25, "name": "Hub-1", "shelfCapacity": 450, "owner": None},
                {"id": 26, "name": "Hub-2", "shelfCapacity": 450, "owner": None},
            ] + [{"id": i, "name": f"Weak-{i}", "shelfCapacity": 200, "owner": None} for i in range(27, 65)],
        }
        w.update_from_game_state(new_gs, api)
        self.assertEqual(len(w.stores), 40, "Old LOBBY stores must be pruned when map changes")
        self.assertEqual(len(w.zones), 2, "Old LOBBY zones must be pruned when map changes")
        self.assertNotIn(1, w.stores)

        # 2. Symmetric Hub+Filler: grab cheap bargain filler first (have_one=False) -> bid <= 4800
        w.phase = "AUCTION"
        w.auction_settings = {"roundDurationSeconds": 10, "maxStoresPerTeam": 2, "bidCooldownMs": 500}
        # Mark 4 weak stores owned so rounds_elapsed_frac >= 0.05
        for i in range(27, 31):
            w.stores[i]["owner"] = f"Rival{i}"
        api.bid.return_value = True
        auc = AuctionStrategy(api, w)
        auc._rtt_p90_ms = 20.0
        w.open_auctions = {
            1: {
                "roundId": 1, "storeId": 31, "storeName": "Weak-31",
                "currentHighBid": 1500, "currentLeader": "RivalA",
                "endsAtEpochMs": int(time.time() * 1000) + 250,
            }
        }
        auc.decide_and_act()
        self.assertTrue(api.bid.called, "Must grab cheap bargain filler even before Hub")
        filler_bid = api.bid.call_args[0][1]
        self.assertGreater(filler_bid, 1500)
        self.assertLessEqual(filler_bid, 2800)

        # 3. After winning cheap filler (balance=97.2k), Slot 2 must still bid Hub cap (>90k) on Hub-1
        w.stores[31]["owner"] = "Benjamin"
        w.balance = 97_200
        api.bid.reset_mock()
        auc.last_bid_ts = 0.0
        w.open_auctions = {
            2: {
                "roundId": 2, "storeId": 25, "storeName": "Hub-1",
                "currentHighBid": 90_000, "currentLeader": "RivalB",
                "endsAtEpochMs": int(time.time() * 1000) + 250,
            }
        }
        auc.decide_and_act()
        self.assertTrue(api.bid.called, "After cheap filler first, Slot 2 must still compete >90k for top Hub")
        hub_bid = api.bid.call_args[0][1]
        self.assertGreater(hub_bid, 90_000)
        self.assertLessEqual(hub_bid, 97_200 - 5_500)


if __name__ == "__main__":
    unittest.main()
