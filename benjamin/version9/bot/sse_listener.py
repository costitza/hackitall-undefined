import json
import logging
import random
import threading
import time
import traceback

from bot.api_client import GameAPI
from bot.supply_manager import SupplyManager
from bot.world_state import WorldState, core_backend, extract_inventory_qty

log = logging.getLogger("SSEListener")


def iter_sse_events(resp):
    """Pure-stdlib SSE line parser yielding (event_type, data_str) tuples."""
    event_type = "message"
    data_lines: list[str] = []

    while True:
        raw_line = resp.readline()
        if not raw_line:
            if data_lines:
                yield event_type, "\n".join(data_lines)
            break
        line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
        if line == "":
            if data_lines:
                yield event_type, "\n".join(data_lines)
            event_type = "message"
            data_lines = []
            continue
        if line.startswith(":"):
            continue
        if ":" in line:
            field, val = line.split(":", 1)
            if val.startswith(" "):
                val = val[1:]
        else:
            field, val = line, ""

        if field == "event":
            event_type = val
        elif field == "data":
            data_lines.append(val)


def measure_rtt_p90_ms(api: GameAPI, samples_count: int = 3) -> float:
    samples = []
    for _ in range(samples_count):
        t0 = time.perf_counter()
        try:
            api.get_game_state()
            samples.append((time.perf_counter() - t0) * 1000.0)
        except Exception:
            pass
    if not samples:
        return 25.0
    samples.sort()
    idx = min(len(samples) - 1, max(0, int(0.9 * len(samples)) - 1))
    return samples[idx]


class SSEListener:
    def __init__(
        self,
        api: GameAPI,
        world: WorldState,
        time_budget_ratio: float = 0.35,
        horizon: int = 12,
        beam_width: int = 48,
    ):
        self.api = api
        self.world = world
        self.time_budget_ratio = time_budget_ratio
        self.horizon = horizon
        self.beam_width = beam_width
        self.lock = threading.Lock()
        self._stop_event = threading.Event()
        self._acted_tick0 = False
        self._pending_tick: int | None = None
        self._pending_since: float = 0.0
        self._got_market = False
        self._got_contracts = False
        self._seen_auction_rounds: set[int] = set()
        self._rtt_p90_ms: float | None = None
        self._last_bid_ts = 0.0
        self._rng = random.Random()
        self.supply_manager = SupplyManager(api, world)

    def _run_auction_mc_locked(self):
        if not self.world.open_auctions:
            return
        if self._rtt_p90_ms is None:
            self._rtt_p90_ms = min(200.0, max(5.0, measure_rtt_p90_ms(self.api)))
            log.info(f"Measured RTT_p90={self._rtt_p90_ms:.1f} ms")

        cooldown = self.world.auction_settings.get("bidCooldownMs", 500) / 1000.0
        if time.time() - self._last_bid_ts < cooldown + 0.03:
            return

        max_stores = int(self.world.auction_settings.get("maxStoresPerTeam", 2) or 2)
        jittered_rtt = self._rtt_p90_ms + self._rng.uniform(-15.0, 15.0)
        dec_raw = core_backend.solve_auction_mc_json(
            self.world.to_snapshot_json(),
            json.dumps(self.world.serialize_open_auctions()),
            self.world.observed_market_ratio,
            max_stores,
            max(5.0, jittered_rtt),
            self.world.server_now_ms(),
            self.world.auction_cap_mult,
        )
        dec = json.loads(dec_raw)
        if not dec:
            return
        self.world._seen_round_npvs[dec["round_id"]] = (dec["max_bid"], dec["npv_estimate"])
        if dec.get("should_bid_now"):
            rid = dec["round_id"]
            offer = dec["offer_bid"]
            log.info(
                f"[AUCTION-MC] Bid {offer} on round={rid} "
                f"(cap={dec['max_bid']}, npv={dec['npv_estimate']:.0f}, ev_wait={dec['ev_wait']:.0f}, dnq={dec['anti_dnq']})"
            )
            self._last_bid_ts = time.time()
            self.api.bid(rid, offer)

    def _run_joint_planner_locked(self):
        if not self.world.my_stores():
            return
        self.world.run_spy_fusion(force=False)

        # Pass 1: Adaptive Supply Manager (FIFO queue priority + fair store split + congestion learning)
        self.supply_manager.step()

        # Pass 2: Joint Multi-Store Anytime Price Beam Search
        budget_ms = max(25.0, self.time_budget_ratio * self.world.measured_tick_interval_ms)
        plan_raw = core_backend.solve_joint_plan_json(
            self.world.to_snapshot_json(),
            budget_ms,
            self.horizon,
            self.beam_width,
        )
        plan = json.loads(plan_raw)

        for pa in plan.get("prices", []):
            sid = pa["store_id"]
            new_p = int(pa["price"])
            st = self.world.stores.get(sid)
            if st and new_p != st.get("price"):
                if self.api.set_price(sid, new_p):
                    st["price"] = new_p
                    log.info(
                        f"[TICK {self.world.tick}] Store '{st['name']}': price={new_p} | "
                        f"inv={st['inventory']}/{st['shelfCapacity']} | rating={st['rating']:.3f} | "
                        f"nodes={plan.get('nodes_evaluated', 0)} ({plan.get('elapsed_ms', 0.0):.1f}ms)"
                    )

    def _run_pending_trading_locked(self):
        if self._pending_tick is None or self.world.phase != "PLAYING":
            return
        self._pending_tick = None
        self._run_joint_planner_locked()

    def _timer_loop(self):
        while not self._stop_event.is_set():
            time.sleep(0.02 if self.world.phase == "AUCTION" else 0.03)
            with self.lock:
                if self.world.phase == "AUCTION" and self.world.open_auctions:
                    try:
                        self._run_auction_mc_locked()
                    except Exception as e:
                        log.debug(f"Auction timer error: {e}")
                elif (
                    self.world.phase == "PLAYING"
                    and self._pending_tick is not None
                    and (time.monotonic() - self._pending_since) >= 0.08
                ):
                    try:
                        self._run_pending_trading_locked()
                    except Exception as e:
                        log.error(f"Trading timer error: {e}")

    def _set_initial_auction_prices_locked(self):
        init_p = max(1, int(round(self.world.reservation_price * 0.6)))
        for st in self.world.my_stores():
            if st.get("price", 0) <= 0:
                if self.api.set_price(st["id"], init_p):
                    st["price"] = init_p
                    log.info(f"[AUCTION] Pre-priced newly won store '{st['name']}' at {init_p}")

    def run(self):
        threading.Thread(target=self._timer_loop, daemon=True).start()
        backoff = 1.0
        try:
            while not self._stop_event.is_set():
                conn = None
                try:
                    with self.lock:
                        self.world.load_initial(self.api)
                        log.info(
                            f"Connected '{self.world.team_name}' | Phase={self.world.phase} | "
                            f"Balance={self.world.balance} | R={self.world.reservation_price:.1f}"
                        )
                        if self.world.phase == "FINISHED":
                            return

                    if self._rtt_p90_ms is None:
                        self._rtt_p90_ms = min(200.0, max(5.0, measure_rtt_p90_ms(self.api)))
                        log.info(f"Measured RTT_p90={self._rtt_p90_ms:.1f} ms")
                    conn, resp = self.api.open_sse_stream(timeout=60.0)
                    backoff = 1.0
                    for ev_type, ev_data in iter_sse_events(resp):
                        if not ev_data or ev_type == "heartbeat":
                            continue
                        data = json.loads(ev_data)
                        try:
                            if self._dispatch_event(ev_type, data):
                                return
                        except Exception as err:
                            log.error(f"Error handling '{ev_type}': {err}")
                            traceback.print_exc()
                except KeyboardInterrupt:
                    return
                except Exception as e:
                    log.error(f"SSE disconnected ({e}). Reconnecting in {backoff:.1f}s...")
                    time.sleep(backoff)
                    backoff = min(15.0, backoff * 1.5)
                finally:
                    if conn is not None:
                        try:
                            conn.close()
                        except Exception:
                            pass
        finally:
            self._stop_event.set()

    def _dispatch_event(self, event_type: str, data: dict) -> bool:
        with self.lock:
            if event_type == "tick":
                self.world.tick = int(data.get("tick") or self.world.tick)
                self.world.phase = data.get("phase", self.world.phase)
                self.world.record_tick_arrival()
                leaderboard = data.get("leaderboard", [])
                if leaderboard:
                    self.world.update_leaderboard(leaderboard)

                if self.world.phase == "PLAYING":
                    if self.world.tick == 0:
                        self._acted_tick0 = True
                        self._run_joint_planner_locked()
                    else:
                        self._pending_tick = self.world.tick
                        self._pending_since = time.monotonic()
                        self._got_market = False
                        self._got_contracts = False
                elif self.world.phase == "FINISHED":
                    try:
                        self.world.update_from_game_state(self.api.get_game_state(), self.api)
                    except Exception:
                        pass
                    self.world.save_inter_round_memory()
                    log.info(f"Game finished! NetWorth={self.world.net_worth} | Cash={self.world.balance}")
                    return True

            elif event_type == "market":
                for st in data.get("stores", []):
                    sid = int(st.get("storeId") or st.get("id"))
                    if sid in self.world.stores:
                        self.world.stores[sid]["inventory"] = extract_inventory_qty(st.get("inventory", 0))
                        self.world.stores[sid]["rating"] = float(
                            st.get("rating", self.world.stores[sid]["rating"])
                        )
                if self.world.phase == "PLAYING" and self.world.tick == 0 and not self._acted_tick0:
                    self._acted_tick0 = True
                    self._run_joint_planner_locked()
                elif self.world.phase == "PLAYING" and self._pending_tick is not None:
                    self._got_market = True
                    if self._got_contracts:
                        self._run_pending_trading_locked()

            elif event_type == "contracts":
                for c in data.get("contracts", []):
                    cid = c.get("id") or c.get("contractId")
                    if cid is not None:
                        self.world.contracts[int(cid)] = c
                for cid in data.get("expired", []) + data.get("cancelled", []):
                    self.world.contracts.pop(int(cid), None)
                if self.world.phase == "PLAYING" and self._pending_tick is not None:
                    self._got_contracts = True
                    if self._got_market:
                        self._run_pending_trading_locked()

            elif event_type == "zone-stats":
                zones_list = data if isinstance(data, list) else data.get("zones", [])
                self.world.update_zone_stats(zones_list)

            elif event_type == "auction":
                if self.world.phase != "AUCTION":
                    self.world.phase = "AUCTION"
                    me = self.api.get_me()
                    self.world.balance = int(me.get("balance", self.world.balance))
                    self.world.update_from_game_state(self.api.get_game_state(), self.api)
                    log.info(f"Auction started! Balance={self.world.balance}")

                rid = int(data["roundId"])
                if data.get("status") == "CLOSED":
                    prev_auc = self.world.open_auctions.pop(rid, None)
                    high = int(data.get("currentHighBid", 0) or 0)
                    if rid in self.world._seen_round_npvs and high > 0:
                        our_cap, npv_est = self.world._seen_round_npvs[rid]
                        if npv_est > 0:
                            ratio = max(0.20, min(1.15, high / npv_est))
                            self.world.observed_market_ratio = 0.7 * self.world.observed_market_ratio + 0.3 * ratio
                        if data.get("currentLeader") != self.world.team_name and high >= our_cap * 0.90:
                            self.world._auction_misses += 1
                    try:
                        self.world.balance = int(self.api.get_me().get("balance", self.world.balance))
                    except Exception:
                        pass
                    self.world.update_from_game_state(self.api.get_game_state(), self.api)
                    self._set_initial_auction_prices_locked()
                else:
                    ends_ms = int(data.get("endsAtEpochMs") or 0)
                    round_dur_s = int(self.world.auction_settings.get("roundDurationSeconds", 10) or 10)
                    if ends_ms > 0 and rid not in self._seen_auction_rounds and int(data.get("currentHighBid", 0)) == 0:
                        self._seen_auction_rounds.add(rid)
                        sample_offset = (ends_ms - round_dur_s * 1000.0) - (time.time() * 1000.0)
                        if abs(sample_offset) > 1500.0:
                            self.world.clock_offset_ms = (
                                sample_offset
                                if self.world.clock_offset_ms == 0.0
                                else 0.7 * self.world.clock_offset_ms + 0.3 * sample_offset
                            )
                    self.world.open_auctions[rid] = data
                    self._run_auction_mc_locked()

        return False
