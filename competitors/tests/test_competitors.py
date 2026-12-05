import os
import sys
import unittest
from unittest.mock import MagicMock

COMP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, COMP_DIR)

from base_bot import CompetitorWorld
from bots import BOT_REGISTRY


def _make_world(tick: int = 10, balance: int = 80_000) -> CompetitorWorld:
    w = CompetitorWorld()
    w.team_name = "TestBot"
    w.balance = balance
    w.tick = tick
    w.playing_ticks = 500
    w.max_contract_fraction = 0.1
    w.wholesale_avg = 20.0
    w.lowest_supplier_price = 18.0
    w.reservation_price = 60.0
    w.suppliers = [
        {"id": 1, "pricePerUnit": 18, "capacityPerTick": 400, "usedCapacity": 0, "queuedQuantity": 0},
        {"id": 2, "pricePerUnit": 24, "capacityPerTick": 400, "usedCapacity": 0, "queuedQuantity": 0},
    ]
    w.zones = {
        1: {"id": 1, "name": "Z1", "population": 600, "storeIds": [1]},
        2: {"id": 2, "name": "Z2", "population": 600, "storeIds": [1, 2]},
    }
    w.stores = {
        1: {"id": 1, "name": "BorderHub", "shelfCapacity": 500, "owner": "TestBot", "rating": 3.0, "inventory": 100, "price": 0},
        2: {"id": 2, "name": "RivalStore", "shelfCapacity": 400, "owner": "Rival", "rating": 3.0, "inventory": 50, "price": 35},
    }
    return w


class TestCompetitors(unittest.TestCase):
    def test_all_7_bots_registered_and_run_playing_tick(self):
        self.assertEqual(len(BOT_REGISTRY), 7)
        for name, cls in BOT_REGISTRY.items():
            api = MagicMock()
            api.get_suppliers.return_value = _make_world().suppliers
            api.create_contract.return_value = (True, "")
            api.set_price.return_value = True

            w = _make_world(tick=5)
            bot = cls(api, w)
            bot.on_playing_tick()
            api.set_price.assert_called()

    def test_blitz_dumps_early_then_monetizes(self):
        api = MagicMock()
        api.get_suppliers.return_value = _make_world().suppliers
        api.create_contract.return_value = (True, "")
        api.set_price.return_value = True

        w = _make_world(tick=10)
        bot = BOT_REGISTRY["blitz"](api, w)
        bot.on_playing_tick()
        early_price = api.set_price.call_args[0][1]
        self.assertLessEqual(early_price, 23)  # Dumping near cost + 3

        w.tick = 120
        bot.on_playing_tick()
        late_price = api.set_price.call_args[0][1]
        self.assertGreater(late_price, early_price)

    def test_cartel_corners_max_duration_and_preserves_auction_cash(self):
        w = _make_world(tick=0, balance=100_000)
        cartel = BOT_REGISTRY["cartel"](MagicMock(), w)
        # With 65k reserve, auction cap <= 35k
        cap = cartel.auction_max_bid({"roundId": 1}, 1, slots_left=2, unowned_count=20, elapsed_frac=0.1)
        self.assertLessEqual(cap, 35_000)

        w.stores[1]["shelfCapacity"] = 70
        w.stores[1]["inventory"] = 0
        api = MagicMock()
        api.get_suppliers.return_value = w.suppliers
        api.create_contract.return_value = (True, "")
        api.set_price.return_value = True
        cartel.api = api
        cartel.on_playing_tick()
        _, _, _, offered_p, dur = api.create_contract.call_args[0]
        self.assertEqual(dur, 50)
        self.assertGreaterEqual(offered_p, 21)  # +3 bump at tick 0

    def test_shark_waits_first_28_percent_then_bids(self):
        w = _make_world(tick=0, balance=90_000)
        shark = BOT_REGISTRY["shark"](MagicMock(), w)
        self.assertEqual(shark.auction_max_bid({"roundId": 1}, 1, 2, 28, 0.15), 0)
        self.assertGreater(shark.auction_max_bid({"roundId": 1}, 1, 2, 15, 0.50), 10_000)

    def test_surfer_places_50_tick_contracts_on_expiry_wave(self):
        api = MagicMock()
        api.get_suppliers.return_value = _make_world().suppliers
        api.create_contract.return_value = (True, "")
        api.set_price.return_value = True

        w = _make_world(tick=47, balance=500_000)  # Right before 50-tick expiry wave!
        surfer = BOT_REGISTRY["surfer"](api, w)
        surfer.on_playing_tick()
        _, _, _, offered_p, dur = api.create_contract.call_args[0]
        self.assertEqual(dur, 50)
        self.assertEqual(offered_p, 19)  # +1 bump

    def test_vulture_spikes_price_when_rival_empty(self):
        api = MagicMock()
        api.get_suppliers.return_value = _make_world().suppliers
        api.create_contract.return_value = (True, "")
        api.set_price.return_value = True

        w = _make_world(tick=20)
        w.empty_stores.add(2)  # RivalStore hit -0.04 empty shelf!
        vulture = BOT_REGISTRY["vulture"](api, w)
        vulture.on_playing_tick()
        spike_price = api.set_price.call_args[0][1]
        self.assertGreaterEqual(spike_price, 48)  # ~0.82 * 60 = 49


if __name__ == "__main__":
    unittest.main()
