"""Bot 2 — „Rechinul de Supply”: contractele cu furnizorii.

Corecturi și optimizări față de ideea inițială:
- Pipelining fără pauze și fără livrări duble: un contract semnat după tick-ul N livrează la N+2…endTick.
  Botul verifică acoperirea pentru tick-ul N+2 și comandă exact golul -> contractul nou se semnează
  când cel vechi mai are 1 livrare (nu 2), deci livrările se înlănțuie perfect.
- Supralicitare +1 doar la furnizorii ieftini; dacă un contract rămâne în coadă, prima +1 crește pentru
  acel furnizor (până la premium_max) și contractul blocat se anulează imediat: la QUEUED primești 80%
  înapoi, iar dacă îl lași, fiecare tick de așteptare pierde 1/D din livrări (20–25%) — anularea e mai ieftină.
- Durata: maximă permisă; spre final contractul se termină la T+1 (încă ACTIVE la final => 80% din
  valoarea rămasă intră în scor), ceea ce e mai ieftin pe unitate decât să se termine fix la T.
  Ultimul contract util se semnează la T−2 (nu există „Horizon Gate” fix de 3 tick-uri).
- Cantitatea: vânzările estimate la prețul de echilibru × (1 + buffer) − stocul rămas − ce vine deja;
  plafonată la raft (ce depășește raftul se aruncă, dar se plătește).
- Se comandă doar dacă prețul de vânzare acoperă costul pe unitate livrată (D/(D−1) × ofertă).
"""
from __future__ import annotations

import logging
import math
import re

import model as M
from client import ApiError

log = logging.getLogger("supply")


class SupplyManager:
    def __init__(self, ctx, client):
        self.ctx = ctx
        self.c = client
        self.bump: dict[int, int] = {}            # supplierId -> primă suplimentară după congestie
        self.congested_at: dict[int, int] = {}    # supplierId -> ultimul tick cu contract blocat
        self.cancelled: set[int] = set()
        self.probed = False
        self.goods_spent = 0                      # v6: contabilitate
        self.cancel_loss = 0.0
        self.n_cancel = 0
        from collections import deque as _dq
        self.recent = _dq(maxlen=60)              # v6: (tick, cost pe unitate, cantitate) — costul marginal real
        self.stuck_rate: dict[int, float] = {}
        self.clear_offer: dict[int, int] = {}     # v9: furnizor -> prețul oferit care intră sigur (învățat)
        self.clear_seen: dict[int, int] = {}
        self.cancel_ticks: dict[int, list[int]] = {}   # v9: furnizor -> tick-urile anulărilor recente    # v4: furnizor -> cât de des ne rămân contractele în coadă
        self.outcome_seen: set[int] = set()

    # -------------------------------------------------------------- limita de durată
    def probe_max_duration(self, store_id: int):
        """Aflăm limita reală cerând un contract imposibil: 400 cu limita în mesaj, fără cost."""
        if self.probed or not self.ctx.s.suppliers:
            return
        self.probed = True
        sup = min(self.ctx.s.suppliers, key=lambda x: x["pricePerUnit"])
        try:
            self.c.submit_contract(sup["id"], store_id, 1, sup["pricePerUnit"], 99_999_999)
            log.error("probe-ul de durată a fost acceptat?! (anulează contractul manual)")
        except ApiError as e:
            m = re.search(r"limit of (\d+) ticks", e.message)
            if m:
                self.ctx.max_dur = int(m.group(1))
                gp = self.ctx.gp
                expected = M.max_contract_duration(gp.playing_ticks, gp.max_contract_fraction) \
                    if gp.playing_ticks else None
                log.info("Durata maximă a contractelor: %d ticks (joc: %d ticks%s)", self.ctx.max_dur,
                         self.ctx.T, "" if gp.playing_ticks else ", DEDUS — dă --playing-ticks!")
                if expected is not None and expected != self.ctx.max_dur:
                    log.warning("--playing-ticks=%d nu se potrivește cu limita %d (aștept %d); verifică setările",
                                gp.playing_ticks, self.ctx.max_dur, expected)
            else:
                log.warning("probe durată: răspuns neașteptat: %s", e.message)

    # -------------------------------------------------------------- contracte blocate
    def learn_outcomes(self):
        """v4: după prima șansă de activare aflăm dacă un contract a intrat sau a rămas în coadă."""
        s = self.ctx.s
        for c in s.contracts.values():
            cid = int(c["contractId"])
            if cid in self.outcome_seen:
                continue
            submitted = int(c["endTick"]) - int(c["durationTicks"])
            if s.contracts_tick < submitted + 1:
                continue
            self.outcome_seen.add(cid)
            sup = int(c["supplierId"])
            stuck = 1.0 if c["status"] == "QUEUED" else 0.0
            self.stuck_rate[sup] = 0.7 * self.stuck_rate.get(sup, 0.0) + 0.3 * stuck
            # v9: ce preț trebuie oferit ca să fim activați la acest furnizor (contractele intră în ordinea
            # prețului oferit): blocat la X -> data viitoare măcar X+1; activat la X -> putem coborî încet
            offer = int(c["offeredPrice"])
            cur = self.clear_offer.get(sup)
            if stuck:
                self.clear_offer[sup] = max(cur or 0, offer + 1)
            elif cur is not None:
                self.clear_offer[sup] = max(0, min(cur, offer) - (1 if offer <= cur else 0))
            self.clear_seen[sup] = s.tick

    def cancel_stuck(self):
        s, p = self.ctx.s, self.ctx.p
        self.learn_outcomes()
        N, T = s.tick, self.ctx.T
        for c in list(s.contracts.values()):
            cid = int(c["contractId"])
            if c["status"] != "QUEUED" or cid in self.cancelled:
                continue
            submitted = int(c["endTick"]) - int(c["durationTicks"])
            # a avut o șansă de activare (tick submitted+1) și tot e în coadă
            if s.contracts_tick >= submitted + 1:
                D = int(c["durationTicks"])
                left = min(int(c["endTick"]), T) - (N + 1)
                waited = s.contracts_tick - submitted
                sup = int(c["supplierId"])
                # v9: anularea costă 20% din valoare; fiecare tick de așteptare pierde ~1/D din livrări.
                # Așteptăm deci cam 0,2·D tick-uri înainte să anulăm (un contract de 50 de tick-uri: ~10).
                patience = max(1, int(round(p.cancel_patience * 0.2 * D)))
                recent = [t for t in self.cancel_ticks.get(sup, []) if N - t <= p.cancel_window]
                too_many = len(recent) >= p.max_cancels_window   # v9: fără bucle de anulări la același furnizor
                poor = s.balance < p.poor_cash and waited < p.poor_wait and left > 0
                if (waited < patience or too_many or poor) and left > 0:
                    # v4: un contract lung pierde puțin dacă mai așteaptă un tick; anularea pierde 20%
                    sup = int(c["supplierId"])
                    if self.congested_at.get(sup) != N:
                        self.bump[sup] = min(p.premium_max, self.bump.get(sup, 0) + 1)
                    self.congested_at[sup] = N
                    continue
                try:
                    self.c.cancel_contract(cid)
                    self.cancelled.add(cid)
                    self.n_cancel += 1
                    value = int(c["offeredPrice"]) * int(c["quantityPerTick"]) * int(c["durationTicks"])
                    self.cancel_loss += 0.2 * value
                    self.goods_spent -= 0.8 * value           # v9: banii returnați nu sunt cost de marfă
                    self.cancel_ticks.setdefault(sup, []).append(N)
                    if self.congested_at.get(sup) != s.tick:      # o singură creștere per furnizor per tick
                        # v5: urcăm prima mai repede (+bump_step): fiecare anulare costă 20%
                        self.bump[sup] = min(self.ctx.p.premium_max, self.bump.get(sup, 0) + self.ctx.p.bump_step)
                    self.congested_at[sup] = s.tick
                    log.info("Anulat contractul blocat %d la %s (refund 80%%); prima acolo +%d",
                             cid, c.get("supplierName"), self.bump[sup])
                except ApiError as e:
                    log.debug("anulare eșuată %d: %s", cid, e.message)
                    self.cancelled.add(cid)

    # -------------------------------------------------------------- planificare
    def _premium(self, sup: dict) -> int:
        p, s = self.ctx.p, self.ctx.s
        listed = int(sup["pricePerUnit"])
        cheap = listed <= s.min_listed() + p.cheap_tier
        prem = p.base_premium if cheap else 0
        if cheap and s.tick <= 1:
            prem = max(prem, p.first_wave_premium)       # la start toți se înghesuie la cel mai ieftin
            # v4: merită să plătim aproape cât alternativa (al treilea cel mai ieftin furnizor): contractele
            # se activează în ordinea prețului oferit, iar cine prinde capacitatea la start o ține 50 de tick-uri
            listed_all = sorted(int(x["pricePerUnit"]) for x in s.suppliers)
            alt = listed_all[min(2, len(listed_all) - 1)]
            prem = max(prem, min(p.premium_max, alt - listed - 1))
        sid = int(sup["id"])
        last = self.congested_at.get(sid)
        if last is not None and s.tick - last <= p.congestion_memory:
            prem += self.bump.get(sid, 0)
        elif sid in self.bump:
            self.bump[sid] = max(0, self.bump[sid] - 1)   # uităm treptat congestia
        return min(prem, p.premium_max)

    def marginal_cost(self) -> float | None:
        """v6: costul mediu pe unitate livrată al contractelor semnate în ultimele ~15 tick-uri."""
        N = self.ctx.s.tick
        xs = [(c, q) for t, c, q in self.recent if N - t <= 15 and c != float("inf")]
        tot = sum(q for _, q in xs)
        return sum(c * q for c, q in xs) / tot if tot else None

    def _free_capacity(self, sup: dict, pending: dict[int, int]) -> int:
        cap = int(sup["capacityPerTick"])
        used = int(sup.get("usedCapacity") or 0)
        queued = int(sup.get("queuedQuantity") or 0)    # vizibil doar dacă organizatorii îl expun
        return cap - used - queued - pending.get(int(sup["id"]), 0)

    def plan_store(self, sid: int, dec, cash: int) -> int:
        """Semnează contractele pentru un magazin. Întoarce banii cheltuiți."""
        ctx, s, p = self.ctx, self.ctx.s, self.ctx.p
        m = s.market.get(sid)
        if not m or not s.suppliers or dec is None:
            return 0
        N, T = s.tick, ctx.T
        D = M.best_duration(N, T, ctx.contract_duration())
        if D < 2:
            return 0
        shelf = int(m["shelfCapacity"])
        # buffer „newsvendor”: cu cât marja e mai mare (o vânzare pierdută costă mult, plus rating),
        # cu atât merită mai mult stoc de siguranță; o unitate în plus costă doar cash blocat
        c_unit = ctx.replacement_cost()
        p_sell = max(dec.p_ss, dec.p_sale or 0)
        margin_ratio = (p_sell - c_unit) / max(1.0, c_unit)
        buffer = p.supply_buffer * min(2.0, max(0.5, margin_ratio / max(0.05, p.buffer_ref_margin)))
        q_target = min(shelf, math.ceil(dec.q_ss * (1.0 + buffer)))
        if q_target <= 0:
            return 0
        cover = ctx.deliveries_at(sid, N + 2, include_queued=True)
        leftover = max(0, dec.leftover)
        need = q_target - cover - leftover
        need = min(need, shelf - cover - leftover)
        # final de joc: nu comanda mai mult decât se mai poate vinde
        if T - N <= 2 * ctx.contract_duration():
            future = sum(ctx.deliveries_at(sid, t, include_queued=True) for t in range(N + 2, T + 1))
            remaining_demand = dec.q_ss * max(0, T - N - 1)
            need = min(need, int(remaining_demand - future - leftover))
        min_qty = max(p.min_qty_abs, int(p.min_qty_frac * q_target))
        live = sum(1 for c in s.contracts.values() if c["status"] in ("QUEUED", "ACTIVE"))
        crowded = live >= p.live_contract_soft          # v5: serverul refuză peste 256 de contracte vii
        if crowded:
            min_qty = max(min_qty, int(0.25 * q_target))
        if need < min_qty:
            return 0

        # v5: nu mai trimitem comenzi noi cât avem deja mulți bani blocați în contracte neactivate
        queued_value = sum(int(c["offeredPrice"]) * int(c["quantityPerTick"]) * int(c["durationTicks"])
                           for c in s.contracts.values() if c["status"] == "QUEUED"
                           and int(c["contractId"]) not in self.cancelled)
        if queued_value > p.queued_cash_frac * max(1, s.balance + queued_value):
            return 0
        pending: dict[int, int] = {}
        for c in s.contracts.values():
            if c["status"] == "QUEUED":
                pending[int(c["supplierId"])] = pending.get(int(c["supplierId"]), 0) + int(c["quantityPerTick"])

        # v6 — aprovizionare „în trepte”: o bază sigură (base_frac din vânzări) cu contracte lungi, la furnizorii
        # ieftini (țin capacitatea), restul cu contracte scurte de completare -> fără marfă aruncată și fără
        # stoc de lichidat ieftin când vânzările scad
        long_cover = 0
        for c in s.contracts.values():
            if int(c["storeId"]) != sid or int(c["contractId"]) in self.cancelled:
                continue
            if int(c["durationTicks"]) >= p.ladder_long_min and int(c["endTick"]) >= N + 2 \
                    and c["status"] in ("ACTIVE", "QUEUED"):
                long_cover += int(c["quantityPerTick"])
        base_frac = p.ladder_base_frac
        if N <= 2 and cash >= p.open_lock_cash:
            # v6: la start, cu bani destui, prindem mai multă capacitate ieftină pe termen lung (o ține 50 de
            # tick-uri; cine a plătit mult la licitație nu-și permite asta și rămâne cu furnizorii scumpi)
            base_frac = min(1.0, base_frac + p.open_lock_extra)
        long_need = max(0, int(base_frac * dec.q_ss) - long_cover)
        q_long = min(need, long_need)
        D_short = max(2, min(D, p.ladder_short_ticks))
        segments = [(q_long, D), (need - q_long, D_short)] if p.ladder_enabled else [(need, D)]

        sale_price = max(dec.p_ss, dec.p_sale or 0)
        end_game = T - N <= p.end_cheap_ticks
        spent = 0
        for seg_need, seg_D in segments:
            if seg_need < min_qty:
                continue
            got = self._order(sid, seg_need, seg_D, min_qty, cash - spent, pending, sale_price, end_game, crowded)
            spent += got
        return spent

    def _order(self, sid: int, need: int, D: int, min_qty: int, cash: int, pending: dict, sale_price: float,
               end_game: bool, crowded: bool) -> int:
        ctx, s, p = self.ctx, self.ctx.s, self.ctx.p
        N, T = s.tick, ctx.T
        cheapest = s.min_listed()
        offers = []
        for sup in s.suppliers:
            listed = int(sup["pricePerUnit"])
            cheap = listed <= cheapest + p.cheap_tier
            if end_game and not cheap:
                continue                                  # v6: la final doar marfă ieftină (restul rămâne pe raft)
            offer = listed + self._premium(sup)
            clear = self.clear_offer.get(int(sup["id"]))
            if clear is not None and N - self.clear_seen.get(int(sup["id"]), N) <= p.clear_memory:
                # v9: oferim de la început cât trebuie ca să intrăm (nu +1 după fiecare anulare),
                # dar niciodată peste prima maximă
                offer = max(offer, min(clear, listed + p.premium_max))
            ucost = M.unit_cost(offer, N, D, T, ctx.gp.cancel_penalty_pct)
            # v6: marfa scumpă se cumpără doar cu marjă serioasă; altfel urcăm prețul în loc s-o cumpărăm
            margin_min = p.order_margin_min if cheap else p.expensive_margin_min
            mine_q = pending.get(int(sup["id"]), 0)
            risk = p.spread_penalty * mine_q / max(1.0, self._free_capacity(sup, pending) + mine_q)
            risk += p.stuck_risk * self.stuck_rate.get(int(sup["id"]), 0.0)
            offers.append((ucost * (1.0 + risk), ucost, offer, sup, margin_min))
        offers.sort(key=lambda x: (x[0], -self._free_capacity(x[3], pending)))

        spent = 0
        for _, ucost, offer, sup, margin_min in offers:
            if need < min_qty:
                break
            if ucost * margin_min > sale_price:
                continue
            free = self._free_capacity(sup, pending)
            if free < min_qty:
                continue
            chunk = free if crowded else max(min_qty, int(p.chunk_frac * int(sup["capacityPerTick"])))
            chunk = max(min_qty, int(chunk * (1.0 - p.stuck_shrink * self.stuck_rate.get(int(sup["id"]), 0.0))))
            qty = min(need, free, chunk)
            budget = cash - spent - p.cash_buffer
            d = D
            if offer * qty * d > budget:
                d = max(p.min_contract_ticks, min(D, budget // max(1, offer * qty)))
                if T > 0 and N + d > T + 1:
                    d = max(2, T + 1 - N)
                if offer * qty * d > budget:
                    qty = budget // max(1, offer * d)
                ucost = M.unit_cost(offer, N, d, T, ctx.gp.cancel_penalty_pct)
                if ucost * margin_min > sale_price:
                    continue
            m = s.market.get(sid) or {}
            if qty < min_qty and qty >= p.min_qty_abs and (m.get("usedShelfSpace") or 0) == 0:
                pass                                       # raft gol și cash puțin -> comandăm cât putem
            elif qty < min_qty:
                log.info("Cash insuficient pentru marfă la magazinul %d", sid)
                break
            try:
                self.c.submit_contract(sup["id"], sid, qty, offer, d)
            except ApiError as e:
                lim = re.search(r"limit of (\d+) ticks", e.message)
                if lim:
                    ctx.max_dur = int(lim.group(1))
                    log.warning("limita de durată corectată la %d", ctx.max_dur)
                    return spent
                log.warning("contract respins la %s: %s", sup.get("name"), e.message)
                if "Insufficient balance" in e.message or e.status == 429:
                    break
                continue
            cost = offer * qty * d
            spent += cost
            need -= qty
            pending[int(sup["id"])] = pending.get(int(sup["id"]), 0) + qty
            self.goods_spent += cost
            self.recent.append((N, ucost, qty))
            log.info("CONTRACT mag.%d <- %s: %d/tick × %d ticks la %d (cost %d, %.2f/unit livrat)",
                     sid, sup.get("name"), qty, d, offer, cost, ucost)
        return spent
