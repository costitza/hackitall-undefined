import io
import os
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock

V8_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, V8_DIR)
sys.path.insert(0, os.path.join(V8_DIR, "strategies"))

from sse_listener import SSEListener, iter_sse_events
from strategies.auction_strategy import AuctionStrategy, compute_npv_caps
from strategies.beam_trading_strategy import BeamTradingStrategy, rating_terminal_value
from world_state import WorldState


class TestVersion8(unittest.TestCase):
    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        self.state_file = os.path.join(self._tmp_dir.name, "benjamin_state.json")

    def tearDown(self):
        self._tmp_dir.cleanup()

    def test_npv_caps_hub_cannibalization_and_82k_ceiling(self):
        zones = {
            1: {"id": 1, "name": "Z1", "population": 1000, "storeIds": [1, 2]},
            2: {"id": 2, "name": "Z2", "population": 1000, "storeIds": [1, 3]},
            3: {"id": 3, "name": "Z3", "population": 200, "storeIds": [4]},
        }
        stores = {
            1: {"id": 1, "name": "Hub", "shelfCapacity": 1000},
            2: {"id": 2, "name": "S2", "shelfCapacity": 400},
            3: {"id": 3, "name": "S3", "shelfCapacity": 400},
            4: {"id": 4, "name": "Weak", "shelfCapacity": 200},
        }
        caps, _ = compute_npv_caps(
            stores, zones, wholesale_avg=20.0, reservation_price=60.0, balance=100_000, playing_ticks=500
        )
        self.assertGreater(caps[1], caps[4])
        self.assertLessEqual(caps[1], 82_000)

        # If we already own store 2 in Z1, store 1 should be discounted due to cannibalization
        caps_cannibal, _ = compute_npv_caps(
            stores,
            zones,
            wholesale_avg=20.0,
            reservation_price=60.0,
            balance=100_000,
            playing_ticks=500,
            owned_store_ids={2},
        )
        self.assertLessEqual(caps_cannibal[1], caps[1])

    def test_auction_rival_cap_and_snipe_timing(self):
        api = MagicMock()
        api.get_game_state.return_value = {}
        api.bid.return_value = True

        world = WorldState(state_file=self.state_file)
        world.team_name = "Benjamin"
        world.balance = 100_000
        world.wholesale_avg = 20.0
        world.reservation_price = 60.0
        world.auction_settings = {"maxStoresPerTeam": 2, "bidCooldownMs": 100, "roundDurationSeconds": 10}
        world.zones = {1: {"id": 1, "name": "Z1", "population": 1000, "storeIds": [1, 2]}}
        world.stores = {
            1: {"id": 1, "name": "Hub", "shelfCapacity": 600, "owner": None, "rating": 3.0},
            2: {"id": 2, "name": "Other", "shelfCapacity": 300, "owner": None, "rating": 3.0},
        }
        world.rival_balances = {"Cockson": 42_000, "Dragon": 35_000}
        world.open_auctions = {
            1: {
                "roundId": 1,
                "storeId": 1,
                "storeName": "Hub",
                "shelfCapacity": 600,
                "currentHighBid": 41_500,
                "currentLeader": "Cockson",
                "endsAtEpochMs": int((time.time() + 0.08) * 1000),
            }
        }
        strat = AuctionStrategy(api, world)
        strat._rtt_p90_ms = 20.0  # snipe_trigger ~ 115ms +- 15ms -> 80ms remaining is inside window
        strat.decide_and_act()
        api.bid.assert_called_once()
        _, bid_amount = api.bid.call_args[0]
        self.assertLessEqual(bid_amount, 42_001)

    def test_auction_anti_dnq_triggers_on_last_6_rounds(self):
        api = MagicMock()
        api.get_game_state.return_value = {}
        api.bid.return_value = True

        world = WorldState(state_file=self.state_file)
        world.team_name = "Benjamin"
        world.balance = 100_000
        world.wholesale_avg = 20.0
        world.reservation_price = 60.0
        world.auction_settings = {"maxStoresPerTeam": 2, "bidCooldownMs": 100, "roundDurationSeconds": 10}
        world.zones = {1: {"id": 1, "name": "Z1", "population": 50, "storeIds": [1]}}
        world.stores = {
            1: {"id": 1, "name": "Tiny", "shelfCapacity": 50, "owner": None, "rating": 3.0},
        }
        world.open_auctions = {
            1: {
                "roundId": 1,
                "storeId": 1,
                "storeName": "Tiny",
                "shelfCapacity": 50,
                "currentHighBid": 20_000,
                "currentLeader": "Dragon",
                "endsAtEpochMs": int((time.time() + 0.08) * 1000),
            }
        }
        strat = AuctionStrategy(api, world)
        strat._rtt_p90_ms = 20.0
        strat.decide_and_act()
        api.bid.assert_called_once()
        _, bid_amount = api.bid.call_args[0]
        self.assertGreater(bid_amount, 20_000)
        self.assertLessEqual(bid_amount, 60_000)

    def test_global_spy_detects_empty_rival_shelf(self):
        world = WorldState(state_file=self.state_file)
        world.team_name = "Benjamin"
        world.stores = {
            1: {"id": 1, "name": "Mine", "shelfCapacity": 200, "owner": "Benjamin", "rating": 3.0},
            2: {"id": 2, "name": "Rival", "shelfCapacity": 200, "owner": "Cockson", "rating": 3.0},
        }
        world.zones = {1: {"id": 1, "name": "Z1", "population": 500, "storeIds": [1, 2]}}

        # Tick 1: initial ratings
        world.update_zone_stats([
            {"id": 1, "name": "Z1", "stores": [
                {"storeId": 1, "owner": "Benjamin", "rating": 3.0},
                {"storeId": 2, "owner": "Cockson", "rating": 3.0},
            ]}
        ])
        # Tick 2: Rival drops by exactly -0.040000 -> empty shelf!
        world.update_zone_stats([
            {"id": 1, "name": "Z1", "stores": [
                {"storeId": 1, "owner": "Benjamin", "rating": 3.004},
                {"storeId": 2, "owner": "Cockson", "rating": 2.96},
            ]}
        ])
        self.assertEqual(world.rival_status.get(2), "empty")

    def test_inter_round_memory_persistence(self):
        world = WorldState(state_file=self.state_file)
        world.team_name = "Benjamin"
        world._auction_target_misses = 2
        world._shelf_ticks = 20
        world._overflow_ticks = 5  # 25% overflow -> lower safety factor
        world.save_inter_round_memory()

        world2 = WorldState(state_file=self.state_file)
        self.assertGreater(world2.auction_cap_mult, 1.0)
        self.assertLess(world2.supply_safety_factor, 1.25)

    def test_scarcity_vs_abundance_supply_and_liquidation(self):
        api = MagicMock()
        api.create_contract.return_value = (True, "")
        api.set_price.return_value = True

        world = WorldState(state_file=self.state_file)
        world.team_name = "Benjamin"
        world.balance = 250_000
        world.playing_ticks = 500
        world.playing_ticks_explicit = True
        world.max_contract_fraction = 0.1
        world.wholesale_avg = 20.0
        world.lowest_supplier_price = 18.0
        world.reservation_price = 60.0
        world.zones = {1: {"id": 1, "name": "Z1", "population": 1000, "storeIds": [1]}}
        world.stores = {1: {"id": 1, "name": "Hub", "shelfCapacity": 500, "owner": "Benjamin", "rating": 3.0, "inventory": 0, "price": 36}}

        # Scarcity: supplier cap 200 << demand 1500
        world.suppliers = [{"id": 10, "pricePerUnit": 18, "capacityPerTick": 200, "usedCapacity": 0, "queuedQuantity": 0}]
        api.get_suppliers.return_value = world.suppliers
        self.assertLess(world.supply_demand_ratio(), 0.8)

        strat = BeamTradingStrategy(api, world)
        strat.decide_and_act()
        self.assertTrue(api.create_contract.called)
        _, _, _, offered_price, dur = api.create_contract.call_args_list[0][0]
        self.assertGreater(offered_price, 18)  # Scarcity premium
        self.assertEqual(dur, 50)              # Max duration in scarcity

        # Liquidation: ticks_left <= 12 -> rating terminal value is 0
        self.assertEqual(rating_terminal_value(0.1, 40.0, 1.5, 10.0, ticks_left=10), 0.0)
        self.assertLess(
            rating_terminal_value(0.1, 40.0, 1.5, 10.0, ticks_left=400, cash_survival=True),
            rating_terminal_value(0.1, 40.0, 1.5, 10.0, ticks_left=400, cash_survival=False),
        )

    def test_sse_parser_and_auction_prepricing(self):
        raw_sse = b"event: tick\ndata: {\"tick\":1}\n\nevent: heartbeat\ndata: {}\n\n"
        events = list(iter_sse_events(io.BytesIO(raw_sse)))
        self.assertEqual(events, [("tick", '{"tick":1}'), ("heartbeat", "{}")])

        api = MagicMock()
        api.get_me.return_value = {"teamName": "Benjamin", "balance": 20_000}
        api.get_game_state.return_value = {
            "phase": "AUCTION",
            "stores": [{"id": 1, "name": "Hub", "shelfCapacity": 400, "owner": "Benjamin", "rating": 3.0}],
        }
        api.set_price.return_value = True

        world = WorldState(state_file=self.state_file)
        world.team_name = "Benjamin"
        world.reservation_price = 60.0
        listener = SSEListener(api, world, MagicMock(), MagicMock())
        listener._dispatch_event("auction", {"roundId": 1, "status": "CLOSED"})
        api.set_price.assert_called_once_with(1, 36)  # 0.6 * 60 = 36


if __name__ == "__main__":
    unittest.main()
