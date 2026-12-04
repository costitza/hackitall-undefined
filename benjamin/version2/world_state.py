from api_client import GameAPI


def extract_inventory_qty(inv_field) -> int:
    """Convertește câmpul inventory din API (int sau listă de obiecte) într-un int."""
    if isinstance(inv_field, (int, float)):
        return int(inv_field)
    if isinstance(inv_field, list):
        return sum(int(item.get("quantity", 0)) for item in inv_field if isinstance(item, dict))
    return 0


class WorldState:
    def __init__(self):
        self.team_name = ""
        self.balance = 0
        self.phase = "LOBBY"
        self.tick = 0
        self.playing_ticks = 50
        self.max_contract_fraction = 0.1
        self.demand_per_customer = 1.5
        self.elasticity_k = 3.0

        self.suppliers = []
        self.wholesale_avg = 20.0
        self.lowest_supplier_price = 18.0
        self.reservation_price = 60.0

        self.zones = {}             # zone_id -> dict
        self.stores = {}            # store_id -> dict
        self.zone_stats = {}        # zone_key (id sau name) -> dict live
        self.auction_settings = {}
        self.open_auctions = {}     # round_id -> dict
        self.contracts = {}         # contract_id -> dict
        self.store_value_score = {} # store_id -> scor economic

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
        self.tick = int(gs.get("tick") or self.tick)

        pt = gs.get("playingTicks")
        if isinstance(pt, (int, float)) and pt > 0:
            self.playing_ticks = int(pt)

        mcf = gs.get("maxContractDurationFraction")
        if isinstance(mcf, (int, float)) and mcf > 0:
            self.max_contract_fraction = float(mcf)

        dpc = gs.get("demandPerCustomer")
        if isinstance(dpc, (int, float)) and dpc > 0:
            self.demand_per_customer = float(dpc)

        ek = gs.get("demandElasticityK")
        if isinstance(ek, (int, float)) and ek > 0:
            self.elasticity_k = float(ek)

        self.reservation_price = self.elasticity_k * self.wholesale_avg
        self.auction_settings = gs.get("auctionSettings") or self.auction_settings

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
                try:
                    detail = api.get_store(sid)
                except Exception:
                    detail = st
                self.stores[sid] = {
                    "id": sid,
                    "name": detail.get("name", f"Store-{sid}"),
                    "shelfCapacity": int(detail.get("shelfCapacity", 500)),
                    "owner": st.get("owner"),
                    "rating": float(st.get("rating", 3.0)),
                    "inventory": extract_inventory_qty(st.get("inventory", 0)),
                    "price": 0,
                }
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