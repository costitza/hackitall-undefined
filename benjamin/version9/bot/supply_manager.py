"""Adaptive Supply Manager with per-supplier congestion learning, fair multi-store split, and Expiry-Wave Surfer."""

from __future__ import annotations

import contextlib
import logging
import math
import re
import threading
import time

from bot.api_client import GameAPI
from bot.world_state import WorldState

log = logging.getLogger("SupplyManager")


class SupplyManager:
    def __init__(self, api: GameAPI, world: WorldState, world_lock: threading.Lock | None = None):
        self.api = api
        self.world = world
        self.world_lock = world_lock
        self.learned_max_dur: int | None = None
        self._duration_probed = False
        self.cancelled_ids: set[int] = set()
        self.congested_until: dict[int, int] = {}
        self.supplier_bump: dict[int, int] = {}
        self.stuck_rate: dict[int, float] = {}
        self._outcome_seen: set[int] = set()
        self._optimistic_contracts: list[dict] = []
        self._insufficient_cooldown_until_tick: int = -1

    def _state_lock(self):
        return self.world_lock if self.world_lock is not None else contextlib.nullcontext()

    def _supply_demand_ratio(self) -> float:
        tot_cap = sum(int(s.get("capacityPerTick", 0) or 0) for s in self.world.suppliers)
        tot_pop = sum(int(z.get("population", 0) or 0) for z in self.world.zones.values())
        if tot_cap <= 0:
            return 1.0
        return tot_cap / max(1.0, tot_pop * self.world.demand_per_customer)

    def _estimate_store_demand(self, st: dict) -> float:
        sid = int(st["id"])
        rating = float(st.get("rating", 3.0))
        spy_by_z = {s["zone_id"]: s for s in self.world.spy_zones}
        dem = 0.0
        for z in self.world.zones.values():
            if sid not in z.get("storeIds", []):
                continue
            zid = int(z["id"])
            r_sum = spy_by_z[zid]["rival_rating_sum"] if zid in spy_by_z else max(0, len(z["storeIds"]) - 1) * 3.0
            tot_r = r_sum + rating
            if tot_r > 0:
                cus = z["population"] * (rating / tot_r)
                dem += cus * self.world.demand_per_customer
        if dem <= 0:
            dem = float(st.get("shelfCapacity", 300)) * 0.6
        return max(1.0, min(float(st.get("shelfCapacity", 300)), dem))

    def _active_and_queued_contracts(self, store_id: int) -> list[dict]:
        out = [
            c
            for c in self.world.contracts.values()
            if int(c.get("storeId", 0)) == store_id and str(c.get("status", "")).upper() in ("ACTIVE", "QUEUED")
        ]
        seen = {(int(c.get("quantityPerTick", 0)), int(c.get("endTick", 0))) for c in out}
        for oc in self._optimistic_contracts:
            if oc["storeId"] == store_id and (oc["quantityPerTick"], oc["endTick"]) not in seen:
                out.append(oc)
        return out

    def step(self):
        with self._state_lock():
            if self.world.phase == "FINISHED":
                return
            owned = self.world.my_stores()
            if not owned:
                return

            opt_ttl_ticks = 3 if self.world.measured_tick_interval_ms < 750.0 else 1
            self._optimistic_contracts = [
                oc for oc in self._optimistic_contracts if oc["_submitted_tick"] >= self.world.tick - opt_ttl_ticks
            ]
            ticks_left_pre = max(0, self.world.playing_ticks - self.world.tick)
            min_floor = max(100, int(self.world.lowest_supplier_price * 5))
            need_suppliers = (
                ticks_left_pre >= 3
                and self.world.balance >= min_floor
                and self.world.tick >= self._insufficient_cooldown_until_tick
            ) or not self.world.suppliers

            probe_args = None
            if not self._duration_probed and self.world.suppliers and self.world.tick <= 2:
                self._duration_probed = True
                if not self.world.playing_ticks_explicit:
                    probe_sup = min(self.world.suppliers, key=lambda s: s["pricePerUnit"])
                    probe_args = (probe_sup["id"], owned[0]["id"], probe_sup["pricePerUnit"])

        if need_suppliers and self.world.phase != "FINISHED":
            try:
                fresh_sup = self.api.get_suppliers()
                with self._state_lock():
                    self.world.suppliers = fresh_sup
            except Exception:
                pass

        if probe_args is not None and self.world.phase != "FINISHED":
            ok, err = self.api.create_contract(probe_args[0], probe_args[1], 1, probe_args[2], 1_000_000_000)
            if not ok and err:
                m = re.search(r"limit of (\d+) ticks", err)
                if m:
                    with self._state_lock():
                        max_dur = int(m.group(1))
                        self.learned_max_dur = max_dur
                        frac = max(0.01, float(self.world.max_contract_fraction or 0.1))
                        self.world.playing_ticks = max(self.world.playing_ticks, int(round(max_dur / frac)))

        cancel_candidates: list[tuple[int, dict]] = []
        with self._state_lock():
            if self.world.phase == "FINISHED":
                return
            supply_ratio = self._supply_demand_ratio()
            is_scarcity = supply_ratio < 0.85
            is_abundance = supply_ratio >= 1.05

            for cid, c in self.world.contracts.items():
                if cid in self._outcome_seen or (isinstance(cid, int) and cid < 0):
                    continue
                end_t = int(c.get("endTick") or 0)
                dur_t = int(c.get("durationTicks") or 1)
                sub_t = end_t - dur_t
                if self.world.tick < sub_t + 1:
                    continue
                self._outcome_seen.add(cid)
                sup_id = c.get("supplierId")
                if sup_id is not None:
                    sid_int = int(sup_id)
                    stuck = 1.0 if str(c.get("status", "")).upper() == "QUEUED" else 0.0
                    self.stuck_rate[sid_int] = 0.7 * self.stuck_rate.get(sid_int, 0.0) + 0.3 * stuck

            for cid, c in list(self.world.contracts.items()):
                if isinstance(cid, int) and cid < 0:
                    continue
                if str(c.get("status", "")).upper() != "QUEUED" or cid in self.cancelled_ids:
                    continue
                end_tick = int(c.get("endTick") or 0)
                dur_ticks = int(c.get("durationTicks") or 1)
                sub_tick = end_tick - dur_ticks
                stuck_ticks = self.world.tick - sub_tick
                rem_ticks_left = end_tick - self.world.tick

                if is_scarcity:
                    worth_keeping = dur_ticks >= 15 and rem_ticks_left >= dur_ticks * 0.70
                    should_cancel = (rem_ticks_left <= 2 and self.world.balance < 15_000) or (
                        stuck_ticks >= 2 and not worth_keeping and self.world.balance < 25_000
                    )
                else:
                    worth_keeping = dur_ticks >= 12 and rem_ticks_left >= dur_ticks * 0.75
                    should_cancel = end_tick <= self.world.tick + 1 or (stuck_ticks >= 2 and not worth_keeping)

                if should_cancel:
                    cancel_candidates.append((cid, c))

        for cid, c in cancel_candidates:
            if self.world.phase == "FINISHED":
                return
            if self.api.cancel_contract(cid):
                with self._state_lock():
                    self.cancelled_ids.add(cid)
                    end_tick = int(c.get("endTick") or 0)
                    dur_ticks = int(c.get("durationTicks") or 1)
                    sub_tick = end_tick - dur_ticks
                    rem_ticks = max(0, end_tick - max(self.world.tick, sub_tick))
                    c_qty = int(c.get("quantityPerTick") or c.get("qtyPerTick") or 0)
                    c_price = int(c.get("offeredPrice") or c.get("pricePerUnit") or 0)
                    if c_qty > 0 and c_price > 0 and rem_ticks > 0:
                        refund_pct = max(0.0, 1.0 - self.world.cancel_penalty_percent / 100.0)
                        self.world.balance += int(round(c_qty * c_price * rem_ticks * refund_pct))
                    sup_id = c.get("supplierId")
                    if sup_id is not None:
                        sid_int = int(sup_id)
                        self.congested_until[sid_int] = self.world.tick + 3
                        self.supplier_bump[sid_int] = min(4, self.supplier_bump.get(sid_int, 0) + 1)
                    self.world.contracts.pop(cid, None)
                    log.info(f"[TICK {self.world.tick}] Cancelled stuck QUEUED contract {cid} (sup={sup_id})")

        planned_orders: list[tuple[int, int, int, int]] = []
        with self._state_lock():
            if self.world.phase == "FINISHED":
                return
            ticks_left = max(0, self.world.playing_ticks - self.world.tick)
            if ticks_left < 3 or self.world.tick < self._insufficient_cooldown_until_tick:
                return

            owned = self.world.my_stores()
            if not owned:
                return

            server_max_dur = max(
                2,
                min(
                    ticks_left,
                    math.floor(self.world.playing_ticks * self.world.max_contract_fraction),
                ),
            )
            if self.learned_max_dur is not None:
                server_max_dur = min(server_max_dur, self.learned_max_dur)

            expiry_wave_near = any(
                self.world.tick + 1 <= et <= self.world.tick + 2
                for r in self.world.spy_rivals
                for et in r.get("expiry_waves", [])
            )

            demands = {int(st["id"]): self._estimate_store_demand(st) for st in owned}
            owned_sorted = sorted(owned, key=lambda s: demands[int(s["id"])], reverse=True)
            total_demand = max(1.0, sum(demands.values()))
            total_cash = self.world.balance
            live_contracts = sum(
                1 for c in self.world.contracts.values() if str(c.get("status", "")).upper() in ("ACTIVE", "QUEUED")
            )

            for st in owned_sorted:
                if live_contracts >= 220 or self.world.balance <= 0:
                    break
                sid = int(st["id"])
                shelf = int(st.get("shelfCapacity", 300))
                inv = int(st.get("inventory", 0))
                st_contracts = self._active_and_queued_contracts(sid)

                est_dem = demands[sid]
                pipe_t2 = sum(
                    int(c.get("quantityPerTick") or 0)
                    for c in st_contracts
                    if int(c.get("endTick") or 0) >= self.world.tick + 2
                )
                pipe_ongoing = sum(
                    int(c.get("quantityPerTick") or 0)
                    for c in st_contracts
                    if int(c.get("endTick") or 0) >= self.world.tick + 3
                )
                if inv <= shelf * 0.12:
                    buf = 1.18
                elif inv <= shelf * 0.25:
                    buf = 1.00
                else:
                    buf = 0.85
                target_rate = min(shelf, max(8, int(math.ceil(est_dem * 0.46 * buf))))
                shelf_cap_frac = 0.65 if is_scarcity else 0.45
                shelf_room = max(0, int(shelf * shelf_cap_frac) - inv - pipe_t2)
                need = min(target_rate - pipe_ongoing, shelf_room)

                if ticks_left <= 12:
                    dur = min(server_max_dur, max(2, ticks_left - 1))
                elif self.world.tick <= 3 or self.world.balance < 20_000:
                    # Short 3-5 tick startup contracts so a 5.5k-7k post-hub balance delivers immediately on tick 2
                    dur = min(server_max_dur, 3 if (self.world.tick <= 2 or self.world.balance < 12_000) else 5)
                elif is_scarcity or expiry_wave_near:
                    dur = server_max_dur if self.world.balance >= 60_000 else min(server_max_dur, 15)
                else:
                    dur = min(server_max_dur, 12 if self.world.balance >= 40_000 else 8)
                # Never sign a contract extending past the final playing tick (avoids 20% endgame value loss)
                dur = min(dur, max(2, ticks_left - 1))

                if ticks_left <= 12:
                    future_deliv = sum(
                        int(c.get("quantityPerTick") or 0)
                        * max(0, min(int(c.get("endTick") or 0), self.world.tick + ticks_left) - (self.world.tick + 1))
                        for c in st_contracts
                        if int(c.get("endTick") or 0) >= self.world.tick + 2
                    )
                    if ticks_left <= 6:
                        need = 0
                    else:
                        max_sell = max(0, int(est_dem * 0.42 * max(0, ticks_left - 2) - future_deliv - inv))
                        per_tick_cap = max(0, int(math.floor(max_sell / max(1, dur - 1))))
                        need = min(need, per_tick_cap)
                elif ticks_left <= 2 * server_max_dur:
                    future_deliv = sum(
                        int(c.get("quantityPerTick") or 0)
                        * max(0, min(int(c.get("endTick") or 0), self.world.tick + ticks_left) - (self.world.tick + 1))
                        for c in st_contracts
                        if int(c.get("endTick") or 0) >= self.world.tick + 2
                    )
                    max_sell = max(0, int(est_dem * 0.48 * max(0, ticks_left - 1) - future_deliv - inv))
                    per_tick_cap = max(0, int(math.floor(max_sell / max(1, dur - 1))))
                    need = min(need, per_tick_cap)

                if need < max(3, int(est_dem * 0.05)):
                    continue

                share = demands[sid] / total_demand
                store_budget = min(self.world.balance, int(round(total_cash * share)) if len(owned_sorted) > 1 else self.world.balance)

                planned_orders.append((sid, need, dur, store_budget))

        live_rtt = getattr(self.api, "last_rtt_ms", None)
        rtt_eff = max(15.0, float(live_rtt)) if isinstance(live_rtt, (int, float)) and live_rtt > 0 else 50.0
        tick_ms_eff = max(200.0, float(self.world.measured_tick_interval_ms or 1000.0))
        max_orders_submit = max(1, min(6, int(0.60 * tick_ms_eff / rtt_eff)))
        submit_budget_s = max(0.20, min(1.50, 0.60 * (tick_ms_eff / 1000.0)))
        submit_t0 = time.monotonic()
        submitted_count = 0
        self._abort_orders = False

        for sid, need, dur, store_budget in planned_orders:
            if (
                self._abort_orders
                or self.world.phase == "FINISHED"
                or submitted_count >= max_orders_submit
                or (submitted_count >= 1 and (time.monotonic() - submit_t0) > submit_budget_s)
            ):
                break
            spent, cnt = self._order_supply(
                sid,
                need,
                dur,
                max_cash=store_budget,
                is_scarcity=is_scarcity,
                is_abundance=is_abundance,
                expiry_wave_near=expiry_wave_near,
                ticks_left=ticks_left,
                max_submits=max_orders_submit - submitted_count,
            )
            submitted_count += cnt

    def _order_supply(
        self,
        store_id: int,
        qty: int,
        duration: int,
        max_cash: int,
        is_scarcity: bool,
        is_abundance: bool,
        expiry_wave_near: bool,
        ticks_left: int,
        max_submits: int = 4,
    ) -> tuple[int, int]:
        rem = qty
        total_spent = 0
        submitted = 0

        with self._state_lock():
            budget_left = min(self.world.balance, max_cash)
            candidates = []
            for sup in self.world.suppliers:
                sup_id = int(sup["id"])
                if self.congested_until.get(sup_id, 0) > self.world.tick:
                    continue
                free = int(sup["capacityPerTick"]) - int(sup.get("usedCapacity", 0)) - int(sup.get("queuedQuantity", 0))
                if free <= 0:
                    continue
                cap_ratio = free / max(1, int(sup["capacityPerTick"]))
                p_unit = int(sup["pricePerUnit"])

                if is_abundance and self.world.tick > 2:
                    bump = 0
                elif self.world.tick <= 1 and p_unit <= self.world.lowest_supplier_price + 1:
                    bump = 3 if is_scarcity else 2
                elif is_abundance:
                    bump = 0
                elif is_scarcity:
                    bump = 3 if cap_ratio < 0.50 else 2
                elif expiry_wave_near:
                    bump = 1
                else:
                    bump = 1 if cap_ratio < 0.60 else 0

                if not (is_abundance and self.world.tick > 2):
                    bump = min(4, max(bump, self.supplier_bump.get(sup_id, 0)))
                    s_rate = self.stuck_rate.get(sup_id, 0.0)
                    if not is_abundance and s_rate > 0.35 and bump < 4:
                        bump += 1
                else:
                    s_rate = self.stuck_rate.get(sup_id, 0.0)

                offer_p = p_unit + bump
                spread_risk = 1.0 + 0.25 * s_rate
                candidates.append((offer_p * spread_risk, offer_p, -free, sup, free))

            candidates.sort(key=lambda item: (item[0], item[2]))
            res_p = self.world.reservation_price

        min_dur = min(duration, 3 if (self.world.tick <= 3 or budget_left < 20_000) else (8 if ticks_left >= 15 else (5 if ticks_left >= 8 else 2)))

        for _, offer_p, _, sup, free in candidates:
            if rem <= 0 or budget_left <= 0 or submitted >= max_submits or self.world.phase == "FINISHED":
                break
            dur = duration
            eff_cost = offer_p * dur / max(1, dur - 1)
            if eff_cost >= res_p * 0.90:
                continue
            oq = min(rem, free)
            cost = oq * offer_p * dur
            if cost > budget_left and dur > min_dur:
                dur = max(min_dur, min(dur, int(budget_left // max(1, oq * offer_p))))
                cost = oq * offer_p * dur
            if cost > budget_left:
                oq = int(budget_left // max(1, offer_p * dur))
                cost = oq * offer_p * dur

            if cost <= budget_left and oq >= 1 and dur >= 2:
                ok, err = self.api.create_contract(sup["id"], store_id, oq, offer_p, dur)
                if ok:
                    submitted += 1
                    api_c = getattr(self.api, "last_created_contract", None)
                    with self._state_lock():
                        self.world.record_spend(cost)
                        self.world.record_optimistic_contract(
                            sup["id"], store_id, oq, offer_p, dur, api_contract=api_c
                        )
                        budget_left = min(budget_left - cost, self.world.balance)
                        total_spent += cost
                        sup["usedCapacity"] = int(sup.get("usedCapacity", 0)) + oq
                        rem -= oq
                        self._optimistic_contracts.append(
                            {
                                "id": -(len(self._optimistic_contracts) + 1),
                                "storeId": store_id,
                                "supplierId": sup["id"],
                                "quantityPerTick": oq,
                                "offeredPrice": offer_p,
                                "durationTicks": dur,
                                "startTick": self.world.tick + 1,
                                "endTick": self.world.tick + dur,
                                "status": "QUEUED",
                                "_submitted_tick": self.world.tick,
                            }
                        )
                        log.info(
                            f"[TICK {self.world.tick}] [CONTRACT] Store {store_id} <- {oq} u/tick x {dur}t @ {offer_p} (cash={self.world.balance})"
                        )
                else:
                    err_l = (err or "").lower()
                    if "wrong_phase" in err_l or "outside_game_map" in err_l:
                        with self._state_lock():
                            self.world.phase = "FINISHED"
                        self._abort_orders = True
                        break
                    if "game_reset" in err_l:
                        try:
                            gs = self.api.get_game_state()
                            with self._state_lock():
                                self.world.update_from_game_state(gs, self.api)
                        except Exception:
                            pass
                        self._abort_orders = True
                        break
                    if "insufficient" in err_l:
                        try:
                            me = self.api.get_me()
                            with self._state_lock():
                                if isinstance(me, dict) and "balance" in me:
                                    self.world.balance = int(me["balance"])
                                self._insufficient_cooldown_until_tick = self.world.tick + (
                                    3 if self.world.measured_tick_interval_ms < 750.0 else 1
                                )
                        except Exception:
                            pass
                        self._abort_orders = True
                        break
                    if "duration" in err_l or "cap" in err_l or "limit" in err_l:
                        with self._state_lock():
                            self.learned_max_dur = max(2, dur // 2)
                        break

        return total_spent, submitted
