"""Server de arenă în Python (HTTP + SSE) pentru mai multe echipe, peste replica motorului (sim/engine.py).

Imită API-ul serverului Java suficient de fidel ca boții reali (Dragon, colegii) să joace nemodificați:
licitație secvențială cu termen absolut și cooldown de 500 ms per echipă, faza PLAYING cu tick-uri,
evenimentele SSE tick / auction / market / contracts / zone-stats, /game/state cu storeIds pe zone.
Folosit pentru meciuri rapide fără Java (antrenament, comparații). La final scrie scorurile în --out.

    python -m sim.arena_server --teams 20 --ticks 500 --tick-ms 300 --round-s 3 --seed 1 --out rez.json
Cheile echipelor: arena-key-01 ... arena-key-NN (echipele „Arena 01” ...).
"""
from __future__ import annotations

import argparse
import json
import logging
import queue
import random
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import model as M
from sim.engine import SimError, World
from sim.maps import default_map, generate_map

log = logging.getLogger("arena-server")

START_CASH = 100_000
COOLDOWN_MS = 500
MAX_STORES = 2


def team_name(i: int) -> str:
    return f"Arena {i:02d}"


def team_key(i: int) -> str:
    return f"arena-key-{i:02d}"


class Game:
    def __init__(self, n_teams: int, ticks: int, tick_ms: int, round_s: float, seed: int, kind: str,
                 start_wait: float, min_connected: int):
        m = default_map() if kind == "default" else generate_map(kind, seed)
        self.w = World.from_yaml_like(M.GameParams(playing_ticks=ticks), m["stores"], m["zones"], m["suppliers"])
        self.w.phase = "LOBBY"
        self.ticks, self.tick_ms, self.round_s = ticks, tick_ms, round_s
        self.start_wait, self.min_connected = start_wait, min_connected
        self.rnd = random.Random(seed)
        self.keys = {team_key(i): team_name(i) for i in range(1, n_teams + 1)}
        self.display: dict[str, str | None] = {t: None for t in self.keys.values()}
        for t in self.keys.values():
            self.w.teams[t] = {"balance": START_CASH, "revenue": 0}
        self.lock = threading.RLock()
        self.subs: list[queue.Queue] = []
        self.rounds: dict[int, dict] = {}
        self.bids: dict[int, list] = {}
        self.last_bid_ms: dict[str, float] = {}
        self.done = threading.Event()
        self.result: dict = {}

    # -------------------------------------------------------------- SSE
    def emit(self, name: str, data, team: str | None = None):
        for q in list(self.subs):
            if team is None or q.team == team:
                q.put((name, data))

    def connected(self) -> set[str]:
        return {q.team for q in self.subs}

    def tick_event(self) -> dict:
        ev = self.w.ev_tick()
        for e in ev["leaderboard"]:
            e["displayName"] = self.display.get(e["teamName"])
        return ev

    def auction_event(self, rid: int) -> dict:
        r = self.rounds[rid]
        bl = self.bids.get(rid) or []
        top = max(bl, key=lambda b: (b[1], -b[2])) if bl else None
        st = self.w.stores[r["store"]]
        zones = [z["name"] for z in sorted(self.w.zones, key=lambda z: z["id"]) if r["store"] in z["stores"]]
        return {"roundId": rid, "storeId": r["store"], "storeName": st["name"], "shelfCapacity": st["shelf"],
                "currentHighBid": top[1] if top else 0, "currentLeader": top[0] if top else None,
                "endsAtEpochMs": int(r["ends"]), "restricted": False, "status": r["status"],
                "zoneNames": zones, "winOutcome": r.get("outcome"), "winner": r.get("winner")}

    def game_state(self) -> dict:
        gs = self.w.game_state_json()
        gs["zones"] = [{"id": z["id"], "name": z["name"], "population": z["pop"], "storeIds": list(z["stores"])}
                       for z in self.w.zones]
        gs["teamDisplayNames"] = dict(self.display)
        gs["auctionSettings"] = {"startingBalance": START_CASH, "roundDurationSeconds": self.round_s,
                                 "pollIntervalMs": 250, "bidCooldownMs": COOLDOWN_MS, "maxStoresPerTeam": MAX_STORES,
                                 "minBid": 1, "maxBid": 1_000_000}
        if self.w.phase == "LOBBY":
            con = self.connected()
            gs["lobbyTeams"] = [{"name": t, "displayName": self.display.get(t), "connected": t in con}
                                for t in self.keys.values()]
        return gs

    # -------------------------------------------------------------- licitație
    def owned(self, team):
        return [s for s, st in self.w.stores.items() if st["owner"] == team]

    def place_bid(self, team: str, rid: int, amount: int):
        with self.lock:
            if self.w.phase != "AUCTION":
                raise SimError(409, "Bidding is only available during AUCTION", "WRONG_PHASE")
            now = time.time() * 1000
            if now - self.last_bid_ms.get(team, 0) < COOLDOWN_MS:
                raise SimError(429, "Bid rate limited", "BID_RATE_LIMITED")
            self.last_bid_ms[team] = now
            r = self.rounds.get(rid)
            if not r or r["status"] != "OPEN":
                raise SimError(409, "No open auction round with that id", "NO_OPEN_ROUND")
            if now >= r["ends"]:
                raise SimError(409, "Auction round has expired", "ROUND_EXPIRED")
            if len(self.owned(team)) >= MAX_STORES:
                raise SimError(409, "Team already owns the maximum number of stores", "STORE_LIMIT_REACHED")
            if amount < 1:
                raise SimError(400, "Bid must be at least 1", "BID_TOO_LOW")
            bl = self.bids.setdefault(rid, [])
            if bl:
                top = max(bl, key=lambda b: (b[1], -b[2]))
                if top[0] == team:
                    raise SimError(409, "Team is already leading this auction", "ALREADY_LEADING")
                if amount <= top[1]:
                    raise SimError(400, f"Bid must exceed current high bid of {top[1]}", "BID_TOO_LOW")
            if self.w.teams[team]["balance"] < amount:
                raise SimError(400, "Insufficient balance", "INSUFFICIENT_FUNDS")
            bl.append((team, int(amount), now))

    def close_round(self, rid: int):
        r = self.rounds[rid]
        ordered = sorted(self.bids.get(rid) or [], key=lambda b: (-b[1], b[2]))
        r["outcome"] = "NO_BIDS" if not ordered else "NO_WINNER"
        for i, (team, amount, _) in enumerate(ordered):
            if len(self.owned(team)) < MAX_STORES and self.w.teams[team]["balance"] >= amount:
                self.w.teams[team]["balance"] -= amount
                self.w.stores[r["store"]]["owner"] = team
                r["outcome"] = "HIGH_BIDDER" if i == 0 else "FALLBACK"
                r["winner"] = team
                break
        r["status"] = "CLOSED"
        self.emit("auction", self.auction_event(rid))

    # -------------------------------------------------------------- bucla jocului
    def run(self):
        t0 = time.time()
        while time.time() - t0 < self.start_wait:
            if len(self.connected()) >= self.min_connected and time.time() - t0 > 2.0:
                break
            time.sleep(0.2)
        time.sleep(1.0)
        log.info("start licitație: %d echipe conectate", len(self.connected()))
        order = list(self.w.stores)
        self.rnd.shuffle(order)
        with self.lock:
            self.w.phase = "AUCTION"
            for i, sid in enumerate(order, 1):
                self.rounds[i] = {"store": sid, "status": "PENDING", "ends": 0}
            self.emit("tick", self.tick_event())
        for rid in self.rounds:
            with self.lock:
                r = self.rounds[rid]
                r["status"] = "OPEN"
                r["ends"] = time.time() * 1000 + self.round_s * 1000
            last = None
            while time.time() * 1000 < r["ends"]:
                with self.lock:
                    ev = self.auction_event(rid)
                if ev != last:
                    self.emit("auction", ev)
                    last = ev
                time.sleep(0.05)
            with self.lock:
                self.close_round(rid)
        with self.lock:
            self.w.phase = "PLAYING"
            self.emit("tick", self.tick_event())
            for t in self.keys.values():
                self.emit("market", self.w.ev_market(t), t)
                self.emit("contracts", self.w.ev_contracts(t), t)
        nxt = time.time()
        while self.w.phase == "PLAYING":
            nxt += self.tick_ms / 1000
            time.sleep(max(0.0, nxt - time.time()))
            with self.lock:
                self.w.step()
                self.emit("tick", self.tick_event())
                self.emit("zone-stats", self.w.ev_zone_stats())
                for t in self.keys.values():
                    self.emit("market", self.w.ev_market(t), t)
                    self.emit("contracts", self.w.ev_contracts(t), t)
        with self.lock:
            lb = self.tick_event()["leaderboard"]
            self.result = {"scores": {e["teamName"]: e["score"] for e in lb},
                           "display": dict(self.display),
                           "stores": {t: [self.w.stores[s]["name"] for s in self.owned(t)] for t in self.keys.values()},
                           "revenue": {e["teamName"]: e["totalRevenue"] for e in lb}}
        log.info("FINISHED: %s", [(e["teamName"], e["score"]) for e in lb[:5]])
        time.sleep(1.5)
        self.done.set()


def make_handler(g: Game):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _team(self) -> str | None:
            return g.keys.get(self.headers.get("X-Api-Key") or "")

        def _send(self, code, obj=None):
            raw = b"" if obj is None else json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n)) if n else {}

        def _err(self, e: SimError):
            self._send(e.status, {"error": e.message, "code": e.code})

        def do_GET(self):
            p = self.path.split("?")[0]
            team = self._team()
            if team is None:
                return self._send(401, {"error": "Invalid API key"})
            if p == "/stream":
                return self._stream(team)
            with g.lock:
                if p == "/teams/me":
                    return self._send(200, {"teamName": team, "displayName": g.display.get(team),
                                            "balance": g.w.teams[team]["balance"]})
                if p == "/game/state":
                    return self._send(200, g.game_state())
                if p == "/game/map":
                    return self._send(404, {"error": "no map"})
                if p == "/suppliers":
                    return self._send(200, g.w.suppliers_json())
                if p == "/leaderboard":
                    return self._send(200, g.tick_event()["leaderboard"])
                m = re.match(r"/stores/(\d+)$", p)
                if m and int(m.group(1)) in g.w.stores:
                    s = g.w.stores[int(m.group(1))]
                    return self._send(200, {"id": int(m.group(1)), "name": s["name"], "shelfCapacity": s["shelf"],
                                            "rating": s["rating"], "owner": s["owner"]})
            self._send(404, {"error": "not found"})

        def _stream(self, team: str):
            q = queue.Queue()
            q.team = team
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            with g.lock:
                g.subs.append(q)
                q.put(("tick", g.tick_event()))
                if g.w.phase == "AUCTION":
                    for rid, r in g.rounds.items():
                        if r["status"] != "PENDING":
                            q.put(("auction", g.auction_event(rid)))
                if g.w.phase in ("PLAYING", "FINISHED"):
                    q.put(("market", g.w.ev_market(team)))
                    q.put(("contracts", g.w.ev_contracts(team)))
            try:
                while not g.done.is_set():
                    try:
                        name, data = q.get(timeout=1.0)
                    except queue.Empty:
                        name, data = "heartbeat", {}
                    self.wfile.write(f"event:{name}\ndata:{json.dumps(data)}\n\n".encode())
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            finally:
                with g.lock:
                    if q in g.subs:
                        g.subs.remove(q)

        def do_POST(self):
            team = self._team()
            if team is None:
                return self._send(401, {"error": "Invalid API key"})
            body = self._body()
            try:
                if self.path == "/auction/bid":
                    g.place_bid(team, int(body["roundId"]), int(body["amount"]))
                    return self._send(200, {"accepted": True})
                if self.path == "/contracts":
                    with g.lock:
                        cid = g.w.submit_contract(team, int(body["supplierId"]), int(body["storeId"]),
                                                  int(body["quantityPerTick"]), int(body["offeredPrice"]),
                                                  int(body["durationTicks"]))
                    return self._send(200, {"contractId": cid, "status": "QUEUED"})
            except SimError as e:
                return self._err(e)
            except (KeyError, ValueError, TypeError) as e:
                return self._send(400, {"error": f"bad request: {e}"})
            self._send(404, {"error": "not found"})

        def do_PUT(self):
            team = self._team()
            if team is None:
                return self._send(401, {"error": "Invalid API key"})
            body = self._body()
            if self.path == "/teams/me":
                with g.lock:
                    name = str(body.get("displayName") or "")[:40] or None
                    if name and any(v == name for t, v in g.display.items() if t != team):
                        return self._send(409, {"error": "Display name already taken"})
                    g.display[team] = name
                return self._send(200, {"teamName": team, "displayName": name})
            m = re.match(r"/stores/(\d+)/pricing$", self.path)
            if m:
                try:
                    with g.lock:
                        if g.w.phase not in ("AUCTION", "PLAYING"):
                            raise SimError(409, "wrong phase", "WRONG_PHASE")
                        g.w.set_price(team, int(m.group(1)), int(body["price"]))
                    return self._send(200, {})
                except SimError as e:
                    return self._err(e)
                except (KeyError, ValueError, TypeError) as e:
                    return self._send(400, {"error": f"bad request: {e}"})
            self._send(404, {"error": "not found"})

        def do_DELETE(self):
            team = self._team()
            if team is None:
                return self._send(401, {"error": "Invalid API key"})
            m = re.match(r"/contracts/(\d+)$", self.path)
            if m:
                try:
                    with g.lock:
                        g.w.cancel_contract(team, int(m.group(1)))
                    return self._send(200, {})
                except SimError as e:
                    return self._err(e)
            self._send(404, {"error": "not found"})

    return H


def serve(g: Game, port: int) -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer(("127.0.0.1", port), make_handler(g))
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8095)
    ap.add_argument("--teams", type=int, default=20)
    ap.add_argument("--ticks", type=int, default=500)
    ap.add_argument("--tick-ms", type=int, default=300)
    ap.add_argument("--round-s", type=int, default=3)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--map", default="contest")
    ap.add_argument("--start-wait", type=float, default=60.0, help="cât așteptăm boții să se conecteze")
    ap.add_argument("--min-connected", type=int, default=0, help="pornește când s-au conectat atâtea echipe")
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s arena-server: %(message)s")
    g = Game(a.teams, a.ticks, a.tick_ms, a.round_s, a.seed, a.map, a.start_wait, a.min_connected or a.teams)
    srv = serve(g, a.port)
    g.run()
    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            json.dump(g.result, f, indent=2)
    srv.shutdown()


if __name__ == "__main__":
    main()
