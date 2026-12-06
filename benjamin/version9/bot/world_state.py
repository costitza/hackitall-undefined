import json
import logging
import os
import statistics
import time

from bot.api_client import GameAPI

log = logging.getLogger("WorldState")

try:
    import benjamin_core as core_backend

    USING_RUST_CORE = True
except ImportError:
    from bot import py_core as core_backend

    USING_RUST_CORE = False

DEFAULT_STATE_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "benjamin_v9_state.json"
)


def extract_inventory_qty(inv_field) -> int:
    if isinstance(inv_field, (int, float)):
        return int(inv_field)
    if isinstance(inv_field, list):
        return sum(int(item.get("quantity", 0)) for item in inv_field if isinstance(item, dict))
    return 0


class WorldState:
    """Python game state + fast serialization bridge to benjamin_core (with automatic Python fallback)."""

    def __init__(self, state_file: str = DEFAULT_STATE_PATH):
        self.team_name = ""
        self.team_display_names: dict[str, str] = {}
        self.balance = 0
        self.net_worth = 0
        self.phase = "LOBBY"
        self.tick = 0
        self.playing_ticks = 500
        self.playing_ticks_explicit = False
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
        self.lowest_supplier_price = 18
        self.reservation_price = 60.0

        self.zones: dict[int, dict] = {}
        self.zone_name_to_id: dict[str, int] = {}
        self.stores: dict[int, dict] = {}
        self.zone_stats: dict = {}
        self.auction_settings: dict = {}
        self.open_auctions: dict[int, dict] = {}
        self.contracts: dict[int, dict] = {}

        # Timing & clock skew (median filter + close-error telemetry)
        self.clock_offset_ms: float = 0.0
        self._clock_samples_ms: list[float] = []
        self.measured_tick_interval_ms: float = 500.0
        self._last_tick_mono: float | None = None

        # Spy 2.0 native tracker + latest fused outputs
        self.spy_tracker = core_backend.SpyTracker()
        self.latest_leaderboard: list[tuple[str, int, int, int]] = []
        self.spy_rivals: list[dict] = []
        self.spy_zones: list[dict] = []
        self.spy_activity: list = []
        self._last_spy_tick: int = -1

        # Auction market calibration
        self.observed_market_ratio: float = 0.55
        self._auction_ratios: list[float] = []
        self._seen_round_npvs: dict[int, tuple[int, float]] = {}

        # Inter-round memory
        self.state_file = state_file
        self.auction_cap_mult: float = 1.0
        self._auction_misses = 0
        self.last_spend_tick: int = -1
        self._local_contract_seq: int = 0
        self.load_inter_round_memory()

    def record_spend(self, cost: int):
        self.balance = max(0, int(self.balance) - int(cost))
        self.last_spend_tick = int(self.tick)

    def record_optimistic_contract(
        self,
        supplier_id: int,
        store_id: int,
        qty_per_tick: int,
        offered_price: int,
        duration_ticks: int,
        api_contract: dict | None = None,
    ):
        """Immediately record a newly signed contract in world.contracts to avoid double-ordering over Wi-Fi."""
        now_m = time.monotonic()
        if isinstance(api_contract, dict) and (api_contract.get("id") or api_contract.get("contractId")):
            cid = int(api_contract.get("id") or api_contract.get("contractId"))
            entry = dict(api_contract)
            entry.setdefault("id", cid)
            entry.setdefault("storeId", store_id)
            entry.setdefault("supplierId", supplier_id)
            entry.setdefault("quantityPerTick", qty_per_tick)
            entry.setdefault("offeredPrice", offered_price)
            entry.setdefault("durationTicks", duration_ticks)
            entry.setdefault("endTick", self.tick + duration_ticks)
            entry.setdefault("status", "QUEUED")
            self.contracts[cid] = entry
            return

        self._local_contract_seq += 1
        syn_id = -self._local_contract_seq
        self.contracts[syn_id] = {
            "id": syn_id,
            "storeId": store_id,
            "supplierId": supplier_id,
            "quantityPerTick": qty_per_tick,
            "offeredPrice": offered_price,
            "durationTicks": duration_ticks,
            "startTick": self.tick,
            "endTick": self.tick + duration_ticks,
            "status": "QUEUED",
            "_local_created_tick": self.tick,
            "_local_created_ts": now_m,
        }

    def reconcile_contracts_from_sse(self, contracts_list: list, expired_ids: list, cancelled_ids: list):
        for c in contracts_list:
            cid = c.get("id") or c.get("contractId")
            if cid is not None:
                ic = int(cid)
                self.contracts[ic] = c
                for scid in [k for k in self.contracts if isinstance(k, int) and k < 0]:
                    sc = self.contracts[scid]
                    if (
                        sc.get("storeId") == c.get("storeId")
                        and sc.get("supplierId") == c.get("supplierId")
                        and sc.get("quantityPerTick") == c.get("quantityPerTick")
                    ):
                        self.contracts.pop(scid, None)
                        break
        for cid in expired_ids + cancelled_ids:
            self.contracts.pop(int(cid), None)
        now_m = time.monotonic()
        ttl_ticks = 4 if self.measured_tick_interval_ms < 750.0 else 2
        for scid in [k for k in self.contracts if isinstance(k, int) and k < 0]:
            sc = self.contracts[scid]
            age_ticks = self.tick - int(sc.get("_local_created_tick", self.tick))
            age_s = now_m - float(sc.get("_local_created_ts", now_m))
            if age_ticks >= ttl_ticks and age_s >= 2.5:
                self.contracts.pop(scid, None)

    def server_now_ms(self) -> int:
        return int(time.time() * 1000.0 + self.clock_offset_ms)

    def add_clock_offset_sample(self, sample_ms: float, max_samples: int = 15, max_jump_ms: float = 2500.0):
        if not (-86_400_000.0 <= sample_ms <= 86_400_000.0):
            return
        if len(self._clock_samples_ms) >= 3:
            med = statistics.median(self._clock_samples_ms)
            if abs(sample_ms - med) > max_jump_ms:
                sample_ms = med + (max_jump_ms if sample_ms > med else -max_jump_ms)
        self._clock_samples_ms.append(float(sample_ms))
        if len(self._clock_samples_ms) > max_samples:
            self._clock_samples_ms = self._clock_samples_ms[-max_samples:]
        self.clock_offset_ms = float(statistics.median(self._clock_samples_ms))

    def record_auction_close_error(self, ends_at_epoch_ms: int, local_close_ms: float):
        if ends_at_epoch_ms <= 0:
            return
        predicted_close_local = ends_at_epoch_ms - self.clock_offset_ms
        err_ms = local_close_ms - predicted_close_local
        if abs(err_ms) < 60_000.0:
            self.add_clock_offset_sample(ends_at_epoch_ms - (local_close_ms - 50.0))

    def load_inter_round_memory(self):
        if not self.state_file or not os.path.exists(self.state_file):
            return
        try:
            with open(self.state_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.auction_cap_mult = max(0.75, min(1.25, float(data.get("auction_cap_mult", 1.0))))
            self.observed_market_ratio = max(0.25, min(1.10, float(data.get("observed_market_ratio", 0.55))))
        except Exception as e:
            log.debug(f"Could not load inter-round memory: {e}")

    def save_inter_round_memory(self):
        if not self.state_file:
            return
        mult = self.auction_cap_mult
        if len(self.my_stores()) == 0 or self._auction_misses >= 2:
            mult = min(1.25, mult + 0.06)
        payload = {
            "auction_cap_mult": round(mult, 4),
            "observed_market_ratio": round(self.observed_market_ratio, 4),
            "last_net_worth": int(self.net_worth),
            "last_stores_owned": len(self.my_stores()),
            "backend": "rust" if USING_RUST_CORE else "python",
        }
        try:
            with open(self.state_file, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
        except Exception as e:
            log.debug(f"Could not save inter-round memory: {e}")

    def record_tick_arrival(self):
        now = time.monotonic()
        if self._last_tick_mono is not None:
            dt_ms = (now - self._last_tick_mono) * 1000.0
            if 150.0 <= dt_ms <= 10_000.0:
                self.measured_tick_interval_ms = 0.8 * self.measured_tick_interval_ms + 0.2 * dt_ms
        self._last_tick_mono = now

    def load_initial(self, api: GameAPI):
        me = api.get_me()
        self.team_name = me["teamName"]
        self.balance = int(me["balance"])
        self.suppliers = api.get_suppliers()
        if self.suppliers:
            prices = [int(s["pricePerUnit"]) for s in self.suppliers]
            self.wholesale_avg = sum(prices) / len(prices)
            self.lowest_supplier_price = min(prices)
        gs = api.get_game_state()
        self.update_from_game_state(gs, api)

    def update_from_game_state(self, gs: dict, api: GameAPI):
        self.phase = gs.get("phase", self.phase)
        raw_tick = gs.get("tick")
        if raw_tick is not None:
            self.tick = int(raw_tick)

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
                if attr == "playing_ticks" and self.playing_ticks_explicit:
                    continue
                setattr(self, attr, cast(val))

        tick_ms = gs.get("tickIntervalMs")
        if isinstance(tick_ms, (int, float)) and tick_ms > 0:
            self.measured_tick_interval_ms = float(tick_ms)

        self.reservation_price = self.elasticity_k * self.wholesale_avg
        self.auction_settings = gs.get("auctionSettings") or self.auction_settings
        if isinstance(gs.get("teamDisplayNames"), dict):
            self.team_display_names.update(gs["teamDisplayNames"])
        if isinstance(gs.get("leaderboard"), list):
            self.update_leaderboard(gs["leaderboard"])

        gs_zones = gs.get("zones", [])
        if gs_zones:
            valid_zids = {int(z.get("id") or z.get("zoneId")) for z in gs_zones}
            for old_zid in list(self.zones.keys()):
                if old_zid not in valid_zids:
                    old_z = self.zones.pop(old_zid, None)
                    if old_z and old_z.get("name"):
                        self.zone_name_to_id.pop(old_z["name"], None)
                    self.zone_stats.pop(old_zid, None)
        for z in gs_zones:
            z_id = int(z.get("id") or z.get("zoneId"))
            z_name = z.get("name", f"Zone-{z_id}")
            store_ids = [int(s["id"]) if isinstance(s, dict) else int(s) for s in (z.get("storeIds") or z.get("stores") or [])]
            self.zones[z_id] = {
                "id": z_id,
                "name": z_name,
                "population": int(z.get("population", 0)),
                "storeIds": store_ids,
            }
            self.zone_name_to_id[z_name] = z_id

        gs_stores = gs.get("stores", [])
        if gs_stores:
            valid_sids = {int(st.get("id") or st.get("storeId")) for st in gs_stores}
            for old_sid in list(self.stores.keys()):
                if old_sid not in valid_sids:
                    self.stores.pop(old_sid, None)
        for st in gs_stores:
            sid = int(st.get("id") or st.get("storeId"))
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
                for zn in zone_names:
                    zid = self.zone_name_to_id.get(zn)
                    if zid is not None and sid not in self.zones[zid]["storeIds"]:
                        self.zones[zid]["storeIds"].append(sid)
            else:
                self.stores[sid]["owner"] = st.get("owner", self.stores[sid]["owner"])
                self.stores[sid]["rating"] = float(st.get("rating", self.stores[sid]["rating"]))
                if "inventory" in st:
                    self.stores[sid]["inventory"] = extract_inventory_qty(st["inventory"])

    def update_leaderboard(self, leaderboard: list):
        lb_tuples = []
        for row in leaderboard:
            tname = row.get("teamName")
            if not tname:
                continue
            bal = int(row.get("balance", 0) or 0)
            score = int(row.get("score", bal) or 0)
            tot_rev = int(row.get("totalRevenue", 0) or 0)
            lb_tuples.append((tname, bal, score, tot_rev))
            if tname == self.team_name:
                guard_ticks = 2 if self.measured_tick_interval_ms < 750.0 else 1
                if self.last_spend_tick >= self.tick - guard_ticks and self.phase == "PLAYING":
                    self.balance = min(int(self.balance), bal)
                else:
                    self.balance = bal
                self.net_worth = score
        if lb_tuples:
            self.latest_leaderboard = lb_tuples

    def update_zone_stats(self, zones_list: list):
        for z in zones_list:
            z_id = z.get("id") or z.get("zoneId")
            z_name = z.get("name") or z.get("zoneName")
            if z_id is not None:
                self.zone_stats[int(z_id)] = z
            if z_name is not None:
                self.zone_stats[z_name] = z
            store_ids = []
            for st in z.get("stores", []):
                sid = st.get("storeId") or st.get("id")
                if sid is None:
                    continue
                sid = int(sid)
                store_ids.append(sid)
                if sid in self.stores:
                    owner = st.get("owner") or st.get("ownerTeam")
                    if owner:
                        self.stores[sid]["owner"] = owner
                    if "rating" in st:
                        self.stores[sid]["rating"] = float(st["rating"])
            if z_id is not None and int(z_id) in self.zones and store_ids:
                self.zones[int(z_id)]["storeIds"] = store_ids

        self.run_spy_fusion()

    def run_spy_fusion(self, force: bool = True):
        if not force and self._last_spy_tick == self.tick:
            return
        out_raw = self.spy_tracker.update_json(
            self.tick,
            self.team_name,
            json.dumps(self.latest_leaderboard),
            json.dumps(self._serialize_stores()),
            json.dumps(self._serialize_zones()),
            json.dumps(self._serialize_params()),
        )
        res = json.loads(out_raw)
        self.spy_rivals = res.get("rivals", [])
        self.spy_zones = res.get("zone_spy", [])
        self.spy_activity = res.get("store_activity", [])
        self._last_spy_tick = self.tick

    def my_stores(self) -> list[dict]:
        return [s for s in self.stores.values() if s.get("owner") == self.team_name]

    def _serialize_params(self) -> dict:
        return {
            "playing_ticks": int(self.playing_ticks),
            "max_contract_fraction": float(self.max_contract_fraction),
            "demand_per_customer": float(self.demand_per_customer),
            "demand_elasticity_k": float(self.elasticity_k),
            "fulfillment_target": float(self.fulfillment_target),
            "fulfillment_reward_scale": float(self.fulfillment_reward_scale),
            "stockout_penalty_scale": float(self.stockout_penalty_scale),
            "rating_delta_scale": float(self.rating_delta_scale),
            "rating_floor": float(self.rating_floor),
            "rating_ceiling": float(self.rating_ceiling),
            "cancel_penalty_percent": float(self.cancel_penalty_percent),
            "wholesale_avg": float(self.wholesale_avg),
            "lowest_supplier_price": int(self.lowest_supplier_price),
            "reservation_price": float(self.reservation_price),
        }

    def _serialize_zones(self) -> list[dict]:
        return [
            {
                "id": int(z["id"]),
                "name": z["name"],
                "population": int(z["population"]),
                "store_ids": [int(s) for s in z.get("storeIds", [])],
            }
            for z in self.zones.values()
        ]

    def _serialize_stores(self) -> list[dict]:
        out = []
        for s in self.stores.values():
            sid = int(s["id"])
            zids = [int(z["id"]) for z in self.zones.values() if sid in z.get("storeIds", [])]
            out.append(
                {
                    "id": sid,
                    "name": s["name"],
                    "shelf_capacity": int(s["shelfCapacity"]),
                    "owner": s.get("owner"),
                    "rating": float(s.get("rating", 3.0)),
                    "inventory": int(s.get("inventory", 0)),
                    "price": int(s.get("price", 0)),
                    "zone_ids": zids,
                }
            )
        return out

    def _serialize_suppliers(self) -> list[dict]:
        return [
            {
                "id": int(sup["id"]),
                "price_per_unit": int(sup["pricePerUnit"]),
                "capacity_per_tick": int(sup.get("capacityPerTick", 0)),
                "used_capacity": int(sup.get("usedCapacity", 0)),
                "queued_quantity": int(sup.get("queuedQuantity", 0)),
            }
            for sup in self.suppliers
        ]

    def _serialize_contracts(self) -> list[dict]:
        out = []
        for cid, c in self.contracts.items():
            status = str(c.get("status", "QUEUED")).upper()
            if status not in ("QUEUED", "ACTIVE"):
                continue
            end_tick = int(c.get("endTick") or self.tick + 1)
            if end_tick < self.tick + 1:
                continue
            out.append(
                {
                    "id": int(cid),
                    "store_id": int(c.get("storeId", 0)),
                    "supplier_id": int(c.get("supplierId", 0)),
                    "quantity_per_tick": int(c.get("quantityPerTick") or c.get("qtyPerTick") or 0),
                    "offered_price": int(c.get("offeredPrice") or c.get("pricePerUnit") or 0),
                    "duration_ticks": int(c.get("durationTicks") or 1),
                    "start_tick": c.get("startTick"),
                    "end_tick": end_tick,
                    "status": status,
                }
            )
        return out

    def to_snapshot_json(self) -> str:
        return json.dumps(
            {
                "team_name": self.team_name,
                "tick": int(self.tick),
                "balance": int(self.balance),
                "net_worth": int(self.net_worth),
                "params": self._serialize_params(),
                "suppliers": self._serialize_suppliers(),
                "zones": self._serialize_zones(),
                "stores": self._serialize_stores(),
                "contracts": self._serialize_contracts(),
                "rivals": self.spy_rivals,
                "zone_spy": self.spy_zones,
                "store_activity": self.spy_activity,
            }
        )

    def serialize_open_auctions(self) -> list[dict]:
        out = []
        for rid, auc in self.open_auctions.items():
            sid = auc.get("storeId")
            if not sid and auc.get("storeName"):
                for st_id, st in self.stores.items():
                    if st.get("name") == auc["storeName"]:
                        sid = st_id
                        break
            sid_int = int(sid or 0)
            zids = [int(z["id"]) for z in self.zones.values() if sid_int in z.get("storeIds", [])]
            out.append(
                {
                    "round_id": int(rid),
                    "store_id": sid_int,
                    "store_name": auc.get("storeName", ""),
                    "shelf_capacity": int(auc.get("shelfCapacity", 300)),
                    "current_high_bid": int(auc.get("currentHighBid", 0)),
                    "current_leader": auc.get("currentLeader"),
                    "ends_at_epoch_ms": int(auc.get("endsAtEpochMs", 0)),
                    "zone_ids": zids,
                }
            )
        return out
