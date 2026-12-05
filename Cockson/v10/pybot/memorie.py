"""Memoria lui Cockson între meciurile aceluiași turneu (v9).

Un fișier JSON cu ultimele meciuri. Pentru fiecare meci păstrăm ce am observat, nu decizii:
  - piata: (rang, preț ÷ cash de start) pentru toate rundele închise -> modelul pieței din meciul următor;
  - eficacitate: cât din efectul de preț asupra ratingului s-a realizat de fapt (0 = deloc, 1 = cât prezicea formula);
  - blocat_start: în câte tick-uri din primele 60 n-am avut cash de marfă (-> rezerva de cash după licitație);
  - scor, loc, echipe: rezultatul final.
Fișierul se scrie atomic (tmp + replace), ca o oprire bruscă să nu-l strice.
"""
from __future__ import annotations

import json
import logging
import os
import time

log = logging.getLogger("memorie")

MAX_MECIURI = 6


class Memorie:
    def __init__(self, path: str | None):
        self.path = path
        self.meciuri: list[dict] = []
        self.curent: dict | None = None
        if path and os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    data = json.load(f)
                self.meciuri = [m for m in data.get("meciuri", []) if isinstance(m, dict)][-MAX_MECIURI:]
            except (OSError, ValueError) as e:
                log.warning("memoria %s nu poate fi citită (%s): pornim fără", path, e)

    # ------------------------------------------------------------------ citire
    def market_obs(self, exclude: str | None = None) -> list[tuple[float, float]]:
        """Rundele din meciurile trecute (fără meciul `exclude`: un restart în același meci nu le dublează)."""
        out = []
        for m in self.meciuri:
            if exclude and m.get("cheie") == exclude:
                continue
            out += [(float(r), float(p)) for r, p in m.get("piata", []) if p]
        return out

    def eficacitate(self, implicit: float) -> float:
        """Media eficacității din meciurile trecute, trasă spre valoarea implicită (un meci = o observație)."""
        vals = [float(m["eficacitate"]) for m in self.meciuri if m.get("eficacitate") is not None]
        return (implicit + sum(vals)) / (1 + len(vals))

    def blocat_start(self) -> float | None:
        vals = [float(m["blocat_start"]) for m in self.meciuri if m.get("blocat_start") is not None]
        return sum(vals) / len(vals) if vals else None

    def rezumat(self) -> str:
        if not self.meciuri:
            return "fără meciuri anterioare"
        parts = []
        for m in self.meciuri:
            loc = f"loc {m['loc']}/{m.get('echipe', '?')}" if m.get("loc") else "fără rezultat"
            parts.append(f"{loc}, {len(m.get('piata', []))} runde")
        return f"{len(self.meciuri)} meciuri: " + "; ".join(parts)

    # ------------------------------------------------------------------ scriere
    def actualizeaza(self, cheie: str, **campuri):
        """Completează înregistrarea meciului curent (identificat după hartă) și salvează."""
        if not self.path:
            return
        if self.curent is None or self.curent.get("cheie") != cheie:
            prev = next((m for m in self.meciuri if m.get("cheie") == cheie), None)
            if prev is None:
                prev = {"cheie": cheie, "start": int(time.time())}
                self.meciuri.append(prev)
            self.curent = prev
        self.curent.update(campuri)
        self.meciuri = self.meciuri[-MAX_MECIURI:]
        self._scrie()

    def _scrie(self):
        try:
            d = os.path.dirname(os.path.abspath(self.path))
            os.makedirs(d, exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"versiune": 1, "meciuri": self.meciuri}, f)
            os.replace(tmp, self.path)
        except OSError as e:
            log.warning("memoria nu poate fi scrisă în %s: %s", self.path, e)
