"""Licitația pe o rundă sintetică: ceas controlat, client fals care înregistrează ofertele."""
import time
import unittest

import model as M
from client import ApiError, LatencyTracker
from config import Params
from sim.engine import World
from sim.maps import default_map
from sim.offline import FakeClient
from state import GameState
from strategies.auction import AuctionSniper
from strategies.common import Ctx


class BidClient(FakeClient):
    def __init__(self, w, team):
        super().__init__(w, team)
        self.bids = []

    def bid(self, rid, amount):
        self.bids.append((rid, amount, time.time() * 1000))
        return None


def make(seq_teams=20, ticks=50):
    m = default_map()
    gp = M.GameParams(playing_ticks=ticks)
    w = World.from_yaml_like(gp, m["stores"], m["zones"], m["suppliers"])
    for i in range(seq_teams):
        w.teams[f"t{i}"] = {"balance": 100000, "revenue": 0}
    c = BidClient(w, "t0")
    s = GameState()
    s.team_name = "t0"
    s.apply_game_state(w.game_state_json())
    s.apply_map(w.map_json())
    s.suppliers = w.suppliers_json()
    s.balance = 100000
    s.auction_settings = {"startingBalance": 100000, "roundDurationSeconds": 10, "bidCooldownMs": 500,
                          "maxStoresPerTeam": 2, "minBid": 1, "maxBid": 1000000}
    s.phase = "AUCTION"
    ctx = Ctx(s, Params(), gp)
    return s, ctx, c


class AuctionTest(unittest.TestCase):
    def test_values_rank_multizone_first(self):
        s, ctx, c = make()
        a = AuctionSniper(ctx, c)
        vals = {st["name"]: a.store_value(sid)[0] for sid, st in s.stores.items()}
        best = max(vals, key=vals.get)
        self.assertIn(best, ("Malachite Salt Shop", "Badlands Spice Vault"))
        self.assertGreater(vals["Malachite Salt Shop"], 2 * vals["Duneshade Trade Depot"])

    def test_snipe_timing(self):
        s, ctx, c = make()
        a = AuctionSniper(ctx, c)
        now = time.time() * 1000
        rid = 7
        s.rounds[rid] = {"roundId": rid, "storeName": "Malachite Salt Shop", "status": "OPEN",
                         "currentHighBid": 5000, "currentLeader": "t5", "endsAtEpochMs": now + 5000}
        a.step()
        self.assertEqual(c.bids, [], "nu licităm devreme")
        s.rounds[rid]["endsAtEpochMs"] = time.time() * 1000 + 1500
        a.step()
        self.assertEqual(len(c.bids), 1)          # oferta devreme
        early = c.bids[-1][1]
        self.assertGreater(early, 5000)
        # rivalul ne depășește; ne apropiem de final
        s.rounds[rid].update(currentHighBid=early + 1000, currentLeader="t5",
                             endsAtEpochMs=time.time() * 1000 + 300)
        a.last_attempt = 0
        a.step()
        self.assertEqual(len(c.bids), 2)
        final = c.bids[-1][1]
        cap = a.store_value(s.name_to_id["Malachite Salt Shop"])[0] * Params().max_value_frac
        self.assertGreater(final, early + 1000)
        self.assertLessEqual(final, cap + 1)

    def test_no_bid_when_full(self):
        s, ctx, c = make()
        a = AuctionSniper(ctx, c)
        for sid in list(s.stores)[:2]:
            s.stores[sid]["owner"] = "t0"
        s.rounds[1] = {"roundId": 1, "storeName": "Malachite Salt Shop", "status": "OPEN",
                       "currentHighBid": 0, "currentLeader": None, "endsAtEpochMs": time.time() * 1000 + 200}
        a.step()
        self.assertEqual(c.bids, [])


class OptimalStoppingTest(unittest.TestCase):
    def _final_bid(self, closed_ratio):
        s, ctx, c = make()
        a = AuctionSniper(ctx, c)
        vals = a.cached_values()
        # 8 runde închise la `closed_ratio` × valoare => piața învățată
        for i, (sid, st) in enumerate(list(s.stores.items())[:8], 1):
            s.rounds[100 + i] = {"roundId": 100 + i, "storeName": st["name"], "status": "CLOSED",
                                 "currentHighBid": int(vals[sid][0] * closed_ratio), "winOutcome": "HIGH_BIDDER"}
            st["owner"] = f"t{i}"
        s.rounds[3] = {"roundId": 3, "storeName": "Malachite Salt Shop", "status": "OPEN",
                       "currentHighBid": 500, "currentLeader": "t9", "endsAtEpochMs": time.time() * 1000 + 250}
        a.step()
        return c.bids[-1][1] if c.bids else 0

    def test_learns_market_price(self):
        cheap, pricey = self._final_bid(0.10), self._final_bid(0.60)
        self.assertGreater(pricey, cheap * 2, (cheap, pricey))

    def test_skips_weak_store_when_better_ones_remain(self):
        s, ctx, c = make()
        a = AuctionSniper(ctx, c)
        s.rounds[3] = {"roundId": 3, "storeName": "Duneshade Trade Depot", "status": "OPEN",
                       "currentHighBid": 15000, "currentLeader": "t1", "endsAtEpochMs": time.time() * 1000 + 250}
        a.step()
        self.assertEqual(c.bids, [])


class RivalCashTest(unittest.TestCase):
    def test_never_pays_more_than_needed(self):
        """Dacă cel mai bogat rival cu loc liber are 3.000, oferta noastră nu trece de 3.001."""
        s, ctx, c = make(seq_teams=4)
        a = AuctionSniper(ctx, c)
        s.rival_cash = {"t1": 3000, "t2": 2500, "t3": 90000}
        for sid in list(s.stores)[:2]:
            s.stores[sid]["owner"] = "t3"            # t3 are deja 2 magazine: nu mai poate licita
        s.rounds[3] = {"roundId": 3, "storeName": "Malachite Salt Shop", "status": "OPEN",
                       "currentHighBid": 500, "currentLeader": "t1", "endsAtEpochMs": time.time() * 1000 + 250}
        a.step()
        self.assertTrue(c.bids)
        self.assertLessEqual(c.bids[-1][1], 3001)

    def test_fill_mode_guaranteed_win(self):
        """Puține runde rămase și un loc liber: oferim exact cât să nu ne poată depăși nimeni."""
        s, ctx, c = make(seq_teams=4)
        a = AuctionSniper(ctx, c)
        names = [st["name"] for st in s.stores.values()]
        s.stores[s.name_to_id[names[0]]]["owner"] = "t0"          # avem deja un magazin
        for i, n in enumerate(names[1:-3]):                       # toate în afară de ultimele 3 sunt vândute
            sid = s.name_to_id[n]
            s.stores[sid]["owner"] = f"x{i}"                   # echipe din afara acestui test
            s.rounds[200 + i] = {"roundId": 200 + i, "storeName": n, "status": "CLOSED",
                                 "currentHighBid": 1000, "winOutcome": "HIGH_BIDDER"}
        s.rival_cash = {"t1": 7000, "t2": 4000, "t3": 1000}
        target = names[-3]
        s.rounds[3] = {"roundId": 3, "storeName": target, "status": "OPEN",
                       "currentHighBid": 500, "currentLeader": "t1", "endsAtEpochMs": time.time() * 1000 + 250}
        a.step()
        self.assertTrue(c.bids)
        self.assertEqual(c.bids[-1][1], 7001)


if __name__ == "__main__":
    unittest.main()
