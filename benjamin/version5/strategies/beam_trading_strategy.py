import logging
import math
import re
from typing import List, Tuple

from api_client import GameAPI
from bandit import EXP3Bandit
from fast_sim import (
    SimContract,
    SimParams,
    SimStoreState,
    SimZone,
    simulate_store_tick,
    store_net_worth,
)
from world_state import WorldState

log = logging.getLogger("BeamTradingStrategy")


class BeamTradingStrategy:
    """
    Version 5 Hybrid Strategy:
      1. FastSimulator + Beam Search (horizon H=5, beam width B=6, +-3 integer refinement)
      2. EXP3 Adversarial Bandit for online adaptation to rival pricing aggressiveness
      3. Newsvendor margin-scaled safety buffer + long-duration contracts (up to 20 ticks when cash-rich)
      4. Cash-first duration shortening (shorten duration before cutting qty when cash is tight)
      5. Congestion-aware supplier selection (queuedQuantity + spread penalty) & doomed QUEUED cancellation
    """

    def __init__(self, api: GameAPI, world: WorldState, horizon: int = 5, beam_width: int = 6):
        self.api = api
        self.world = world
        self.horizon = horizon
        self.beam_width = beam_width
        self.bandit = EXP3Bandit(arms=[-0.06, -0.02, 0.0, 0.02, 0.06], gamma=0.08)
        self.prev_net_worth: float | None = None
        self.learned_max_dur: int | None = None
        self._duration_probed: bool = False
        self.cancelled_ids: set[int] = set()
        self.congested_until: dict[int, int] = {}
        self.supplier_bump: dict[int, int] = {}
        self.prev_store_obs: dict[int, tuple[int, float, int]] = {}  # sid -> (inv, rating, price_set)
        self.observed_zone_avg: dict[int, float] = {}  # sid -> inferred competitor avg price
        self._optimistic_contracts: list[tuple[int, int, int, int, int, int]] = []

    def decide_and_act(self):
        owned = self.world.my_stores()
        if not owned:
            return

        # 1. Update EXP3 bandit with observed net-worth gain from previous tick.
        cur_nw = float(self.world.net_worth or self.world.balance)
        if self.prev_net_worth is not None and self.world.tick > 1:
            delta = cur_nw - self.prev_net_worth
            norm = 0.5 + math.tanh(delta / 2000.0) * 0.5
            self.bandit.update(norm)
        self.prev_net_worth = cur_nw

        _, rival_offset = self.bandit.select_arm()

        # Prune optimistic contracts after 1 tick.
        self._optimistic_contracts = [
            oc for oc in self._optimistic_contracts if oc[5] >= self.world.tick - 1
        ]

        # 2. Refresh live supplier capacities.
        try:
            self.world.suppliers = self.api.get_suppliers()
        except Exception:
            pass

        # 3. Cancel stuck/doomed QUEUED contracts after 1 tick in queue so cash isn't trapped.
        for cid, c in list(self.world.contracts.items()):
            if c.get("status") == "QUEUED" and cid not in self.cancelled_ids:
                end_tick = int(c.get("endTick") or 0)
                dur_ticks = int(c.get("durationTicks") or 1)
                submitted_tick = end_tick - dur_ticks
                if end_tick <= self.world.tick + 1 or (self.world.tick - submitted_tick) >= 1:
                    if self.api.cancel_contract(cid):
                        self.cancelled_ids.add(cid)
                        rem_ticks = max(0, end_tick - max(self.world.tick, submitted_tick))
                        c_qty = int(c.get("quantityPerTick") or c.get("qtyPerTick") or 0)
                        c_price = int(c.get("offeredPrice") or c.get("pricePerUnit") or 0)
                        if c_qty > 0 and c_price > 0 and rem_ticks > 0:
                            refund_pct = max(0.0, 1.0 - self.world.cancel_penalty_percent / 100.0)
                            self.world.balance += int(round(c_qty * c_price * rem_ticks * refund_pct))
                        sup_id = c.get("supplierId")
                        if sup_id is not None:
                            sid_int = int(sup_id)
                            self.congested_until[sid_int] = self.world.tick + 4
                            self.supplier_bump[sid_int] = min(3, self.supplier_bump.get(sid_int, 0) + 1)
                        self.world.contracts.pop(cid, None)
                        self._optimistic_contracts = [
                            oc for oc in self._optimistic_contracts
                            if not (oc[0] == c.get("storeId") and oc[1] == c_qty and oc[4] == end_tick)
                        ]
                        log.info(f"[TICK {self.world.tick}] Cancelled stuck QUEUED contract {cid}")

        # Probe server max contract duration once at start of PLAYING (costs $0, discovers total ticks).
        if not self._duration_probed and owned and self.world.suppliers and self.world.tick <= 2:
            self._duration_probed = True
            if not getattr(self.world, "playing_ticks_explicit", False):
                probe_sup = min(self.world.suppliers, key=lambda s: s["pricePerUnit"])
                ok, err = self.api.create_contract(
                    probe_sup["id"], owned[0]["id"], 1, probe_sup["pricePerUnit"], 1_000_000_000
                )
                if not ok and err:
                    m = re.search(r"limit of (\d+) ticks", err)
                    if m:
                        max_dur = int(m.group(1))
                        self.learned_max_dur = max_dur
                        frac = max(0.01, float(self.world.max_contract_fraction or 0.1))
                        est_ticks = max(self.world.playing_ticks, int(round(max_dur / frac)))
                        self.world.playing_ticks = est_ticks
                        log.info(f"Probed max contract duration={max_dur} -> estimated playingTicks={est_ticks}")

        # Safety net: never stall mid-game if server is still PLAYING past estimated playing_ticks.
        if (
            not getattr(self.world, "playing_ticks_explicit", False)
            and self.world.phase == "PLAYING"
            and self.world.tick >= self.world.playing_ticks - 2
        ):
            self.world.playing_ticks = self.world.tick + 15

        ticks_left = max(0, self.world.playing_ticks - self.world.tick)
        server_max_dur = max(
            1,
            min(
                self.world.playing_ticks,
                math.floor(self.world.playing_ticks * self.world.max_contract_fraction),
            ),
        )
        if self.learned_max_dur is not None:
            server_max_dur = min(server_max_dur, self.learned_max_dur)

        params = self._build_sim_params()
        cheapest_sup_price = int(self.world.lowest_supplier_price)

        for idx_st, st in enumerate(owned):
            sid = st["id"]
            self._observe_zone_avg(sid, st)
            zones = self._build_sim_zones(sid, st["rating"], rival_offset)
            sim_state = self._build_sim_store_state(st)

            best_price = self._beam_search_price(sim_state, zones, params, ticks_left)

            if best_price != st.get("price"):
                if self.api.set_price(sid, best_price):
                    st["price"] = best_price
                    log.info(
                        f"[TICK {self.world.tick}] Store '{st['name']}': price={best_price} | "
                        f"inv={st['inventory']}/{st['shelfCapacity']} | rating={st['rating']:.3f} | "
                        f"bandit_off={rival_offset:+.2f}"
                    )

            self.prev_store_obs[sid] = (
                int(st.get("inventory", 0)),
                float(st.get("rating", 3.0)),
                int(st.get("price", 0)),
            )

            if ticks_left >= 3:
                # Choose agile 8-tick duration early or when cash is tight; scale up to 20 ticks when cash-rich.
                max_pref_dur = 20 if self.world.balance >= 120_000 else (12 if self.world.balance >= 50_000 else 8)
                dur = min(server_max_dur, ticks_left, max_pref_dur)
                if dur >= 2:
                    order_qty = self._compute_supply_order(
                        sim_state, zones, params, best_price, ticks_left, dur, cheapest_sup_price
                    )
                    if order_qty >= 1:
                        stores_remaining = max(1, len(owned) - idx_st)
                        per_store_cash = self.world.balance // stores_remaining if stores_remaining > 1 else self.world.balance
                        self._order_supply(sid, order_qty, dur, max_cash=per_store_cash)

    def _build_sim_params(self) -> SimParams:
        return SimParams(
            reservation_price=max(2.0, self.world.reservation_price),
            lowest_supplier_price=max(1.0, self.world.lowest_supplier_price),
            demand_per_customer=self.world.demand_per_customer,
            fulfillment_target=self.world.fulfillment_target,
            fulfillment_reward_scale=self.world.fulfillment_reward_scale,
            stockout_penalty_scale=self.world.stockout_penalty_scale,
            rating_delta_scale=self.world.rating_delta_scale,
            rating_floor=self.world.rating_floor,
            rating_ceiling=self.world.rating_ceiling,
            cancel_penalty_percent=self.world.cancel_penalty_percent,
        )

    def _observe_zone_avg(self, sid: int, st: dict):
        prev = self.prev_store_obs.get(sid)
        if prev is None:
            return
        prev_inv, prev_r, prev_p = prev
        cur_inv = int(st.get("inventory", 0))
        cur_r = float(st.get("rating", 3.0))
        if prev_p <= 0 or prev_inv <= 0 or cur_inv == 0:
            return
        delta_r = cur_r - prev_r
        inferred = prev_p + (delta_r - 0.02) * 30.0
        if 5.0 < inferred < self.world.reservation_price:
            old = self.observed_zone_avg.get(sid)
            self.observed_zone_avg[sid] = inferred if old is None else (0.7 * old + 0.3 * inferred)

    def _build_sim_zones(self, store_id: int, my_rating: float, rival_offset: float) -> List[SimZone]:
        res_p = max(2.0, self.world.reservation_price)
        base_rival_price = (
            self.observed_zone_avg.get(store_id)
            or (
                max(
                    self.world.lowest_supplier_price + 1.0,
                    (res_p + self.world.lowest_supplier_price * 1.2) * 0.5,
                )
            )
        ) * (1.0 + rival_offset)

        sim_zones: List[SimZone] = []
        for z in self.world.zones.values():
            if store_id not in z.get("storeIds", []):
                continue
            z_stat = self.world.zone_stats.get(z["id"]) or self.world.zone_stats.get(z.get("name")) or {}
            rival_rating_sum = 0.0
            rival_count = 0
            observed_prices: List[float] = []
            for zs in z_stat.get("stores", []):
                if zs.get("storeId") == store_id:
                    continue
                if (zs.get("owner") or zs.get("ownerTeam")) is None:
                    continue
                r_rating = float(zs.get("rating") or 3.0)
                rival_rating_sum += r_rating
                rival_count += 1
                p = zs.get("price") or 0
                if p and p > 0:
                    observed_prices.append(float(p))

            if not z_stat:
                for s_id in z.get("storeIds", []):
                    if s_id != store_id and self.world.stores.get(s_id, {}).get("owner"):
                        rival_rating_sum += float(self.world.stores[s_id].get("rating", 3.0))
                        rival_count += 1
                # If owners aren't known yet on tick 1, assume ~85% of other zone stores are active rivals.
                if rival_count == 0 and len(z.get("storeIds", [])) > 1:
                    est_rivals = len(z["storeIds"]) - 1
                    rival_rating_sum = est_rivals * 3.0 * 0.85
                    rival_count = est_rivals

            rival_avg = (
                (sum(observed_prices) / len(observed_prices)) * (1.0 + rival_offset * 0.5)
                if observed_prices
                else base_rival_price
            )
            rival_avg = max(self.world.lowest_supplier_price + 1.0, min(res_p - 1.0, rival_avg))

            sim_zones.append(
                SimZone(
                    zone_id=z["id"],
                    population=float(z.get("population", 0)),
                    rival_rating_sum=rival_rating_sum,
                    rival_count=rival_count,
                    rival_avg_price=rival_avg,
                )
            )
        return sim_zones

    def _build_sim_store_state(self, st: dict) -> SimStoreState:
        sid = st["id"]
        contracts: List[SimContract] = []
        seen_signatures: set[tuple[int, int]] = set()
        for c in self.world.contracts.values():
            if c.get("storeId") != sid:
                continue
            status = c.get("status")
            if status not in ("ACTIVE", "QUEUED"):
                continue
            qty = int(c.get("quantityPerTick", 0))
            end_t = int(c.get("endTick", self.world.tick + 1))
            seen_signatures.add((qty, end_t))
            contracts.append(
                SimContract(
                    qty_per_tick=qty,
                    offered_price=int(c.get("offeredPrice", self.world.lowest_supplier_price)),
                    end_tick=end_t,
                    duration_ticks=int(c.get("durationTicks", 1)),
                    start_tick=c.get("startTick"),
                    status=status,
                )
            )
        for o_sid, o_qty, o_price, o_dur, o_end, _ in self._optimistic_contracts:
            if o_sid == sid and (o_qty, o_end) not in seen_signatures:
                contracts.append(
                    SimContract(
                        qty_per_tick=o_qty,
                        offered_price=o_price,
                        end_tick=o_end,
                        duration_ticks=o_dur,
                        status="QUEUED",
                    )
                )
        return SimStoreState(
            tick=self.world.tick,
            cash=float(self.world.balance),
            inventory=int(st.get("inventory", 0)),
            rating=float(st.get("rating", 3.0)),
            shelf_capacity=int(st.get("shelfCapacity", 200)),
            contracts=contracts,
        )

    def _candidate_prices(self, state: SimStoreState, zones: List[SimZone], params: SimParams) -> List[int]:
        min_p = max(1, int(math.ceil(params.lowest_supplier_price)) + 1)
        max_p = max(min_p, int(math.floor(params.reservation_price)) - 1)

        next_deliv = sum(
            c.qty_per_tick
            for c in state.contracts
            if c.status == "ACTIVE" and c.end_tick >= state.tick + 1
        )
        proj_inv = min(state.shelf_capacity, state.inventory + next_deliv)

        if proj_inv <= 0:
            return [max(min_p, int(math.ceil(params.reservation_price)))]

        max_dem = 0.0
        for z in zones:
            sum_r = z.rival_rating_sum + state.rating
            cus = round(z.population * (state.rating / sum_r)) if sum_r > 0 else 0
            max_dem += round(cus * params.demand_per_customer)
        if max_dem <= 0:
            max_dem = max(60.0, state.shelf_capacity * 0.85)

        p_rev = params.reservation_price * 0.5
        est_unit_cost = params.lowest_supplier_price * 1.15
        p_profit = (params.reservation_price + est_unit_cost) * 0.5
        cands = {
            min_p,
            int(round(p_rev * 0.72)),
            int(round(p_rev)),
            int(round(p_rev * 0.90)),
            int(round(p_profit * 0.92)),
            int(round(p_profit * 0.96)),
            int(round(p_profit)),
            int(round(p_profit * 1.04)),
        }
        if max_dem > 0:
            p_clear = params.reservation_price * max(0.0, 1.0 - (proj_inv / max_dem))
            cands.add(int(round(p_clear)))
            cands.add(int(round(p_clear * 0.95)))

        if zones:
            avg_rival = sum(z.rival_avg_price for z in zones) / len(zones)
            cands.add(int(round(avg_rival * 0.90)))
            cands.add(int(round(avg_rival)))

        valid = sorted({max(min_p, min(max_p, p)) for p in cands})
        return valid

    def _compute_supply_order(
        self,
        state: SimStoreState,
        zones: List[SimZone],
        params: SimParams,
        price_now: int,
        ticks_left: int,
        dur: int,
        sup_price: int,
    ) -> int:
        if ticks_left < 3 or dur < 2:
            return 0

        max_dem = 0.0
        for z in zones:
            sum_r = z.rival_rating_sum + state.rating
            cus = round(z.population * (state.rating / sum_r)) if sum_r > 0 else 0
            max_dem += round(cus * params.demand_per_customer)
        if max_dem <= 0:
            max_dem = max(60.0, state.shelf_capacity * 0.85)

        est_unit_cost = sup_price * dur / max(1, dur - 1)
        p_plan = max(price_now, int(round((params.reservation_price + est_unit_cost) * 0.5)))
        if p_plan >= params.reservation_price:
            p_plan = int(round((params.reservation_price + est_unit_cost) * 0.5))
        base_willing = round(max_dem * max(0.0, 1.0 - (p_plan / params.reservation_price)))

        # Newsvendor margin-scaled buffer: higher margin -> larger safety stock to prevent stockouts.
        margin_ratio = (p_plan - est_unit_cost) / max(1.0, est_unit_cost)
        buf = 1.0 + 0.22 * min(2.0, max(0.8, margin_ratio))
        if state.inventory < base_willing * 0.25:
            buf = max(buf, 1.38)
        target_rate = min(state.shelf_capacity, max(10, int(math.ceil(base_willing * buf))))

        next_deliv = sum(
            c.qty_per_tick for c in state.contracts if c.status == "ACTIVE" and c.end_tick >= state.tick + 1
        )
        stock_next = min(state.shelf_capacity, state.inventory + next_deliv)
        leftover = max(0, stock_next - base_willing)

        pipeline_t2 = sum(
            c.qty_per_tick
            for c in state.contracts
            if c.status in ("ACTIVE", "QUEUED") and c.end_tick >= state.tick + 2
        )
        needed = target_rate - pipeline_t2 - max(0, leftover - int(base_willing * 0.20))
        if needed < max(5, int(base_willing * 0.1)):
            return 0

        # Allow _order_supply to shorten duration if cash is tight instead of prematurely throttling qty here.
        affordable_min_dur = int(state.cash // max(1, (sup_price + 1) * 2))
        shelf_fill = 0.98 if state.inventory <= state.shelf_capacity * 0.05 else 0.92
        shelf_limit = max(0, int(state.shelf_capacity * shelf_fill) - stock_next - pipeline_t2)
        qty = max(0, min(needed, affordable_min_dur, shelf_limit))
        if ticks_left <= 2 * dur:
            future_deliv = sum(
                c.qty_per_tick * max(0, min(c.end_tick, state.tick + ticks_left) - (state.tick + 1))
                for c in state.contracts
                if c.status in ("ACTIVE", "QUEUED") and c.end_tick >= state.tick + 2
            )
            max_sellable = max(0, int(base_willing * max(0, ticks_left - 1) - future_deliv - leftover))
            qty = min(qty, max_sellable)
        return qty

    def _beam_search_price(
        self,
        initial: SimStoreState,
        zones: List[SimZone],
        params: SimParams,
        ticks_left: int,
    ) -> int:
        horizon = min(self.horizon, max(1, ticks_left))
        eval_params = SimParams(
            reservation_price=params.reservation_price,
            lowest_supplier_price=(
                params.lowest_supplier_price * 1.15 if ticks_left > 2 else params.lowest_supplier_price
            ),
            demand_per_customer=params.demand_per_customer,
            fulfillment_target=params.fulfillment_target,
            fulfillment_reward_scale=params.fulfillment_reward_scale,
            stockout_penalty_scale=params.stockout_penalty_scale,
            rating_delta_scale=params.rating_delta_scale,
            rating_floor=params.rating_floor,
            rating_ceiling=params.rating_ceiling,
            cancel_penalty_percent=params.cancel_penalty_percent,
        )

        max_dem_est = 0.0
        for z in zones:
            sum_r = z.rival_rating_sum + initial.rating
            cus = round(z.population * (initial.rating / sum_r)) if sum_r > 0 else 0
            max_dem_est += round(cus * params.demand_per_customer)
        rating_per_tick_val = max(400.0, (max_dem_est / max(1.0, initial.rating)) * 10.0)

        beam: List[Tuple[float, SimStoreState, int | None]] = [(0.0, initial, None)]

        for depth in range(horizon):
            next_beam: List[Tuple[float, SimStoreState, int | None]] = []
            for _, st, fp in beam:
                prices = self._candidate_prices(st, zones, params)
                if depth == 0 and len(prices) > 1:
                    coarse: List[Tuple[float, SimStoreState, int]] = []
                    for p in prices:
                        nxt = simulate_store_tick(st, zones, p, params)
                        nw = store_net_worth(nxt, eval_params)
                        rem_after = max(0, ticks_left - 1)
                        score = nw + (nxt.rating - initial.rating) * rem_after * rating_per_tick_val
                        coarse.append((score, nxt, p))
                    coarse.sort(key=lambda x: x[0], reverse=True)
                    best_p0 = coarse[0][2]
                    min_p, max_p = prices[0], prices[-1]
                    prices = sorted(set(prices) | set(range(max(min_p, best_p0 - 3), min(max_p, best_p0 + 4))))
                for p in prices:
                    nxt = simulate_store_tick(st, zones, p, params)
                    nw = store_net_worth(nxt, eval_params)
                    rem_after = max(0, ticks_left - (depth + 1))
                    rating_value = (nxt.rating - initial.rating) * rem_after * rating_per_tick_val
                    score = nw + rating_value
                    next_beam.append((score, nxt, p if fp is None else fp))

            next_beam.sort(key=lambda x: x[0], reverse=True)
            beam = next_beam[: self.beam_width]
            if not beam:
                break

        if not beam or beam[0][2] is None:
            return max(1, int(round(params.reservation_price * 0.5)))

        return int(beam[0][2])

    def _order_supply(self, store_id: int, qty: int, duration: int, max_cash: int | None = None):
        remaining_qty = qty
        budget_left = self.world.balance if max_cash is None else min(self.world.balance, max_cash)
        queued_mine: dict[int, int] = {}
        for c in self.world.contracts.values():
            if c.get("status") == "QUEUED" and int(c.get("contractId") or 0) not in self.cancelled_ids:
                sid_sup = c.get("supplierId")
                if sid_sup is not None:
                    queued_mine[int(sid_sup)] = queued_mine.get(int(sid_sup), 0) + int(
                        c.get("quantityPerTick") or c.get("qtyPerTick") or 0
                    )

        candidates = []
        for sup in self.world.suppliers:
            sup_id = sup["id"]
            if self.congested_until.get(sup_id, 0) > self.world.tick:
                continue
            free_cap = (
                sup["capacityPerTick"]
                - sup.get("usedCapacity", 0)
                - sup.get("queuedQuantity", 0)
            )
            if free_cap <= 0:
                continue
            cap_ratio = free_cap / max(1, sup["capacityPerTick"])
            bump = 0
            if sup["pricePerUnit"] <= self.world.lowest_supplier_price:
                bump = 2 if (self.world.tick <= 1 or cap_ratio < 0.6) else 1
            elif sup["pricePerUnit"] <= self.world.lowest_supplier_price + 1 and cap_ratio < 0.75:
                bump = 1
            elif cap_ratio < 0.4:
                bump = 2
            elif cap_ratio < 0.65:
                bump = 1
            bump = min(3, max(bump, self.supplier_bump.get(sup_id, 0)))
            offer_price = sup["pricePerUnit"] + bump
            mine_q = queued_mine.get(sup_id, 0)
            spread_risk = 1.0 + 0.15 * mine_q / max(1.0, free_cap + mine_q)
            candidates.append((offer_price * spread_risk, offer_price, -free_cap, sup, free_cap))

        candidates.sort(key=lambda item: (item[0], item[2]))
        for _, offer_price, _, sup, free_cap in candidates:
            if remaining_qty <= 0:
                break
            order_qty = min(remaining_qty, free_cap)
            dur = duration
            cost = order_qty * offer_price * dur

            # Shorten contract duration first when cash is tight, before cutting qty/tick.
            if cost > budget_left and dur > 2:
                dur = max(2, min(dur, int(budget_left // max(1, order_qty * offer_price))))
                cost = order_qty * offer_price * dur
            if cost > budget_left:
                order_qty = int(budget_left // max(1, offer_price * dur))
                cost = order_qty * offer_price * dur

            if cost <= budget_left and order_qty >= 1 and dur >= 2:
                ok, err = self.api.create_contract(sup["id"], store_id, order_qty, offer_price, dur)
                if ok:
                    self.world.balance -= cost
                    budget_left -= cost
                    sup["usedCapacity"] = sup.get("usedCapacity", 0) + order_qty
                    self._optimistic_contracts.append(
                        (store_id, order_qty, offer_price, dur, self.world.tick + dur, self.world.tick)
                    )
                    remaining_qty -= order_qty
                    log.info(
                        f"[CONTRACT] Store {store_id} <- {order_qty} u/tick x {dur} ticks "
                        f"@ {offer_price} (cost={cost}, cash={self.world.balance})"
                    )
                elif "duration" in err.lower() or "cap" in err.lower() or "limit" in err.lower():
                    self.learned_max_dur = max(2, dur // 2)
                    log.info(f"Adapted max contract duration to {self.learned_max_dur}")
                    break
