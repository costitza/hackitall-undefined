"""Formulele economice ale jocului, copiate din SimulationEngine (serverul Java).

Toate funcțiile sunt pure (fără rețea), deci le poți testa separat.
"""
from __future__ import annotations

import math


def jround(x: float) -> int:
    """Math.round din Java (rotunjire .5 în sus). Python round() rotunjește la par, deci nu e la fel."""
    return math.floor(x + 0.5)


def reservation_price(suppliers: list[dict], k: float) -> float:
    """Prețul la care nimeni nu mai cumpără: k × media prețurilor listate ale furnizorilor."""
    prices = [s["pricePerUnit"] for s in suppliers]
    return k * sum(prices) / len(prices) if prices else 0.0


def willing(pool: int, price: int, r_price: float) -> int:
    """Câți clienți vor să cumpere la acest preț (din `pool` = clienți × cerere/client)."""
    if r_price <= 0:
        return pool
    return jround(pool * max(0.0, 1.0 - price / r_price))


def store_pool(store_zones: list[tuple[int, float, float]], dpc: float) -> int:
    """Cererea maximă (la preț 0) a unui magazin pe un tick.

    store_zones = [(populație_zonă, rating_magazin, suma_ratingurilor_magazinelor_deținute_din_zonă), ...]
    """
    total = 0
    for pop, rating, sum_ratings in store_zones:
        customers = jround(pop * rating / sum_ratings) if sum_ratings > 0 else 0
        total += jround(customers * dpc)
    return total


def best_price(pool: int, r_price: float, unit_value: float, stock: int | None = None,
               lo: int = 1) -> int:
    """Prețul care maximizează (preț − valoarea_unei_unități_nevândute) × unități_vândute.

    - unit_value = cât valorează pentru noi o unitate rămasă pe raft
      (în timpul jocului ≈ costul de înlocuire; la final ≈ prețul minim al furnizorilor).
    - dacă stocul e limitat, formula urcă automat prețul până cererea ≈ stocul
      (vindem tot, mai scump, și evităm penalizarea de stockout).
    """
    hi = max(lo, math.ceil(r_price))
    best_p, best_v = hi, -math.inf
    for p in range(lo, hi + 1):
        sold = willing(pool, p, r_price)
        if stock is not None:
            sold = min(sold, stock)
        v = (p - unit_value) * sold
        if v > best_v:
            best_p, best_v = p, v
    return best_p


def ration_price(pool: int, r_price: float, stock: int, start: int) -> int:
    """Cel mai mic preț >= start la care cererea nu depășește stocul (ca să nu avem stockout)."""
    p = start
    top = math.ceil(r_price)
    while p < top and willing(pool, p, r_price) > stock:
        p += 1
    return p


def contract_cost(offered: int, qty: int, duration: int) -> int:
    return offered * qty * duration


def effective_unit_cost(offered: float, duration: int) -> float:
    """Un contract de D ticks livrează doar de D−1 ori (tick-ul de activare nu livrează)."""
    if duration <= 1:
        return math.inf
    return offered * duration / (duration - 1)


def best_duration(tick: int, playing_ticks: int, cap: int) -> int:
    """Durata unui contract semnat acum (după tick-ul `tick`): livrează la tick+2 … tick+D.

    Spre final contractul se termină la T+1: e încă ACTIVE la final, iar 80% din valoarea rămasă
    intră în scor. Pe unitate livrată e mai ieftin decât unul care se termină fix la T.
    Întoarce 0 dacă un contract nou nu mai apucă să livreze.
    """
    if playing_ticks <= 0:
        return cap
    if tick > playing_ticks - 2:
        return 0
    return max(2, min(cap, playing_ticks - tick + 1))


def unit_cost(offered: float, tick: int, duration: int, playing_ticks: int, penalty_pct: int = 20) -> float:
    """Costul net pe unitate livrată al unui contract nou, cu rambursarea de la final inclusă."""
    if duration < 2:
        return math.inf
    if playing_ticks > 0 and tick + duration > playing_ticks:
        deliveries = playing_ticks - tick - 1          # tick+2 … T
        if deliveries <= 0:
            return math.inf
        remaining = duration - (playing_ticks - (tick + 1))
        net = duration - (1.0 - penalty_pct / 100.0) * remaining
        return offered * net / deliveries
    return offered * duration / (duration - 1)
