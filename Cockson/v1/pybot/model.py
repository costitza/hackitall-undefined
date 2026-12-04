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
