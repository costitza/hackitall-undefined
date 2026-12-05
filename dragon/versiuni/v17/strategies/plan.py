"""v17 — planul de licitație: un singur model, o singură decizie (all-in sau strategia de bază).

1. Modelul pieței după RANG (0 = cel mai bun magazin de pe hartă, 1 = cel mai slab):
   prețul cu care se vinde un magazin, ca fracție din cash-ul de start. Pornește de la o distribuție
   a priori (măsurată în seriile noastre: topul 75–95%, primul sfert 40–60%, restul aproape gratis)
   și se corectează cu fiecare rundă închisă din meciul ăsta (greutate 1) și din runda trecută (memorie).
   F(rang, x) = șansa ca rivalii să nu ofere peste x pe un magazin de rangul ăsta = șansa să-l luăm cu x.

2. Valoarea unui plan (în bani, pe tot jocul) — „ce câștigăm dacă păstrăm un loc liber și L bani”:
   pentru fiecare magazin care urmează, oferta x ≤ L cu cel mai bun F(x) × (valoare − cost(x));
   le încercăm pe cele mai bune pe rând (dacă îl ratăm pe unul, rămâne următorul), iar dacă le ratăm pe
   toate rămânem cu un magazin slab de la final. Cu două locuri împărțim banii între un magazin mare
   și unul ieftin (cea mai bună împărțire).

3. Plafonul pe magazinul curent = cât putem plăti ca planul „îl iau cu c” să fie la fel de bun ca planul
   „îl las și păstrez locul și banii”. Oferta = suma cu cel mai mare F(c | oferta curentă) × câștig(c);
   dacă niciun rival cu loc liber nu are atâția bani (plafonul rivalilor), oferim exact cât să-i depășim.

4. Decizia, o singură dată, când știm valorile tuturor magazinelor: ALL-IN pe magazinul nr. 1 doar dacă
   (a) oferta optimă pe el e mare (≥ allin_min_frac din banii disponibili) cu șansă mare (F ≥ allin_min_p)
   și (b) planul „îl iau” bate planul „fără el” cu cel puțin allin_margin. Altfel: strategia de bază.
   Cost(c) = c × cash_cost: banii dați pe magazin lipsesc la marfă la început (pornim mai încet).
"""
from __future__ import annotations

import math

# (rang, preț ca fracție din cash-ul de start) — prior din seriile pe serverul Java (20 de echipe, 40 de magazine)
PRIOR = [(0.00, 0.95), (0.00, 0.85), (0.02, 0.92), (0.03, 0.90), (0.05, 0.80), (0.08, 0.75), (0.10, 0.70),
         (0.13, 0.55), (0.15, 0.50), (0.18, 0.60), (0.20, 0.45), (0.23, 0.50), (0.25, 0.40),
         (0.28, 0.35), (0.30, 0.45), (0.33, 0.15), (0.35, 0.30), (0.40, 0.12), (0.45, 0.20),
         (0.50, 0.10), (0.55, 0.12), (0.60, 0.08), (0.65, 0.10), (0.70, 0.06), (0.75, 0.05),
         (0.80, 0.06), (0.85, 0.03), (0.90, 0.02), (0.95, 0.01), (1.00, 0.0)]
GRID = [0.0, 0.01, 0.02, 0.03, 0.05, 0.07, 0.1, 0.12, 0.15, 0.2, 0.25, 0.3, 0.35, 0.4, 0.45, 0.5, 0.55,
        0.6, 0.65, 0.7, 0.75, 0.8, 0.85, 0.9, 0.93, 0.96, 0.99]


class PriceModel:
    def __init__(self, prior_w: float = 0.5, width: float = 0.08):
        self.prior_w = prior_w
        self.width = width
        self.pts: list[tuple[float, float, float]] = [(r, f, prior_w) for r, f in PRIOR]
        self.version = 0

    def add(self, rank: float, frac: float, w: float = 1.0):
        self.pts.append((rank, max(0.0, min(1.5, frac)), w))
        self.version += 1

    def _weights(self, rank: float) -> list[tuple[float, float]]:
        out = []
        for r, f, w in self.pts:
            d = (r - rank) / self.width
            k = math.exp(-0.5 * d * d)
            if k > 1e-3:
                out.append((f, w * k))
        return out

    def cdf(self, rank: float, x: float) -> float:
        """Șansa ca prețul de vânzare (oferta maximă a rivalilor) să fie < x."""
        ws = self._weights(rank)
        tot = sum(w for _, w in ws)
        if tot <= 0:
            return 0.5
        below = sum(w for f, w in ws if f < x)
        return below / tot

    def quantile(self, rank: float, q: float) -> float:
        ws = sorted(self._weights(rank))
        tot = sum(w for _, w in ws)
        acc = 0.0
        for f, w in ws:
            acc += w
            if acc >= q * tot:
                return f
        return ws[-1][0] if ws else 0.5


class Planner:
    """Calculele planului pentru o licitație. Toate sumele sunt în bani; rangurile în [0, 1]."""

    def __init__(self, model: PriceModel, start: float, cash_cost: float = 1.25, options: int = 4,
                 fallback_q: float = 0.75):
        self.m = model
        self.start = float(start)
        self.cash_cost = cash_cost
        self.options = options
        self.fallback_q = fallback_q
        self.cache: dict = {}

    def f_win(self, rank: float, amount: float, ceiling: float | None) -> float:
        if ceiling is not None and amount > ceiling:
            return 1.0                                   # niciun rival cu loc liber nu are atâția bani
        return min(0.97, self.m.cdf(rank, amount / self.start + 1e-9))   # un rival poate pune oricând tot

    def best_offer(self, rank: float, value: float, lim: float, ceiling: float | None) -> tuple[float, float, float]:
        """(câștig așteptat, șansă, surplus) pentru cea mai bună ofertă ≤ lim pe un magazin."""
        best = (0.0, 0.0, 0.0)
        amounts = [x * self.start for x in GRID if x * self.start <= lim]
        if ceiling is not None and ceiling + 1 <= lim:
            amounts.append(ceiling + 1)
        for a in amounts:
            f = self.f_win(rank, a, ceiling)
            sur = value - self.cash_cost * a
            g = f * sur
            if g > best[0]:
                best = (g, f, sur)
        return best

    def fallback(self, cands: list[tuple[float, float]], lim: float, ceiling: float | None) -> float:
        """Magazinul slab de la final dacă le ratăm pe toate: îl luăm aproape sigur, ieftin."""
        if not cands or lim <= 0:
            return 0.0
        vs = sorted(cands, key=lambda c: -c[1])
        rank, v = vs[min(len(vs) - 1, int(self.fallback_q * len(vs)))]
        pay = min(lim, self.m.quantile(rank, 0.5) * self.start)
        f = 1.0 if (ceiling is not None and lim > ceiling) else max(0.5, self.m.cdf(rank, lim / self.start))
        return f * max(0.0, v - self.cash_cost * pay)

    def p1(self, lim: float, cands: list[tuple[float, float]], excl_rank: float | None = None,
           ceiling: float | None = None) -> tuple[float, int | None]:
        """Valoarea așteptată a unui loc liber cu cel mult `lim` bani pe magazinele care urmează."""
        key = ("p1", int(lim) // 250, hash(tuple(r for r, _ in cands)), excl_rank, None if ceiling is None else int(ceiling) // 500,
               self.m.version)
        hit = self.cache.get(key)
        if hit is not None:
            return hit
        opts = []
        for i, (rank, v) in enumerate(cands):
            if excl_rank is not None and rank == excl_rank:
                continue
            g, f, sur = self.best_offer(rank, v, lim, ceiling)
            if g > 0:
                opts.append((sur, f, i))
        opts.sort(reverse=True)                           # cel mai mare surplus întâi
        ev, miss = 0.0, 1.0
        for sur, f, _ in opts[:self.options]:
            ev += miss * f * sur
            miss *= 1.0 - f
        ev += miss * self.fallback(cands, lim, ceiling)
        out = (ev, opts[0][2] if opts else None)
        if len(self.cache) > 20000:
            self.cache.clear()
        self.cache[key] = out
        return out

    def p2(self, budget: float, cands: list[tuple[float, float]], ceiling: float | None = None) -> float:
        """Două locuri libere: cea mai bună împărțire a banilor între un magazin mare și unul ieftin."""
        best = None
        for frac in (0.02, 0.04, 0.07, 0.1, 0.15, 0.25, 0.35, 0.5):
            small = frac * self.start
            if small > budget:
                break
            big_ev, top = self.p1(budget - small, cands, None, ceiling)
            small_ev, _ = self.p1(small, cands, cands[top][0] if top is not None else None, ceiling)
            if best is None or big_ev + small_ev > best:
                best = big_ev + small_ev
        return best if best is not None else self.p1(budget, cands, None, ceiling)[0]

    def plan_without(self, slots: int, budget: float, cands, ceiling) -> float:
        return self.p1(budget, cands, None, ceiling)[0] if slots <= 1 else self.p2(budget, cands, ceiling)

    def gain(self, value: float, c: float, slots: int, budget: float, cands, ceiling, lose: float) -> float:
        """Cu cât e mai bun planul „îl iau cu c” decât planul „îl las” (în bani, pe tot jocul)."""
        rest = 0.0 if slots <= 1 else self.p1(max(0.0, budget - c), cands, None, ceiling)[0]
        return value - self.cash_cost * c + rest - lose

    def cap(self, value: float, slots: int, budget: float, cands, ceiling) -> tuple[float, float]:
        """(plafonul, valoarea planului fără magazinul ăsta)."""
        lose = self.plan_without(slots, budget, cands, ceiling)
        if budget <= 0:
            return -1.0, lose
        if slots <= 1:
            return min(budget, (value - lose) / self.cash_cost), lose
        if self.gain(value, 0.0, slots, budget, cands, ceiling, lose) < 0:
            return -1.0, lose
        if self.gain(value, budget, slots, budget, cands, ceiling, lose) >= 0:
            return budget, lose
        lo, up = 0.0, budget
        for _ in range(18):
            mid = (lo + up) / 2
            if self.gain(value, mid, slots, budget, cands, ceiling, lose) >= 0:
                lo = mid
            else:
                up = mid
        return lo, lose

    def best_bid(self, rank: float, value: float, high: float, step: float, cap: float, slots: int,
                 budget: float, cands, ceiling, lose: float) -> tuple[int, float]:
        """(suma, șansa) cu cel mai mare F(sumă | oferta curentă) × câștig. Licitație „cu plic închis”:
        rivalii pun ofertele în ultimele sute de ms, deci oferta curentă spune doar unde începe."""
        lo = high + step
        if lo > cap:
            return -1, 0.0
        f_hi = self.f_win(rank, high, ceiling) if high > 0 else 0.0
        amounts = {lo, cap} | {x * self.start for x in GRID if lo < x * self.start < cap}
        if ceiling is not None and lo <= ceiling + 1 <= cap:
            amounts.add(ceiling + 1)
        best_a, best_ev, best_f = lo, -math.inf, 0.0
        for a in sorted(amounts):
            f = self.f_win(rank, a, ceiling)
            fc = 1.0 if f >= 0.999 else (f if f_hi >= f else max(0.0, (f - f_hi) / (1.0 - f_hi)))
            ev = fc * self.gain(value, a, slots, budget, cands, ceiling, lose)
            if ev > best_ev:
                best_a, best_ev, best_f = a, ev, fc
        return int(best_a), best_f
