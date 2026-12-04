import logging
import math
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
        self.bandit = EXP3Bandit(arms=[-0.15, -0.07, 0.0, 0.07, 0.15])
        self.prev_net_worth: float | None = None
        self.learned_max_dur: int | None = None
        self.cancelled_ids: set[int] = set()
        self.congested_until: dict[int, int] = {}
        self.prev_store_obs: dict[int, tuple[int, float, int]] = {}  # sid -> (inv, rating, price_set)
        self.observed_zone_avg: dict[int, float] = {}  # sid -> inferred competitor avg price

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
                        sup_id = c.get("supplierId")
                        if sup_id is not None:
                            self.congested_until[int(sup_id)] = self.world.tick + 4
                        self.world.contracts.pop(cid, None)
                        log.info(f"[TICK {self.world.tick}] Cancelled stuck QUEUED contract {cid}")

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

            best_price, best_qty = self._beam_search(
                sim_state, zones, params, ticks_left, server_max_dur, cheapest_sup_price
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

            if best_qty >= 1 and ticks_left >= 3:
                dur = min(server_max_dur, ticks_left)
                if dur >= 2:
                    self._order_supply(sid, best_qty, dur)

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
            obs_avg * (1.0 + rival_offset * 0.5)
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
        for c in self.world.contracts.values():
            if c.get("storeId") != sid:
                continue
            status = c.get("status")
            if status not in ("ACTIVE", "QUEUED"):
                continue
            contracts.append(
                SimContract(
                    qty_per_tick=int(c.get("quantityPerTick", 0)),
                    offered_price=int(c.get("offeredPrice", self.world.lowest_supplier_price)),
                    end_tick=int(c.get("endTick", self.world.tick + 1)),
                    duration_ticks=int(c.get("durationTicks", 1)),
                    start_tick=c.get("startTick"),
                    status=status,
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

        p_rev = params.reservation_price * 0.5
        # Effective unit cost with 5-tick contract activating after 1 tick (~1.25x unit price).
        est_unit_cost = params.lowest_supplier_price * 1.25
        p_profit = (params.reservation_price + est_unit_cost) * 0.5
        cands = {
            int(round(p_rev)),
            int(round(p_rev * 0.90)),
            int(round(p_profit * 0.92)),
            int(round(p_profit)),
            int(round(p_profit * 1.08)),
            int(round(p_profit * 1.18)),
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

    def _candidate_orders(
        self, state: SimStoreState, zones: List[SimZone], params: SimParams, ticks_left: int, max_dur: int, sup_price: int
    ) -> List[int]:
        if ticks_left < 3 or max_dur < 2:
            return [0]

        next_deliv = sum(
            c.qty_per_tick for c in state.contracts if c.status == "ACTIVE" and c.end_tick >= state.tick + 1
        )
        if state.inventory + next_deliv >= int(state.shelf_capacity * 0.88):
            return [0]

        pipeline_t2 = sum(
            c.qty_per_tick
            for c in state.contracts
            if c.status in ("ACTIVE", "QUEUED") and c.end_tick >= state.tick + 2
        )

        max_dem = 0.0
        for z in zones:
            sum_r = z.rival_rating_sum + state.rating
            cus = round(z.population * (state.rating / sum_r)) if sum_r > 0 else 0
            max_dem += round(cus * params.demand_per_customer)

        target_rate = max(10, int(round(max_dem * 0.52)))
        needed = max(0, target_rate - pipeline_t2)
        if needed == 0:
            return [0]

        dur = min(max_dur, ticks_left)
        affordable_max = int(state.cash // max(1, sup_price * dur))
        shelf_cap_limit = max(0, state.shelf_capacity - state.inventory)
        cap = min(affordable_max, shelf_cap_limit)

        raw = {0, min(cap, needed), min(cap, max(1, needed // 2)), min(cap, int(needed * 1.25))}
        return sorted({q for q in raw if q >= 0})

    def _beam_search(
        self,
        initial: SimStoreState,
        zones: List[SimZone],
        params: SimParams,
        ticks_left: int,
        max_dur: int,
        sup_price: int,
    ) -> Tuple[int, int]:
        horizon = min(self.horizon, max(1, ticks_left))
        dur = min(max_dur, max(2, ticks_left))

        # Beam entries: (score, sim_state, first_price, first_qty)
        beam: List[Tuple[float, SimStoreState, int | None, int | None]] = [(0.0, initial, None, None)]

        for depth in range(horizon):
            next_beam: List[Tuple[float, SimStoreState, int | None, int | None]] = []
            for _, st, fp, fq in beam:
                prices = self._candidate_prices(st, zones, params)
                orders = (
                    self._candidate_orders(st, zones, params, ticks_left - depth, max_dur, sup_price)
                    if depth == 0
                    else [0]
                )
                for p in prices:
                    for q in orders:
                        new_c = None
                        if q > 0:
                            new_c = SimContract(
                                qty_per_tick=q,
                                offered_price=sup_price,
                                end_tick=st.tick + dur,
                                duration_ticks=dur,
                                status="QUEUED",
                            )
                        nxt = simulate_store_tick(st, zones, p, params, new_contract=new_c)
                        nw = store_net_worth(nxt, params)
                        # Value rating compounding beyond the rollout horizon.
                        rem_after = max(0, ticks_left - (depth + 1))
                        rating_value = (nxt.rating - initial.rating) * rem_after * 150.0
                        score = nw + rating_value
                        next_beam.append((score, nxt, p if fp is None else fp, q if fq is None else fq))

            next_beam.sort(key=lambda x: x[0], reverse=True)
            if depth == 0:
                # Preserve diversity across initial order quantities q so contracts
                # (which pay upfront and only deliver starting at depth=1) are not
                # prematurely pruned at depth=0 before their deliveries occur.
                by_q: dict[int | None, list] = {}
                for item in next_beam:
                    by_q.setdefault(item[3], [])
                    if len(by_q[item[3]]) < 2:
                        by_q[item[3]].append(item)
                diversified = [it for grp in by_q.values() for it in grp]
                diversified.sort(key=lambda x: x[0], reverse=True)
                beam = diversified[: max(self.beam_width, len(by_q) * 2)]
            else:
                beam = next_beam[: self.beam_width]
            if not beam:
                break

        if not beam or beam[0][2] is None:
            fallback_p = max(1, int(round(params.reservation_price * 0.5)))
            return fallback_p, 0

        return int(beam[0][2]), int(beam[0][3] or 0)

    def _order_supply(self, store_id: int, qty: int, duration: int):
        remaining_qty = qty
        for sup in sorted(self.world.suppliers, key=lambda s: s["pricePerUnit"]):
            if remaining_qty <= 0:
                break
            if self.congested_until.get(sup["id"], 0) > self.world.tick:
                continue
            free_cap = sup["capacityPerTick"] - sup.get("usedCapacity", 0)
            if free_cap <= 0:
                continue

            order_qty = min(remaining_qty, free_cap)
            cap_ratio = free_cap / max(1, sup["capacityPerTick"])
            # Offer +1 on the cheapest supplier or tight capacity to win queue priority.
            bump = 1 if (sup["pricePerUnit"] <= self.world.lowest_supplier_price or cap_ratio < 0.4) else 0
            offer_price = sup["pricePerUnit"] + bump
            dur = min(duration, 2) if offer_price > self.world.lowest_supplier_price + 2 else duration
            cost = order_qty * offer_price * dur

            if cost <= self.world.balance and order_qty >= 1 and dur >= 2:
                ok, err = self.api.create_contract(sup["id"], store_id, order_qty, offer_price, dur)
                if ok:
                    self.world.balance -= cost
                    sup["usedCapacity"] = sup.get("usedCapacity", 0) + order_qty
                    remaining_qty -= order_qty
                    log.info(
                        f"[CONTRACT] Store {store_id} <- {order_qty} u/tick x {dur} ticks "
                        f"@ {offer_price} (cost={cost}, cash={self.world.balance})"
                    )
                elif "duration" in err.lower() or "cap" in err.lower() or "limit" in err.lower():
                    self.learned_max_dur = max(2, dur // 2)
                    log.info(f"Adapted max contract duration to {self.learned_max_dur}")
                    break
