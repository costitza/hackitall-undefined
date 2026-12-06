"""Botul Spice Rush în Python.

Rulare:
    python bot.py --api-key alpha-key-0000000100000000000000
    python bot.py --server https://SERVER --api-key CHEIA --playing-ticks 1800
"""
from __future__ import annotations

import argparse
import logging
import sys
import threading
import time
from queue import Empty, Queue

from client import ApiError, Client
from state import GameState
from strategy import Config, Strategy

log = logging.getLogger("bot")

DECISION_TIMEOUT = 0.15  # dacă market/contracts nu sosesc, decidem oricum după atât
LOOP_WAIT = 0.01         # cât așteaptă bucla un eveniment (10 ms: reacționăm imediat după tick)


def refresh_world(c: Client, s: GameState):
    try:
        s.apply_game_state(c.game_state())
        me = c.me()
        s.team_name = me["teamName"]
        s.balance = int(me["balance"])
    except ApiError as e:
        log.warning("citire stare eșuată: %s", e)


def main():
    ap = argparse.ArgumentParser(description="Bot Spice Rush")
    ap.add_argument("--server", default="http://localhost:8080")
    ap.add_argument("--api-key", required=True)
    ap.add_argument("--playing-ticks", type=int, default=None,
                    help="durata jocului în ticks (de la organizatori); implicit se deduce")
    ap.add_argument("--bid-confidence", type=float, default=0.55,
                    help="ce fracție din valoarea estimată a unui magazin plătim (cele din top: +0.25)")
    ap.add_argument("--undercut", type=float, default=0.03)
    ap.add_argument("--snipe-ms", type=int, default=130,   # v15: era 280 și suprascria config-ul
                    help="oferta finală pleacă cu latența măsurată + atâtea ms înainte de final")
    ap.add_argument("--log-level", default="INFO")
    ap.add_argument("--v7", action="store_true",
                    help="oprește tot ce e nou în v8 (pentru comparație în turneu: același cod, decizii ca v7)")
    ap.add_argument("--v8", action="store_true",
                    help="oprește tot ce e nou în v9 (licitația după plan, efectul învățat al prețului)")
    ap.add_argument("--memory", default=None,
                    help="fișier JSON de memorie între meciuri (piața licitației, eficacitatea prețului, rezultate)")
    args = ap.parse_args()

    for stream in (sys.stdout, sys.stderr):  # diacritice corecte și când log-ul e redirecționat
        stream.reconfigure(encoding="utf-8")
    logging.basicConfig(level=args.log_level.upper(),
                        format="%(asctime)s %(levelname)-5s %(name)s: %(message)s", datefmt="%H:%M:%S")

    cfg = Config(playing_ticks=args.playing_ticks, bid_confidence=args.bid_confidence,
                 bid_confidence_top=min(1.0, args.bid_confidence + 0.25),
                 undercut=args.undercut, snipe_final_ms=args.snipe_ms, memory_path=args.memory)
    if args.v8 or args.v7:
        cfg.auction_v9 = cfg.price_eff = False   # v8: fără planul de licitație și fără efectul învățat al prețului
        cfg.v8_cash_floor = True
        cfg.price_soldout = False
        cfg.premium_free_frac = 1.0
        cfg.v9_reserve_second = cfg.v9_reserve
    if args.v7:
        cfg.econ_auction = cfg.econ_cancel = cfg.econ_supply = False
        cfg.great_reserve = cfg.target_reserve       # v7: fără excepția pentru ținta excepțională
    client = Client(args.server, args.api_key)
    state = GameState()
    strat = Strategy(cfg, client, state)

    # 1. Identificare + lumea jocului
    refresh_world(client, state)
    try:
        state.apply_map(client.game_map())
    except ApiError as e:
        log.info("fără date de hartă: %s", e)
    strat.refresh_suppliers()
    log.info("Echipa %s | faza %s | cash %d | %d magazine, %d zone, %d furnizori",
             state.team_name, state.phase, state.balance, len(state.store_info),
             len(state.zone_pop), len(state.suppliers))

    # 2. Stream-ul de evenimente
    events: Queue = Queue()
    stop = threading.Event()
    client.start_stream(events, stop)

    last_refresh = 0.0
    fast_poll_until = 0.0   # după ultima rundă de licitație verificăm des când începe PLAYING
    known_stores: set[int] = set()
    played = False  # am văzut un joc activ în această rulare?
    try:
        while True:
            # 3. Consumăm toate evenimentele sosite
            try:
                name, data = events.get(timeout=LOOP_WAIT)
                while True:
                    if name == "connected":
                        refresh_world(client, state)
                    else:
                        if name == "tick" and int(data["tick"]) != state.tick:
                            strat.on_new_tick()
                        if name == "auction" and data.get("status") == "CLOSED":
                            last_refresh = 0.0  # aflăm repede cine a câștigat
                        state.on_event(name, data)
                        if name == "auction" and data.get("status") == "CLOSED" and state.auction_done():
                            fast_poll_until = time.monotonic() + 5.0   # PLAYING începe acum
                    name, data = events.get_nowait()
            except Empty:
                pass

            now = time.monotonic()
            if state.phase in ("LOBBY", "AUCTION", "PLAYING"):
                played = True
            if state.phase == "FINISHED" and not played:
                # Jocul vechi s-a terminat; așteptăm să fie creat unul nou.
                if now - last_refresh > 2.0:
                    if last_refresh == 0.0:
                        log.info("Ultimul joc e terminat. Aștept un joc nou...")
                    last_refresh = now
                    refresh_world(client, state)
                continue
            if state.phase == "FINISHED":
                log.info("JOC TERMINAT. Scor final %d, cash %d", state.score, state.balance)
                for i, e in enumerate(state.leaderboard, 1):
                    log.info("  %2d. %-20s scor %d", i, e["teamName"], e["score"])
                try:
                    strat.auction_finished()
                    strat.game_finished()
                except Exception:
                    log.exception("memoria nu a putut fi salvată")
                break

            # 4. În LOBBY/AUCTION citim starea periodic (proprietari, sold, trecerea la PLAYING)
            period = 0.1 if now < fast_poll_until else (0.5 if state.phase == "AUCTION" else 2.0)
            # v15: refresh-ul face 2 GET-uri blocante (~2 × RTT). În ultimele 1,5 s ale unei runde ar întârzia oferta
            # finală, deci îl amânăm; prețurile curente vin oricum pe SSE.
            busy = state.phase == "AUCTION" and now >= fast_poll_until and any(
                r.get("status") == "OPEN" and int(r.get("endsAtEpochMs") or 0) - state.server_now_ms() < 1500
                for r in state.rounds.values())
            if state.phase in ("LOBBY", "AUCTION") and now - last_refresh > period and not busy:
                last_refresh = now
                prev_phase = state.phase
                refresh_world(client, state)
                if state.phase == "PLAYING" and prev_phase != "PLAYING":
                    log.info("PLAYING a început (tick %d)", state.tick)
                    state.pending_decision = True       # semnăm contracte imediat, din tick 0
                    state.tick_wall = 0.0
                    try:
                        strat.auction_finished()
                    except Exception:
                        log.exception("memoria licitației nu a putut fi salvată")

            if state.phase == "AUCTION":
                strat.auction_step()
            elif state.phase == "PLAYING" and not strat.auction_saved and strat.cfg.memory_path:
                try:
                    strat.auction_finished()               # PLAYING văzut direct din stream
                except Exception:
                    log.exception("memoria licitației nu a putut fi salvată")

            mine = {sid for sid, _ in state.my_stores()}
            if mine - known_stores:
                for sid in mine - known_stores:
                    log.info("Am câștigat magazinul %d", sid)
                known_stores |= mine
                strat.park_prices()

            # 5. O decizie pe tick, imediat ce au sosit market + contracts pentru tick-ul curent.
            # Viteza contează: la preț egal, furnizorul activează întâi contractul trimis primul.
            fresh = state.market_tick == state.tick and state.contracts_tick == state.tick
            if state.phase == "PLAYING" and state.pending_decision and \
                    (fresh or state.tick_wall == 0.0 or now - state.tick_wall >= DECISION_TIMEOUT):
                state.pending_decision = False
                try:
                    strat.playing_step()
                except Exception:
                    log.exception("eroare în playing_step")
    except KeyboardInterrupt:
        log.info("Oprit de utilizator")
    finally:
        stop.set()


if __name__ == "__main__":
    main()
