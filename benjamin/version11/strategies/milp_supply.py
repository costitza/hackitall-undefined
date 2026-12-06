from dataclasses import dataclass
import logging
import math
import time
from typing import Callable

try:
    import highspy
    import numpy as np

    _HIGHS_AVAILABLE = True
except ImportError:  # pragma: no cover - tested via monkeypatch
    highspy = None
    np = None
    _HIGHS_AVAILABLE = False

log = logging.getLogger("MilpSupplyPlanner")


@dataclass
class PlannedOrder:
    """Single new supplier contract decision to execute at t=0."""

    store_id: int
    supplier_id: int
    quantity_per_tick: int
    offered_price: int
    duration_ticks: int


@dataclass
class SupplyPlanResult:
    """Output of RecedingHorizonSupplyPlanner.plan()."""

    orders: list[PlannedOrder]
    planned_deliveries: dict[int, dict[int, int]]  # store_id -> {abs_tick: qty}
    planned_cash: list[float]
    used_fallback: bool = False
    status: str = "ok"
    solve_time_ms: float = 0.0
    committed_deliveries: dict[int, dict[int, int]] | None = None


def build_concave_price_segments(
    reservation_price: float,
    lowest_supplier_price: float,
    max_demand: float,
    num_segments: int = 5,
    p_low_override: float | None = None,
) -> tuple[list[float], list[float]]:
    """
    Build a 5-segment concave piecewise-linear approximation of revenue Rev(Q) = R*Q*(1 - Q/D)
    with decreasing marginal segment prices between 0.85*R and lowest_supplier_price + 1.

    Using secant slopes of Rev(Q) ensures sum_k(seg_price[k] * q[k]) equals true uniform-price
    revenue at breakpoints without needing binary variables.
    """
    r_val = max(2.0, float(reservation_price))
    p_high = 0.85 * r_val
    p_low = max(1.0, float(p_low_override if p_low_override is not None else (lowest_supplier_price + 1.0)))
    dem = max(0.0, float(max_demand))

    if dem <= 0.0:
        return [p_high] * num_segments, [0.0] * num_segments

    if p_high <= p_low + 0.5:
        # Compressed margin regime: linearly descending prices with small caps
        step = max(0.25, (p_high * 0.5) / max(1, num_segments - 1))
        prices = [max(1.0, p_high - k * step) for k in range(num_segments)]
        caps = [dem * 0.03 for _ in range(num_segments)]
        return prices, caps

    s_total = 1.0 - (p_low / r_val)
    # Normal regime: s_total > 0.30 allows exact u_1 = 0.15 => seg_price[0] = 0.85 * R
    if s_total > 0.305:
        u1 = 0.15
        denom = float(2 * num_segments - 3)  # 7.0 for num_segments == 5
        d_step = (s_total - 2.0 * u1) / denom
        u_pts = [0.0] + [u1 + k * d_step for k in range(num_segments)]
        prices = [r_val * (1.0 - (u_pts[k] + u_pts[k + 1])) for k in range(num_segments)]
        caps = [max(0.0, (u_pts[k + 1] - u_pts[k]) * dem) for k in range(num_segments)]
        return prices, caps

    # Tight margin where lowest_supplier_price + 1 >= 0.695 * R
    step = (p_high - p_low) / max(1, num_segments - 1)
    prices = [p_high - k * step for k in range(num_segments)]
    q_max = dem * max(0.02, 0.5 * s_total)
    caps = [q_max / num_segments for _ in range(num_segments)]
    return prices, caps


class RecedingHorizonSupplyPlanner:
    """
    Joint multi-store Receding-Horizon MILP supply planner powered by HiGHS (`highspy`).

    Plans procurement across all owned stores simultaneously over H = min(30, ticks_left)
    ticks, respecting supplier capacities (including expiry of existing ACTIVE contracts),
    store shelf capacities (zero overflow), per-tick cash-flow bounds, and end-of-game
    liquidation/cancellation values. Executes only t=0 decisions and passes the resulting
    planned delivery schedule to BeamSearch.
    """

    def __init__(
        self,
        time_limit: float = 0.04,
        cash_floor: float = 500.0,
        horizon_cap: int = 30,
        max_live_contracts: int = 220,
    ):
        self.time_limit = float(time_limit)
        self.cash_floor = float(cash_floor)
        self.horizon_cap = int(horizon_cap)
        self.max_live_contracts = int(max_live_contracts)

    def _create_highs(self):
        h = highspy.Highs()
        h.setOptionValue("output_flag", False)
        h.setOptionValue("threads", 1)
        h.setOptionValue("presolve", "off")
        h.setOptionValue("time_limit", self.time_limit)
        return h

    def _estimate_store_max_demand(self, world, st: dict) -> float:
        sid = st["id"]
        rating = float(st.get("rating", 3.0))
        dem = 0.0
        for z in world.zones.values():
            store_ids = z.get("storeIds", [])
            if sid not in store_ids:
                continue
            z_stat = world.zone_stats.get(z.get("id")) or world.zone_stats.get(z.get("name")) or {}
            sum_r = 0.0
            saw_self = False
            for zs in z_stat.get("stores", []):
                z_sid = zs.get("storeId") or zs.get("id")
                owner = zs.get("owner") or zs.get("ownerTeam")
                if z_sid == sid:
                    sum_r += rating
                    saw_self = True
                elif owner is not None:
                    sum_r += float(zs.get("rating", 3.0) or 3.0)
            if not z_stat.get("stores"):
                sum_r = rating
                saw_self = True
                for other_id in store_ids:
                    if other_id != sid and world.stores.get(other_id, {}).get("owner"):
                        sum_r += float(world.stores[other_id].get("rating", 3.0) or 3.0)
                if sum_r == rating and len(store_ids) > 1:
                    sum_r += (len(store_ids) - 1) * 3.0 * 0.85
            elif not saw_self:
                sum_r += rating

            if sum_r > 0:
                pop = float(z.get("population", 0) or 0)
                customers = round(pop * (rating / sum_r))
                dem += round(customers * float(world.demand_per_customer))

        if dem <= 0:
            shelf_cap = float(st.get("shelfCapacity", 200) or 200)
            return max(1.0, shelf_cap * 0.85)
        return dem

    def _collect_existing_pipelines(
        self,
        world,
        store_ids: set[int],
        horizon: int,
        optimistic_contracts: list[tuple] | None = None,
    ) -> tuple[
        dict[int, list[int]],
        dict[int, list[int]],
        dict[int, list[int]],
        int,
    ]:
        """
        Return:
          - existing_deliv[store_id][t] for t=0..horizon
          - our_active_sup[sup_id][t] for t=0..horizon
          - our_queued_sup[sup_id][t] for t=0..horizon
          - live_contract_count
        """
        cur_tick = int(world.tick)
        existing_deliv = {sid: [0] * (horizon + 1) for sid in store_ids}
        our_active_sup: dict[int, list[int]] = {}
        our_queued_sup: dict[int, list[int]] = {}
        live_count = 0
        seen_sigs: set[tuple[int, int, int]] = set()

        for c in world.contracts.values():
            status = c.get("status")
            if status not in ("ACTIVE", "QUEUED"):
                continue
            live_count += 1
            sid = c.get("storeId")
            sup_id = c.get("supplierId")
            qty = int(c.get("quantityPerTick") or c.get("qtyPerTick") or 0)
            end_t = int(c.get("endTick") or (cur_tick + 1))
            if qty <= 0:
                continue
            if sid is not None:
                seen_sigs.add((int(sid), qty, end_t))

            max_t = min(horizon, end_t - cur_tick)
            if status == "ACTIVE":
                if sid in existing_deliv and max_t >= 1:
                    arr = existing_deliv[sid]
                    for t in range(1, max_t + 1):
                        arr[t] += qty
                if sup_id is not None and max_t >= 1:
                    s_int = int(sup_id)
                    s_arr = our_active_sup.setdefault(s_int, [0] * (horizon + 1))
                    for t in range(1, max_t + 1):
                        s_arr[t] += qty
            elif status == "QUEUED" and end_t > cur_tick + 1:
                if sid in existing_deliv and max_t >= 2:
                    arr = existing_deliv[sid]
                    for t in range(2, max_t + 1):
                        arr[t] += qty
                if sup_id is not None and max_t >= 1:
                    s_int = int(sup_id)
                    s_arr = our_queued_sup.setdefault(s_int, [0] * (horizon + 1))
                    for t in range(1, max_t + 1):
                        s_arr[t] += qty

        for oc in optimistic_contracts or ():
            o_sid, o_qty, _, _, o_end = oc[:5]
            if o_qty <= 0 or (int(o_sid), int(o_qty), int(o_end)) in seen_sigs:
                continue
            live_count += 1
            max_t = min(horizon, int(o_end) - cur_tick)
            if o_sid in existing_deliv and max_t >= 2:
                arr = existing_deliv[o_sid]
                for t in range(2, max_t + 1):
                    arr[t] += int(o_qty)
            if len(oc) >= 7 and oc[6] is not None and max_t >= 1:
                s_int = int(oc[6])
                s_arr = our_queued_sup.setdefault(s_int, [0] * (horizon + 1))
                for t in range(1, max_t + 1):
                    s_arr[t] += int(o_qty)

        return existing_deliv, our_active_sup, our_queued_sup, live_count

    def _compute_supplier_profiles(
        self,
        world,
        horizon: int,
        our_active_sup: dict[int, list[int]],
        our_queued_sup: dict[int, list[int]],
        congested_until: dict[int, int] | None = None,
        supplier_bump: dict[int, int] | None = None,
        stuck_rate: dict[int, float] | None = None,
    ) -> list[dict]:
        supply_ratio = world.supply_demand_ratio()
        is_scarcity = supply_ratio < 1.05
        is_abundance = supply_ratio >= 1.25
        cur_tick = int(world.tick)
        congested = congested_until or {}
        bumps = supplier_bump or {}
        stucks = stuck_rate or {}

        flags = getattr(world, "flags", None)
        zero_bump_ab = bool(getattr(flags, "buy_abundance_zero_bump", True))

        sup_list = (
            list(world.suppliers.values())
            if isinstance(world.suppliers, dict)
            else list(world.suppliers)
        )

        profiles = []
        for sup in sup_list:
            sup_id = int(sup["id"])
            listed_price = int(sup["pricePerUnit"])
            total_cap = int(sup.get("capacityPerTick", 0) or 0)
            used_now = int(sup.get("usedCapacity", 0) or 0)
            queued_now = int(sup.get("queuedQuantity", 0) or 0)
            if total_cap <= 0:
                continue

            act_arr = our_active_sup.get(sup_id)
            que_arr = our_queued_sup.get(sup_id)
            act_1 = act_arr[1] if act_arr else 0
            que_1 = que_arr[1] if que_arr else 0

            rival_used = max(0, used_now - act_1)
            rival_queued = max(0, queued_now - que_1) if queued_now > 0 else 0

            free_cap = [0] * (horizon + 1)
            occ_1 = max(used_now + queued_now, rival_used + act_1 + que_1 + rival_queued)
            free_cap[1] = max(0, total_cap - occ_1)
            for t in range(2, horizon + 1):
                occ_t = rival_used + (act_arr[t] if act_arr else 0) + (que_arr[t] if que_arr else 0)
                free_cap[t] = max(0, total_cap - occ_t)

            if max(free_cap[1:]) <= 0:
                continue

            cap_ratio = free_cap[1] / max(1, total_cap)
            bump = 0
            if zero_bump_ab and is_abundance and cur_tick > 2:
                # Task 3.x: Strictly bump = 0 after tick 2 in abundance (>= 1.25)
                bump = 0
            elif cur_tick <= 2 and listed_price <= world.lowest_supplier_price + 2:
                bump = 3
            elif is_abundance:
                bump = min(2, bumps.get(sup_id, 0))
            elif is_scarcity:
                if listed_price <= world.lowest_supplier_price + 1:
                    bump = 3 if (cur_tick <= 2 or cap_ratio < 0.50) else 2
                elif cap_ratio < 0.50:
                    bump = 2
                else:
                    bump = 1
                bump = min(4, max(bump, bumps.get(sup_id, 0)))
            else:
                if listed_price <= world.lowest_supplier_price and cap_ratio < 0.6:
                    bump = 1
                elif cap_ratio < 0.4:
                    bump = 2
                elif cap_ratio < 0.65:
                    bump = 1
                bump = min(3, max(bump, bumps.get(sup_id, 0)))

            s_rate = stucks.get(sup_id, 0.0)
            max_bump = 2 if is_abundance else (4 if is_scarcity else 3)
            if not (zero_bump_ab and is_abundance and cur_tick > 2):
                if s_rate > 0.25 and bump < max_bump:
                    bump += 1
                if bump >= 4 and (listed_price + 4) * 1.1 >= world.reservation_price * 0.85:
                    bump = 3
                if cur_tick <= 2 and is_scarcity and (listed_price + bump) >= world.reservation_price * 0.80:
                    bump = max(0, min(bump, 3))

            blocked_until_rel = max(0, congested.get(sup_id, 0) - cur_tick)
            profiles.append(
                {
                    "id": sup_id,
                    "listed_price": listed_price,
                    "offered_price": listed_price + bump,
                    "free_cap": free_cap,
                    "blocked_until_rel": blocked_until_rel,
                }
            )

        profiles.sort(key=lambda p: (p["offered_price"], -p["free_cap"][1]))
        return profiles

    def _fallback_plan(
        self,
        world,
        owned: list[dict],
        existing_deliv: dict[int, list[int]],
        horizon: int,
        fallback_fn: Callable[[], SupplyPlanResult] | None,
        status: str,
        elapsed_ms: float,
    ) -> SupplyPlanResult:
        if fallback_fn is not None:
            res = fallback_fn()
            res.used_fallback = True
            res.status = status
            res.solve_time_ms = elapsed_ms
            return res

        cur_tick = int(world.tick)
        planned_deliv = {
            st["id"]: {cur_tick + t: existing_deliv[st["id"]][t] for t in range(1, horizon + 1)}
            for st in owned
        }
        return SupplyPlanResult(
            orders=[],
            planned_deliveries=planned_deliv,
            planned_cash=[float(world.balance)] * (horizon + 1),
            used_fallback=True,
            status=status,
            solve_time_ms=elapsed_ms,
        )

    def plan(
        self,
        world,
        owned_stores: list[dict] | None = None,
        store_max_demands: dict[int, float] | None = None,
        store_target_prices: dict[int, float] | None = None,
        server_max_dur: int | None = None,
        congested_until: dict[int, int] | None = None,
        supplier_bump: dict[int, int] | None = None,
        stuck_rate: dict[int, float] | None = None,
        optimistic_contracts: list[tuple] | None = None,
        live_contracts_count: int | None = None,
        cash_floor: float | None = None,
        fallback_fn: Callable[[], SupplyPlanResult] | None = None,
    ) -> SupplyPlanResult:
        t_start = time.perf_counter()
        owned = list(owned_stores) if owned_stores is not None else list(world.my_stores())
        if not owned:
            return SupplyPlanResult(orders=[], planned_deliveries={}, planned_cash=[float(world.balance)])

        cur_tick = int(world.tick)
        ticks_left = max(0, int(world.playing_ticks) - cur_tick)
        horizon = min(self.horizon_cap, ticks_left)
        store_ids = {int(st["id"]) for st in owned}

        existing_deliv, our_active_sup, our_queued_sup, detected_live = self._collect_existing_pipelines(
            world, store_ids, max(1, horizon), optimistic_contracts=optimistic_contracts
        )
        live_count = detected_live if live_contracts_count is None else live_contracts_count

        if horizon < 2 or ticks_left < 2:
            planned_deliv = {
                st["id"]: {cur_tick + t: existing_deliv[st["id"]][t] for t in range(1, horizon + 1)}
                for st in owned
            }
            return SupplyPlanResult(
                orders=[],
                planned_deliveries=planned_deliv,
                planned_cash=[float(world.balance)] * (horizon + 1),
                used_fallback=False,
                status="end_of_game",
                solve_time_ms=(time.perf_counter() - t_start) * 1000.0,
            )

        if not _HIGHS_AVAILABLE:
            return self._fallback_plan(
                world,
                owned,
                existing_deliv,
                horizon,
                fallback_fn,
                status="highspy_missing",
                elapsed_ms=(time.perf_counter() - t_start) * 1000.0,
            )

        if server_max_dur is None:
            server_max_dur = max(
                1,
                min(
                    int(world.playing_ticks),
                    math.floor(int(world.playing_ticks) * float(world.max_contract_fraction)),
                ),
            )
        if server_max_dur < 2:
            planned_deliv = {
                st["id"]: {cur_tick + t: existing_deliv[st["id"]][t] for t in range(1, horizon + 1)}
                for st in owned
            }
            return SupplyPlanResult(
                orders=[],
                planned_deliveries=planned_deliv,
                planned_cash=[float(world.balance)] * (horizon + 1),
                used_fallback=False,
                status="max_dur_below_2",
                solve_time_ms=(time.perf_counter() - t_start) * 1000.0,
            )

        min_dur = 5 if ticks_left >= 8 else 2
        is_scarcity_mode = world.supply_demand_ratio() < 1.05
        if ticks_left <= 22:
            exact_end = max(2, min(server_max_dur, ticks_left))
            durations = sorted({max(2, min(d, server_max_dur)) for d in (min_dur, min(10, exact_end), exact_end)})
        elif cur_tick <= 2 and ticks_left > 22:
            # Startup ticks 0-2: use short 3-5 tick contracts regardless of cash so we never lock 95% cash in a
            # large 10t queued contract that stalls and cancels at -20% penalty (live R6 finding).
            durations = sorted({max(2, min(d, server_max_dur)) for d in (3, min_dur)})
        elif is_scarcity_mode and world.balance >= 25_000:
            # Allow 10t top-ups alongside 20t/server_max_dur in scarcity to avoid locking small top-ups for 20t
            durations = sorted({max(2, min(d, server_max_dur)) for d in (10, 20, server_max_dur)})
        elif cur_tick <= 6 and world.balance < 30_000:
            durations = sorted({max(2, min(d, server_max_dur)) for d in (3, min_dur, 10)})
        elif world.balance < 45_000:
            durations = sorted({max(2, min(d, server_max_dur)) for d in (min_dur, 10, server_max_dur)})
        else:
            durations = sorted({max(2, min(d, server_max_dur)) for d in (min_dur, 15, server_max_dur)})

        sup_profiles = self._compute_supplier_profiles(
            world,
            horizon,
            our_active_sup,
            our_queued_sup,
            congested_until=congested_until,
            supplier_bump=supplier_bump,
            stuck_rate=stuck_rate,
        )
        if not sup_profiles:
            planned_deliv = {
                st["id"]: {cur_tick + t: existing_deliv[st["id"]][t] for t in range(1, horizon + 1)}
                for st in owned
            }
            return SupplyPlanResult(
                orders=[],
                planned_deliveries=planned_deliv,
                planned_cash=[float(world.balance)] * (horizon + 1),
                used_fallback=False,
                status="no_supplier_capacity",
                solve_time_ms=(time.perf_counter() - t_start) * 1000.0,
            )

        try:
            res = self._solve_lp_and_round(
                world=world,
                owned=owned,
                horizon=horizon,
                durations=durations,
                sup_profiles=sup_profiles,
                existing_deliv=existing_deliv,
                store_max_demands=store_max_demands,
                store_target_prices=store_target_prices,
                live_count=live_count,
                cash_floor=self.cash_floor if cash_floor is None else float(cash_floor),
                t_start=t_start,
            )
        except Exception as exc:
            log.warning(f"MILP solver error, falling back to v8 supply: {exc}")
            res = None

        if res is None:
            return self._fallback_plan(
                world,
                owned,
                existing_deliv,
                horizon,
                fallback_fn,
                status="solver_fallback",
                elapsed_ms=(time.perf_counter() - t_start) * 1000.0,
            )
        return res

    def _solve_lp_and_round(
        self,
        world,
        owned: list[dict],
        horizon: int,
        durations: list[int],
        sup_profiles: list[dict],
        existing_deliv: dict[int, list[int]],
        store_max_demands: dict[int, float] | None,
        store_target_prices: dict[int, float] | None,
        live_count: int,
        cash_floor: float,
        t_start: float,
    ) -> SupplyPlanResult | None:
        S = len(owned)
        H = horizon
        SUP = len(sup_profiles)
        K = 2

        cur_tick = int(world.tick)
        initial_cash = float(world.balance)
        eff_cash_floor = min(cash_floor, initial_cash) if initial_cash >= 0 else initial_cash
        res_price = max(2.0, float(world.reservation_price))
        lowest_sup = max(1.0, float(world.lowest_supplier_price))
        cancel_refund_rate = max(0.0, 1.0 - float(world.cancel_penalty_percent) / 100.0)
        overflow_penalty = max(1000.0, 10.0 * res_price)

        shelf_caps = [max(1.0, float(st.get("shelfCapacity", 200) or 200)) for st in owned]
        init_invs = [max(0.0, float(st.get("inventory", 0) or 0)) for st in owned]
        store_ids = [int(st["id"]) for st in owned]

        ticks_left = max(0, int(world.playing_ticks) - cur_tick)
        sup_cap_tot = sum(max(0, int(p["free_cap"][1])) for p in sup_profiles)
        weighted_sup_p = (
            sum(float(p["offered_price"]) * max(0, int(p["free_cap"][1])) for p in sup_profiles) / sup_cap_tot
            if sup_cap_tot > 0
            else lowest_sup
        )
        # Rolling mid-game terminal inventory retains ~97% replacement value for balanced safety stock.
        term_inv_val = lowest_sup if ticks_left <= H else max(lowest_sup, weighted_sup_p * 0.97)

        seg_prices_all: list[list[float]] = []
        seg_caps_all: list[list[float]] = []
        store_dems_list: list[float] = []
        for idx, st in enumerate(owned):
            sid = store_ids[idx]
            max_dem = (
                float(store_max_demands[sid])
                if (store_max_demands and sid in store_max_demands)
                else self._estimate_store_max_demand(world, st)
            )
            store_dems_list.append(max_dem)
            if store_target_prices and sid in store_target_prices:
                p_tgt = float(store_target_prices[sid])
            else:
                p_tgt = (res_price + weighted_sup_p) * 0.5
            p_tgt = max(lowest_sup + 2.0, min(0.85 * res_price, p_tgt))

            q_tgt = min(shelf_caps[idx], max_dem * max(0.05, 1.0 - p_tgt / res_price))
            p_disc = max(lowest_sup + 2.0, p_tgt * 0.90)
            q_disc_tot = min(shelf_caps[idx], max_dem * max(0.0, 1.0 - p_disc / res_price))
            cur_rat_st = float(st.get("rating", 3.0) or 3.0)
            if ticks_left <= 22 or (cur_rat_st >= 4.65 and init_invs[idx] >= 0.25 * shelf_caps[idx]):
                q_disc = 0.0
            else:
                q_disc = max(0.0, min(q_tgt * 0.08, q_disc_tot - q_tgt))

            seg_prices_all.append([p_tgt, p_disc])
            seg_caps_all.append([q_tgt, q_disc])

        # Row layout:
        #   r_cash0 (1 row)
        #   r_cash  (H rows, t=1..H)
        #   r_bal   (S * H rows)
        #   r_ovf   (S * H rows)
        #   r_buf   (S * H rows, safety-stock soft floor)
        #   r_sup   (SUP * H rows)
        flags = getattr(world, "flags", None)
        adaptive_safety = bool(getattr(flags, "buy_adaptive_safety_stock", True))
        analytic_rv = bool(getattr(flags, "pricing_analytic_rating_value", True))

        tot_sup_cap_all = sum(
            int(s.get("capacityPerTick", 0) or 0)
            for s in (world.suppliers.values() if isinstance(world.suppliers, dict) else world.suppliers)
        )
        free_sup_ratio = (sup_cap_tot / max(1.0, float(tot_sup_cap_all))) if tot_sup_cap_all > 0 else 0.0
        fill_ema_map = getattr(world, "store_fulfillment_ema", {}) or {}

        buf_targets = []
        for i in range(S):
            if ticks_left <= 12:
                buf_targets.append(0.0)
                continue
            sid_i = store_ids[i]
            fill_i = float(fill_ema_map.get(sid_i, 0.90))
            if adaptive_safety and fill_i >= 0.96 and free_sup_ratio >= 0.25:
                # Task 3.x: Leaner safety stock when fulfillment ~1.0 & suppliers have free capacity
                shelf_buf_frac = 0.10
                dem_buf_frac = 0.25
            else:
                shelf_buf_frac = 0.22
                dem_buf_frac = 0.50
            bt = (
                min(shelf_buf_frac * shelf_caps[i], dem_buf_frac * seg_caps_all[i][0])
                * max(0.0, min(1.0, 1.0 - max(0.0, init_invs[i] - 0.35 * shelf_caps[i]) / max(1.0, 0.35 * shelf_caps[i])))
            )
            buf_targets.append(bt)
        short_penalty = max(2.0, 0.25 * max(1.0, res_price - weighted_sup_p))

        r_cash0 = 0
        r_cash = 1
        r_bal = 1 + H
        r_ovf = r_bal + S * H
        r_buf = r_ovf + S * H
        r_sup = r_buf + S * H
        n_rows = r_sup + SUP * H

        cols_start = [0]
        rows: list[int] = []
        vals: list[float] = []
        col_cost: list[float] = []
        col_lb: list[float] = []
        col_ub: list[float] = []

        # 1. q[s, t_idx, k] — target-price revenue in r_cash, rating-growth shadow value in objective
        margin_span = max(0.0, res_price - weighted_sup_p)
        for s_idx in range(S):
            bal_base = r_bal + s_idx * H
            sp = seg_prices_all[s_idx]
            sc = seg_caps_all[s_idx]
            cur_rat = float(owned[s_idx].get("rating", 3.0) or 3.0)
            dem_tie = 0.05 * (store_dems_list[s_idx] / (store_dems_list[s_idx] + 100.0))
            if analytic_rv:
                # Task 2.3: Analytic dCustomers/dr rating bonus (0 if capacity-bound or near 5.0)
                is_cap_bound_s = (sc[0] >= shelf_caps[s_idx] - 1e-3)
                if ticks_left <= 12 or is_cap_bound_s or cur_rat >= 4.999:
                    rating_bonus = dem_tie
                else:
                    sid_s = store_ids[s_idx]
                    d_cust_dr = 0.0
                    for z in world.zones.values():
                        s_ids = z.get("storeIds", [])
                        if sid_s not in s_ids:
                            continue
                        z_stat = world.zone_stats.get(z.get("id")) or world.zone_stats.get(z.get("name")) or {}
                        rival_r_sum = 0.0
                        for zs in z_stat.get("stores", []):
                            z_sid = zs.get("storeId") or zs.get("id")
                            owner = zs.get("owner") or zs.get("ownerTeam")
                            if z_sid != sid_s and owner is not None:
                                rival_r_sum += float(zs.get("rating", 3.0) or 3.0)
                        if not z_stat.get("stores"):
                            for other_id in s_ids:
                                if other_id != sid_s and world.stores.get(other_id, {}).get("owner"):
                                    rival_r_sum += float(world.stores[other_id].get("rating", 3.0) or 3.0)
                            if rival_r_sum == 0.0 and len(s_ids) > 1:
                                rival_r_sum = (len(s_ids) - 1) * 3.0 * 0.85
                        sum_r = cur_rat + rival_r_sum
                        if sum_r > 0 and rival_r_sum > 0:
                            d_cust_dr += float(z.get("population", 0) or 0) * rival_r_sum / (sum_r * sum_r)
                    ticks_eff = min(float(max(0, ticks_left - H)), max(0.0, (5.0 - cur_rat) / 0.006))
                    p_t = sp[0]
                    unit_marg_t = max(0.0, p_t - weighted_sup_p) * max(0.0, 1.0 - p_t / res_price)
                    val_per_r = d_cust_dr * float(world.demand_per_customer) * unit_marg_t * ticks_eff
                    dr_per_unit = float(getattr(world, "fulfillment_reward_scale", 0.02)) / max(1.0, sc[0])
                    rating_bonus = min(8.0, max(0.0, dr_per_unit * val_per_r)) + dem_tie
            else:
                rat_gain_factor = min(1.2, max(0.0, (4.85 - cur_rat) / 1.85)) if ticks_left > 12 else 0.0
                rating_bonus = min(8.0, 0.20 * margin_span) * rat_gain_factor + dem_tie
            for t_idx in range(H):
                rc = r_cash + t_idx
                rb = bal_base + t_idx
                for k in range(K):
                    col_cost.append(rating_bonus if k == 0 else dem_tie)
                    col_lb.append(0.0)
                    col_ub.append(sc[k])
                    rows.append(rc)
                    rows.append(rb)
                    vals.append(-sp[k])
                    vals.append(1.0)
                    cols_start.append(len(rows))

        # 2. inv[s, t_idx]
        inv_col_base = len(col_cost)
        for s_idx in range(S):
            bal_base = r_bal + s_idx * H
            ovf_base = r_ovf + s_idx * H
            buf_base = r_buf + s_idx * H
            scap = shelf_caps[s_idx]
            for t_idx in range(H):
                # Tiny holding cost for t_idx < H-1 prevents hoarding 500/600 on one shelf;
                # terminal inventory keeps term_inv_val.
                inv_val = term_inv_val if t_idx == H - 1 else -0.02
                col_cost.append(inv_val)
                col_lb.append(0.0)
                col_ub.append(scap)
                rows.append(bal_base + t_idx)
                vals.append(1.0)
                rows.append(buf_base + t_idx)
                vals.append(1.0)
                if t_idx + 1 < H:
                    rows.append(bal_base + t_idx + 1)
                    vals.append(-1.0)
                    rows.append(ovf_base + t_idx + 1)
                    vals.append(1.0)
                cols_start.append(len(rows))

        # 2b. short[s, t_idx] (safety-stock shortfall slack)
        for s_idx in range(S):
            buf_base = r_buf + s_idx * H
            bt = buf_targets[s_idx]
            for t_idx in range(H):
                col_cost.append(-short_penalty)
                col_lb.append(0.0)
                col_ub.append(bt if (1 <= t_idx < H - 1 and bt > 0.0) else 0.0)
                rows.append(buf_base + t_idx)
                vals.append(1.0)
                cols_start.append(len(rows))

        # 3. ovf[s, t_idx]
        for s_idx in range(S):
            bal_base = r_bal + s_idx * H
            ovf_base = r_ovf + s_idx * H
            for t_idx in range(H):
                col_cost.append(-overflow_penalty)
                col_lb.append(0.0)
                col_ub.append(highspy.kHighsInf)
                rows.append(bal_base + t_idx)
                rows.append(ovf_base + t_idx)
                vals.append(1.0)
                vals.append(-1.0)
                cols_start.append(len(rows))

        # 4. x[s, u, dur, tau] for tau in 0..H-2
        x_meta: list[tuple[int, int, int, int, int]] = []  # (col_idx, s_idx, u_idx, dur, tau)
        for s_idx in range(S):
            bal_base = r_bal + s_idx * H
            ovf_base = r_ovf + s_idx * H
            scap = shelf_caps[s_idx]
            for u_idx, sup in enumerate(sup_profiles):
                sup_base = r_sup + u_idx * H
                p_u = float(sup["offered_price"])
                free_cap = sup["free_cap"]
                blocked_rel = sup["blocked_until_rel"]
                for dur in durations:
                    c_cost = p_u * dur
                    for tau in range(H - 1):
                        if tau < blocked_rel:
                            continue
                        cap_act = free_cap[tau + 1]
                        if cap_act <= 0:
                            continue
                        col_idx = len(col_cost)
                        x_meta.append((col_idx, s_idx, u_idx, dur, tau))

                        end_t = H if tau + dur >= H else tau + dur
                        n_deliv = max(0, end_t - (tau + 1))
                        n_cap = end_t - tau

                        rows.append(r_cash0 if tau == 0 else r_cash + tau - 1)
                        vals.append(c_cost)
                        if n_deliv > 0:
                            d_start = tau + 1
                            rows.extend(range(bal_base + d_start, bal_base + end_t))
                            vals.extend([-1.0] * n_deliv)
                            rows.extend(range(ovf_base + d_start, ovf_base + end_t))
                            vals.extend([1.0] * n_deliv)
                        rows.extend(range(sup_base + tau, sup_base + end_t))
                        vals.extend([1.0] * n_cap)

                        term_rem = (tau + dur - H) if (tau + dur > H) else 0
                        eff_refund = cancel_refund_rate if ticks_left > H else (cancel_refund_rate * 0.85)
                        # Slight preference for acting at tau=0 rather than procrastinating to tau>=1
                        tau_bias = -0.02 * tau
                        col_cost.append(term_rem * p_u * eff_refund + tau_bias)
                        col_lb.append(0.0)
                        col_ub.append(float(min(scap, cap_act)))
                        cols_start.append(len(rows))

        # 5. cash[t] for t=0..H
        cash_col_base = len(col_cost)
        for t in range(H + 1):
            col_cost.append(1.0 if t == H else 0.0)
            col_lb.append(eff_cash_floor)
            col_ub.append(highspy.kHighsInf)
            if t == 0:
                rows.append(r_cash0)
                vals.append(1.0)
                rows.append(r_cash)
                vals.append(-1.0)
            else:
                rows.append(r_cash + t - 1)
                vals.append(1.0)
                if t < H:
                    rows.append(r_cash + t)
                    vals.append(-1.0)
            cols_start.append(len(rows))

        rl = np.zeros(n_rows, dtype=np.float64)
        ru = np.zeros(n_rows, dtype=np.float64)
        rl[r_cash0] = initial_cash
        ru[r_cash0] = initial_cash

        for s_idx, sid in enumerate(store_ids):
            ex_arr = existing_deliv[sid]
            bal_base = r_bal + s_idx * H
            ovf_base = r_ovf + s_idx * H
            buf_base = r_buf + s_idx * H
            scap = shelf_caps[s_idx]
            inv0 = init_invs[s_idx]
            bt = buf_targets[s_idx]

            rl[bal_base] = inv0 + ex_arr[1]
            ru[bal_base] = inv0 + ex_arr[1]
            rl[ovf_base] = -highspy.kHighsInf
            ru[ovf_base] = scap - inv0 - ex_arr[1]
            rl[buf_base] = -highspy.kHighsInf
            ru[buf_base] = highspy.kHighsInf

            for t_idx in range(1, H):
                t = t_idx + 1
                rl[bal_base + t_idx] = float(ex_arr[t])
                ru[bal_base + t_idx] = float(ex_arr[t])
                rl[ovf_base + t_idx] = -highspy.kHighsInf
                ru[ovf_base + t_idx] = scap - float(ex_arr[t])
                rl[buf_base + t_idx] = bt if (t_idx < H - 1 and bt > 0.0) else -highspy.kHighsInf
                ru[buf_base + t_idx] = highspy.kHighsInf

        split_sup_cap = None
        if (
            cur_tick <= 1
            and world.supply_demand_ratio() < 1.05
            and len(sup_profiles) >= 2
            and sum(p["free_cap"][1] for p in sup_profiles) >= sum(shelf_caps) * 0.8
        ):
            split_sup_cap = max(20, int(math.ceil(sum(shelf_caps) * 0.55)))

        for u_idx, sup in enumerate(sup_profiles):
            sup_base = r_sup + u_idx * H
            free_cap = sup["free_cap"]
            for t_idx in range(H):
                rl[sup_base + t_idx] = -highspy.kHighsInf
                cap_bound = free_cap[t_idx + 1]
                if split_sup_cap is not None and t_idx == 0:
                    cap_bound = min(cap_bound, split_sup_cap)
                ru[sup_base + t_idx] = float(cap_bound)

        lp = highspy.HighsLp()
        lp.num_col_ = len(col_cost)
        lp.num_row_ = n_rows
        lp.sense_ = highspy.ObjSense.kMaximize
        lp.col_cost_ = np.array(col_cost, dtype=np.float64)
        lp.col_lower_ = np.array(col_lb, dtype=np.float64)
        lp.col_upper_ = np.array(col_ub, dtype=np.float64)
        lp.row_lower_ = rl
        lp.row_upper_ = ru
        lp.a_matrix_.format_ = highspy.MatrixFormat.kColwise
        lp.a_matrix_.start_ = np.array(cols_start, dtype=np.int32)
        lp.a_matrix_.index_ = np.array(rows, dtype=np.int32)
        lp.a_matrix_.value_ = np.array(vals, dtype=np.float64)

        # Fresh Highs instance per solve ensures HiGHS internal runtime does not accumulate across calls.
        h = self._create_highs()
        h.passModel(lp)
        h.run()

        elapsed_ms = (time.perf_counter() - t_start) * 1000.0
        if h.getModelStatus() != highspy.HighsModelStatus.kOptimal:
            return None

        col_val = h.getSolution().col_value
        if not col_val or len(col_val) < len(col_cost):
            return None

        lp_cash = [float(col_val[cash_col_base + t]) for t in range(H + 1)]
        min_lp_cash = min(lp_cash)

        # Separate LP future deliveries (tau >= 1) and t=0 continuous decisions
        future_lp_deliv = [[0.0] * (H + 1) for _ in range(S)]
        # Aggregate t=0 LP decisions by (s_idx, u_idx) -> pick dominant duration when split
        t0_by_su: dict[tuple[int, int], list[tuple[int, float]]] = {}
        lp_t0_spend = 0.0

        for col_idx, s_idx, u_idx, dur, tau in x_meta:
            val = float(col_val[col_idx])
            if val <= 1e-6:
                continue
            if tau == 0:
                p_u = sup_profiles[u_idx]["offered_price"]
                lp_t0_spend += val * p_u * dur
                t0_by_su.setdefault((s_idx, u_idx), []).append((dur, val))
            else:
                end_t = H if tau + dur >= H else tau + dur
                arr = future_lp_deliv[s_idx]
                for t in range(tau + 2, end_t + 1):
                    arr[t] += val

        max_t0_spend = max(0.0, initial_cash - eff_cash_floor)
        max_extra_spend = max(0.0, min_lp_cash - eff_cash_floor)

        t0_cands = []
        for (s_idx, u_idx), dur_vals in t0_by_su.items():
            tot_val = sum(v for _, v in dur_vals)
            if tot_val < 0.35:
                continue
            if len(dur_vals) == 1:
                dur, val = dur_vals[0]
                t0_cands.append((s_idx, u_idx, dur, val))
            else:
                # Consolidate split durations into the dominant duration ONLY if it doesn't blow up upfront cost
                p_u = sup_profiles[u_idx]["offered_price"]
                orig_cost = sum(v * p_u * d for d, v in dur_vals)
                best_dur, _ = max(dur_vals, key=lambda dv: dv[1])
                consol_cost = tot_val * p_u * best_dur
                if consol_cost <= orig_cost * 1.05 and consol_cost <= max_t0_spend:
                    t0_cands.append((s_idx, u_idx, best_dur, tot_val))
                else:
                    for dur, val in sorted(dur_vals, key=lambda dv: dv[0]):
                        if val >= 0.35:
                            t0_cands.append((s_idx, u_idx, dur, val))

        # Feasible integer rounding for t=0 orders
        # Start with floor (strictly clamped to remaining cash budget), then greedily round up remainders.
        qty_ints: dict[tuple[int, int, int], int] = {}
        sup_used_t0 = [0] * SUP
        store_deliv_t0 = [[0] * (H + 1) for _ in range(S)]
        actual_t0_spend = 0.0

        frac_list = []
        for s_idx, u_idx, dur, val in t0_cands:
            p_u = sup_profiles[u_idx]["offered_price"]
            unit_cost = max(1, p_u * dur)
            max_aff = int(max(0.0, max_t0_spend - actual_t0_spend) // unit_cost)
            q_floor = min(int(math.floor(val + 1e-9)), max_aff)
            frac = max(0.0, val - q_floor)
            key = (s_idx, u_idx, dur)
            qty_ints[key] = qty_ints.get(key, 0) + q_floor
            if q_floor > 0:
                actual_t0_spend += q_floor * unit_cost
                sup_used_t0[u_idx] += q_floor
                end_t = min(H, dur)
                for t in range(2, end_t + 1):
                    store_deliv_t0[s_idx][t] += q_floor
            if frac >= 0.35:
                # Prioritize higher demand/margin store & larger fractional part
                frac_list.append((frac, seg_caps_all[s_idx][0], -p_u, s_idx, u_idx, dur))

        frac_list.sort(reverse=True)

        for _, _, _, s_idx, u_idx, dur in frac_list:
            p_u = sup_profiles[u_idx]["offered_price"]
            unit_cost = p_u * dur
            if actual_t0_spend + unit_cost > max_t0_spend + 1e-6:
                continue
            if actual_t0_spend + unit_cost - lp_t0_spend > max_extra_spend + 1e-6:
                continue
            end_t = min(H, dur)
            free_cap = sup_profiles[u_idx]["free_cap"]
            if any(sup_used_t0[u_idx] + 1 > free_cap[t] for t in range(1, end_t + 1)):
                continue

            sid = store_ids[s_idx]
            scap = shelf_caps[s_idx]
            ex_arr = existing_deliv[sid]
            # Verify shelf capacity across t=2..end_t
            can_fit = True
            for t in range(2, end_t + 1):
                inv_prev = init_invs[s_idx] if t == 1 else float(col_val[inv_col_base + s_idx * H + (t - 2)])
                tot_at_t = inv_prev + ex_arr[t] + store_deliv_t0[s_idx][t] + 1 + future_lp_deliv[s_idx][t]
                if tot_at_t > scap + 1e-5 or (ex_arr[t] + store_deliv_t0[s_idx][t] + 1) > scap:
                    can_fit = False
                    break
            if not can_fit:
                continue

            key = (s_idx, u_idx, dur)
            qty_ints[key] = qty_ints.get(key, 0) + 1
            actual_t0_spend += unit_cost
            sup_used_t0[u_idx] += 1
            for t in range(2, end_t + 1):
                store_deliv_t0[s_idx][t] += 1

        # Build final filtered PlannedOrder list (qty >= 1, profitable, within contract limit)
        raw_orders: list[tuple[float, PlannedOrder, int]] = []
        for (s_idx, u_idx, dur), q_int in qty_ints.items():
            if q_int < 1:
                continue
            # Avoid micro <= 5 u/tick churn spam on stores that already have stock or active next-tick deliveries
            avail_stock_s = init_invs[s_idx] + existing_deliv[store_ids[s_idx]][1]
            if ticks_left > 15 and avail_stock_s > 0.15 * shelf_caps[s_idx] and (
                (q_int <= 5 and (q_int * dur < 30 or seg_caps_all[s_idx][0] >= 25.0))
                or (q_int * dur < 20)
            ):
                continue
            p_u = sup_profiles[u_idx]["offered_price"]
            eff_deliv_cost = p_u * dur / max(1, dur - 1)
            if eff_deliv_cost >= res_price * 0.95:
                continue
            score = q_int * max(1.0, res_price - eff_deliv_cost)
            raw_orders.append(
                (
                    score,
                    PlannedOrder(
                        store_id=store_ids[s_idx],
                        supplier_id=sup_profiles[u_idx]["id"],
                        quantity_per_tick=q_int,
                        offered_price=int(p_u),
                        duration_ticks=int(dur),
                    ),
                    s_idx,
                )
            )

        slots_avail = max(0, self.max_live_contracts - live_count)
        max_per_tick = min(slots_avail, 4) if ticks_left > 12 else slots_avail
        if len(raw_orders) > max_per_tick:
            raw_orders.sort(key=lambda item: item[0], reverse=True)
            raw_orders = raw_orders[:max_per_tick]

        orders = [item[1] for item in raw_orders]

        # Recompute exact t=0 accepted deliveries and cash trajectory
        final_t0_deliv = [[0] * (H + 1) for _ in range(S)]
        final_t0_spend = 0.0
        for _, ord_obj, s_idx in raw_orders:
            final_t0_spend += ord_obj.quantity_per_tick * ord_obj.offered_price * ord_obj.duration_ticks
            end_t = min(H, ord_obj.duration_ticks)
            for t in range(2, end_t + 1):
                final_t0_deliv[s_idx][t] += ord_obj.quantity_per_tick

        spend_delta = final_t0_spend - lp_t0_spend
        planned_cash = [max(0.0, c - spend_delta) for c in lp_cash]
        planned_cash[0] = max(0.0, initial_cash - final_t0_spend)

        planned_deliveries: dict[int, dict[int, int]] = {}
        committed_deliveries: dict[int, dict[int, int]] = {}
        for s_idx, sid in enumerate(store_ids):
            scap_int = int(shelf_caps[s_idx])
            ex_arr = existing_deliv[sid]
            s_map: dict[int, int] = {}
            c_map: dict[int, int] = {}
            for t in range(1, H + 1):
                c_tot = ex_arr[t] + final_t0_deliv[s_idx][t]
                c_map[cur_tick + t] = min(scap_int, max(0, c_tot))
                tot = c_tot + int(round(future_lp_deliv[s_idx][t]))
                s_map[cur_tick + t] = min(scap_int, max(0, tot))
            planned_deliveries[sid] = s_map
            committed_deliveries[sid] = c_map

        return SupplyPlanResult(
            orders=orders,
            planned_deliveries=planned_deliveries,
            planned_cash=planned_cash,
            used_fallback=False,
            status="optimal",
            solve_time_ms=elapsed_ms,
            committed_deliveries=committed_deliveries,
        )
