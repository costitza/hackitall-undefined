"""Formulele economice ale serverului, copiate exact din SimulationEngine.java / ContractService.java.

Toate funcțiile sunt pure (fără rețea), deci sunt folosite și de simulatorul offline (sim/engine.py),
de MPC și de teste. Orice diferență față de server aici = decizii greșite peste tot, așa că
rotunjirile sunt identice cu Java (Math.round = floor(x + 0.5), împărțiri întregi etc.).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field


def jround(x: float) -> int:
    """Math.round din Java pentru double (rotunjire .5 în sus). round() din Python rotunjește la par."""
    return math.floor(x + 0.5)


@dataclass
class GameParams:
    """Setările jocului (default = serverul). Se suprascriu din flag-uri dacă organizatorii le schimbă."""
    playing_ticks: int = 0                 # 0 = necunoscut (se deduce din limita contractelor)
    demand_per_customer: float = 1.5
    elasticity_k: float = 3.0
    fulfillment_target: float = 0.8
    fulfillment_reward: float = 0.02
    stockout_penalty: float = 0.05
    rating_delta_scale: float = 0.05
    min_rating: float = 0.5
    max_rating: float = 5.0
    cancel_penalty_pct: int = 20
    max_contract_fraction: float = 0.1

    @property
    def stockout_delta(self) -> float:
        """Schimbarea de rating când nu vinzi nimic dar cineva voia să cumpere (−0.04 implicit)."""
        return -self.fulfillment_target * self.stockout_penalty

    @property
    def full_fill_delta(self) -> float:
        """Bonusul la 100% cerere onorată (+0.004 implicit)."""
        return (1.0 - self.fulfillment_target) * self.fulfillment_reward


# --------------------------------------------------------------------------- cerere
def avg_wholesale(prices: list[float]) -> float:
    return sum(prices) / len(prices) if prices else 0.0


def reservation(avg_cost: float, k: float) -> float:
    """Prețul de rezervare k × costul mediu listat. La preț >= acesta cererea dorită e 0."""
    return k * avg_cost


def shield_price(res: float) -> int:
    """Cel mai mic preț întreg la care cererea dorită e EXACT 0 (fără penalizare de stockout).

    Atenție: reservation − 1 NU e suficient (ex. R=65.57, p=65 -> round(168×0.0087)=1 client -> −0.04).
    """
    return int(math.floor(res)) + 1 if res > 0 else 1_000_000


def demand_fraction(price: float, avg_cost: float, k: float) -> float:
    """Exact ca serverul: max(0, 1 − price / (k × wholesale))."""
    if avg_cost <= 0 or k <= 0:
        return 1.0
    return max(0.0, 1.0 - price / (k * avg_cost))


def customers(pop: int, my_rating: float, total_rating: float, n_owned: int) -> int:
    if total_rating > 0:
        return jround(pop * my_rating / total_rating)
    return pop // max(1, n_owned)


def pool(customers_: int, dpc: float) -> int:
    return jround(customers_ * dpc)


def willing(pool_: int, fraction: float) -> int:
    return jround(pool_ * fraction)


def allocate_stock(stock: int, demand: list[int]) -> list[int]:
    """allocateStock din server: cote proporționale întregi, restul la cele mai mari resturi
    (egalitate -> indexul mai mic, adică zona cu id mai mic)."""
    n = len(demand)
    alloc = [0] * n
    total = sum(demand)
    if total == 0 or stock <= 0:
        return alloc
    available = min(stock, total)
    leftover = available
    rem = [0] * n
    for i, d in enumerate(demand):
        num = available * d
        alloc[i] = num // total
        leftover -= alloc[i]
        rem[i] = num % total
    order = sorted(range(n), key=lambda i: (-rem[i], i))
    for i in range(leftover):
        alloc[order[i]] += 1
    return alloc


@dataclass
class StoreShop:
    """Rezultatul cumpărăturilor pentru un magazin într-un tick."""
    sold: list[int]           # pe zone (ordinea zonelor după id)
    demanded: int             # cererea dorită (plafonată de pool), cea folosită la fulfillment
    willing_by_zone: list[int]

    @property
    def total_sold(self) -> int:
        return sum(self.sold)


def shop_store(price: int, stock: int, pools: list[int], fraction: float) -> StoreShop:
    """Un singur produs: cerere dorită pe zone, apoi stocul comun împărțit proporțional."""
    will = [willing(p, fraction) for p in pools]
    demand = [min(w, p) for w, p in zip(will, pools)]
    sold = allocate_stock(stock, demand)
    return StoreShop(sold=sold, demanded=sum(min(w, p) for w, p in zip(will, pools)), willing_by_zone=will)


# --------------------------------------------------------------------------- rating
def fulfillment_delta(demanded: int, sold: int, gp: GameParams) -> float:
    if demanded <= 0:
        return 0.0
    f = sold / demanded
    if f >= gp.fulfillment_target:
        return (f - gp.fulfillment_target) * gp.fulfillment_reward
    return -(gp.fulfillment_target - f) * gp.stockout_penalty


def price_delta(my_price: int, sold_by_zone: list[int], rival_units: list[float], rival_value: list[float],
                gp: GameParams) -> float:
    """Componenta de preț pentru magazinul nostru.

    rival_units/rival_value = unități vândute și valoarea vânzărilor (Σ preț×unități) ale RIVALILOR
    în fiecare zonă. Media zonei include și vânzările noastre; contează doar dacă vinde și altcineva.
    """
    total = sum(sold_by_zone)
    if total <= 0:
        return 0.0
    acc = 0.0
    for q, ru, rv in zip(sold_by_zone, rival_units, rival_value):
        if q <= 0 or ru <= 0:
            continue
        avg = (rv + my_price * q) / (ru + q)
        if avg == 0:
            continue
        acc += (q / total) * (avg - my_price) / avg * gp.rating_delta_scale
    return acc


def clamp_rating(r: float, gp: GameParams) -> float:
    return min(gp.max_rating, max(gp.min_rating, r))


# --------------------------------------------------------------------------- contracte
def max_contract_duration(playing_ticks: int, fraction: float) -> int:
    if playing_ticks <= 0:
        return 1
    return max(1, min(playing_ticks, math.floor(playing_ticks * fraction)))


def contract_refund(offered: int, qty: int, duration: int, status: str, start_tick: int | None,
                    end_tick: int, current_tick: int, penalty_pct: int) -> int:
    """ContractRefundCalculator: valoarea de anulare = valoarea contractului în scor."""
    if status == "QUEUED":
        remaining = duration if current_tick < end_tick else 0
    elif status == "ACTIVE" and start_tick is not None:
        remaining = max(0, duration - (current_tick - start_tick))
    else:
        return 0
    cost = offered * qty * remaining
    refund = cost - (cost * penalty_pct) // 100
    return max(0, min(refund, offered * qty * duration))


def best_duration(tick: int, playing_ticks: int, cap: int) -> int:
    """Durata optimă pentru un contract semnat acum (după tick-ul `tick`).

    Contractul se activează la tick+1 și livrează la tick+2 … endTick (deci D−1 livrări).
    Spre final, un contract care se termină la T+1 (încă ACTIVE la final) e mai ieftin pe unitate
    livrată decât unul care se termină fix la T: la final valoarea rămasă intră în scor la 80%.
    Întoarce 0 dacă un contract nou nu mai apucă să livreze nimic.
    """
    if playing_ticks > 0 and tick > playing_ticks - 2:
        return 0
    if playing_ticks <= 0:
        return cap
    left = playing_ticks - tick
    return max(2, min(cap, left + 1))


def unit_cost(offered: float, tick: int, duration: int, playing_ticks: int, penalty_pct: int) -> float:
    """Costul net pe unitate livrată al unui contract nou (ține cont de rambursarea de la final)."""
    if duration < 2:
        return math.inf
    end = tick + duration
    if playing_ticks > 0 and end > playing_ticks:
        deliveries = playing_ticks - tick - 1          # tick+2 … T
        if deliveries <= 0:
            return math.inf
        remaining = duration - (playing_ticks - (tick + 1))
        keep = 1.0 - penalty_pct / 100.0
        net = duration - keep * remaining
        return offered * net / deliveries
    return offered * duration / (duration - 1)


def margin_per_pool(res: float, cost: float) -> tuple[float, float]:
    """(prețul optim, profit pe unitate de pool) pentru max (p − c)(1 − p/R), cu stoc suficient."""
    if res <= cost or res <= 0:
        return res, 0.0
    p = (res + cost) / 2.0
    return p, (p - cost) * (1.0 - p / res)
