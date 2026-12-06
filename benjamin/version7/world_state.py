import time
from api_client import GameAPI


def extract_inventory_qty(inv_field) -> int:
    """Convert inventory field from API (int or list of item dicts) into an int."""
    if isinstance(inv_field, (int, float)):
        return int(inv_field)
    if isinstance(inv_field, list):
        return sum(int(item.get("quantity", 0)) for item in inv_field if isinstance(item, dict))
    return 0


class WorldState:
    def __init__(self):
        self.team_name = ""
        self.team_display_names = {}  # teamName -> displayName
        self.balance = 0
        self.net_worth = 0
        self.phase = "LOBBY"
        self.tick = 0
        self.playing_ticks = 50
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

        self.suppliers = []
        self.wholesale_avg = 20.0
        self.lowest_supplier_price = 18.0
        self.reservation_price = 60.0

        self.zones = {}             # zone_id -> dict
        self.stores = {}            # store_id -> dict
        self.zone_stats = {}        # zone_key (id or name) -> dict live
        self.auction_settings = {}
        self.open_auctions = {}     # round_id -> dict
        self.contracts = {}         # contract_id -> dict
        self.store_value_score = {} # store_id -> economic score
        self.clock_offset_ms: float = 0.0
        self.last_spend_tick: int = -1
        self.tick_interval_ms: float = 1000.0
        self._local_contract_seq: int = 0

    def server_now_ms(self) -> int:
        return int(time.time() * 1000.0 + self.clock_offset_ms)

    def record_spend(self, cost: int):
        self.balance = max(0, int(self.balance) - int(cost))
        self.last_spend_tick = int(self.tick)

    def update_leaderboard_row(self, row: dict):
        if row.get("teamName") != self.team_name:
            return
        if "balance" in row and row["balance"] is not None:
            srv_bal = int(row["balance"])
            guard_ticks = 2 if self.tick_interval_ms < 750.0 else 1
            if self.last_spend_tick >= self.tick - guard_ticks and self.phase == "PLAYING":
                self.balance = min(int(self.balance), srv_bal)
            else:
                self.balance = srv_bal
        self.net_worth = int(row.get("score", self.net_worth))

    def record_optimistic_contract(
        self,
        supplier_id: int,
        store_id: int,
        qty_per_tick: int,
        offered_price: int,
        duration_ticks: int,
        api_contract: dict | None = None,
    ):
        now_m = time.monotonic()
        if isinstance(api_contract, dict) and (api_contract.get("id") or api_contract.get("contractId")):
            cid = api_contract.get("id") or api_contract.get("contractId")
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
                self.contracts[cid] = c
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
            self.contracts.pop(cid, None)
        now_m = time.monotonic()
        ttl_ticks = 4 if self.tick_interval_ms < 750.0 else 2
        for scid in [k for k in self.contracts if isinstance(k, int) and k < 0]:
            sc = self.contracts[scid]
            age_ticks = self.tick - int(sc.get("_local_created_tick", self.tick))
            age_s = now_m - float(sc.get("_local_created_ts", now_m))
            if age_ticks >= ttl_ticks and age_s >= 2.5:
                self.contracts.pop(scid, None)

    def load_initial(self, api: GameAPI):
        me = api.get_me()
        self.team_name = me["teamName"]
        self.balance = int(me["balance"])

        self.suppliers = api.get_suppliers()
        if self.suppliers:
            prices = [s["pricePerUnit"] for s in self.suppliers]
            self.wholesale_avg = sum(prices) / len(prices)
            self.lowest_supplier_price = min(prices)

        gs = api.get_game_state()
        self.update_from_game_state(gs, api)
        self.compute_store_potentials()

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
                setattr(self, attr, cast(val))

        self.reservation_price = self.elasticity_k * self.wholesale_avg
        self.auction_settings = gs.get("auctionSettings") or self.auction_settings
        if isinstance(gs.get("teamDisplayNames"), dict):
            self.team_display_names.update(gs["teamDisplayNames"])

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
                if zone_names:
                    for z in self.zones.values():
                        if z.get("name") in zone_names and sid not in z["storeIds"]:
                            z["storeIds"].append(sid)
            else:
                self.stores[sid]["owner"] = st.get("owner", self.stores[sid]["owner"])
                self.stores[sid]["rating"] = float(st.get("rating", self.stores[sid]["rating"]))
                if "inventory" in st:
                    self.stores[sid]["inventory"] = extract_inventory_qty(st["inventory"])

    def compute_store_potentials(self):
        for sid, st in self.stores.items():
            potential_demand = 0.0
            for z in self.zones.values():
                if sid in z["storeIds"] and len(z["storeIds"]) > 0:
                    potential_demand += (z["population"] * self.demand_per_customer) / len(z["storeIds"])
            self.store_value_score[sid] = min(st["shelfCapacity"], potential_demand)

    def my_stores(self) -> list:
        return [s for s in self.stores.values() if s.get("owner") == self.team_name]
