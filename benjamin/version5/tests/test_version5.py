import os
import sys
import time
import unittest
from unittest.mock import MagicMock

V5_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, V5_DIR)
sys.path.insert(0, os.path.join(V5_DIR, "strategies"))

from bandit import EXP3Bandit
from fast_sim import SimContract, SimParams, SimStoreState, SimZone, simulate_store_tick
from strategies.auction_strategy import AuctionStrategy
from strategies.beam_trading_strategy import BeamTradingStrategy
from world_state import WorldState


class TestVersion5(unittest.TestCase):
    def test_fast_sim_worked_example(self):
        params = SimParams(reservation_price=60.0, lowest_supplier_price=20.0, demand_per_customer=1.5)
        state = SimStoreState(tick=10, cash=1000.0, inventory=10, rating=3.0, shelf_capacity=200, contracts=[])
        zones = [SimZone(zone_id=1, population=200, rival_rating_sum=3.0, rival_count=1, rival_avg_price=36.0)]
        nxt = simulate_store_tick(state, zones, price=30, params=params)
        self.assertEqual(nxt.inventory, 0)
        self.assertGreater(nxt.cash, 1000.0)

    def test_bandit_updates_weights(self):
        b = EXP3Bandit(arms=[-0.05, 0.0, 0.05], gamma=0.1)
        b.last_arm_idx = 2
        for _ in range(10):
            b.update(1.0)
            b.last_arm_idx = 2
        self.assertGreater(b.weights[2], b.weights[0])

    def test_auction_optimal_stopping_and_deadline(self):
        api = MagicMock()
        api.bid.return_value = True
        world = WorldState()
        world.team_name = "TeamAlpha"
        world.balance = 100_000
        world.playing_ticks = 500
        world.lowest_supplier_price = 18.0
        world.reservation_price = 63.0
        world.auction_settings = {"maxStoresPerTeam": 2, "bidCooldownMs": 100, "roundDurationSeconds": 10}
        world.zones = {1: {"id": 1, "name": "Z1", "population": 400, "storeIds": [1]}}
        world.stores = {1: {"id": 1, "name": "Goldsand", "shelfCapacity": 300, "owner": None, "rating": 3.0}}

        world.open_auctions = {
            1: {
                "roundId": 1,
                "storeId": 1,
                "storeName": "Goldsand",
                "shelfCapacity": 300,
                "currentHighBid": 100,
                "currentLeader": "Beta",
                "endsAtEpochMs": int((time.time() + 8) * 1000),
            }
        }
        strat = AuctionStrategy(api, world)
        strat.decide_and_act()
        api.bid.assert_not_called()

        world.open_auctions[1]["endsAtEpochMs"] = int((time.time() + 1.5) * 1000)
        strat.decide_and_act()
        api.bid.assert_called_once()

    def test_beam_trading_probes_500_ticks_and_shortens_duration_on_low_cash(self):
        api = MagicMock()
        api.get_suppliers.return_value = [
            {"id": 10, "name": "Sup", "pricePerUnit": 18, "capacityPerTick": 500, "usedCapacity": 0}
        ]
        # First call is the 1_000_000_000 probe -> rejected with server limit 50; second call succeeds.
        api.create_contract.side_effect = [
            (False, "Contract duration exceeds limit of 50 ticks"),
            (True, ""),
        ]
        api.set_price.return_value = True

        world = WorldState()
        world.team_name = "TeamAlpha"
        world.phase = "PLAYING"
        world.tick = 1
        world.balance = 3000  # tight cash: can't afford 20 ticks, should shorten duration!
        world.playing_ticks = 50
        world.max_contract_fraction = 0.1
        world.lowest_supplier_price = 18.0
        world.reservation_price = 63.0
        world.suppliers = api.get_suppliers()
        world.zones = {1: {"id": 1, "name": "Z1", "population": 400, "storeIds": [1]}}
        world.stores = {
            1: {"id": 1, "name": "S1", "shelfCapacity": 300, "owner": "TeamAlpha", "rating": 3.0, "inventory": 0, "price": 0}
        }

        strat = BeamTradingStrategy(api, world)
        strat.decide_and_act()

        self.assertEqual(world.playing_ticks, 500)
        self.assertEqual(api.create_contract.call_count, 2)
        _, _, qty, offer, dur = api.create_contract.call_args_list[1][0]
        self.assertGreaterEqual(dur, 2)
        self.assertLessEqual(qty * offer * dur, 3000)


if __name__ == "__main__":
    unittest.main()
