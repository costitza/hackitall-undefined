"""Pure-Python automatic fallback mirroring the Rust benjamin_core PyO3 API 1:1."""

from __future__ import annotations

import json
import math
import random
import time
from collections import defaultdict


def java_round(x: float) -> int:
    return int(math.floor(x + 0.5)) if x >= 0.0 else int(math.ceil(x - 0.5))


def allocate_stock_across_zones(stock: int, zone_demands: list[tuple[int, int]]) -> dict[int, int]:
    if stock <= 0 or not zone_demands:
        return {zid: 0 for zid, _ in zone_demands}
    total_demand = sum(max(0, d) for _, d in zone_demands)
    if total_demand <= 0:
        return {zid: 0 for zid, _ in zone_demands}
    if stock >= total_demand:
        return {zid: max(0, d) for zid, d in zone_demands}

    alloc: dict[int, int] = {}
    remainders: list[tuple[float, int]] = []
    used = 0
    for zid, d in zone_demands:
        exact = stock * (max(0, d) / total_demand)
        whole = int(math.floor(exact))
        alloc[zid] = whole
        used += whole
        remainders.append((exact - whole, -zid))

    remainders.sort(reverse=True)
    for i in range(min(max(0, stock - used), len(remainders))):
        zid = -remainders[i][1]
        alloc[zid] += 1
    return alloc


def contract_cancel_value(c: dict, current_tick: int, cancel_penalty_percent: float) -> int:
    status = c.get("status")
    dur = int(c.get("durationTicks", c.get("duration_ticks", 0)))
    end_t = int(c.get("endTick", c.get("end_tick", 0)))
    qty = int(c.get("quantityPerTick", c.get("quantity_per_tick", 0)))
    price = int(c.get("offeredPrice", c.get("offered_price", 0)))

    if status == "QUEUED":
        rem_ticks = max(0, dur) if current_tick < end_t else 0
    elif status == "ACTIVE":
        start = c.get("startTick", c.get("start_tick"))
        start_i = current_tick if start is None else int(start)
        rem_ticks = max(0, dur - (current_tick - start_i))
    else:
        return 0

    rem_cost = price * qty * rem_ticks
    orig_cost = price * qty * max(0, dur)
    penalty = int(math.floor(rem_cost * (cancel_penalty_percent / 100.0)))
    return max(0, min(orig_cost, rem_cost - penalty))


class SpyTracker:
    """Python fallback for Spy 2.0 (tick leaderboard + zone-stats fusion)."""

    def __init__(self):
        self.prev_ratings: dict[int, float] = {}
        self.store_activity: dict[int, str] = {}
        self.rival_est_price: dict[int, float] = {}
        self.zone_avg: dict[int, float] = {}
        self.rivals: dict[str, dict] = {}
        self.detected_contracts: list[dict] = []

    def update_json(
        self,
        tick: int,
        my_team: str,
        leaderboard_json: str,
        stores_json: str,
        zones_json: str,
        params_json: str,
    ) -> str:
        lb = json.loads(leaderboard_json)
        stores = json.loads(stores_json)
        zones = json.loads(zones_json)
        params = json.loads(params_json)

        max_dur = max(1, int(math.floor(params["playing_ticks"] * params["max_contract_fraction"])))
        refund_factor = max(0.1, 1.0 - params["cancel_penalty_percent"] / 100.0)

        owned_by_team: dict[str, list[dict]] = defaultdict(list)
        for st in stores:
            if st.get("owner"):
                owned_by_team[st["owner"]].append(st)

        # 1. Leaderboard contract detection & 1-store revenue factorization
        for tname, bal, score, tot_rev in lb:
            team_stores = owned_by_team.get(tname, [])
            entry = self.rivals.get(tname)
            if entry is None:
                entry = {
                    "team_name": tname,
                    "balance": bal,
                    "score": score,
                    "total_revenue": tot_rev,
                    "prev_balance": bal,
                    "prev_score": score,
                    "prev_total_revenue": tot_rev,
                    "stores_owned": len(team_stores),
                    "inferred_price": None,
                    "inferred_units": None,
                    "expiry_waves": [],
                }
                self.rivals[tname] = entry

            prev_non_cash = entry["prev_score"] - entry["prev_balance"]
            curr_non_cash = score - bal
            delta_non_cash = curr_non_cash - prev_non_cash
            delta_rev = tot_rev - entry["prev_total_revenue"]

            if tname != my_team and delta_non_cash > 200 and delta_rev == 0:
                est_cost = int(round(delta_non_cash / refund_factor))
                est_end = min(params["playing_ticks"], tick + max_dur)
                entry["expiry_waves"] = [et for et in entry["expiry_waves"] if et > tick] + [est_end]
                self.detected_contracts.append(
                    {"team_name": tname, "detected_tick": tick, "est_cost": est_cost, "est_end_tick": est_end}
                )

            if len(team_stores) == 1 and delta_rev > 0:
                st = team_stores[0]
                prev_r = self.prev_ratings.get(st["id"], st["rating"])
                d_r = st["rating"] - prev_r
                fact = _factorize_revenue(
                    delta_rev,
                    st["shelf_capacity"],
                    params["lowest_supplier_price"],
                    params["reservation_price"],
                    d_r,
                )
                if fact is not None:
                    p, q = fact
                    entry["inferred_price"] = p
                    entry["inferred_units"] = q
                    self.rival_est_price[st["id"]] = float(p)

            entry["prev_balance"] = entry["balance"]
            entry["prev_score"] = entry["score"]
            entry["prev_total_revenue"] = entry["total_revenue"]
            entry["balance"] = bal
            entry["score"] = score
            entry["total_revenue"] = tot_rev
            entry["stores_owned"] = len(team_stores)

        # 2. Store activity classification
        stockout_delta = -params["fulfillment_target"] * params["stockout_penalty_scale"]
        full_fill_delta = (1.0 - params["fulfillment_target"]) * params["fulfillment_reward_scale"]
        store_deltas: dict[int, float] = {}
        store_map = {s["id"]: s for s in stores}

        for st in stores:
            if not st.get("owner"):
                continue
            sid = st["id"]
            if sid in self.prev_ratings:
                d = st["rating"] - self.prev_ratings[sid]
                store_deltas[sid] = d
                clamped = (
                    st["rating"] <= params["rating_floor"] + 1e-6
                    or st["rating"] >= params["rating_ceiling"] - 1e-6
                )
                if not clamped:
                    if abs(d - stockout_delta) < 1e-5:
                        self.store_activity[sid] = "Empty"
                    elif abs(d) < 1e-7:
                        self.store_activity[sid] = "Idle"
                    else:
                        self.store_activity[sid] = "Active"
            self.prev_ratings[sid] = st["rating"]

        # 3. Zone average price & active sellers
        default_avg = (params["reservation_price"] + params["lowest_supplier_price"] * 1.1) * 0.5
        max_p = params["reservation_price"] * 0.88
        min_p = float(params["lowest_supplier_price"] + 1)
        zone_spy_out = []

        for z in zones:
            active_sellers = 0
            empty_count = 0
            rival_r_sum = 0.0
            known_prices = []
            active_deltas = []

            for sid in z["store_ids"]:
                st = store_map.get(sid)
                if not st or not st.get("owner"):
                    continue
                if st["owner"] != my_team:
                    rival_r_sum += st["rating"]
                act = self.store_activity.get(sid, "Active")
                if act == "Empty":
                    empty_count += 1
                elif act == "Active":
                    active_sellers += 1
                    if st.get("price", 0) > 0:
                        known_prices.append(float(st["price"]))
                    elif sid in self.rival_est_price:
                        known_prices.append(self.rival_est_price[sid])
                    if sid in store_deltas and abs(store_deltas[sid]) < 0.03:
                        active_deltas.append((sid, store_deltas[sid]))

            cur_avg = self.zone_avg.get(z["id"], default_avg)
            new_avg = cur_avg
            if known_prices:
                new_avg = 0.5 * cur_avg + 0.5 * (sum(known_prices) / len(known_prices))
            elif active_deltas and active_sellers >= 2:
                ests = []
                for sid, d in active_deltas:
                    price_adj = d - full_fill_delta
                    ratio = max(-0.30, min(0.30, price_adj / max(1e-6, params["rating_delta_scale"])))
                    est_p = cur_avg * (1.0 - ratio)
                    if min_p <= est_p <= max_p:
                        self.rival_est_price[sid] = est_p
                        ests.append(est_p)
                if ests:
                    new_avg = 0.75 * cur_avg + 0.25 * (sum(ests) / len(ests))

            new_avg = max(min_p, min(max_p, new_avg))
            self.zone_avg[z["id"]] = new_avg
            zone_spy_out.append(
                {
                    "zone_id": z["id"],
                    "estimated_zone_avg": new_avg,
                    "active_sellers_count": active_sellers,
                    "empty_stores_count": empty_count,
                    "rival_rating_sum": rival_r_sum,
                }
            )

        return json.dumps(
            {
                "rivals": list(self.rivals.values()),
                "zone_spy": zone_spy_out,
                "store_activity": list(self.store_activity.items()),
            }
        )


def _factorize_revenue(
    delta_rev: int,
    shelf_capacity: int,
    min_sup_price: int,
    reservation_price: float,
    rating_delta: float,
) -> tuple[int, int] | None:
    min_p = max(1, min_sup_price + 1)
    max_p = max(min_p, int(math.floor(reservation_price)))
    mid_p = int(round((reservation_price + min_sup_price) * 0.5))
    best = None
    for p in range(min_p, max_p + 1):
        if delta_rev % p != 0:
            continue
        q = delta_rev // p
        if q <= 0 or q > shelf_capacity * 2:
            continue
        if rating_delta > 0.004 and p > reservation_price * 0.85:
            continue
        dist = abs(p - mid_p)
        if best is None or dist < best[0]:
            best = (dist, p, q)
    return (best[1], best[2]) if best else None


def simulate_tick_json(
    tick: int,
    team_cash_json: str,
    stores_json: str,
    zones_json: str,
    suppliers_json: str,
    contracts_json: str,
    params_json: str,
) -> str:
    team_cash = json.loads(team_cash_json)
    stores = json.loads(stores_json)
    zones = json.loads(zones_json)
    suppliers = json.loads(suppliers_json)
    contracts = json.loads(contracts_json)
    params = json.loads(params_json)

    t = tick + 1
    store_by_id = {s["id"]: i for i, s in enumerate(stores)}
    sup_by_id = {s["id"]: i for i, s in enumerate(suppliers)}

    # Step 2: Deliver from ACTIVE contracts
    for c in contracts:
        if c["status"] == "ACTIVE":
            start = t if c.get("start_tick") is None else int(c["start_tick"])
            if start < t <= int(c["end_tick"]):
                si = store_by_id.get(c["store_id"])
                if si is not None:
                    stores[si]["inventory"] = min(
                        stores[si]["shelf_capacity"], stores[si]["inventory"] + c["quantity_per_tick"]
                    )

    # Step 3: Expire QUEUED & activate eligible by offered_price DESC
    for c in contracts:
        if c["status"] == "QUEUED" and c["end_tick"] <= t:
            c["status"] = "EXPIRED"

    queued = [i for i, c in enumerate(contracts) if c["status"] == "QUEUED"]
    queued.sort(key=lambda i: (-contracts[i]["offered_price"], contracts[i]["id"]))
    for i in queued:
        sup_i = sup_by_id.get(contracts[i]["supplier_id"])
        if sup_i is not None:
            rem_cap = suppliers[sup_i]["capacity_per_tick"] - suppliers[sup_i]["used_capacity"]
            if contracts[i]["quantity_per_tick"] <= rem_cap:
                suppliers[sup_i]["used_capacity"] += contracts[i]["quantity_per_tick"]
                contracts[i]["status"] = "ACTIVE"
                contracts[i]["start_tick"] = t

    # Step 4: Expire ACTIVE
    for c in contracts:
        if c["status"] == "ACTIVE" and c["end_tick"] <= t:
            c["status"] = "EXPIRED"
            sup_i = sup_by_id.get(c["supplier_id"])
            if sup_i is not None:
                suppliers[sup_i]["used_capacity"] = max(
                    0, suppliers[sup_i]["used_capacity"] - c["quantity_per_tick"]
                )

    # Step 5: Shopping
    res_p = params["reservation_price"]
    store_zone_willing: list[list[tuple[int, int]]] = [[] for _ in stores]
    for z in zones:
        eligible = [store_by_id[sid] for sid in z["store_ids"] if sid in store_by_id and stores[store_by_id[sid]].get("owner")]
        sum_r = sum(stores[si]["rating"] for si in eligible)
        if sum_r <= 0.0:
            continue
        for si in eligible:
            st = stores[si]
            customers = java_round(z["population"] * (st["rating"] / sum_r))
            max_dem = java_round(customers * params["demand_per_customer"])
            if st["price"] <= 0 or st["price"] >= res_p or res_p <= 0.0:
                willing = 0
            else:
                willing = java_round(max_dem * max(0.0, 1.0 - st["price"] / res_p))
            store_zone_willing[si].append((z["id"], max(0, willing)))

    zone_sales: dict[int, list[tuple[int, int, int]]] = defaultdict(list)
    store_willing = [0] * len(stores)
    store_sold = [0] * len(stores)
    store_rev = [0] * len(stores)

    for si, st in enumerate(stores):
        if not st.get("owner"):
            continue
        zw = store_zone_willing[si]
        alloc = allocate_stock_across_zones(st["inventory"], zw)
        price = st["price"]
        for zid, w in zw:
            store_willing[si] += w
            sold_z = min(w, alloc.get(zid, 0))
            if sold_z > 0:
                store_sold[si] += sold_z
                st["inventory"] -= sold_z
                store_rev[si] += price * sold_z
                zone_sales[zid].append((si, sold_z, price))
        team_cash[st["owner"]] = team_cash.get(st["owner"], 0) + store_rev[si]

    # Step 6: Re-rate
    store_delta_sum = [0.0] * len(stores)
    for zid, slist in zone_sales.items():
        if len(slist) < 2:
            continue
        tot_u = sum(s for _, s, _ in slist)
        tot_r = sum(s * p for _, s, p in slist)
        if tot_u <= 0 or tot_r <= 0:
            continue
        z_avg = tot_r / tot_u
        for si, sold_z, price in slist:
            local_d = ((z_avg - price) / z_avg) * params["rating_delta_scale"]
            store_delta_sum[si] += sold_z * local_d

    results = []
    for si, st in enumerate(stores):
        if not st.get("owner"):
            continue
        w = store_willing[si]
        s = store_sold[si]
        if w > 0:
            gap = (s / w) - params["fulfillment_target"]
            scale = params["fulfillment_reward_scale"] if gap >= 0 else params["stockout_penalty_scale"]
            f_adj = gap * scale
        else:
            f_adj = 0.0
        p_adj = (store_delta_sum[si] / s) if s > 0 else 0.0
        new_r = max(params["rating_floor"], min(params["rating_ceiling"], st["rating"] + f_adj + p_adj))
        st["rating"] = new_r
        results.append(
            {
                "store_id": st["id"],
                "willing_demand": w,
                "sold": s,
                "revenue": store_rev[si],
                "fulfillment_adj": f_adj,
                "price_adj": p_adj,
                "new_rating": new_r,
            }
        )

    return json.dumps({"tick": t, "team_cash": team_cash, "stores": stores, "contracts": contracts, "results": results})


def solve_auction_mc_json(
    world_json: str,
    open_auctions_json: str,
    observed_market_ratio: float,
    max_stores_per_team: int,
    rtt_p90_ms: float,
    now_ms: int,
    cap_mult: float,
) -> str:
    world = json.loads(world_json)
    open_auctions = json.loads(open_auctions_json)
    if not open_auctions:
        return "null"

    team = world["team_name"]
    params = world["params"]
    stores = world["stores"]
    zones = world["zones"]

    owned_or_leading = {s["id"] for s in stores if s.get("owner") == team}
    owned_count = len(owned_or_leading)
    leading_count = 0
    committed = 0
    for auc in open_auctions:
        if auc.get("current_leader") == team:
            leading_count += 1
            committed += auc["current_high_bid"]
            owned_or_leading.add(auc["store_id"])

    slots_left = max_stores_per_team - owned_count - leading_count
    if slots_left <= 0:
        return "null"

    have_one = (owned_count + leading_count) >= 1
    reserve = 8_000 if have_one else min(18_000, int(world["balance"] * 0.20))
    cash_avail = max(0, world["balance"] - committed - reserve)
    if cash_avail <= 0:
        return "null"

    owned_by_rival: dict[str, int] = defaultdict(int)
    for st in stores:
        if st.get("owner"):
            owned_by_rival[st["owner"]] += 1
    rival_cash_eligible = [
        r["balance"]
        for r in world.get("rivals", [])
        if r["team_name"] != team and owned_by_rival.get(r["team_name"], 0) < max_stores_per_team
    ]
    max_rival_cash = max(rival_cash_eligible) if rival_cash_eligible else None

    # Compute NPVs with cannibalization
    owned_per_zone: dict[int, int] = defaultdict(int)
    for z in zones:
        for sid in z["store_ids"]:
            if sid in owned_or_leading:
                owned_per_zone[z["id"]] += 1

    zone_by_id = {z["id"]: z for z in zones}
    est_margin = max(2.0, (params["reservation_price"] - params["wholesale_avg"]) * 0.30)
    t_ticks = max(100, params["playing_ticks"])
    npvs: dict[int, float] = {}
    for st in stores:
        raw_d = 0.0
        for zid in st["zone_ids"]:
            z = zone_by_id.get(zid)
            if z:
                share = (z["population"] * params["demand_per_customer"]) / max(1, len(z["store_ids"]))
                k = owned_per_zone.get(zid, 0)
                if k > 0 and st["id"] not in owned_or_leading:
                    share *= 0.55 if k == 1 else 0.35
                raw_d += share
        if raw_d <= 0:
            raw_d = st["shelf_capacity"] * 0.5
        npvs[st["id"]] = max(1_000.0, min(st["shelf_capacity"], raw_d) * est_margin * t_ticks * 0.04)

    unowned = [s for s in stores if not s.get("owner")]
    elapsed_frac = 1.0 - (len(unowned) / max(1, len(stores)))
    anti_dnq = (owned_count + leading_count == 0) and (len(unowned) <= 6)

    sorted_rem = sorted((npvs.get(s["id"], 10_000.0) for s in unowned), reverse=True)
    slot1_frac = 0.20 if elapsed_frac < 0.40 else 0.35
    slot1_cut = sorted_rem[min(len(sorted_rem) - 1, max(0, int(math.ceil(len(sorted_rem) * slot1_frac)) - 1))] if sorted_rem else 0.0

    candidates = sorted(
        [a for a in open_auctions if a.get("current_leader") != team],
        key=lambda a: a["ends_at_epoch_ms"],
    )
    if not candidates:
        return "null"
    lot = candidates[0]
    lot_npv = npvs.get(lot["store_id"], 15_000.0)
    if not have_one and not anti_dnq and len(unowned) > 10 and lot_npv < slot1_cut:
        return "null"
    rem_npvs = [npvs.get(s["id"], 10_000.0) for s in unowned if s["id"] != lot["store_id"]]

    # Python fallback uses 400 fast rollouts
    rng = random.Random(42)
    m_ratio = max(0.25, min(1.15, observed_market_ratio))
    ev_wait_sum = 0.0
    rollouts = 400
    for _ in range(rollouts):
        if not rem_npvs:
            break
        best_s = 0.0
        second_s = 0.0
        for _k in range(min(12, len(rem_npvs))):
            v = rng.choice(rem_npvs)
            cp = v * m_ratio * rng.uniform(0.78, 1.22)
            if rival_cash_eligible:
                cp = min(cp, rng.choice(rival_cash_eligible))
            if cp <= cash_avail and v > cp:
                s = v - cp
                if s > best_s:
                    second_s, best_s = best_s, s
                elif s > second_s:
                    second_s = s
        ev_wait_sum += (best_s + 0.5 * second_s) if slots_left >= 2 else best_s

    ev_wait = ev_wait_sum / rollouts
    opt_disc = 0.45 if have_one else 0.85
    if not have_one and not anti_dnq and len(unowned) > 10 and lot_npv >= slot1_cut:
        mc_cap = int(round((lot_npv - ev_wait * 0.25) * cap_mult))
        b_max = max(mc_cap, min(cash_avail, int(82_000 * cap_mult)))
    else:
        b_max = int(round((lot_npv - ev_wait * opt_disc) * cap_mult))
    if have_one and elapsed_frac < 0.35 and len(unowned) > 10:
        b_max = min(b_max, 4_000)
    b_max = min(cash_avail, b_max)
    if anti_dnq:
        b_max = max(b_max, int(round((world["balance"] - committed) * 0.65)))
    if max_rival_cash is not None and max_rival_cash > 0:
        b_max = min(b_max, max_rival_cash + 1)
    b_max = max(0, min(world["balance"] - committed, b_max))

    high = lot["current_high_bid"]
    ms_rem = lot["ends_at_epoch_ms"] - now_ms
    snipe_ms = 100.0 + rtt_p90_ms
    step = max(150, min(800, int(round(b_max * 0.04))))
    if ms_rem <= snipe_ms:
        if anti_dnq or (not have_one and b_max >= 50_000):
            jump = int(min(b_max * 0.45, max(2500.0, high * 0.35)))
        else:
            jump = int(min(b_max * 0.35, max(1200.0, high * 0.25)))
        offer_bid = min(b_max, high + max(step, jump))
    else:
        offer_bid = min(b_max, max(high + step, int(b_max * 0.25)))

    should_bid = offer_bid > high and ms_rem >= (rtt_p90_ms + 10.0) and ms_rem <= 3500.0
    return json.dumps(
        {
            "round_id": lot["round_id"],
            "max_bid": b_max,
            "offer_bid": offer_bid,
            "ev_buy_now": lot_npv - offer_bid,
            "ev_wait": ev_wait,
            "npv_estimate": lot_npv,
            "anti_dnq": anti_dnq,
            "should_bid_now": should_bid,
        }
    )


def _concave_rating_weight(rating: float, ticks_left: int, cash_survival: bool) -> float:
    if ticks_left <= 12:
        return 0.0
    if cash_survival:
        return 0.15
    if rating < 2.5:
        return 1.20
    if rating < 4.3:
        return 0.85
    if rating < 4.75:
        return 0.40
    return 0.10


def solve_joint_plan_json(
    world_json: str,
    time_budget_ms: float,
    horizon: int,
    beam_width: int,
) -> str:
    t0 = time.perf_counter()
    world = json.loads(world_json)
    team = world["team_name"]
    params = world["params"]
    my_stores = [s for s in world["stores"] if s.get("owner") == team]
    if not my_stores:
        return json.dumps({"prices": [], "contracts": [], "objective_score": 0.0, "nodes_evaluated": 0, "elapsed_ms": 0.0})

    ticks_left = max(1, params["playing_ticks"] - world["tick"])
    max_depth = max(1, min(horizon, ticks_left))
    cash_survival = world["balance"] < 15_000 and world["tick"] <= 20
    zone_by_id = {z["id"]: z for z in world["zones"]}
    zone_spy_map = {s["zone_id"]: s for s in world.get("zone_spy", [])}
    zones_by_store = [[zone_by_id[zid] for zid in st["zone_ids"] if zid in zone_by_id] for st in my_stores]

    # Pure Joint Multi-Store Price Beam Search (supply is handled by SupplyManager)
    supply_options = [(0, [], [])]
    init_invs = [s["inventory"] for s in my_stores]
    init_rats = [s["rating"] for s in my_stores]

    root_nodes = []
    nodes_eval = 0
    for upfront, actions, new_cs in supply_options:
        contracts = [dict(c) for c in world["contracts"]]
        cash = world["balance"] - upfront
        cancel_ids = {a["contract_id"] for a in actions if a["kind"] == "cancel"}
        if cancel_ids:
            for c in contracts:
                if c["id"] in cancel_ids:
                    cash += contract_cancel_value(c, world["tick"], params["cancel_penalty_percent"])
            contracts = [c for c in contracts if c["id"] not in cancel_ids]
        contracts.extend(new_cs)

        top_ps = []
        for si, st in enumerate(my_stores):
            deliv = sum(
                c["quantity_per_tick"]
                for c in contracts
                if c["store_id"] == st["id"]
                and c["status"] == "ACTIVE"
                and (world["tick"] + 1 if c.get("start_tick") is None else int(c["start_tick"])) < world["tick"] + 1
                and c["end_tick"] >= world["tick"] + 1
            )
            avail = min(st["shelf_capacity"], init_invs[si] + deliv)
            cands = _build_price_candidates(st, avail, init_rats[si], zones_by_store[si], zone_spy_map, params, ticks_left)
            scored = []
            for p in cands:
                rev, inv_e, new_r, cpr = _sim_store_one(
                    st, init_invs[si], init_rats[si], p, contracts, world["tick"] + 1, zones_by_store[si], zone_spy_map, params
                )
                rw = _concave_rating_weight(init_rats[si], ticks_left, cash_survival)
                ref_margin = max(3.0, (params["reservation_price"] - params["lowest_supplier_price"] * 1.1) * 0.45)
                eff_h = min(140, max(0, ticks_left - 1))
                tv = (new_r - init_rats[si]) * cpr * params["demand_per_customer"] * ref_margin * eff_h * rw
                scored.append((rev + inv_e * params["lowest_supplier_price"] + tv, p))
            scored.sort(reverse=True)
            take_n = 12 if len(my_stores) == 1 else 5
            top_ps.append([x[1] for x in scored[:take_n]])

        combos = [[]]
        for plist in top_ps:
            combos = [cb + [p] for cb in combos for p in plist]

        for p_vec in combos:
            sim_cash = cash
            next_invs, next_rats = [], []
            tv_sum = 0.0
            for si, st in enumerate(my_stores):
                rev, inv_e, new_r, cpr = _sim_store_one(
                    st, init_invs[si], init_rats[si], p_vec[si], contracts, world["tick"] + 1, zones_by_store[si], zone_spy_map, params
                )
                sim_cash += rev
                next_invs.append(inv_e)
                next_rats.append(new_r)
                rw = _concave_rating_weight(init_rats[si], ticks_left, cash_survival)
                ref_margin = max(3.0, (params["reservation_price"] - params["lowest_supplier_price"] * 1.1) * 0.45)
                eff_h = min(140, max(0, ticks_left - 1))
                tv_sum += (new_r - init_rats[si]) * cpr * params["demand_per_customer"] * ref_margin * eff_h * rw
            nodes_eval += 1
            inv_v = sum(iv * params["lowest_supplier_price"] for iv in next_invs)
            c_val_sum = 0
            for c in contracts:
                if c["status"] in ("ACTIVE", "QUEUED"):
                    if c["id"] < 0:
                        c_val_sum += c["offered_price"] * c["quantity_per_tick"] * max(0, c["end_tick"] - (world["tick"] + 1))
                    else:
                        c_val_sum += contract_cancel_value(c, world["tick"] + 1, params["cancel_penalty_percent"])
            root_nodes.append((sim_cash + inv_v + c_val_sum + tv_sum, sim_cash, next_invs, next_rats, contracts, p_vec, actions))

    root_nodes.sort(key=lambda x: x[0], reverse=True)
    beam = root_nodes[: min(beam_width, 24)]

    budget_limit = max(5.0, time_budget_ms * 0.85)
    for depth in range(1, max_depth):
        if (time.perf_counter() - t0) * 1000.0 >= budget_limit or not beam:
            break
        next_tick = world["tick"] + 1 + depth
        rem_ticks = max(0, params["playing_ticks"] - next_tick + 1)
        nxt_beam = []
        for _, b_cash, b_invs, b_rats, b_cs, fp, fc in beam:
            if (time.perf_counter() - t0) * 1000.0 >= budget_limit:
                break
            top_ps = []
            for si, st in enumerate(my_stores):
                deliv = sum(
                    c["quantity_per_tick"]
                    for c in b_cs
                    if c["store_id"] == st["id"]
                    and c["status"] == "ACTIVE"
                    and (next_tick if c.get("start_tick") is None else int(c["start_tick"])) < next_tick
                    and c["end_tick"] >= next_tick
                )
                avail = min(st["shelf_capacity"], b_invs[si] + deliv)
                cands = _build_price_candidates(st, avail, b_rats[si], zones_by_store[si], zone_spy_map, params, rem_ticks)
                if len(cands) > 4:
                    cands = sorted({cands[0], cands[len(cands) // 2], cands[-1], fp[si]})
                top_ps.append(cands)
            combos = [[]]
            for plist in top_ps:
                combos = [cb + [p] for cb in combos for p in plist]
            for p_vec in combos:
                sim_cash = b_cash
                next_invs, next_rats = [], []
                tv_sum = 0.0
                for si, st in enumerate(my_stores):
                    rev, inv_e, new_r, cpr = _sim_store_one(
                        st, b_invs[si], b_rats[si], p_vec[si], b_cs, next_tick, zones_by_store[si], zone_spy_map, params
                    )
                    sim_cash += rev
                    next_invs.append(inv_e)
                    next_rats.append(new_r)
                    rw = _concave_rating_weight(b_rats[si], rem_ticks, cash_survival)
                    ref_margin = max(3.0, (params["reservation_price"] - params["lowest_supplier_price"] * 1.1) * 0.45)
                    eff_h = min(140, max(0, rem_ticks - 1))
                    tv_sum += (new_r - init_rats[si]) * cpr * params["demand_per_customer"] * ref_margin * eff_h * rw
                nodes_eval += 1
                inv_v = sum(iv * params["lowest_supplier_price"] for iv in next_invs)
                c_v = 0
                for c in b_cs:
                    if c["status"] in ("ACTIVE", "QUEUED"):
                        if c["id"] < 0:
                            c_v += c["offered_price"] * c["quantity_per_tick"] * max(0, c["end_tick"] - next_tick)
                        else:
                            c_v += contract_cancel_value(c, next_tick, params["cancel_penalty_percent"])
                nxt_beam.append((sim_cash + inv_v + c_v + tv_sum, sim_cash, next_invs, next_rats, b_cs, fp, fc))
        if nxt_beam:
            nxt_beam.sort(key=lambda x: x[0], reverse=True)
            beam = nxt_beam[: min(beam_width, 24)]

    if beam:
        best = beam[0]
        prices = [{"store_id": st["id"], "price": best[5][i]} for i, st in enumerate(my_stores)]
        contracts_out = best[6]
        obj = best[0]
    else:
        fp = max(1, int(round(params["reservation_price"] * 0.5)))
        prices = [{"store_id": st["id"], "price": fp} for st in my_stores]
        contracts_out = []
        obj = 0.0

    return json.dumps(
        {
            "prices": prices,
            "contracts": contracts_out,
            "objective_score": obj,
            "nodes_evaluated": nodes_eval,
            "elapsed_ms": (time.perf_counter() - t0) * 1000.0,
        }
    )


def _est_store_dem(st: dict, rating: float, zones: list[dict], zone_spy_map: dict, params: dict):
    tot = 0.0
    info = []
    default_avg = (params["reservation_price"] + params["lowest_supplier_price"] * 1.1) * 0.5
    for z in zones:
        spy = zone_spy_map.get(z["id"])
        r_sum = spy["rival_rating_sum"] if spy else max(0, len(z["store_ids"]) - 1) * 3.0
        sum_r = r_sum + rating
        cus = java_round(z["population"] * (rating / sum_r)) if sum_r > 0 else 0
        md_z = float(java_round(cus * params["demand_per_customer"]))
        tot += md_z
        z_avg = spy["estimated_zone_avg"] if spy else default_avg
        act_s = spy["active_sellers_count"] if spy else len(z["store_ids"])
        info.append((z["id"], md_z, z_avg, act_s))
    return tot, info


def _build_price_candidates(st: dict, avail: int, rating: float, zones: list[dict], zone_spy_map: dict, params: dict, ticks_left: int) -> list[int]:
    res_p = params["reservation_price"]
    ceil_r = int(math.ceil(res_p))
    if avail <= 0:
        return [max(1, ceil_r)]
    min_p = max(1, params["lowest_supplier_price"] + (2 if ticks_left > 12 else 1))
    max_p = max(min_p, ceil_r - 1)
    max_dem, z_info = _est_store_dem(st, rating, zones, zone_spy_map, params)
    cands = set(range(min_p, max_p + 1, 2))
    cands.add(max_p)
    if max_dem > 0 and avail > 0:
        p_clear = int(math.floor(res_p * max(0.0, 1.0 - avail / max_dem)))
        for off in (-1, 0, 1, 2):
            cands.add(max(min_p, min(max_p, p_clear + off)))
    avg_z = sum(x[2] for x in z_info) / len(z_info) if z_info else (res_p + params["lowest_supplier_price"]) * 0.5
    avg_i = int(round(avg_z))
    for off in (-2, -1, 0, 3, 6):
        cands.add(max(min_p, min(max_p, avg_i + off)))
    cands.add(max(min_p, min(max_p, int(round(res_p * 0.65)))))
    cands.add(max(min_p, min(max_p, int(round(res_p * 0.75)))))
    if ticks_left <= 12:
        cands.add(max(1, ceil_r))
    return sorted(cands)


def _sim_store_one(st: dict, inv_start: int, rating_start: float, price: int, contracts: list[dict], next_tick: int, zones: list[dict], zone_spy_map: dict, params: dict):
    inv = inv_start
    for c in contracts:
        if c["store_id"] == st["id"] and c["status"] == "ACTIVE":
            start = next_tick if c.get("start_tick") is None else int(c["start_tick"])
            if start < next_tick <= int(c["end_tick"]):
                inv = min(st["shelf_capacity"], inv + c["quantity_per_tick"])

    res_p = params["reservation_price"]
    _, z_info = _est_store_dem(st, rating_start, zones, zone_spy_map, params)
    z_dem = []
    for zid, md_z, _, _ in z_info:
        w = 0 if (price <= 0 or price >= res_p or res_p <= 0) else max(0, java_round(md_z * max(0.0, 1.0 - price / res_p)))
        z_dem.append((zid, w))

    alloc = allocate_stock_across_zones(inv, z_dem)
    tot_w, tot_s, w_delta = 0, 0, 0.0
    for idx, (zid, w) in enumerate(z_dem):
        tot_w += w
        sold_z = min(w, alloc.get(zid, 0))
        if sold_z > 0:
            tot_s += sold_z
            inv -= sold_z
            _, _, z_avg, act_s = z_info[idx]
            if act_s >= 2 and z_avg > 0:
                w_delta += sold_z * ((z_avg - price) / z_avg) * params["rating_delta_scale"]

    rev = max(0, price) * tot_s
    if tot_w > 0:
        gap = (tot_s / tot_w) - params["fulfillment_target"]
        f_adj = gap * (params["fulfillment_reward_scale"] if gap >= 0 else params["stockout_penalty_scale"])
    else:
        f_adj = 0.0
    p_adj = (w_delta / tot_s) if tot_s > 0 else 0.0
    new_r = max(params["rating_floor"], min(params["rating_ceiling"], rating_start + f_adj + p_adj))

    cpr = 0.0
    for z in zones:
        r_sum = zone_spy_map[z["id"]]["rival_rating_sum"] if z["id"] in zone_spy_map else max(0, len(z["store_ids"]) - 1) * 3.0
        tot = r_sum + new_r
        if tot > 0:
            cpr += z["population"] * r_sum / (tot * tot)
    return rev, inv, new_r, cpr


def _build_supply_options(world: dict, my_stores: list[dict], zones_by_store: list[list[dict]], zone_spy_map: dict, ticks_left: int):
    options = [(0, [], [])]
    if ticks_left < 3 or not world["suppliers"] or not my_stores:
        return options
    params = world["params"]
    tot_cap = sum(s["capacity_per_tick"] for s in world["suppliers"])
    tot_pop = sum(z["population"] for z in world["zones"])
    supply_ratio = tot_cap / max(1.0, tot_pop * params["demand_per_customer"])
    is_scarcity = supply_ratio < 1.05
    server_max_dur = min(ticks_left, max(2, int(math.floor(params["playing_ticks"] * params["max_contract_fraction"]))))
    expiry_near = any(world["tick"] + 1 <= et <= world["tick"] + 2 for r in world.get("rivals", []) for et in r.get("expiry_waves", []))
    sups = sorted(world["suppliers"], key=lambda s: (s["price_per_unit"], -s["capacity_per_tick"]))

    needs = []
    for si, st in enumerate(my_stores):
        md, _ = _est_store_dem(st, st["rating"], zones_by_store[si], zone_spy_map, params)
        pipe = sum(c["quantity_per_tick"] for c in world["contracts"] if c["store_id"] == st["id"] and c["status"] in ("ACTIVE", "QUEUED") and c["end_tick"] >= world["tick"] + 2)
        need = min(int(math.ceil(md * 0.55)), st["shelf_capacity"]) - pipe
        need = min(need, int(st["shelf_capacity"] * 0.92) - st["inventory"] - pipe)
        if need >= 4:
            needs.append((si, need))

    if needs:
        if is_scarcity or expiry_near:
            durs = [server_max_dur, min(ticks_left, max(12, server_max_dur // 2))] if world["balance"] >= 60_000 else [min(server_max_dur, 15), min(server_max_dur, 10)]
        else:
            durs = [min(server_max_dur, 20), min(server_max_dur, 12)]
        for dur in durs:
            if dur < 2:
                continue
            min_dur = min(dur, 8) if ticks_left >= 15 else (min(dur, 5) if ticks_left >= 8 else 2)
            budget = world["balance"]
            actions, new_cs, tot_cost = [], [], 0
            for si, need in needs:
                st = my_stores[si]
                rem = need
                for sup in sups:
                    if rem <= 0 or budget <= 0:
                        break
                    free = sup["capacity_per_tick"] - sup["used_capacity"] - sup["queued_quantity"]
                    if free <= 0:
                        continue
                    cap_ratio = free / max(1, sup["capacity_per_tick"])
                    if world["tick"] <= 1 and sup["price_per_unit"] <= params["lowest_supplier_price"] + 1:
                        bump = 3 if is_scarcity else 2
                    elif is_scarcity:
                        bump = 3 if cap_ratio < 0.50 else 2
                    elif expiry_near:
                        bump = 1
                    else:
                        bump = 0
                    offer_p = sup["price_per_unit"] + bump
                    if offer_p * dur / max(1, dur - 1) >= params["reservation_price"] * 0.90:
                        continue
                    oq = min(rem, free)
                    d = dur
                    if oq * offer_p * d > budget and d > min_dur:
                        d = max(min_dur, min(d, budget // max(1, oq * offer_p)))
                    if oq * offer_p * d > budget:
                        oq = budget // max(1, offer_p * d)
                    if oq >= 1 and d >= 2 and oq * offer_p * d <= budget:
                        cost = oq * offer_p * d
                        budget -= cost
                        tot_cost += cost
                        rem -= oq
                        actions.append({"kind": "create", "store_id": st["id"], "supplier_id": sup["id"], "contract_id": 0, "qty_per_tick": oq, "offered_price": offer_p, "duration_ticks": d})
                        new_cs.append({"id": -len(actions), "store_id": st["id"], "supplier_id": sup["id"], "quantity_per_tick": oq, "offered_price": offer_p, "duration_ticks": d, "start_tick": world["tick"] + 1, "end_tick": world["tick"] + d, "status": "ACTIVE"})
            if actions:
                options.append((tot_cost, actions, new_cs))

    cancels = []
    for c in world["contracts"]:
        if c["status"] == "QUEUED":
            stuck_t = world["tick"] - (c["end_tick"] - c["duration_ticks"])
            rem_t = c["end_tick"] - world["tick"]
            do_c = ((rem_t <= 2 and world["balance"] < 15_000) or (stuck_t >= 2 and c["duration_ticks"] <= 15 and world["balance"] < 15_000)) if is_scarcity else (c["end_tick"] <= world["tick"] + 1 or (stuck_t >= 2 and c["duration_ticks"] <= 15))
            if do_c:
                cancels.append({"kind": "cancel", "store_id": c["store_id"], "supplier_id": c["supplier_id"], "contract_id": c["id"], "qty_per_tick": c["quantity_per_tick"], "offered_price": c["offered_price"], "duration_ticks": c["duration_ticks"]})
    if cancels:
        options.append((0, cancels, []))
    return options
