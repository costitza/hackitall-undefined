"""Starea jocului, așa cum o vede botul. Se actualizează din evenimente SSE și din citiri REST."""
from __future__ import annotations

import copy
import logging
import time

from model import jround

log = logging.getLogger("state")


class GameState:
    def __init__(self):
        self.team_name: str = ""
        self.phase: str = "LOBBY"
        self.tick: int = 0
        self.balance: int = 0
        self.score: int = 0
        self.auction_settings: dict = {}
        self.roster_size: int = 0
        self.roster: list[str] = []                      # numele echipelor din joc (fără Spectator)

        # Lumea (harta)
        self.zone_pop: dict[str, int] = {}               # zonă -> populație
        self.store_info: dict[str, dict] = {}            # nume magazin -> {id, rating, owner}
        self.store_zones: dict[str, list[str]] = {}      # nume magazin -> zonele pe care le servește
        self.store_shelf: dict[str, int] = {}            # nume magazin -> capacitate raft
        self.suppliers: list[dict] = []

        # Licitație
        self.rounds: dict[int, dict] = {}                # roundId -> ultimul eveniment auction
        self.seen_rounds: set[int] = set()
        self.clock_offset_ms: float = 0.0                # ceas server − ceas local (estimat)
        self._offset_samples: list[float] = []

        # Joc (PLAYING) — doar magazinele noastre
        self.market: dict[int, dict] = {}                # storeId -> StoreState (din evenimentul market)
        self.prev_market: dict[int, dict] = {}
        self.contracts: dict[int, dict] = {}             # contractId -> contract viu (QUEUED/ACTIVE)
        self.prev_contracts: dict[int, dict] = {}
        self.contracts_tick: int = -1                    # tick-ul la care a sosit ultimul eveniment contracts
        self.market_tick: int = -1                       # tick-ul la care a sosit ultimul eveniment market
        self.zone_tick: int = -1                         # tick-ul ultimului zone-stats
        self.prev_ratings: dict[str, float] = {}         # ratingurile de dinaintea ultimului tick (toate magazinele)
        self.leaderboard: list[dict] = []

        # Semnal pentru bucla principală: a venit un tick nou și trebuie să decidem
        self.pending_decision = False
        self.tick_wall = 0.0

    # ------------------------------------------------------------ evenimente
    def on_event(self, name: str, data):
        if name == "tick":
            new_tick = int(data["tick"])
            if new_tick != self.tick:
                # Păstrăm ce știam înainte de acest tick (necesar pentru a calcula vânzările).
                self.prev_market = copy.deepcopy(self.market)
                self.prev_contracts = copy.deepcopy(self.contracts)
            self.tick = new_tick
            self.phase = data["phase"]
            self.leaderboard = data.get("leaderboard") or []
            for e in self.leaderboard:
                if e["teamName"] == self.team_name:
                    self.balance = int(e["balance"])
                    self.score = int(e["score"])
            if self.phase == "PLAYING":
                self.pending_decision = True
                self.tick_wall = time.monotonic()
        elif name == "auction":
            self._on_auction(data)
        elif name == "market":
            self.market = {int(s["storeId"]): s for s in data.get("stores") or []}
            for s in self.market.values():
                info = self.store_info.setdefault(s["storeName"], {"id": int(s["storeId"])})
                info["rating"] = s["rating"]
                info["owner"] = self.team_name
                self.store_shelf[s["storeName"]] = s["shelfCapacity"]
            self.market_tick = self.tick
        elif name == "contracts":
            self.contracts = {int(c["contractId"]): c for c in data.get("contracts") or []
                              if c["status"] in ("QUEUED", "ACTIVE")}
            self.contracts_tick = self.tick
        elif name == "zone-stats":
            if self.zone_tick != self.tick:
                self.prev_ratings = {n: float(i.get("rating") or 3.0) for n, i in self.store_info.items()}
                self.zone_tick = self.tick
            zones_of: dict[str, list[str]] = {}
            for z in data.get("zones") or []:
                self.zone_pop[z["zoneName"]] = int(z["population"])
                for st in z.get("stores") or []:
                    zones_of.setdefault(st["storeName"], []).append(z["zoneName"])
                    info = self.store_info.setdefault(st["storeName"], {})
                    info.update(id=int(st["storeId"]), rating=st["rating"], owner=st.get("ownerTeam"))
            if zones_of:
                self.store_zones = zones_of  # adevărul complet de la server

    def _on_auction(self, ev: dict):
        rid = int(ev["roundId"])
        log.debug("auction %s %s %s high=%s leader=%s ends_in=%dms", rid, ev.get("status"), ev.get("storeName"),
                  ev.get("currentHighBid"), ev.get("currentLeader"), ev["endsAtEpochMs"] - time.time() * 1000)
        if ev.get("status") == "OPEN" and self.phase in ("LOBBY", "AUCTION"):
            self.phase = "AUCTION"
        if ev.get("zoneNames"):
            self.store_zones.setdefault(ev["storeName"], list(ev["zoneNames"]))
        if ev.get("shelfCapacity"):
            self.store_shelf.setdefault(ev["storeName"], int(ev["shelfCapacity"]))
        # Estimăm diferența dintre ceasul serverului și al nostru, din prima vedere a unei runde.
        if rid not in self.seen_rounds and ev.get("status") == "OPEN":
            self.seen_rounds.add(rid)
            dur_ms = 1000 * int(self.auction_settings.get("roundDurationSeconds") or 0)
            if dur_ms:
                est = ev["endsAtEpochMs"] - dur_ms - time.time() * 1000
                if abs(est) < 120_000:
                    self._offset_samples.append(est)
                    # Fiecare estimare e prea mică cu latența; cea mai mare e cea mai apropiată de adevăr.
                    self.clock_offset_ms = max(self._offset_samples[-10:])
        old = self.rounds.get(rid)
        if ev.get("status") not in (None, "OPEN") and (old is None or old.get("status") == "OPEN"):
            # linie fixă pentru analiza de după meci (turneu/analiza.py)
            log.info("RUNDA|%s|%s|%s|%s", rid, ev.get("storeName"), ev.get("currentLeader") or "none",
                     int(ev.get("currentHighBid") or 0))
        # Nu suprascriem cu un snapshot mai vechi decât ce avem (ex. bid-ul nostru local).
        if old and old.get("status") == "OPEN" and ev.get("status") == "OPEN" \
                and ev.get("currentHighBid", 0) < old.get("currentHighBid", 0):
            return
        self.rounds[rid] = ev

    def apply_game_state(self, gs: dict):
        self.phase = gs.get("phase") or self.phase
        self.tick = int(gs.get("tick") or 0)
        if gs.get("auctionSettings"):
            self.auction_settings = gs["auctionSettings"]
        names = [n for n in (gs.get("teamDisplayNames") or {}) if n != "Spectator"]
        if names:
            self.roster_size = len(names)
            self.roster = names
        for z in gs.get("zones") or []:
            self.zone_pop[z["name"]] = int(z["population"])
        id_to_name = {}
        for st in gs.get("stores") or []:
            info = self.store_info.setdefault(st["name"], {})
            info.update(id=int(st["id"]), rating=st.get("rating"), owner=st.get("owner"))
            id_to_name[int(st["id"])] = st["name"]
        if id_to_name:
            # v12: la un joc nou pe același proces, magazinele hărții vechi (inclusiv cele „ale noastre”)
            # rămâneau în store_info/market și ne ocupau un slot la licitație. Păstrăm doar harta curentă.
            cur = set(id_to_name.values())
            for n in [n for n in self.store_info if n not in cur]:
                del self.store_info[n]
            for sid in [sid for sid in self.market if sid not in id_to_name]:
                del self.market[sid]
        # Serverul nou trimite și storeIds per zonă: știm zonele fiecărui magazin încă dinainte de licitație.
        zones_of: dict[str, list[str]] = {}
        for z in gs.get("zones") or []:
            for sid in z.get("storeIds") or []:
                if int(sid) in id_to_name:
                    zones_of.setdefault(id_to_name[int(sid)], []).append(z["name"])
        for name, zs in zones_of.items():
            self.store_zones[name] = zs

    def apply_map(self, game_map: dict | None):
        data = (game_map or {}).get("data") or {}
        for st in data.get("stores") or []:
            if st.get("zones"):
                self.store_zones.setdefault(st["name"], list(st["zones"]))
            if st.get("shelfCapacity"):
                self.store_shelf.setdefault(st["name"], int(st["shelfCapacity"]))

    # --------------------------------------------------------------- ajutoare
    def my_stores(self) -> list[tuple[int, str]]:
        """[(storeId, nume)] pentru magazinele noastre."""
        out = {sid: s["storeName"] for sid, s in self.market.items()}
        for name, info in self.store_info.items():
            if info.get("owner") == self.team_name and info.get("id") is not None:
                out.setdefault(int(info["id"]), name)
        return sorted(out.items())

    def server_now_ms(self) -> float:
        return time.time() * 1000 + self.clock_offset_ms

    def auction_done(self) -> bool:
        """Toate rundele s-au închis (câte una per magazin): PLAYING începe imediat."""
        closed = sum(1 for r in self.rounds.values() if r.get("status") == "CLOSED")
        return bool(self.store_info) and closed >= len(self.store_info)

    def pool(self, store_name: str, dpc: float) -> int:
        """Cererea maximă (la preț 0) a magazinului nostru pe tick-ul următor, din ratingurile actuale."""
        total = 0
        me = self.store_info.get(store_name, {})
        my_rating = float(me.get("rating") or 3.0)
        for z in self.store_zones.get(store_name, []):
            pop = self.zone_pop.get(z, 0)
            sum_r = 0.0
            for name, zones in self.store_zones.items():
                if z in zones:
                    info = self.store_info.get(name, {})
                    if info.get("owner") or name == store_name:
                        sum_r += float(info.get("rating") or 3.0)
            if sum_r > 0:
                total += jround(jround(pop * my_rating / sum_r) * dpc)
        return total
