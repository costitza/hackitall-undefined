"""Adversar simplu pentru arenă (port Python al botului de referință, cu variații):
licitează o fracție din cash la primele runde, preț fix = marjă × cost mediu, contracte fixe.

    python -m trainer.naive_bot --api-key KEY [--bid-frac 0.3 --margin 1.2 --qty 10 --style naive|greedy]
"""
from __future__ import annotations

import argparse
import logging
import threading
import time
from queue import Empty, Queue

import model as M
from client import ApiError, Client
from state import GameState

log = logging.getLogger("naive")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--server", default="http://localhost:8080")
    ap.add_argument("--api-key", required=True)
    ap.add_argument("--bid-frac", type=float, default=0.3)
    ap.add_argument("--margin", type=float, default=1.2)
    ap.add_argument("--qty", type=int, default=10)
    ap.add_argument("--style", default="naive", choices=["naive", "greedy"])
    a = ap.parse_args()
    logging.basicConfig(level=logging.WARNING)
    c = Client(a.server, a.api_key)
    s = GameState()
    me = c.me()
    s.team_name = me["teamName"]
    s.apply_game_state(c.game_state())
    s.suppliers = c.suppliers()
    q: Queue = Queue()
    stop = threading.Event()
    c.start_stream(q, stop)
    bid_rounds: set[int] = set()
    last_poll = 0.0
    priced: set[int] = set()
    last_tick = -1
    played = False
    while True:
        try:
            while True:
                n, d, r = q.get(timeout=0.02)
                if n != "connected":
                    s.on_event(n, d, r)
        except Empty:
            pass
        if s.phase in ("LOBBY", "AUCTION", "PLAYING"):
            played = True
        if s.phase == "FINISHED" and played:
            break
        now = time.monotonic()
        if now - last_poll > 0.5:
            last_poll = now
            try:
                s.apply_game_state(c.game_state())
                s.balance = int(c.me()["balance"])
            except ApiError:
                pass
        mine = s.my_store_ids()
        res = M.reservation(s.avg_listed(), 3.0)
        for sid in mine:
            if sid not in priced:
                price = int(s.avg_listed() * a.margin) if a.style == "naive" else int(res * 0.5)
                try:
                    c.set_price(sid, max(1, price))
                    priced.add(sid)
                except ApiError:
                    pass
        if s.phase == "AUCTION":
            for r in list(s.rounds.values()):
                if r.get("status") != "OPEN" or int(r["roundId"]) in bid_rounds:
                    continue
                if len(mine) >= 2 or (a.style == "naive" and mine):
                    break
                amount = max(int(r.get("currentHighBid") or 0) + 1, int(s.balance * a.bid_frac))
                if amount > s.balance * 0.8:
                    continue
                bid_rounds.add(int(r["roundId"]))
                try:
                    c.bid(r["roundId"], amount)
                except ApiError:
                    pass
        if s.phase == "PLAYING" and s.tick != last_tick and mine:
            last_tick = s.tick
            live = [x for x in s.contracts.values() if x["status"] in ("QUEUED", "ACTIVE")]
            target = 3 if a.style == "naive" else 2 * len(mine)
            try:
                sups = sorted(c.suppliers(), key=lambda x: x["pricePerUnit"])
            except ApiError:
                continue
            for i, sup in enumerate(sups):
                if len(live) >= target:
                    break
                sid = mine[i % len(mine)]
                for dur in (5, 3, 2):
                    try:
                        c.submit_contract(sup["id"], sid, a.qty, sup["pricePerUnit"] + (1 if a.style == "greedy" else 0), dur)
                        live.append({})
                        break
                    except ApiError as e:
                        if "limit of" not in e.message:
                            break
    stop.set()


if __name__ == "__main__":
    main()
