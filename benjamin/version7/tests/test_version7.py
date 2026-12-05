import os
import sys
import time
import unittest
from unittest.mock import MagicMock

V7_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, V7_DIR)
sys.path.insert(0, os.path.join(V7_DIR, "strategies"))

from strategies.auction_strategy import AuctionStrategy, compute_vorp_caps
from strategies.beam_trading_strategy import (
    BeamTradingStrategy,
    infer_zone_avg_price,
    rating_terminal_value,
)
from world_state import WorldState


class TestVersion7(unittest.TestCase):
    def test_vorp_caps_prefers_multi_zone_hub(self):
        zones = {
            1: {"id": 1, "name": "Z1", "population": 600, "storeIds": [1, 2]},
            2: {"id": 2, "name": "Z2", "population": 500, "storeIds": [1, 3]},
            3: {"id": 3, "name": "Z3", "population": 200, "storeIds": [4]},
        }
        stores = {
            1: {"id": 1, "name": "Hub", "shelfCapacity": 500},
            2: {"id": 2, "name": "S2", "shelfCapacity": 300},
            3: {"id": 3, "name": "S3", "shelfCapacity": 300},
            4: {"id": 4, "name": "Weak", "shelfCapacity": 200},
        }
        caps = compute_vorp_caps(stores, zones, wholesale_avg=20.0, balance=100_000, num_teams=2, max_stores=2)
        self.assertGreater(caps[1], caps[4])

    def test_algebraic_zone_avg_inversion(self):
        # If your_price=36, zone_avg=40 -> priceAdj = ((40-36)/40)*0.05 = +0.005
        # With full fulfillment (gap=0.2, reward_scale=0.02 -> +0.004), total delta = +0.009
        inferred = infer_zone_avg_price(
            prev_rating=3.000,
            new_rating=3.009,
            your_price=36,
            willing_demand=100,
            units_sold=100,
            prev_est_zone_avg=40.0,
        )
        self.assertAlmostEqual(inferred, 40.0, delta=0.5)

    def test_rating_terminal_value_scales_with_ticks_left(self):
        v_long = rating_terminal_value(0.1, 40.0, 1.5, 10.0, ticks_left=400, horizon=5)
        v_end = rating_terminal_value(0.1, 40.0, 1.5, 10.0, ticks_left=5, horizon=5)
        self.assertGreater(v_long, 0.0)
        self.assertEqual(v_end, 0.0)

    def test_auction_rtt_snipe_waits_and_bids(self):
        api = MagicMock()
        api.get_game_state.return_value = {}
        api.bid.return_value = True

        world = WorldState()
        world.team_name = "TeamAlpha"
        world.balance = 100_000
        world.wholesale_avg = 20.0
        world.auction_settings = {"maxStoresPerTeam": 2, "bidCooldownMs": 100, "roundDurationSeconds": 10}
        world.zones = {1: {"id": 1, "name": "Z1", "population": 500, "storeIds": [1, 2]}}
        world.stores = {
            1: {"id": 1, "name": "Hub", "shelfCapacity": 400, "owner": None, "rating": 3.0},
            2: {"id": 2, "name": "Other", "shelfCapacity": 250, "owner": None, "rating": 3.0},
        }
        world.open_auctions = {
            1: {
                "roundId": 1,
                "storeId": 1,
                "storeName": "Hub",
                "shelfCapacity": 400,
                "currentHighBid": 1000,
                "currentLeader": "Beta",
                "endsAtEpochMs": int((time.time() + 6) * 1000),
            }
        }
        strat = AuctionStrategy(api, world)
        strat.decide_and_act()
        api.bid.assert_not_called()

        # Within RTT snipe window (~180ms left) -> should snipe!
        world.open_auctions[1]["endsAtEpochMs"] = int((time.time() + 0.18) * 1000)
        strat.decide_and_act()
        api.bid.assert_called_once()

    def test_beam_trading_base_load_and_peak_orders(self):
        api = MagicMock()
        api.get_suppliers.return_value = [
            {"id": 10, "name": "Sup1", "pricePerUnit": 18, "capacityPerTick": 500, "usedCapacity": 0, "queuedQuantity": 0},
        ]
        api.create_contract.side_effect = [
            (False, "Contract duration exceeds limit of 50 ticks"),
            (True, ""),
            (True, ""),
        ]
        api.set_price.return_value = True

        world = WorldState()
        world.team_name = "TeamAlpha"
        world.phase = "PLAYING"
        world.tick = 1
        world.balance = 150_000
        world.playing_ticks = 50
        world.max_contract_fraction = 0.1
        world.lowest_supplier_price = 18.0
        world.reservation_price = 63.0
        world.suppliers = api.get_suppliers()
        world.zones = {1: {"id": 1, "name": "Z1", "population": 500, "storeIds": [1]}}
        world.stores = {
            1: {"id": 1, "name": "S1", "shelfCapacity": 400, "owner": "TeamAlpha", "rating": 3.0, "inventory": 0, "price": 0}
        }

        strat = BeamTradingStrategy(api, world)
        strat.decide_and_act()

        self.assertEqual(world.playing_ticks, 500)
        # Expect probe + base-load (25t) + peak/buffer (12t in long games)
        self.assertEqual(api.create_contract.call_count, 3)
        base_dur = api.create_contract.call_args_list[1][0][4]
        peak_dur = api.create_contract.call_args_list[2][0][4]
        self.assertEqual(base_dur, 25)
        self.assertEqual(peak_dur, 12)

    def test_snipe_window_fires_at_160ms(self):
        api = MagicMock()
        api.get_game_state.return_value = {}
        api.bid.return_value = True

        world = WorldState()
        world.team_name = "benjamin-v7"
        world.balance = 100_000
        world.wholesale_avg = 20.0
        world.auction_settings = {"maxStoresPerTeam": 2, "bidCooldownMs": 100, "roundDurationSeconds": 10}
        world.zones = {1: {"id": 1, "name": "Z1", "population": 500, "storeIds": [1, 2]}}
        world.stores = {
            1: {"id": 1, "name": "S1", "shelfCapacity": 400},
            2: {"id": 2, "name": "S2", "shelfCapacity": 400},
        }
        # Already probed once; at 160ms remaining, v7's snipe window (rtt+175ms) fires without giving rivals 250ms to counter.
        world.open_auctions = {
            10: {"roundId": 10, "storeId": 1, "storeName": "S1", "currentHighBid": 15000, "endsAtEpochMs": int(time.time() * 1000) + 160}
        }
        strat = AuctionStrategy(api, world)
        strat._rtt_ms = 10.0
        strat._probed_rounds.add(10)
        strat.decide_and_act()
        api.bid.assert_called_once()
        self.assertGreater(api.bid.call_args[0][1], 15000)

    def test_effective_marginal_cost_uses_active_contracts(self):
        api = MagicMock()
        world = WorldState()
        world.lowest_supplier_price = 17.0
        world.suppliers = [{"id": 1, "pricePerUnit": 17, "capacityPerTick": 100, "usedCapacity": 100, "queuedQuantity": 0}]
        world.contracts = {
            101: {"contractId": 101, "storeId": 1, "status": "ACTIVE", "quantityPerTick": 60, "unitPrice": 21, "endTick": 50}
        }
        strat = BeamTradingStrategy(api, world)
        self.assertAlmostEqual(strat._effective_marginal_cost(1), 21.0)


if __name__ == "__main__":
    unittest.main()
