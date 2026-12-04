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
    Hybrid strategy combining:
      1. FastSimulator (exact multi-tick server physics)
      2. Beam Search (horizon H=5, beam width B=6) for joint (price, supply) optimization
      3. EXP3 Adversarial Bandit for online adaptation to rival pricing aggressiveness
      4. Doomed QUEUED contract cancellation for 80% refund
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
        # Optimistic local contract records to prevent double-ordering before SSE ContractsEvent arrives.
        # Each entry: (store_id, qty_per_tick, offered_price, duration_ticks, end_tick, submitted_tick)
        self._optimistic_contracts: list[tuple[int, int, int, int, int, int]] = []

    def decide_and_act(self):
        owned = self.world.my_stores()
        if not owned:
            return

        # 1. Update EXP3 bandit with observed net-worth gain from previous tick.
        cur_nw = float(self.world.net_worth or self.world.balance)
        if self.prev_net_worth is not None and self.world.tick > 1:
            delta = cur_nw - self.prev_net_worth
            # Normalize delta around typical per-tick store profit (~1500) into [0, 1].
            norm = 0.5 + math.tanh(delta / 2000.0) * 0.5
            self.bandit.update(norm)
        self.prev_net_worth = cur_nw

        # Select rival-aggressiveness arm for this tick.
        _, rival_offset = self.bandit.select_arm()

        # Prune optimistic contracts after 1 tick (by tick+2 ContractsEvent has caught up).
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

        for st in owned:
            sid = st["id"]
            self._observe_zone_avg(sid, st)
            zones = self._build_sim_zones(sid, st["rating"], rival_offset)
            sim_state = self._build_sim_store_state(st)

            best_price = self._beam_search_price(
                sim_state, zones, params, ticks_left
            )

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
                dur = min(server_max_dur, ticks_left, 8)
                if dur >= 2:
                    order_qty = self._compute_supply_order(
                        sim_state, zones, params, best_price, ticks_left, dur, cheapest_sup_price
                    )
                    if order_qty >= 1:
                        self._order_supply(sid, order_qty, dur)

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
        if not prev:
            return
        inv_prev, r0, p = prev
        inv_now = int(st.get("inventory", 0))
        r1 = float(st.get("rating", 3.0))
        if p <= 0 or inv_now <= 0 or not (self.world.rating_floor < r1 < self.world.rating_ceiling):
            return
        # When inv_now > 0, fulfillment was 100% -> known fulfillment adjustment.
        fulfil = (1.0 - self.world.fulfillment_target) * self.world.fulfillment_reward_scale
        adj = (r1 - r0) - fulfil
        if abs(adj) > 1e-7 and self.world.rating_delta_scale > 0:
            ratio = adj / self.world.rating_delta_scale
            if ratio < 0.9:
                avg = p / (1.0 - ratio)
                old = self.observed_zone_avg.get(sid)
                self.observed_zone_avg[sid] = avg if old is None else (0.6 * old + 0.4 * avg)

    def _build_sim_zones(self, store_id: int, my_rating: float, rival_offset: float) -> List[SimZone]:
        res_p = max(2.0, self.world.reservation_price)
        obs_avg = self.observed_zone_avg.get(store_id)
        base_rival_price = (
            obs_avg * (1.0 + rival_offset * 0.25)
            if obs_avg
            else max(
                self.world.lowest_supplier_price + 1.0,
                min(res_p - 1.0, (res_p * 0.65) * (1.0 + rival_offset)),
            )
        )

        sim_zones: List[SimZone] = []
        for z_id, z in self.world.zones.items():
            if store_id not in z.get("storeIds", []):
                continue

            z_stat = self.world.zone_stats.get(z_id) or self.world.zone_stats.get(z.get("name"))
            rival_rating_sum = 0.0
            rival_count = 0
            observed_prices: List[float] = []

            if z_stat and z_stat.get("stores"):
                for zs in z_stat["stores"]:
                    z_sid = zs.get("storeId") or zs.get("id")
                    owner = zs.get("ownerTeam") or zs.get("owner")
                    if not owner or z_sid == store_id:
                        continue
                    rival_count += 1
                    rival_rating_sum += float(zs.get("rating", 3.0))
                    p = zs.get("price") or 0
                    if p > 0:
                        observed_prices.append(float(p))
            else:
                n_rivals = max(0, len(z.get("storeIds", [])) - 1)
                rival_count = n_rivals
                rival_rating_sum = n_rivals * 3.0

            rival_avg = (
                (sum(observed_prices) / len(observed_prices)) * (1.0 + rival_offset * 0.5)
                if observed_prices
                else base_rival_price
            )

            sim_zones.append(
                SimZone(
                    zone_id=int(z_id),
                    population=int(z.get("population", 0)),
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

        # Next-tick deliveries happen BEFORE shopping.
        next_deliv = sum(
            c.qty_per_tick
            for c in state.contracts
            if c.status == "ACTIVE" and c.end_tick >= state.tick + 1
        )
        proj_inv = min(state.shelf_capacity, state.inventory + next_deliv)

        if proj_inv <= 0:
            # Price at reservation_price so willingDemand == 0, avoiding stockout penalty.
            return [max(min_p, int(math.ceil(params.reservation_price)))]

        # Estimate maxDemand at current rating.
        max_dem = 0.0
        for z in zones:
            sum_r = z.rival_rating_sum + state.rating
            cus = round(z.population * (state.rating / sum_r)) if sum_r > 0 else 0
            max_dem += round(cus * params.demand_per_customer)
        if max_dem <= 0:
            # Fallback on tick 1 before zone-stats arrive: estimate from shelf capacity.
            max_dem = max(60.0, state.shelf_capacity * 0.85)

        p_rev = params.reservation_price * 0.5
        # Effective unit cost with 5-tick contract activating after 1 tick (~1.25x unit price).
        est_unit_cost = params.lowest_supplier_price * 1.25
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
            # Exact stock-clearing price so willingDemand ≈ proj_inv.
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
            # Fallback on tick 1 before zone-stats arrive: estimate from shelf capacity.
            max_dem = max(60.0, state.shelf_capacity * 0.85)

        est_unit_cost = sup_price * 1.25
        p_plan = max(price_now, int(round((params.reservation_price + est_unit_cost) * 0.5)))
        if p_plan >= params.reservation_price:
            p_plan = int(round((params.reservation_price + est_unit_cost) * 0.5))
        base_willing = round(max_dem * max(0.0, 1.0 - (p_plan / params.reservation_price)))
        # Keep a 20% buffer above base demand (35% when recovering from low/zero stock).
        buf = 1.35 if state.inventory < base_willing * 0.25 else 1.20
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

        affordable_max = int(state.cash // max(1, (sup_price + 1) * dur))
        shelf_fill = 0.98 if state.inventory <= state.shelf_capacity * 0.05 else 0.92
        shelf_limit = max(0, int(state.shelf_capacity * shelf_fill) - stock_next - pipeline_t2)
        qty = max(0, min(needed, affordable_max, shelf_limit))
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
        # During mid-game, unsold stock is worth replacement cost (~1.25x lowest supplier),
        # not lowest_supplier_price; at endgame (ticks_left <= 2), value drops toward floor.
        eval_params = SimParams(
            reservation_price=params.reservation_price,
            lowest_supplier_price=(
                params.lowest_supplier_price * 1.25 if ticks_left > 2 else params.lowest_supplier_price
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

        # Estimate marginal value of +1.0 rating per remaining tick.
        max_dem_est = 0.0
        for z in zones:
            sum_r = z.rival_rating_sum + initial.rating
            cus = round(z.population * (initial.rating / sum_r)) if sum_r > 0 else 0
            max_dem_est += round(cus * params.demand_per_customer)
        # Value of +1.0 rating per tick ≈ (customers/rating) * 0.5 * margin (~20).
        rating_per_tick_val = max(400.0, (max_dem_est / max(1.0, initial.rating)) * 10.0)

        # Beam entries: (score, sim_state, first_price)
        beam: List[Tuple[float, SimStoreState, int | None]] = [(0.0, initial, None)]

        for depth in range(horizon):
            next_beam: List[Tuple[float, SimStoreState, int | None]] = []
            for _, st, fp in beam:
                prices = self._candidate_prices(st, zones, params)
                if depth == 0 and len(prices) > 1:
                    # Evaluate coarse candidates first, then refine +-3 around the top depth-0 price.
                    coarse: List[Tuple[float, SimStoreState, int]] = []
                    for p in prices:
                        nxt = simulate_store_tick(st, zones, p, params)
                        nw = store_net_worth(nxt, eval_params)
                        rem_after = max(0, ticks_left - 1)
                        score = nw + (nxt.rating - initial.rating) * rem_after * rating_per_tick_val
                        coarse.append((score, nxt, p))
                    coarse.sort(key=lambda x: x[0], reverse=True)
                    best_p0 = coarse[0][2]
                    min_p = prices[0]
                    max_p = prices[-1]
                    refined = set(prices) | set(range(max(min_p, best_p0 - 3), min(max_p, best_p0 + 4)))
                    prices = sorted(refined)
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

    def _order_supply(self, store_id: int, qty: int, duration: int):
        remaining_qty = qty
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

            if cost <= self.world.balance and order_qty >= 1 and dur >= 2:
                ok, err = self.api.create_contract(sup["id"], store_id, order_qty, offer_price, dur)
                if ok:
                    self.world.balance -= cost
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
