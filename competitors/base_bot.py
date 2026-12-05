#!/usr/bin/env python3
"""Shared zero-dependency HTTP/SSE engine and base strategy for diverse competitor bots."""

from __future__ import annotations

import http.client
import json
import logging
import math
import random
import socket
import threading
import time
import traceback
import urllib.parse

log = logging.getLogger("CompetitorEngine")


def extract_inventory_qty(inv_field) -> int:
    if isinstance(inv_field, (int, float)):
        return int(inv_field)
    if isinstance(inv_field, list):
        return sum(int(item.get("quantity", 0)) for item in inv_field if isinstance(item, dict))
    return 0


class CompetitorAPI:
    """Thread-safe stdlib HTTP/1.1 keep-alive client."""

    def __init__(self, base_url: str, api_key: str):
        self.base_url = base_url.rstrip("/")
        parsed = urllib.parse.urlsplit(self.base_url)
        self.scheme = parsed.scheme or "http"
        self.host = parsed.hostname or "localhost"
        self.port = parsed.port or (443 if self.scheme == "https" else 80)
        self.base_path = parsed.path.rstrip("/")
        self.api_key = api_key
        self._local = threading.local()

    def _new_conn(self, timeout: float = 5.0) -> http.client.HTTPConnection:
        cls = http.client.HTTPSConnection if self.scheme == "https" else http.client.HTTPConnection
        conn = cls(self.host, self.port, timeout=timeout)
        conn.connect()
        if conn.sock is not None:
            try:
                conn.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
        return conn

    def _get_conn(self, timeout: float = 5.0) -> http.client.HTTPConnection:
        conn = getattr(self._local, "conn", None)
        if conn is None or conn.sock is None:
            conn = self._new_conn(timeout=timeout)
            self._local.conn = conn
        else:
            conn.timeout = timeout
            if conn.sock is not None:
                conn.sock.settimeout(timeout)
        return conn

    def _close_conn(self):
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            self._local.conn = None

    def _request(self, method: str, path: str, payload: dict | None = None, timeout: float = 5.0) -> tuple[int, dict, str]:
        full_path = f"{self.base_path}{path}"
        headers = {
            "X-Api-Key": self.api_key,
            "Content-Type": "application/json",
            "Connection": "keep-alive",
        }
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8") if payload is not None else None
        for attempt in range(2):
            try:
                conn = self._get_conn(timeout=timeout)
                conn.request(method, full_path, body=body, headers=headers)
                resp = conn.getresponse()
                raw = resp.read().decode("utf-8", errors="replace")
                hdrs = {k.lower(): v for k, v in resp.getheaders()}
                return resp.status, hdrs, raw
            except (http.client.HTTPException, OSError):
                self._close_conn()
                if attempt == 0:
                    continue
                raise
        raise RuntimeError("HTTP request failed")

    def open_sse_stream(self, timeout: float = 60.0):
        conn = self._new_conn(timeout=timeout)
        conn.request(
            "GET",
            f"{self.base_path}/stream",
            headers={
                "X-Api-Key": self.api_key,
                "Accept": "text/event-stream",
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
            },
        )
        resp = conn.getresponse()
        if resp.status >= 400:
            body = resp.read().decode("utf-8", errors="replace")
            conn.close()
            raise RuntimeError(f"SSE HTTP {resp.status}: {body}")
        return conn, resp

    def get_me(self) -> dict:
        st, _, raw = self._request("GET", "/teams/me")
        if st >= 400:
            raise RuntimeError(f"GET /teams/me -> {st}: {raw}")
        return json.loads(raw)

    def set_display_name(self, name: str) -> bool:
        try:
            st, _, _ = self._request("PUT", "/teams/me", {"displayName": name}, timeout=3.0)
            return 200 <= st < 300
        except Exception:
            return False

    def get_game_state(self) -> dict:
        st, _, raw = self._request("GET", "/game/state")
        if st >= 400:
            raise RuntimeError(f"GET /game/state -> {st}: {raw}")
        return json.loads(raw)

    def get_suppliers(self) -> list:
        st, _, raw = self._request("GET", "/suppliers")
        if st >= 400:
            raise RuntimeError(f"GET /suppliers -> {st}: {raw}")
        return json.loads(raw)

    def get_store(self, store_id: int) -> dict:
        st, _, raw = self._request("GET", f"/stores/{store_id}")
        if st >= 400:
            raise RuntimeError(f"GET /stores/{store_id} -> {st}: {raw}")
        return json.loads(raw)

    def bid(self, round_id: int, amount: int) -> bool:
        st, hdrs, raw = self._request("POST", "/auction/bid", {"roundId": int(round_id), "amount": int(amount)}, timeout=3.0)
        if st == 429:
            time.sleep(float(hdrs.get("retry-after", 0.5)))
            return False
        return 200 <= st < 300

    def create_contract(self, supplier_id: int, store_id: int, qty_per_tick: int, offered_price: int, duration_ticks: int) -> tuple[bool, str]:
        payload = {
            "supplierId": int(supplier_id),
            "storeId": int(store_id),
            "quantityPerTick": int(qty_per_tick),
            "offeredPrice": int(offered_price),
            "durationTicks": int(duration_ticks),
        }
        st, hdrs, raw = self._request("POST", "/contracts", payload, timeout=3.0)
        if st == 429:
            time.sleep(float(hdrs.get("retry-after", 0.5)))
            return False, "429"
        if not (200 <= st < 300):
            return False, raw
        return True, ""

    def cancel_contract(self, contract_id: int) -> bool:
        st, _, _ = self._request("DELETE", f"/contracts/{contract_id}", timeout=3.0)
        return 200 <= st < 300

    def set_price(self, store_id: int, price: int) -> bool:
        payload = {"productCategory": "PRODUCE", "qualityTier": "STANDARD", "price": int(price)}
        st, _, _ = self._request("PUT", f"/stores/{store_id}/pricing", payload, timeout=3.0)
        return 200 <= st < 300


class CompetitorWorld:
    def __init__(self):
        self.team_name = ""
        self.team_display_names: dict[str, str] = {}
        self.balance = 0
        self.net_worth = 0
        self.phase = "LOBBY"
        self.tick = 0
        self.playing_ticks = 500
        self.max_contract_fraction = 0.1
        self.demand_per_customer = 1.5
        self.elasticity_k = 3.0
        self.fulfillment_target = 0.8
        self.fulfillment_reward_scale = 0.02
        self.stockout_penalty_scale = 0.05
        self.rating_delta_scale = 0.05
        self.rating_floor = 0.5
        self.rating_ceiling = 5.0
        self.cancel_penalty_percent = 20.0

        self.suppliers: list[dict] = []
        self.wholesale_avg = 20.0
        self.lowest_supplier_price = 18.0
        self.reservation_price = 60.0

        self.zones: dict[int, dict] = {}
        self.stores: dict[int, dict] = {}
        self.zone_stats: dict = {}
        self.auction_settings: dict = {}
        self.open_auctions: dict[int, dict] = {}
        self.contracts: dict[int, dict] = {}
        self.rival_balances: dict[str, int] = {}

        # Public zone-stats tracking for all stores
        self.prev_ratings: dict[int, float] = {}
        self.rating_deltas: dict[int, float] = {}
        self.empty_stores: set[int] = set()

    def load_initial(self, api: CompetitorAPI):
        me = api.get_me()
        self.team_name = me["teamName"]
        self.balance = int(me["balance"])
        self.suppliers = api.get_suppliers()
        if self.suppliers:
            prices = [s["pricePerUnit"] for s in self.suppliers]
            self.wholesale_avg = sum(prices) / len(prices)
            self.lowest_supplier_price = min(prices)
        self.update_from_game_state(api.get_game_state(), api)

    def update_from_game_state(self, gs: dict, api: CompetitorAPI):
        self.phase = gs.get("phase", self.phase)
        self.tick = int(gs.get("tick") or self.tick)
        for key, attr, cast in [
            ("playingTicks", "playing_ticks", int),
            ("maxContractDurationFraction", "max_contract_fraction", float),
            ("demandPerCustomer", "demand_per_customer", float),
            ("demandElasticityK", "elasticity_k", float),
            ("fulfillmentTarget", "fulfillment_target", float),
            ("fulfillmentRewardScale", "fulfillment_reward_scale", float),
            ("stockoutPenaltyScale", "stockout_penalty_scale", float),
            ("ratingDeltaScale", "rating_delta_scale", float),
            ("ratingFloor", "rating_floor", float),
            ("ratingCeiling", "rating_ceiling", float),
            ("contractCancelPenaltyPercent", "cancel_penalty_percent", float),
        ]:
            val = gs.get(key)
            if isinstance(val, (int, float)) and val > 0:
                setattr(self, attr, cast(val))
        self.reservation_price = self.elasticity_k * self.wholesale_avg
        self.auction_settings = gs.get("auctionSettings") or self.auction_settings
        if isinstance(gs.get("teamDisplayNames"), dict):
            self.team_display_names.update(gs["teamDisplayNames"])
        if isinstance(gs.get("leaderboard"), list):
            self.update_leaderboard(gs["leaderboard"])

        for z in gs.get("zones", []):
            z_id = z.get("id") or z.get("zoneId")
            store_ids = z.get("storeIds") or [s["id"] for s in z.get("stores", [])]
            self.zones[z_id] = {
                "id": z_id,
                "name": z.get("name", f"Zone-{z_id}"),
                "population": int(z.get("population", 0)),
                "storeIds": store_ids,
            }

        for st in gs.get("stores", []):
            sid = st.get("id") or st.get("storeId")
            if sid not in self.stores:
                if "name" in st and "shelfCapacity" in st:
                    detail = st
                else:
                    try:
                        detail = api.get_store(sid)
                    except Exception:
                        detail = st
                zone_names = [
                    z.get("name") if isinstance(z, dict) else z
                    for z in (detail.get("zones") or detail.get("zoneNames") or [])
                ]
                zone_names = [zn for zn in zone_names if zn]
                if not zone_names:
                    zone_names = [z["name"] for z in self.zones.values() if sid in z.get("storeIds", [])]
                self.stores[sid] = {
                    "id": sid,
                    "name": detail.get("name", f"Store-{sid}"),
                    "shelfCapacity": int(detail.get("shelfCapacity", 500)),
                    "owner": st.get("owner"),
                    "rating": float(st.get("rating", 3.0)),
                    "inventory": extract_inventory_qty(st.get("inventory", 0)),
                    "price": 0,
                    "zoneNames": zone_names,
                }
                for z in self.zones.values():
                    if z.get("name") in zone_names and sid not in z["storeIds"]:
                        z["storeIds"].append(sid)
            else:
                self.stores[sid]["owner"] = st.get("owner", self.stores[sid]["owner"])
                self.stores[sid]["rating"] = float(st.get("rating", self.stores[sid]["rating"]))
                if "inventory" in st:
                    self.stores[sid]["inventory"] = extract_inventory_qty(st["inventory"])

    def update_leaderboard(self, leaderboard: list):
        for row in leaderboard:
            tname = row.get("teamName")
            if not tname:
                continue
            bal = row.get("balance")
            if bal is not None:
                self.rival_balances[tname] = int(bal)
            if tname == self.team_name:
                if bal is not None:
                    self.balance = int(bal)
                self.net_worth = int(row.get("score", self.net_worth))

    def update_zone_stats(self, zones_list: list):
        stockout_delta = -self.fulfillment_target * self.stockout_penalty_scale
        for z in zones_list:
            z_id = z.get("id") or z.get("zoneId")
            z_name = z.get("name") or z.get("zoneName")
            if z_id is not None:
                self.zone_stats[z_id] = z
            if z_name is not None:
                self.zone_stats[z_name] = z
            store_ids = []
            for st in z.get("stores", []):
                sid = st.get("storeId") or st.get("id")
                if sid is None:
                    continue
                store_ids.append(sid)
                new_r = float(st.get("rating", 3.0))
                prev_r = self.prev_ratings.get(sid)
                owner = st.get("owner") or st.get("ownerTeam")
                if sid in self.stores and owner:
                    self.stores[sid]["owner"] = owner
                    self.stores[sid]["rating"] = new_r
                if prev_r is not None and owner:
                    d = new_r - prev_r
                    self.rating_deltas[sid] = d
                    if abs(d - stockout_delta) < 1e-5 and new_r > self.rating_floor + 1e-5:
                        self.empty_stores.add(sid)
                    else:
                        self.empty_stores.discard(sid)
                self.prev_ratings[sid] = new_r
            if z_id in self.zones and store_ids:
                self.zones[z_id]["storeIds"] = store_ids

    def my_stores(self) -> list[dict]:
        return [s for s in self.stores.values() if s.get("owner") == self.team_name]

    def max_contract_duration(self) -> int:
        return max(1, min(self.playing_ticks, math.floor(self.playing_ticks * self.max_contract_fraction)))

    def store_zones(self, store_id: int) -> list[dict]:
        return [z for z in self.zones.values() if store_id in z.get("storeIds", [])]

    def estimate_store_flow(self, store_id: int, rating: float = 3.0) -> float:
        st = self.stores.get(store_id, {})
        shelf = float(st.get("shelfCapacity", 300))
        dem = 0.0
        for z in self.store_zones(store_id):
            sids = z.get("storeIds", [])
            if sids:
                dem += (float(z.get("population", 0)) * self.demand_per_customer) / len(sids)
        if dem <= 0:
            dem = shelf * 0.5
        return min(shelf, dem)


class BaseCompetitorStrategy:
    """Base class providing shared auction sniping, contract helpers, and pricing hooks."""

    name = "base"

    def __init__(self, api: CompetitorAPI, world: CompetitorWorld):
        self.api = api
        self.world = world
        self.last_bid_ts = 0.0
        self._rtt_ms: float | None = None
        self._probed_rounds: set[int] = set()
        self._total_rounds_est = 0
        self._rng = random.Random()

    def _measure_rtt(self) -> float:
        samples = []
        for _ in range(3):
            t0 = time.perf_counter()
            try:
                self.api.get_game_state()
                samples.append((time.perf_counter() - t0) * 1000.0)
            except Exception:
                pass
        return min(samples) if samples else 25.0

    def _resolve_store_id(self, auc: dict) -> int | None:
        sid = auc.get("storeId")
        if sid:
            return sid
        sname = auc.get("storeName")
        if sname:
            for st_id, st in self.world.stores.items():
                if st.get("name") == sname:
                    return st_id
        return None

    def auction_max_bid(self, auc: dict, sid: int | None, slots_left: int, unowned_count: int, elapsed_frac: float) -> int:
        raise NotImplementedError

    def on_auction_tick(self):
        if not self.world.open_auctions:
            return
        if self._rtt_ms is None:
            self._rtt_ms = min(200.0, max(5.0, self._measure_rtt()))

        owned = self.world.my_stores()
        leading_open = sum(1 for a in self.world.open_auctions.values() if a.get("currentLeader") == self.world.team_name)
        max_stores = int(self.world.auction_settings.get("maxStoresPerTeam", 2) or 2)
        slots_left = max_stores - len(owned) - leading_open
        if slots_left <= 0:
            return

        cooldown = self.world.auction_settings.get("bidCooldownMs", 500) / 1000.0
        if time.time() - self.last_bid_ts < cooldown + 0.03:
            return

        committed = sum(
            int(a.get("currentHighBid", 0))
            for a in self.world.open_auctions.values()
            if a.get("currentLeader") == self.world.team_name
        )
        unowned_count = sum(1 for st in self.world.stores.values() if not st.get("owner"))
        if self._total_rounds_est == 0:
            self._total_rounds_est = max(len(self.world.stores), unowned_count, 1)
        elapsed_frac = 1.0 - (unowned_count / max(1, self._total_rounds_est))

        now_ms = int(time.time() * 1000)
        snipe_ms = 120.0 + self._rtt_ms + self._rng.uniform(-10.0, 15.0)
        round_dur_s = int(self.world.auction_settings.get("roundDurationSeconds", 10) or 10)

        for auc in sorted(self.world.open_auctions.values(), key=lambda a: int(a.get("endsAtEpochMs") or 0)):
            if auc.get("currentLeader") == self.world.team_name:
                continue
            rid = auc["roundId"]
            sid = self._resolve_store_id(auc)
            ends_ms = int(auc.get("endsAtEpochMs") or 0)
            ms_rem = (ends_ms - now_ms) if ends_ms > 0 else 9999
            if ends_ms > 0 and round_dur_s > 2:
                window = min(3500, (round_dur_s * 1000) // 2) if round_dur_s > 4 else 1850
                if ms_rem > window or ms_rem < max(25.0, self._rtt_ms + 10.0):
                    continue
                if ms_rem > snipe_ms and rid in self._probed_rounds:
                    continue

            max_bid = self.auction_max_bid(auc, sid, slots_left, unowned_count, elapsed_frac)
            # Anti-DNQ safety net for all competitors on final 4 stores
            if len(owned) + leading_open == 0 and unowned_count <= 4:
                max_bid = max(max_bid, int((self.world.balance - committed) * 0.55))

            max_bid = min(max_bid, self.world.balance - committed)
            high = int(auc.get("currentHighBid", 0))
            if max_bid <= 0 or high >= max_bid:
                continue

            step = max(150, min(800, int(max_bid * 0.04)))
            if ms_rem <= snipe_ms:
                jump = max(step, min(int(max_bid * 0.40), max(1200, int(high * 0.28))))
                offer = min(max_bid, high + jump)
            else:
                offer = min(max_bid, max(high + step, int(max_bid * 0.24)))

            if offer > high and offer <= (self.world.balance - committed):
                if ms_rem > snipe_ms:
                    self._probed_rounds.add(rid)
                self.last_bid_ts = time.time()
                log.info(f"[{self.name}] Bid {offer} on '{auc.get('storeName')}' (high={high}, cap={max_bid}, ms_rem={ms_rem:.0f})")
                self.api.bid(rid, offer)
                break

    def on_playing_tick(self):
        raise NotImplementedError

    def _pipeline_qty(self, store_id: int) -> int:
        return sum(
            int(c.get("quantityPerTick") or c.get("qtyPerTick") or 0)
            for c in self.world.contracts.values()
            if c.get("storeId") == store_id
            and c.get("status") in ("ACTIVE", "QUEUED")
            and int(c.get("endTick") or 0) >= self.world.tick + 2
        )

    def _order_from_cheapest(self, store_id: int, qty: int, dur: int, bump: int = 0, max_cash: int | None = None) -> int:
        if qty <= 0 or dur < 2 or self.world.balance <= 0:
            return 0
        budget = self.world.balance if max_cash is None else min(self.world.balance, max_cash)
        sups = sorted(self.world.suppliers, key=lambda s: (s["pricePerUnit"], -s.get("capacityPerTick", 0)))
        rem = qty
        spent = 0
        for sup in sups:
            if rem <= 0 or budget <= 0:
                break
            free = int(sup.get("capacityPerTick", 0)) - int(sup.get("usedCapacity", 0)) - int(sup.get("queuedQuantity", 0))
            if free <= 0:
                continue
            price = int(sup["pricePerUnit"]) + bump
            oq = min(rem, free)
            d = dur
            if oq * price * d > budget and d > 2:
                d = max(2, budget // max(1, oq * price))
            if oq * price * d > budget:
                oq = budget // max(1, price * d)
            if oq >= 1 and d >= 2 and oq * price * d <= budget:
                ok, _ = self.api.create_contract(sup["id"], store_id, oq, price, d)
                if ok:
                    cost = oq * price * d
                    self.world.balance -= cost
                    budget -= cost
                    spent += cost
                    sup["usedCapacity"] = sup.get("usedCapacity", 0) + oq
                    rem -= oq
        return spent

    def _set_store_price(self, st: dict, price: int):
        price = max(1, int(price))
        if price != st.get("price") and self.api.set_price(st["id"], price):
            st["price"] = price

    def _estimate_willing_demand(self, st: dict, price: int) -> float:
        sid = st["id"]
        rating = float(st.get("rating", 3.0))
        res_p = max(2.0, self.world.reservation_price)
        if price >= res_p:
            return 0.0
        dem = 0.0
        for z in self.world.store_zones(sid):
            z_stat = self.world.zone_stats.get(z["id"]) or self.world.zone_stats.get(z.get("name")) or {}
            sum_r = 0.0
            for zs in z_stat.get("stores", []):
                if (zs.get("owner") or zs.get("ownerTeam")) is not None:
                    sum_r += float(zs.get("rating") or 3.0)
            if sum_r <= 0:
                sum_r = max(1.0, len(z.get("storeIds", []))) * 3.0
            dem += float(z.get("population", 0)) * (rating / sum_r) * self.world.demand_per_customer
        return dem * max(0.0, 1.0 - price / res_p)


def iter_sse_events(resp):
    event_type = "message"
    data_lines: list[str] = []
    while True:
        raw = resp.readline()
        if not raw:
            if data_lines:
                yield event_type, "\n".join(data_lines)
            break
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        if line == "":
            if data_lines:
                yield event_type, "\n".join(data_lines)
            event_type = "message"
            data_lines = []
            continue
        if line.startswith(":"):
            continue
        if ":" in line:
            f, v = line.split(":", 1)
            if v.startswith(" "):
                v = v[1:]
        else:
            f, v = line, ""
        if f == "event":
            event_type = v
        elif f == "data":
            data_lines.append(v)


class CompetitorRunner:
    def __init__(self, api: CompetitorAPI, world: CompetitorWorld, strat: BaseCompetitorStrategy):
        self.api = api
        self.world = world
        self.strat = strat
        self.lock = threading.Lock()
        self._stop = threading.Event()
        self._pending_tick: int | None = None
        self._pending_since = 0.0
        self._got_market = False
        self._got_contracts = False
        self._acted_t0 = False

    def _timer_loop(self):
        while not self._stop.is_set():
            time.sleep(0.025 if self.world.phase == "AUCTION" else 0.05)
            with self.lock:
                if self.world.phase == "AUCTION" and self.world.open_auctions:
                    try:
                        self.strat.on_auction_tick()
                    except Exception:
                        pass
                elif self.world.phase == "PLAYING" and self._pending_tick is not None and (time.monotonic() - self._pending_since) >= 0.15:
                    self._pending_tick = None
                    try:
                        self.strat.on_playing_tick()
                    except Exception as e:
                        log.error(f"Trading error: {e}")

    def run(self):
        threading.Thread(target=self._timer_loop, daemon=True).start()
        backoff = 1.0
        try:
            while not self._stop.is_set():
                conn = None
                try:
                    with self.lock:
                        self.world.load_initial(self.api)
                        log.info(f"[{self.strat.name}] Connected '{self.world.team_name}' | Phase={self.world.phase} | R={self.world.reservation_price:.1f}")
                        if self.world.phase == "FINISHED":
                            return
                    conn, resp = self.api.open_sse_stream()
                    backoff = 1.0
                    for ev_type, ev_data in iter_sse_events(resp):
                        if not ev_data or ev_type == "heartbeat":
                            continue
                        if self._dispatch(ev_type, json.loads(ev_data)):
                            return
                except KeyboardInterrupt:
                    return
                except Exception as e:
                    log.error(f"[{self.strat.name}] SSE error ({e}), retry in {backoff:.1f}s")
                    time.sleep(backoff)
                    backoff = min(15.0, backoff * 1.5)
                finally:
                    if conn:
                        try:
                            conn.close()
                        except Exception:
                            pass
        finally:
            self._stop.set()

    def _dispatch(self, ev_type: str, data: dict) -> bool:
        with self.lock:
            if ev_type == "tick":
                self.world.tick = int(data.get("tick") or self.world.tick)
                self.world.phase = data.get("phase", self.world.phase)
                if data.get("leaderboard"):
                    self.world.update_leaderboard(data["leaderboard"])
                if self.world.phase == "PLAYING":
                    if self.world.tick == 0:
                        self._acted_t0 = True
                        self.strat.on_playing_tick()
                    else:
                        self._pending_tick = self.world.tick
                        self._pending_since = time.monotonic()
                        self._got_market = False
                        self._got_contracts = False
                elif self.world.phase == "FINISHED":
                    log.info(f"[{self.strat.name}] Game finished! NetWorth={self.world.net_worth}")
                    return True
            elif ev_type == "market":
                for st in data.get("stores", []):
                    sid = st.get("storeId") or st.get("id")
                    if sid in self.world.stores:
                        self.world.stores[sid]["inventory"] = extract_inventory_qty(st.get("inventory", 0))
                        self.world.stores[sid]["rating"] = float(st.get("rating", self.world.stores[sid]["rating"]))
                if self.world.phase == "PLAYING" and self.world.tick == 0 and not self._acted_t0:
                    self._acted_t0 = True
                    self.strat.on_playing_tick()
                elif self.world.phase == "PLAYING" and self._pending_tick is not None:
                    self._got_market = True
                    if self._got_contracts:
                        self._pending_tick = None
                        self.strat.on_playing_tick()
            elif ev_type == "contracts":
                for c in data.get("contracts", []):
                    cid = c.get("id") or c.get("contractId")
                    if cid is not None:
                        self.world.contracts[cid] = c
                for cid in data.get("expired", []) + data.get("cancelled", []):
                    self.world.contracts.pop(cid, None)
                if self.world.phase == "PLAYING" and self._pending_tick is not None:
                    self._got_contracts = True
                    if self._got_market:
                        self._pending_tick = None
                        self.strat.on_playing_tick()
            elif ev_type == "zone-stats":
                zones_list = data if isinstance(data, list) else data.get("zones", [])
                self.world.update_zone_stats(zones_list)
            elif ev_type == "auction":
                if self.world.phase != "AUCTION":
                    self.world.phase = "AUCTION"
                    self.world.load_initial(self.api)
                rid = data["roundId"]
                if data.get("status") == "CLOSED":
                    self.world.open_auctions.pop(rid, None)
                    try:
                        self.world.balance = int(self.api.get_me().get("balance", self.world.balance))
                    except Exception:
                        pass
                    self.world.update_from_game_state(self.api.get_game_state(), self.api)
                    init_p = max(1, int(round(self.world.reservation_price * 0.6)))
                    for st in self.world.my_stores():
                        if st.get("price", 0) <= 0:
                            self.strat._set_store_price(st, init_p)
                else:
                    self.world.open_auctions[rid] = data
                    self.strat.on_auction_tick()
        return False
