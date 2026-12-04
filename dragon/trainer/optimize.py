"""Bot 4 — „Antrenorul”: caută automat parametrii din config.py care dau scorul cel mai mare.

Două moduri:
  offline  — meciuri pe simulatorul Python (sim/offline.py): sute de meciuri/minut, optimizează
             prețurile + aprovizionarea + MPC (licitația nu e simulată offline).
  arena    — meciuri reale pe serverul local (trainer/arena.py): lent (~1–2 min/meci), dar include
             licitația și adversari reali; optimizează și parametrii de licitație.

    python -m trainer.optimize --mode offline --trials 200 --out best_params.json
    python -m trainer.optimize --mode arena --trials 30 --start best_params.json --out best_params.json

Folosește Optuna (pip install optuna) dacă e instalat; altfel o căutare aleatoare locală (fără dependențe).
Rezultatul se dă botului cu:  python bot.py ... --params best_params.json
"""
from __future__ import annotations

import argparse
import json
import logging
import random
import statistics
import time

from config import Params

log = logging.getLogger("optimize")

# nume -> (tip, minim, maxim)
SPACE_PLAY = {
    "rating_weight": ("float", 0.0, 3.0),
    "default_rival_price_frac": ("float", 0.45, 0.75),
    "supply_buffer": ("float", 0.0, 0.35),
    "base_premium": ("int", 0, 3),
    "first_wave_premium": ("int", 0, 4),
    "premium_max": ("int", 2, 6),
    "spread_penalty": ("float", 0.0, 2.0),
    "order_margin_min": ("float", 1.0, 1.4),
    "min_qty_frac": ("float", 0.0, 0.25),
    "mpc_horizon": ("int", 2, 8),
    "rival_avg_ema": ("float", 0.1, 0.9),
}
SPACE_AUCTION = {
    "bid_conf": ("float", 0.25, 1.0),
    "bid_conf_top": ("float", 0.4, 1.3),
    "top_quantile": ("float", 0.1, 0.6),
    "desperate_conf": ("float", 0.8, 2.5),
    "desperate_rounds": ("int", 2, 8),
    "value_efficiency": ("float", 0.5, 1.0),
    "reserve_ticks": ("float", 0.5, 3.0),
    "max_store_spend_frac": ("float", 0.3, 0.9),
    "snipe_early_ms": ("int", 600, 3000),
    "snipe_final_ms": ("int", 120, 700),
    "snipe_final_frac": ("float", 0.5, 1.0),
    "cheap_final_frac": ("float", 0.02, 0.5),
    "scarcity_lo": ("float", 0.2, 1.0),
    "scarcity_hi": ("float", 0.9, 2.0),
    "cheap_selectivity": ("float", 0.1, 1.0),
    "open_frac": ("float", 0.02, 0.4),
    "bid_step_frac": ("float", 0.01, 0.2),
}


def apply(base: Params, values: dict) -> Params:
    p = Params(**dict(base.__dict__))
    for k, v in values.items():
        setattr(p, k, v)
    return p


def evaluate_offline(p: Params, seeds: list[int], ticks: int) -> float:
    from sim.maps import default_map, generate_map
    from sim.offline import run_match
    scores = []
    for sd in seeds:
        kind = ["default", "random", "scarcity", "crowded", "rich"][sd % 5]
        m = default_map() if kind == "default" else generate_map(kind, sd)
        r = run_match(m, ticks=ticks, dragons=1, naive=5, aggressive=6, seed=sd, params=p)
        scores.append(r["scores"]["dragon0"])
    return statistics.mean(scores)


def evaluate_arena(p: Params, seeds: list[int], args) -> float:
    from trainer.arena import run_arena
    vals = []
    for sd in seeds:
        kind = ["default", "scarcity", "crowded", "random"][sd % 4] if args.vary_maps else "default"
        r = run_arena(p, teams=args.teams, ticks=args.ticks, tick_ms=args.tick_ms, round_s=args.round_s,
                      scenario=kind, seed=sd, server=args.server, secret=args.secret)
        log.info("arena seed %d (%s): %s", sd, kind, r)
        penalty = 0 if r.get("rank") and not r.get("classification") else 100_000   # DNQ = dezastru
        vals.append(r["score"] - penalty)
    return statistics.mean(vals)


def sample(space: dict, rnd: random.Random, center: Params | None = None, scale: float = 1.0) -> dict:
    out = {}
    for k, (t, lo, hi) in space.items():
        if center is not None and rnd.random() < 0.7:
            c = getattr(center, k)
            span = (hi - lo) * 0.25 * scale
            v = min(hi, max(lo, c + rnd.uniform(-span, span)))
        else:
            v = rnd.uniform(lo, hi)
        out[k] = int(round(v)) if t == "int" else round(v, 4)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", default="offline", choices=["offline", "arena"])
    ap.add_argument("--trials", type=int, default=100)
    ap.add_argument("--seeds", type=int, default=6, help="meciuri per evaluare (offline) / 2 recomandat în arenă")
    ap.add_argument("--ticks", type=int, default=50)
    ap.add_argument("--start", default=None, help="parametri de pornire (JSON)")
    ap.add_argument("--out", default="best_params.json")
    ap.add_argument("--teams", type=int, default=20)
    ap.add_argument("--tick-ms", type=int, default=500)
    ap.add_argument("--round-s", type=int, default=2)
    ap.add_argument("--vary-maps", action="store_true")
    ap.add_argument("--server", default="http://127.0.0.1:8080")
    ap.add_argument("--secret", default="changeme-local")
    ap.add_argument("--no-optuna", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    base = Params.load(args.start)
    space = dict(SPACE_PLAY)
    if args.mode == "arena":
        space.update(SPACE_AUCTION)
    seeds = list(range(1, args.seeds + 1))

    def score(p: Params) -> float:
        if args.mode == "offline":
            return evaluate_offline(p, seeds, args.ticks)
        return evaluate_arena(p, seeds, args)

    t0 = time.time()
    base_score = score(base)
    log.info("scor de pornire: %.0f", base_score)
    best = {"score": base_score, "params": base}

    def record(p: Params, s: float, label: str):
        if s > best["score"]:
            best.update(score=s, params=p)
            p.save(args.out, {"score": s, "mode": args.mode, "baseline": base_score})
            log.info("NOU BEST %.0f (+%.0f față de start) [%s] -> %s", s, s - base_score, label, args.out)

    optuna = None
    if not args.no_optuna:
        try:
            import optuna as _o
            optuna = _o
        except ImportError:
            log.info("optuna nu e instalat -> căutare aleatoare locală (pip install optuna pentru TPE)")
    if optuna is not None:
        optuna.logging.set_verbosity(optuna.logging.WARNING)
        study = optuna.create_study(direction="maximize", sampler=optuna.samplers.TPESampler(seed=0))
        study.enqueue_trial({k: getattr(base, k) for k in space})

        def objective(trial):
            vals = {}
            for k, (t, lo, hi) in space.items():
                vals[k] = trial.suggest_int(k, lo, hi) if t == "int" else trial.suggest_float(k, lo, hi)
            p = apply(base, vals)
            s = score(p)
            record(p, s, f"trial {trial.number}")
            return s

        study.optimize(objective, n_trials=args.trials)
    else:
        rnd = random.Random(0)
        for i in range(args.trials):
            vals = sample(space, rnd, best["params"], scale=max(0.2, 1.0 - i / max(1, args.trials)))
            p = apply(base, vals)
            s = score(p)
            log.info("trial %d: %.0f (best %.0f)", i, s, best["score"])
            record(p, s, f"trial {i}")
    log.info("gata în %.0f s. Best %.0f (start %.0f). Parametri în %s",
             time.time() - t0, best["score"], base_score, args.out)
    if best["score"] <= base_score:
        log.info("nicio îmbunătățire față de start; fișierul nu a fost scris")


if __name__ == "__main__":
    main()
