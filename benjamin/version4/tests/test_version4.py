import os
import sys
import time
import unittest
from unittest.mock import MagicMock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from bandit import EXP3Bandit
from fast_sim import (
    SimContract,
    SimParams,
    SimStoreState,
    SimZone,
    allocate_stock_across_zones,
    simulate_store_tick,
)
from strategies.auction_strategy import AuctionStrategy
from strategies.beam_trading_strategy import BeamTradingStrategy
from world_state import WorldState


class TestFastSimulatorAndManualFormulas(unittest.TestCase):
    def test_multi_zone_fractional_remainder_allocation(self):
        # From GAME_MANUAL.md: 7 available units, zone demands 40 and 60 -> 2.8 and 4.2 -> 3 and 4.
        alloc = allocate_stock_across_zones(7, [(1, 40), (2, 60)])
        self.assertEqual(alloc, {1: 3, 2: 4})

        # Tie-breaking: lower zone_id wins.
        alloc_tie = allocate_stock_across_zones(3, [(10, 10), (5, 10)])
        self.assertEqual(alloc_tie, {5: 2, 10: 1})

    def test_game_manual_worked_example_store_a(self):
        # Worked example from GAME_MANUAL.md:
        # 1 zone of 200 customers, Store A (rating 3.0, price 20, stock 80)
        # Store B (rating 3.0, price 40, stock 50). Reservation price = 60.
        params = SimParams(reservation_price=60.0, lowest_supplier_price=20.0)
        zone = SimZone(
            zone_id=1,
            population=200,
            rival_rating_sum=3.0,
            rival_count=1,
            rival_avg_price=40.0,
        )
        # Store A has 80 units, sells 80 @ 20 = 1600, rival sells 50 @ 40.
        # Note: FastSimulator approximates rival_units_est = sold_z * (rival_rating / my_rating) = 80,
        # whereas exact example has rival_units = 50. Let's verify exact direction & fulfillment=0.
        st_a = SimStoreState(tick=0, cash=0.0, inventory=80, rating=3.0, shelf_capacity=200)
        nxt_a = simulate_store_tick(st_a, [zone], price=20, params=params)
        self.assertEqual(nxt_a.inventory, 0)
        self.assertEqual(nxt_a.cash, 1600.0)
        # Fulfillment adj = (80/100 - 0.8) * 0.02 = 0.0, price adj > 0 because 20 < 40.
        self.assertGreater(nxt_a.rating, 3.0)

    def test_stockout_avoidance_with_zero_projected_inventory(self):
        params = SimParams(reservation_price=60.0, lowest_supplier_price=18.0)
        zone = SimZone(zone_id=1, population=300, rival_rating_sum=3.0, rival_count=1, rival_avg_price=30.0)
        st = SimStoreState(tick=1, cash=1000.0, inventory=0, rating=3.0, shelf_capacity=200)

        # Pricing at reservation price (60) yields 0 willing demand -> 0 stockout penalty.
        nxt_high = simulate_store_tick(st, [zone], price=60, params=params)
        # Pricing at 30 yields willing demand > 0 with 0 stock -> -0.04 penalty.
        nxt_mid = simulate_store_tick(st, [zone], price=30, params=params)
        self.assertGreater(nxt_high.rating, nxt_mid.rating)


class TestEXP3Bandit(unittest.TestCase):
    def test_bandit_shifts_weight_to_rewarded_arm(self):
        b = EXP3Bandit(arms=[-0.15, 0.0, 0.15], gamma=0.15, seed=1)
        b.last_arm_idx = 2
        b.last_prob = 0.33
        b.update(0.95)
        self.assertEqual(b.best_arm_offset(), 0.15)


class TestBeamTradingAndAuction(unittest.TestCase):
    def test_beam_trading_cancels_doomed_and_orders_cheapest(self):
        api = MagicMock()
        api.get_suppliers.return_value = [
            {"id": 1, "name": "Expensive", "pricePerUnit": 24, "capacityPerTick": 500, "usedCapacity": 0},
            {"id": 2, "name": "Cheap", "pricePerUnit": 18, "capacityPerTick": 500, "usedCapacity": 0},
        ]
        api.cancel_contract.return_value = True
        api.set_price.return_value = True
        api.create_contract.return_value = (True, "")

        world = WorldState()
        world.team_name = "TeamAlpha"
        world.balance = 50000
        world.net_worth = 55000
        world.tick = 5
        world.playing_ticks = 50
        world.wholesale_avg = 21.0
        world.lowest_supplier_price = 18.0
        world.reservation_price = 63.0
        world.zones = {
            1: {"id": 1, "name": "Z1", "population": 300, "storeIds": [1, 2]},
        }
        world.stores = {
            1: {"id": 1, "name": "MyStore", "shelfCapacity": 200, "owner": "TeamAlpha", "rating": 3.0, "inventory": 30, "price": 0},
            2: {"id": 2, "name": "Rival", "shelfCapacity": 200, "owner": "TeamBeta", "rating": 3.0, "inventory": 30, "price": 0},
        }
        world.contracts = {
            99: {"contractId": 99, "storeId": 1, "status": "QUEUED", "endTick": 6, "quantityPerTick": 10, "offeredPrice": 18, "durationTicks": 5},
        }

        strat = BeamTradingStrategy(api, world)
        strat.decide_and_act()

        api.cancel_contract.assert_called_once_with(99)
        api.set_price.assert_called_once()
        api.create_contract.assert_called_once()
        # Verify cheapest supplier (id=2) was selected.
        self.assertEqual(api.create_contract.call_args[0][0], 2)

        # Next tick arrives BEFORE SSE ContractsEvent updates world.contracts:
        # optimistic tracking must prevent double-ordering.
        world.tick = 6
        strat.decide_and_act()
        self.assertEqual(api.create_contract.call_count, 1)

    def test_auction_waits_before_deadline_and_bids_near_end(self):
        api = MagicMock()
        api.bid.return_value = True

        world = WorldState()
        world.team_name = "TeamAlpha"
        world.balance = 100000
        world.playing_ticks = 50
        world.wholesale_avg = 21.0
        world.lowest_supplier_price = 18.0
        world.reservation_price = 63.0
        world.auction_settings = {"maxStoresPerTeam": 2, "bidCooldownMs": 100, "roundDurationSeconds": 10}
        world.zones = {1: {"id": 1, "name": "Z1", "population": 400, "storeIds": [1, 2]}}
        world.stores = {1: {"id": 1, "name": "Goldsand", "shelfCapacity": 200, "owner": None, "rating": 3.0}}

        # 8 seconds left -> should wait.
        world.open_auctions = {
            1: {"roundId": 1, "storeId": 1, "storeName": "Goldsand", "shelfCapacity": 200, "currentHighBid": 100, "currentLeader": "Beta", "endsAtEpochMs": int((time.time() + 8) * 1000)}
        }
        strat = AuctionStrategy(api, world)
        strat.decide_and_act()
        api.bid.assert_not_called()

        # 2 seconds left -> should bid!
        world.open_auctions[1]["endsAtEpochMs"] = int((time.time() + 2) * 1000)
        strat.decide_and_act()
        api.bid.assert_called_once()

    def test_auction_works_when_game_state_zones_have_empty_store_ids(self):
        api = MagicMock()
        api.bid.return_value = True

        world = WorldState()
        world.team_name = "TeamAlpha"
        world.balance = 100000
        world.playing_ticks = 50
        world.wholesale_avg = 21.86
        world.lowest_supplier_price = 18.0
        world.reservation_price = 65.57
        world.auction_settings = {"maxStoresPerTeam": 2, "bidCooldownMs": 100, "roundDurationSeconds": 2}
        # GET /game/state omits storeIds in zones!
        world.zones = {1: {"id": 1, "name": "Sandsong Ridge", "population": 450, "storeIds": []}}
        world.stores = {1: {"id": 1, "name": "Malachite Salt Shop", "shelfCapacity": 440, "owner": None, "rating": 3.0}}
        world.open_auctions = {
            1: {
                "roundId": 1,
                "storeName": "Malachite Salt Shop",
                "shelfCapacity": 440,
                "currentHighBid": 0,
                "currentLeader": "",
                "endsAtEpochMs": int((time.time() + 2) * 1000),
                "zoneNames": ["Sandsong Ridge"],
            }
        }
        strat = AuctionStrategy(api, world)
        strat.decide_and_act()
        api.bid.assert_called_once()


if __name__ == "__main__":
    unittest.main()
