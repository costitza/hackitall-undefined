"""Modelul pieței de licitație (v9): cât costă un magazin, după locul lui în clasamentul hărții.

O observație = (rang, preț): rang = (locul magazinului după valoare + 0,5) / numărul de magazine (0 = cel mai bun),
preț = prețul de închidere / cash-ul de start. Din observații estimăm, pentru orice rang, distribuția prețului de
închidere: F(x) = P(prețul pieței < x) = șansa să câștigăm dacă oferim x.

Surse, cu ponderi diferite:
  - prior: cele 118 runde reale din turneul 85475 (20 de echipe, 40 de magazine, câmp agresiv de boți Dragon/Benjamin);
  - memoria: rundele din meciurile anterioare ale aceluiași turneu (aceiași adversari, deci cântăresc mai mult);
  - meciul curent: rundele deja închise (cântăresc cel mai mult).
"""
from __future__ import annotations

import math

# (rang, preț ÷ cash de start) din turneu/logs/meci1..3 ale turneului 85475 (seed 85475001-3)
PRIOR_85475 = [
    (0.013, 0.8162), (0.013, 0.8197), (0.013, 0.9034), (0.037, 0.7712), (0.037, 0.88), (0.037, 0.9113),
    (0.062, 0.7198), (0.062, 0.7957), (0.062, 0.8246), (0.087, 0.8032), (0.087, 0.8367), (0.087, 0.9033),
    (0.113, 0.1689), (0.113, 0.7498), (0.113, 0.8385), (0.138, 0.2285), (0.138, 0.8008), (0.138, 0.8269),
    (0.163, 0.1731), (0.163, 0.3841), (0.163, 0.7389), (0.188, 0.0897), (0.188, 0.2037), (0.188, 0.8162),
    (0.212, 0.0983), (0.212, 0.6734), (0.212, 0.78), (0.237, 0.0299), (0.237, 0.2305), (0.237, 0.2319),
    (0.263, 0.0322), (0.263, 0.4821), (0.263, 0.7389), (0.287, 0.0983), (0.287, 0.0983), (0.287, 0.2031),
    (0.312, 0.0691), (0.312, 0.0817), (0.312, 0.3144), (0.338, 0.0293), (0.338, 0.0534), (0.338, 0.2031),
    (0.362, 0.03), (0.362, 0.1979), (0.362, 0.2382), (0.388, 0.1587), (0.388, 0.2031), (0.412, 0.0983),
    (0.412, 0.1247), (0.412, 0.6661), (0.438, 0.2031), (0.438, 0.2323), (0.438, 0.3087), (0.463, 0.0638),
    (0.463, 0.0646), (0.463, 0.1587), (0.487, 0.0298), (0.487, 0.0437), (0.487, 0.4689), (0.512, 0.0088),
    (0.512, 0.0153), (0.512, 0.0638), (0.537, 0.0638), (0.537, 0.0781), (0.537, 0.131), (0.562, 0.0297),
    (0.562, 0.0299), (0.562, 0.03), (0.588, 0.0658), (0.588, 0.0886), (0.588, 0.2511), (0.613, 0.0297),
    (0.613, 0.0634), (0.613, 0.0648), (0.637, 0.03), (0.637, 0.0547), (0.637, 0.0874), (0.662, 0.0293),
    (0.662, 0.0527), (0.662, 0.0648), (0.688, 0.0266), (0.688, 0.0292), (0.688, 0.5192), (0.713, 0.0298),
    (0.713, 0.0355), (0.713, 0.0409), (0.738, 0.0297), (0.738, 0.0297), (0.738, 0.0437), (0.762, 0.0291),
    (0.762, 0.0605), (0.762, 0.0983), (0.787, 0.0299), (0.787, 0.036), (0.787, 0.048), (0.812, 0.0153),
    (0.812, 0.0435), (0.812, 0.2135), (0.838, 0.0298), (0.838, 0.0331), (0.838, 0.0784), (0.863, 0.0292),
    (0.863, 0.0297), (0.863, 0.0297), (0.887, 0.0122), (0.887, 0.024), (0.887, 0.0288), (0.912, 0.0408),
    (0.912, 0.048), (0.938, 0.0288), (0.938, 0.0298), (0.938, 0.0437), (0.963, 0.0299), (0.963, 0.0311),
    (0.963, 0.048), (0.988, 0.0292), (0.988, 0.0298), (0.988, 0.0408),
]

# Grila de oferte (÷ cash de start) pe care evaluăm șansele: dese jos (magazinele ieftine), dese și sus (țintele).
LEVELS = (0.005, 0.01, 0.015, 0.02, 0.025, 0.03, 0.04, 0.05, 0.065, 0.08, 0.1, 0.125, 0.15, 0.2, 0.25, 0.3, 0.35,
          0.4, 0.45, 0.5, 0.55, 0.6, 0.65, 0.7, 0.75, 0.78, 0.81, 0.84, 0.86, 0.88, 0.9, 0.92, 0.94, 0.96, 0.98)


def _phi(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


class Piata:
    def __init__(self, prior=PRIOR_85475, prior_w: float = 0.35, mem_obs=(), mem_w: float = 1.0,
                 bw_rank: float = 0.05, bw_price: float = 0.25):
        self.bw_rank, self.bw_price = bw_rank, bw_price
        self.obs: list[tuple[float, float, float]] = [(r, p, prior_w) for r, p in prior if p > 0]
        self.obs += [(float(r), float(p), mem_w) for r, p in mem_obs if p and p > 0]
        self.version = 0
        self._tables: dict[float, list[tuple[float, float, float]]] = {}

    def add(self, rank: float, price: float, w: float = 1.5):
        if price > 0:
            self.obs.append((rank, price, w))
            self.version += 1
            self._tables.clear()

    def _near(self, rank: float) -> list[tuple[float, float]]:
        out = []
        for r, p, w in self.obs:
            k = w * math.exp(-0.5 * ((r - rank) / self.bw_rank) ** 2)
            if k > 1e-4:
                out.append((p, k))
        return out

    def table(self, rank: float) -> list[tuple[float, float, float]]:
        """[(ofertă ÷ cash, șansa de câștig, plata medie ÷ cash dacă câștigăm)] pe grila LEVELS."""
        key = round(rank, 3)
        t = self._tables.get(key)
        if t is not None:
            return t
        near = self._near(rank)
        tot = sum(k for _, k in near) or 1.0
        t = []
        for x in LEVELS:
            lx = math.log(x)
            f = m = 0.0
            for p, k in near:
                c = k * _phi((lx - math.log(p)) / self.bw_price)
                f += c
                m += c * min(p, x)
            f /= tot
            pay = (m / tot) / f if f > 1e-9 else x
            t.append((x, f, min(x, pay)))
        self._tables[key] = t
        return t

    def cdf(self, rank: float, x: float) -> float:
        t = self.table(rank)
        if x <= t[0][0]:
            return t[0][1] * x / t[0][0]
        for (x0, f0, _), (x1, f1, _) in zip(t, t[1:]):
            if x <= x1:
                return f0 + (f1 - f0) * (x - x0) / (x1 - x0)
        return t[-1][1] + (1.0 - t[-1][1]) * min(1.0, (x - t[-1][0]) / 0.05)

    def quantile(self, rank: float, q: float) -> float:
        lo, hi = 0.0, 1.05
        for _ in range(30):
            mid = (lo + hi) / 2
            if self.cdf(rank, mid) < q:
                lo = mid
            else:
                hi = mid
        return hi
