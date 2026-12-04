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
        self.stuck_rate: dict[int, float] = {}    # v4: furnizor -> cât de des ne rămân contractele în coadă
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
                # v5: cu cash puțin, anulările repetate (−20% fiecare) ne golesc contul: așteptăm câteva
                # tick-uri să se elibereze capacitate în loc să anulăm și să recomandăm imediat
                poor = s.balance < p.poor_cash and waited < p.poor_wait and left > 0
                if (D > 0 and left / D >= p.keep_frac) or poor:
                    # v4: un contract lung pierde puțin dacă mai așteaptă un tick; anularea pierde 20%
                    sup = int(c["supplierId"])
                    if self.congested_at.get(sup) != N:
                        self.bump[sup] = min(p.premium_max, self.bump.get(sup, 0) + 1)
                    self.congested_at[sup] = N
                    continue
                try:
                    self.c.cancel_contract(cid)
                    self.cancelled.add(cid)
                    sup = int(c["supplierId"])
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

        offers = []
        for sup in s.suppliers:
            offer = int(sup["pricePerUnit"]) + self._premium(sup)
            ucost = M.unit_cost(offer, N, D, T, ctx.gp.cancel_penalty_pct)
            # nu punem toate ouăle în același coș: dacă avem deja comenzi în coada acestui furnizor,
            # riscul să rămânem blocați crește (penalizare doar pentru sortare)
            mine_q = pending.get(int(sup["id"]), 0)
            risk = p.spread_penalty * mine_q / max(1.0, self._free_capacity(sup, pending) + mine_q)
            risk += p.stuck_risk * self.stuck_rate.get(int(sup["id"]), 0.0)   # v4: furnizori care ne blochează des
            offers.append((ucost * (1.0 + risk), ucost, offer, sup))
        offers.sort(key=lambda x: (x[0], -self._free_capacity(x[3], pending)))

        spent = 0
        # comandăm dacă marfa se poate vinde cu profit (prețul de profit maxim, nu cel scăzut pentru rating)
        sale_price = max(dec.p_ss, dec.p_sale or 0)
        for _, ucost, offer, sup in offers:
            if need < min_qty:
                break
            if ucost * p.order_margin_min > sale_price:
                break                                     # mai scump nu are sens
            free = self._free_capacity(sup, pending)
            if free < min_qty:
                continue
            # v4: bucăți de cel mult chunk_frac din capacitate: un contract mic încape în capacitatea rămasă
            # liberă după alții; unul uriaș rămâne blocat în coadă (și anularea costă 20%)
            chunk = free if crowded else max(min_qty, int(p.chunk_frac * int(sup["capacityPerTick"])))
            # v5: la un furnizor unde ne blocăm des cerem bucăți mai mici (încap în capacitatea rămasă)
            chunk = max(min_qty, int(chunk * (1.0 - p.stuck_shrink * self.stuck_rate.get(int(sup["id"]), 0.0))))
            qty = min(need, free, chunk)
            budget = cash - spent - p.cash_buffer
            d = D
            if offer * qty * d > budget:
                # întâi scurtăm contractul (cost pe unitate puțin mai mare), abia apoi tăiem din cantitate
                d = max(p.min_contract_ticks, min(D, budget // max(1, offer * qty)))
                if T > 0 and N + d > T + 1:
                    d = max(2, T + 1 - N)
                if offer * qty * d > budget:
                    qty = budget // max(1, offer * d)
                ucost = M.unit_cost(offer, N, d, T, ctx.gp.cancel_penalty_pct)
                if ucost * p.order_margin_min > sale_price:
                    continue
            if qty < min_qty and qty >= p.min_qty_abs and (m.get("usedShelfSpace") or 0) == 0:
                pass                                       # v4: raft gol și cash puțin -> comandăm cât putem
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
            log.info("CONTRACT mag.%d <- %s: %d/tick × %d ticks la %d (cost %d, %.2f/unit livrat)",
                     sid, sup.get("name"), qty, d, offer, cost, ucost)
        return spent
