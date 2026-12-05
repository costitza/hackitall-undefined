"""Economic Intelligence (Cockson v8): cât de multă marfă există față de cât se poate vinde, măsurat la fiecare meci.

Organizatorul a confirmat că fiecare hartă are alt raport între capacitatea furnizorilor și populație, deci nimic
de aici nu presupune un raport fix. Mecanica serverului pe care se sprijină estimarea (verificată în codul Java):

* furnizorii n-au locație: orice furnizor livrează la orice magazin, deci marfa e un bazin comun al hărții;
* un contract ACTIVE rezervă `quantityPerTick` din capacitatea furnizorului pe toată durata lui (`usedCapacity`);
* coada se activează după prețul oferit (descrescător) și doar întreg, iar cantitatea din coadă nu se vede
  (`queuedQuantity` e ascuns implicit) — de aceea măsurăm și rata reală de activare a contractelor noastre.

Ieșiri (continue — deciziile nu folosesc etichete fixe):
* `rho_struct` (= `rho_nom`) = capacitatea totală ÷ cererea de referință a magazinelor deținute (din lobby);
* `rho_oper`  = capacitatea liberă ÷ cererea noastră neacoperită (doar în joc);
* `rho_access` (= `rho_eff`) = min(rho_struct, rho_oper) -> σ;
* `p_activation` = rata de activare a contractelor noastre (raportată; acționează pe furnizor, în strategy.py);
* `sigma`    = indicele de lipsă, 0 (marfă din belșug) … 1 (lipsă severă), netezit;
* `level()`  = plafonul de marfă pe magazin când marfa se împarte între toate magazinele deținute („water-filling”);
* `regime`   = etichetă cu histerezis, doar pentru loguri și raport.
"""
from __future__ import annotations

import logging
import math

log = logging.getLogger("economy")


class Economy:
    RHO_LOW = 0.40          # sub acest raport lipsa e considerată maximă (sigma = 1)
    SIGMA_ALPHA = 0.15      # netezirea indicelui de lipsă (pe tick)
    # histerezis pentru eticheta de regim: (intrare, ieșire)
    SHORT_IN, SHORT_OUT = 0.85, 0.95
    SURPLUS_IN, SURPLUS_OUT = 1.15, 1.05

    def __init__(self, strategy):
        self.st = strategy
        self.rho_nom: float | None = None
        self.rho_eff: float | None = None      # = rho_access (nume vechi, păstrat pentru loguri și teste)
        self.rho_struct: float | None = None
        self.rho_oper: float | None = None
        self.rho_access: float | None = None
        self.p_activation: float | None = None
        self.sigma: float = 0.0
        self.sigma_ready = False
        self.regime = "necunoscut"
        self.used_ema: float | None = None
        self.act_ema: float | None = None      # rata de activare la prima șansă a contractelor noastre
        self.n_act = 0
        self.demand_ref = 0.0
        self._level_key = None
        self._level = math.inf
        self._last_log = -10 ** 9

    # ------------------------------------------------------------------ intrări
    def supply_nominal(self) -> float:
        return float(sum(int(sp.get("capacityPerTick") or 0) for sp in self.st.s.suppliers))

    def supply_used(self) -> float:
        return float(sum(int(sp.get("usedCapacity") or 0) for sp in self.st.s.suppliers))

    def observe_activation(self, activated: bool):
        """Un contract al nostru a avut prima șansă de activare: a intrat sau a rămas în coadă."""
        x = 1.0 if activated else 0.0
        self.act_ema = x if self.act_ema is None else 0.8 * self.act_ema + 0.2 * x
        self.n_act += 1

    # ------------------------------------------------------- cererea și plafonul
    def store_demands(self) -> list[tuple[str, float, float]]:
        """[(magazin, pondere, vânzări pe tick la prețul de referință, fără limită de marfă)].

        Ponderea = probabilitatea ca magazinul să fie deținut de cineva (1 dacă e deținut, 0 dacă runda s-a închis
        fără câștigător, altfel probabilitatea estimată din licitație)."""
        st, s = self.st, self.st.s
        sold, dead = st.auction_outcomes()
        p_own = st.own_probability()
        out = []
        for name in s.store_info:
            if name in dead:
                continue
            owned = bool((s.store_info.get(name) or {}).get("owner")) or name in sold
            w = 1.0 if owned else p_own
            if w <= 0:
                continue
            out.append((name, w, st.unconstrained_sales(name)))
        return out

    def level(self) -> float:
        """Plafonul de vânzări pe magazin dacă marfa disponibilă se împarte între magazinele deținute:
        cele cu cerere mică își iau tot, restul primesc același plafon L, cu Σ min(cerere, L) = marfa.
        math.inf = marfa ajunge pentru toți."""
        st, s = self.st, self.st.s
        key = (s.tick, len(st.auction_outcomes()[0]), len(s.suppliers),
               sum(1 for i in s.store_info.values() if i.get("owner")))
        if key == self._level_key:
            return self._level
        self._level_key = key
        supply = self.supply_nominal()
        dem = self.store_demands()
        total = sum(w * d for _, w, d in dem)
        self.demand_ref = total
        if supply <= 0 or total <= supply:
            self._level = math.inf
            return self._level
        lo, hi = 0.0, max(d for _, _, d in dem)
        for _ in range(40):                     # căutare binară pe nivelul apei
            mid = (lo + hi) / 2
            if sum(w * min(d, mid) for _, w, d in dem) > supply:
                hi = mid
            else:
                lo = mid
        self._level = lo
        return self._level

    # ---------------------------------------------------------------- estimare
    def update(self):
        """Trei indicatori separați, ca aceeași aglomerare să nu fie penalizată de două ori (punctul 4.2):

        * `rho_struct` = capacitate ÷ cererea magazinelor deținute — structura hărții; îl folosesc licitația și
          plafonul `level()`; nu se schimbă cu ce fac rivalii în joc;
        * `rho_oper`   = capacitatea încă liberă ÷ cererea NOASTRĂ încă neacoperită de contracte ACTIVE — accesul de
          acum la marfă (dacă rivalii au rezervat tot, scade aici, o singură dată);
        * `p_activation` = cât de des intră contractele noastre din coadă. Acționează doar pe furnizor (`stuck_rate`
          -> cantitate mai mică / primă mai mare, în strategy.py); aici doar îl raportăm, nu mai intră în σ.

        σ (prețul-umbră al stocului și prima la furnizorii ieftini) vine din rho_access = min(rho_struct, rho_oper),
        fără nicio combinație multiplicativă."""
        st, s = self.st, self.st.s
        if not s.suppliers:
            return
        supply = self.supply_nominal()
        self.level()                            # recalculează demand_ref
        if self.demand_ref <= 0 or supply <= 0:
            return
        self.rho_struct = self.rho_nom = supply / self.demand_ref
        used = self.supply_used()
        self.used_ema = used if self.used_ema is None else 0.8 * self.used_ema + 0.2 * used
        self.rho_oper = None
        mine = s.my_stores() if s.phase == "PLAYING" else []
        if mine:
            need = sum(st.unconstrained_sales(n) for _, n in mine)
            have = sum(st.delivering_qty(s.contracts, sid, s.tick) for sid, _ in mine)
            unmet = need - have
            if need > 0 and unmet > 0.05 * need:          # altfel suntem acoperiți: accesul nu ne limitează
                self.rho_oper = max(0.0, supply - self.used_ema) / unmet
        rho = self.rho_struct if self.rho_oper is None else min(self.rho_struct, self.rho_oper)
        self.rho_access = self.rho_eff = rho
        self.p_activation = self.act_ema
        raw = max(0.0, min(1.0, (1.0 - rho) / (1.0 - self.RHO_LOW)))
        if not self.sigma_ready:
            self.sigma, self.sigma_ready = raw, True
        else:
            self.sigma += self.SIGMA_ALPHA * (raw - self.sigma)
        self._update_regime(rho)
        if s.tick - self._last_log >= 25 or (s.phase != "PLAYING" and self._last_log < 0):
            self._last_log = s.tick
            log.info("ECONOMIE | regim %s | ρ structural %.2f, operațional %s, acces %.2f | σ %.2f | "
                     "marfă %d/tick (rezervat %d) | cerere ref %d/tick | activare %s | plafon/magazin %s",
                     self.regime, self.rho_struct, "-" if self.rho_oper is None else f"{self.rho_oper:.2f}", rho,
                     self.sigma, supply, used, self.demand_ref,
                     "-" if self.act_ema is None else f"{100 * self.act_ema:.0f}% ({self.n_act})",
                     "∞" if math.isinf(self._level) else f"{self._level:.0f}")

    def _update_regime(self, rho: float):
        r = self.regime
        if r == "lipsă":
            if rho > self.SHORT_OUT:
                r = "surplus" if rho > self.SURPLUS_IN else "echilibru"
        elif r == "surplus":
            if rho < self.SURPLUS_OUT:
                r = "lipsă" if rho < self.SHORT_IN else "echilibru"
        else:
            if rho < self.SHORT_IN:
                r = "lipsă"
            elif rho > self.SURPLUS_IN:
                r = "surplus"
            else:
                r = "echilibru"
        if r != self.regime:
            log.info("Regim economic: %s -> %s (ρ efectiv %.2f)", self.regime, r, rho)
        self.regime = r
