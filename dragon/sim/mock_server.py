"""Server mock (HTTP + SSE) care imită API-ul Spice Rush peste simulatorul Python.

Testează botul cap-coadă prin rețea (licitație secvențială cu termene reale, trecerea în PLAYING,
tick-uri, evenimente SSE) fără serverul Java. Adversarii sunt interni (licitează aleator, apoi joacă
cu politicile scriptate din sim/offline.py).

    python -m sim.mock_server --port 8090 --ticks 30 --tick-ms 400 --round-s 1 --rivals 11
    python bot.py --server http://127.0.0.1:8090 --api-key mock-key --playing-ticks 30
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
from sim.maps import default_map
from sim.offline import AggressivePolicy, NaivePolicy

log = logging.getLogger("mock")
ME = "Team Mock"


class Game:
    def __init__(self, ticks: int, tick_ms: int, round_s: int, rivals: int, seed: int, start_delay: float):
        m = default_map()
        self.w = World.from_yaml_like(M.GameParams(playing_ticks=ticks), m["stores"], m["zones"], m["suppliers"])
        self.w.phase = "LOBBY"
        self.tick_ms, self.round_s, self.start_delay = tick_ms, round_s, start_delay
        self.rnd = random.Random(seed)
        self.teams = [ME] + [f"Rival {i:02d}" for i in range(rivals)]
        for t in self.teams:
            self.w.teams[t] = {"balance": 100_000, "revenue": 0}
        self.lock = threading.RLock()
        self.subs: list[queue.Queue] = []
        self.rounds: dict[int, dict] = {}
        self.bids: dict[int, list] = {}
        self.open_round: int | None = None
        self.last_bid_ms: dict[str, float] = {}
        self.policies = []
        self.done = threading.Event()

    # -------------------------------------------------------------- SSE
    def emit(self, name: str, data, team: str | None = None):
        for q in list(self.subs):
            if team is None or q.team == team:
                q.put((name, data))

    def auction_event(self, rid: int) -> dict:
        r = self.rounds[rid]
        bl = self.bids.get(rid) or []
        top = max(bl, key=lambda b: (b[1], -b[2])) if bl else None
        st = self.w.stores[r["store"]]
        zones = sorted(z["name"] for z in self.w.zones if r["store"] in z["stores"])
        return {"roundId": rid, "storeName": st["name"], "shelfCapacity": st["shelf"],
                "currentHighBid": top[1] if top else 0, "currentLeader": top[0] if top else None,
                "endsAtEpochMs": r["ends"], "restricted": False, "status": r["status"], "zoneNames": zones,
                "winOutcome": r.get("outcome")}

    # -------------------------------------------------------------- licitație
    def owned(self, team):
        return [s for s, st in self.w.stores.items() if st["owner"] == team]

    def place_bid(self, team: str, rid: int, amount: int):
        with self.lock:
            if self.w.phase != "AUCTION":
                raise SimError(409, "Bidding is only available during AUCTION", "WRONG_PHASE")
            now = time.time() * 1000
            if now - self.last_bid_ms.get(team, 0) < 500:
                raise SimError(429, "too fast", "BID_RATE_LIMITED")
            self.last_bid_ms[team] = now
            r = self.rounds.get(rid)
            if not r or r["status"] != "OPEN":
                raise SimError(409, "No open auction round with that id", "NO_OPEN_ROUND")
            if now >= r["ends"]:
                raise SimError(409, "Auction round has expired", "ROUND_EXPIRED")
            if len(self.owned(team)) >= 2:
                raise SimError(409, "store limit", "STORE_LIMIT_REACHED")
            bl = self.bids.setdefault(rid, [])
            if bl:
                top = max(bl, key=lambda b: (b[1], -b[2]))
                if amount <= top[1]:
                    raise SimError(400, f"Bid must exceed current high bid of {top[1]}", "BID_TOO_LOW")
                if top[0] == team:
                    raise SimError(409, "Team is already leading this auction", "ALREADY_LEADING")
            if self.w.teams[team]["balance"] < amount:
                raise SimError(400, "Insufficient balance", "INSUFFICIENT_FUNDS")
            bl.append((team, amount, now))

    def close_round(self, rid: int):
        r = self.rounds[rid]
        for team, amount, _ in sorted(self.bids.get(rid) or [], key=lambda b: (-b[1], b[2])):
            if len(self.owned(team)) < 2 and self.w.teams[team]["balance"] >= amount:
                self.w.teams[team]["balance"] -= amount
                self.w.stores[r["store"]]["owner"] = team
                r["outcome"] = "HIGH_BIDDER"
                break
        else:
            r["outcome"] = "NO_BIDS" if not self.bids.get(rid) else "NO_WINNER"
        r["status"] = "CLOSED"
        self.emit("auction", self.auction_event(rid))

    def rival_bidding(self, rid: int, t_frac: float):
        """Adversarii: unii licitează devreme, alții la final, cu valori aleatoare."""
        r = self.rounds[rid]
        base = 20_000 + 30_000 * len([z for z in self.w.zones if r["store"] in z["stores"]])
        for team in self.teams[1:]:
            if self.rnd.random() < 0.06:
                try:
                    bl = self.bids.get(rid) or []
                    high = max((b[1] for b in bl), default=0)
                    val = int(base * self.rnd.uniform(0.2, 0.9))
                    if val > high:
                        self.place_bid(team, rid, max(high + 100, int(val * (0.5 if t_frac < 0.8 else 1.0))))
                except SimError:
                    pass

    # -------------------------------------------------------------- bucla jocului
    def run(self):
        time.sleep(self.start_delay)
        order = list(self.w.stores)
        self.rnd.shuffle(order)
        with self.lock:
            self.w.phase = "AUCTION"
            for i, sid in enumerate(order, 1):
                self.rounds[i] = {"store": sid, "status": "PENDING", "ends": 0}
        for rid in self.rounds:
            with self.lock:
                r = self.rounds[rid]
                r["status"], start = "OPEN", time.time() * 1000
                r["ends"] = start + self.round_s * 1000
            last = None
            while time.time() * 1000 < r["ends"]:
                with self.lock:
                    self.rival_bidding(rid, (time.time() * 1000 - start) / (self.round_s * 1000))
                    ev = self.auction_event(rid)
                if ev != last:
                    self.emit("auction", ev)
                    last = ev
                time.sleep(0.25)
            with self.lock:
                self.close_round(rid)
        with self.lock:
            self.w.phase = "PLAYING"
            rnd = random.Random(1)
            for t in self.teams[1:]:
                cls = NaivePolicy if rnd.random() < 0.5 else AggressivePolicy
                self.policies.append(cls(self.w, t, rnd))
        while self.w.phase == "PLAYING":
            time.sleep(self.tick_ms / 1000)
            with self.lock:
                for p in self.policies:
                    p.act()
                self.w.step()
                self.emit("tick", self.w.ev_tick())
                self.emit("zone-stats", self.w.ev_zone_stats())
                self.emit("market", self.w.ev_market(ME), ME)
                self.emit("contracts", self.w.ev_contracts(ME), ME)
        log.info("FINISHED: %s", [(e["teamName"], e["score"]) for e in self.w.ev_tick()["leaderboard"][:5]])
        time.sleep(1.0)
        self.done.set()


def make_handler(g: Game):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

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
            p = self.path
            with g.lock:
                if p == "/teams/me":
                    return self._send(200, {"teamName": ME, "displayName": None, "balance": g.w.teams[ME]["balance"]})
                if p == "/game/state":
                    gs = g.w.game_state_json()
                    gs["auctionSettings"] = {"startingBalance": 100000, "roundDurationSeconds": g.round_s,
                                             "pollIntervalMs": 250, "bidCooldownMs": 500, "maxStoresPerTeam": 2,
                                             "minBid": 1, "maxBid": 1000000}
                    return self._send(200, gs)
                if p == "/game/map":
                    return self._send(200, g.w.map_json())
                if p == "/suppliers":
                    return self._send(200, g.w.suppliers_json())
                if p == "/leaderboard":
                    return self._send(200, g.w.ev_tick()["leaderboard"])
                m = re.match(r"/stores/(\d+)$", p)
                if m:
                    s = g.w.stores[int(m.group(1))]
                    return self._send(200, {"id": int(m.group(1)), "name": s["name"], "shelfCapacity": s["shelf"],
                                            "rating": s["rating"], "owner": s["owner"]})
            if p == "/stream":
                return self._stream()
            self._send(404, {"error": "not found"})

        def _stream(self):
            q = queue.Queue()
            q.team = ME
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            with g.lock:
                g.subs.append(q)
                q.put(("tick", g.w.ev_tick()))             # instantaneul de la conectare, ca serverul real
                if g.w.phase in ("PLAYING", "FINISHED"):
                    q.put(("market", g.w.ev_market(ME)))
                    q.put(("contracts", g.w.ev_contracts(ME)))
            try:
                while not g.done.is_set():
                    try:
                        name, data = q.get(timeout=1.0)
                    except queue.Empty:
                        name, data = "heartbeat", {}
                    self.wfile.write(f"event:{name}\ndata:{json.dumps(data)}\n\n".encode())
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                g.subs.remove(q)

        def do_POST(self):
            body = self._body()
            try:
                if self.path == "/auction/bid":
                    g.place_bid(ME, int(body["roundId"]), int(body["amount"]))
                    return self._send(200, {})
                if self.path == "/contracts":
                    with g.lock:
                        g.w.submit_contract(ME, body["supplierId"], body["storeId"], body["quantityPerTick"],
                                            body["offeredPrice"], body["durationTicks"])
                    return self._send(200)
            except SimError as e:
                return self._err(e)
            self._send(404, {"error": "not found"})

        def do_PUT(self):
            body = self._body()
            m = re.match(r"/stores/(\d+)/pricing$", self.path)
            if m:
                try:
                    with g.lock:
                        g.w.set_price(ME, int(m.group(1)), int(body["price"]))
                    return self._send(200)
                except SimError as e:
                    return self._err(e)
            self._send(404, {"error": "not found"})

        def do_DELETE(self):
            m = re.match(r"/contracts/(\d+)$", self.path)
            if m:
                try:
                    with g.lock:
                        g.w.cancel_contract(ME, int(m.group(1)))
                    return self._send(200)
                except SimError as e:
                    return self._err(e)
            self._send(404, {"error": "not found"})

    return H


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8090)
    ap.add_argument("--ticks", type=int, default=30)
    ap.add_argument("--tick-ms", type=int, default=400)
    ap.add_argument("--round-s", type=int, default=1)
    ap.add_argument("--rivals", type=int, default=11)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--start-delay", type=float, default=2.0)
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s mock: %(message)s")
    g = Game(a.ticks, a.tick_ms, a.round_s, a.rivals, a.seed, a.start_delay)
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), make_handler(g))
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    g.run()
    srv.shutdown()


if __name__ == "__main__":
    main()
