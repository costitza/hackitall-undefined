"""Starea jocului, construită din evenimente SSE și citiri REST. Fără logică de decizie."""
from __future__ import annotations

import copy
import logging
import time
from collections import defaultdict, deque

log = logging.getLogger("state")


class GameState:
    def __init__(self):
        self.team_name = ""
        self.phase = "LOBBY"
        self.tick = 0
        self.balance = 0
        self.score = 0
        self.auction_settings: dict = {}
        self.roster: list[str] = []
        self.lobby_connected: set[str] = set()
        self.rival_cash: dict[str, int] = {}       # soldul fiecărei echipe (din clasamentul public)
        self.bidders_seen: set[str] = set()        # echipe văzute conducând o rundă (licitează sigur)
        self.leaderboard: list[dict] = []

        # Lumea: indexată după id
        self.stores: dict[int, dict] = {}          # id -> {name, rating, owner, shelf, zones:[zone names]}
        self.name_to_id: dict[str, int] = {}
        self.zones: dict[str, dict] = {}           # nume zonă -> {id, pop}
        self.suppliers: list[dict] = []
        self.zone_stats_seen = False               # membership exact din zone-stats
        self.zone_ids_known = False                # membership exact din /game/state (zones[].storeIds)

        # Licitație
        self.rounds: dict[int, dict] = {}
        self.closed_rounds: set[int] = set()
        self.clock_offset_ms = 0.0
        self._offset_samples: list[float] = []

        # Joc (doar magazinele noastre)
        self.market: dict[int, dict] = {}
        self.prev_market: dict[int, dict] = {}
        self.contracts: dict[int, dict] = {}
        self.prev_contracts: dict[int, dict] = {}
        self.terminal_ids: set[int] = set()
        self.market_tick = -1                      # tick-ul pentru care avem market
        self.contracts_tick = -1

        # Istoric ratinguri (toate magazinele) pentru Spion
        self.rating_now: dict[int, float] = {}
        self.rating_prev: dict[int, float] = {}
        self.ratings_tick = -1
        self.rating_hist: dict[int, deque] = defaultdict(lambda: deque(maxlen=12))

        # Prețul nostru în vigoare la cumpărăturile tick-ului t: price_at[t][storeId]
        self.price_at: dict[int, dict[int, int]] = {}
        self.current_price: dict[int, int] = {}

        self.tick_wall = 0.0                       # momentul local la care a sosit ultimul tick
        self.wall = time.time                      # ceasul de perete (înlocuit în simulări)

    # ------------------------------------------------------------ evenimente
    def on_event(self, name: str, data, recv_ms: float):
        if name == "tick":
            t = int(data["tick"])
            if t != self.tick:
                self.prev_market = copy.deepcopy(self.market)
                self.prev_contracts = copy.deepcopy(self.contracts)
                # prețul setat înainte de acest tick a fost cel folosit la cumpărăturile lui
                self.price_at[t] = dict(self.current_price)
            self.tick = t
            self.phase = data.get("phase") or self.phase
            self.leaderboard = data.get("leaderboard") or []
            self.apply_leaderboard(self.leaderboard)
            for e in self.leaderboard:
                if e.get("teamName") == self.team_name:
                    self.balance = int(e["balance"])
                    self.score = int(e["score"])
            self.tick_wall = time.monotonic()
        elif name == "auction":
            self._on_auction(data, recv_ms)
        elif name == "market":
            self.market = {int(s["storeId"]): s for s in data.get("stores") or []}
            self.market_tick = self.tick
            for sid, s in self.market.items():
                st = self._store(sid, s.get("storeName"))
                st["rating"] = float(s["rating"])
                st["owner"] = self.team_name
                st["shelf"] = int(s["shelfCapacity"])
        elif name == "contracts":
            self.contracts = {int(c["contractId"]): c for c in data.get("contracts") or []
                              if c.get("status") in ("QUEUED", "ACTIVE")}
            for cid in (data.get("expired") or []) + (data.get("cancelled") or []):
                self.terminal_ids.add(int(cid))
                self.contracts.pop(int(cid), None)
            self.contracts_tick = self.tick
        elif name == "zone-stats":
            self._on_zone_stats(data)

    def _on_zone_stats(self, data):
        zones_of: dict[int, list[tuple[int, str]]] = defaultdict(list)
        new_ratings: dict[int, float] = {}
        for z in data.get("zones") or []:
            zname = z["zoneName"]
            zinfo = self.zones.setdefault(zname, {})
            zinfo["id"] = int(z["zoneId"])
            zinfo["pop"] = int(z["population"])
            for s in z.get("stores") or []:
                sid = int(s["storeId"])
                st = self._store(sid, s.get("storeName"))
                st["owner"] = s.get("ownerTeam")
                st["rating"] = float(s["rating"])
                new_ratings[sid] = float(s["rating"])
                zones_of[sid].append((int(z["zoneId"]), zname))
        for sid, lst in zones_of.items():
            self.stores[sid]["zones"] = [n for _, n in sorted(lst)]
        self.zone_stats_seen = True
        if self.ratings_tick != self.tick:
            self.rating_prev = self.rating_now
            self.ratings_tick = self.tick
        self.rating_now = new_ratings
        for sid, r in new_ratings.items():
            self.rating_hist[sid].append((self.tick, r))

    def _on_auction(self, ev: dict, recv_ms: float):
        rid = int(ev["roundId"])
        if ev.get("status") == "OPEN" and self.phase in ("LOBBY", "AUCTION"):
            self.phase = "AUCTION"
        name = ev.get("storeName")
        if name:
            sid = self.name_to_id.get(name)
            if sid is not None:
                st = self.stores[sid]
                if ev.get("zoneNames") and not st.get("zones") and not self.zone_ids_known:
                    st["zones"] = self.sort_zone_names(list(ev["zoneNames"]))
                if ev.get("shelfCapacity"):
                    st["shelf"] = int(ev["shelfCapacity"])
        if ev.get("status") == "OPEN" and rid not in self.rounds:
            dur_ms = 1000 * int(self.auction_settings.get("roundDurationSeconds") or 0)
            if dur_ms:
                # serverul a deschis runda la endsAt − durată; noi am primit-o puțin după
                est = ev["endsAtEpochMs"] - dur_ms - recv_ms
                if abs(est) < 600_000:
                    self._offset_samples.append(est)
                    self.clock_offset_ms = max(self._offset_samples[-12:])
        if ev.get("status") == "CLOSED":
            self.closed_rounds.add(rid)
        if ev.get("currentLeader"):
            self.bidders_seen.add(ev["currentLeader"])
        old = self.rounds.get(rid)
        if old and old.get("status") == "OPEN" and ev.get("status") == "OPEN" \
                and int(ev.get("currentHighBid") or 0) < int(old.get("currentHighBid") or 0):
            return  # nu suprascriem oferta noastră optimistă cu un snapshot mai vechi
        self.rounds[rid] = dict(ev)

    # ------------------------------------------------------------ citiri REST
    def apply_game_state(self, gs: dict):
        self.phase = str(gs.get("phase") or self.phase)
        self.tick = int(gs.get("tick") or self.tick)
        if gs.get("auctionSettings"):
            self.auction_settings = gs["auctionSettings"]
        names = [n for n in (gs.get("teamDisplayNames") or {}) if n != "Spectator"]
        if names:
            self.roster = names
        if gs.get("lobbyTeams"):                   # doar în LOBBY: cine e efectiv conectat
            self.lobby_connected = {t["name"] for t in gs["lobbyTeams"] if t.get("connected")}
        cur_ids = {int(s["id"]) for s in gs.get("stores") or []}
        if cur_ids:
            # joc nou pe același proces (--loop): uităm magazinele hărții vechi, altfel le credem ale noastre
            for sid in [sid for sid in self.stores if sid not in cur_ids]:
                self.name_to_id.pop(self.stores[sid].get("name"), None)
                del self.stores[sid]
            for sid in [sid for sid in self.market if sid not in cur_ids]:
                del self.market[sid]
        for s in gs.get("stores") or []:
            st = self._store(int(s["id"]), s.get("name"))
            st["rating"] = float(s.get("rating") or 0.0)
            st["owner"] = s.get("owner")
            for pr in s.get("pricing") or []:
                if pr.get("productCategory") == "PRODUCE":
                    st["visible_price"] = int(pr["price"])
        # API nou: fiecare zonă vine cu lista completă de magazine (storeIds), încă din LOBBY.
        # Știm astfel zonele TUTUROR magazinelor înainte de licitație, nu doar pe măsură ce vin rundele.
        zones_of: dict[int, list[tuple[int, str]]] = defaultdict(list)
        has_ids = False
        for z in gs.get("zones") or []:
            zi = self.zones.setdefault(z["name"], {})
            zi["id"] = int(z["id"])
            zi["pop"] = int(z["population"])
            if "storeIds" in z:
                has_ids = True
                for sid in z.get("storeIds") or []:
                    zones_of[int(sid)].append((int(z["id"]), z["name"]))
        if has_ids:
            for sid, lst in zones_of.items():
                self._store(sid, None)["zones"] = [n for _, n in sorted(lst)]
            for sid, st in self.stores.items():
                if sid not in zones_of:
                    st["zones"] = []
            self.zone_ids_known = True

    def apply_leaderboard(self, rows):
        if isinstance(rows, dict):
            rows = rows.get("leaderboard") or rows.get("entries") or []
        for e in rows or []:
            if not e.get("teamName"):
                continue
            if e.get("classificationStatus") == "DSQ":      # descalificații nu mai pot licita
                self.rival_cash.pop(e["teamName"], None)
            else:
                self.rival_cash[e["teamName"]] = int(e.get("balance") or 0)

    def apply_map(self, game_map: dict | None):
        data = (game_map or {}).get("data") or {}
        stores = data.get("stores") if isinstance(data, dict) else None
        for s in stores or []:
            sid = self.name_to_id.get(s.get("name"))
            if sid is None:
                continue
            st = self.stores[sid]
            if s.get("zones") and not self.zone_stats_seen and not self.zone_ids_known:
                st["zones"] = self.sort_zone_names(list(s["zones"]))
            if s.get("shelfCapacity"):
                st["shelf"] = int(s["shelfCapacity"])

    def apply_store_detail(self, d: dict):
        st = self._store(int(d["id"]), d.get("name"))
        if d.get("shelfCapacity"):
            st["shelf"] = int(d["shelfCapacity"])

    # --------------------------------------------------------------- ajutoare
    def _store(self, sid: int, name: str | None) -> dict:
        st = self.stores.get(sid)
        if st is None:
            st = {"id": sid, "name": name or str(sid), "rating": 3.0, "owner": None, "shelf": 0, "zones": []}
            self.stores[sid] = st
        if name:
            st["name"] = name
            self.name_to_id[name] = sid
        return st

    def sort_zone_names(self, names: list[str]) -> list[str]:
        return sorted(names, key=lambda n: (self.zones.get(n, {}).get("id", 1 << 40), n))

    def my_store_ids(self) -> list[int]:
        out = set(self.market)
        out |= {sid for sid, s in self.stores.items() if s.get("owner") == self.team_name}
        return sorted(out)

    def zone_members(self, zname: str) -> list[int]:
        return [sid for sid, s in self.stores.items() if zname in (s.get("zones") or [])]

    def server_now_ms(self, one_way_ms: float = 0.0) -> float:
        # offset-ul estimat e subestimat cu întârzierea de livrare; o adăugăm înapoi
        return self.wall() * 1000 + self.clock_offset_ms + one_way_ms

    def min_listed(self) -> int:
        return min((int(s["pricePerUnit"]) for s in self.suppliers), default=1)

    def avg_listed(self) -> float:
        prices = [float(s["pricePerUnit"]) for s in self.suppliers]
        return sum(prices) / len(prices) if prices else 0.0
