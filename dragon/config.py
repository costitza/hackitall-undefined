"""Toți parametrii reglabili ai botului, într-un singur loc.

Antrenorul (trainer/optimize.py) caută valori mai bune și le salvează în JSON; botul le încarcă cu
`--params best_params.json`. Orice câmp lipsă din JSON rămâne la valoarea implicită de aici.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, fields


@dataclass
class Params:
    # ------------------------------------------------ Bot 3: licitație („Sniper-ul”)
    bid_conf: float = 0.55            # ce fracție din valoarea estimată a magazinului acceptăm să plătim
    bid_conf_top: float = 0.80        # ... pentru magazinele din topul celor rămase
    top_quantile: float = 0.30        # ce înseamnă „top” (fracție din magazinele rămase)
    desperate_conf: float = 1.40      # fără niciun magazin spre final: DNQ e mai rău decât orice preț
    desperate_rounds: int = 4         # câte runde înainte de final intrăm în modul disperat
    value_efficiency: float = 0.80    # cât din profitul teoretic realizăm efectiv (ramp-up, concurență)
    own_fill: float = 0.90            # ce fracție din magazine estimăm că vor fi deținute
    reserve_ticks: float = 1.3        # cash păstrat pentru marfă: × un ciclu de contract per magazin
    max_store_spend_frac: float = 0.65  # plafon total pentru magazine (din cash-ul de start)
    snipe_early_ms: int = 1800        # prima ofertă (dacă nu conducem) cu atât înainte de final
    snipe_final_ms: int = 280         # ultima ofertă: latență + atât înainte de final
    snipe_safety_ms: int = 90         # marjă suplimentară peste latența măsurată
    snipe_final_frac: float = 0.85    # ultima ofertă = max(high + pas, fracția asta × plafon) când e concurență mare
    cheap_final_frac: float = 0.12    # ... când sunt mult mai multe magazine decât cumpărători
    scarcity_lo: float = 0.6          # (sloturi libere ale tuturor / runde rămase) sub care e „belșug”
    scarcity_hi: float = 1.2          # peste care e „criză” (licitație agresivă)
    cheap_selectivity: float = 0.4    # în belșug licităm doar pe magazinele din topul ăsta al celor rămase
    open_frac: float = 0.12           # prima ofertă când nu a licitat nimeni (× plafon)
    bid_step_frac: float = 0.06       # pasul minim față de oferta curentă
    bid_step_min: int = 50
    early_shot: bool = True           # trimitem și oferta „devreme”

    # ------------------------------------------------ Bot 1: prețuri („Dinamicul”)
    rating_weight: float = 1.0        # multiplicator pe valoarea unui punct de rating
    default_rival_price_frac: float = 0.62   # prețul rivalilor (× R) până îl deducem din rating
    rival_avg_ema: float = 0.4        # netezirea estimării prețului mediu al zonei
    solo_zone_ticks: int = 2          # câte tick-uri fără semnal de preț => zona e „solo”

    # ------------------------------------------------ Bot 6: MPC („Strategul pe 5 pași”)
    mpc_enabled: bool = True
    mpc_horizon: int = 5
    mpc_offsets: tuple = (-10, -6, -3, -2, -1, 1, 2, 3, 6, 10)

    # ------------------------------------------------ Bot 2: aprovizionare („Rechinul”)
    supply_buffer: float = 0.12       # comandăm cu atât peste vânzările estimate
    base_premium: int = 1             # supralicitare peste prețul listat la furnizorii ieftini
    premium_max: int = 4              # maxim după congestie repetată
    first_wave_premium: int = 2       # prima la tick 0–1 (cursa pentru furnizorul ieftin)
    spread_penalty: float = 0.6       # cât de mult evităm să comandăm tot de la același furnizor
    cheap_tier: int = 1               # „ieftin” = listat <= minim + atât
    min_qty_frac: float = 0.08
    min_qty_abs: int = 3
    cash_buffer: int = 1500           # nu coborâm cash-ul sub atât prin contracte
    order_margin_min: float = 1.08    # comandăm doar dacă prețul de vânzare > cost unitar × atât
    congestion_memory: int = 6        # câte tick-uri ținem minte un furnizor congestionat

    # ------------------------------------------------ Bot 5: spionul
    spy_enabled: bool = True

    @classmethod
    def load(cls, path: str | None) -> "Params":
        p = cls()
        if not path:
            return p
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        data = data.get("params", data)
        names = {f.name: f for f in fields(cls)}
        for k, v in data.items():
            if k in names:
                cur = getattr(p, k)
                if isinstance(cur, tuple):
                    v = tuple(v)
                elif isinstance(cur, bool):
                    v = bool(v)
                elif isinstance(cur, int):
                    v = int(round(v))
                elif isinstance(cur, float):
                    v = float(v)
                setattr(p, k, v)
        return p

    def save(self, path: str, extra: dict | None = None):
        d = asdict(self)
        d["mpc_offsets"] = list(self.mpc_offsets)
        out = {"params": d}
        if extra:
            out.update(extra)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(out, f, indent=2)
