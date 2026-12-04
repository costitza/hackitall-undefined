"""Bot 4 — „Antrenorul”: caută automat parametrii din config.py care dau scorul cel mai mare.

Trei moduri:
  offline  — meciuri pe simulatorul Python (sim/offline.py): sute de meciuri/minut, optimizează
             prețurile + aprovizionarea + MPC (licitația nu e simulată offline).
  auction  — simulatorul de licitație (sim/auction_sim.py), formatul de concurs: 40 de magazine,
             20 de echipe, 2 / echipă, rivali de mai multe stiluri. Câteva secunde / evaluare.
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
    "rating_horizon": ("int", 10, 300),
    "contract_ticks_pref": ("int", 5, 50),
    "default_rival_price_frac": ("float", 0.45, 0.75),
    "supply_buffer": ("float", 0.0, 0.35),
    "buffer_ref_margin": ("float", 0.3, 2.0),
    "premium_max": ("int", 2, 6),
    "order_margin_min": ("float", 1.0, 1.4),
    "min_qty_frac": ("float", 0.0, 0.25),
    "mpc_horizon": ("int", 2, 8),
    "rival_avg_ema": ("float", 0.1, 0.9),
}
# concurența la furnizori există doar contra boților reali (arena), nu contra celor scriptați offline
SPACE_SUPPLY_REAL = {
    "base_premium": ("int", 0, 3),
    "first_wave_premium": ("int", 0, 4),
    "spread_penalty": ("float", 0.0, 2.0),
}
SPACE_AUCTION = {
    "price_ratio_prior": ("float", 0.1, 0.9),
    "ratio_decay": ("float", 0.5, 1.0),
    "p_win": ("float", 0.15, 0.9),
    "overbid": ("float", 0.0, 0.6),
    "max_value_frac": ("float", 0.5, 1.0),
    "desperate_conf": ("float", 0.8, 2.5),
    "desperate_rounds": ("int", 2, 8),
    "value_efficiency": ("float", 0.5, 1.0),
    "reserve_ticks": ("float", 0.5, 3.0),
    "max_store_spend_frac": ("float", 0.3, 0.9),
    "fill_rounds": ("int", 1, 10),
    "fill_target_frac": ("float", 0.5, 1.0),
    "snipe_early_ms": ("int", 600, 3000),
    "snipe_final_ms": ("int", 120, 700),
    "open_frac": ("float", 0.05, 0.8),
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
    return scores


def evaluate_arena(p: Params, seeds: list[int], args) -> float:
    from trainer.arena import run_arena
    vals = []
    maps = ["contest", "default", "scarcity", "random"]
    for sd in seeds:
        kind = maps[sd % len(maps)] if args.vary_maps else args.map
        r = run_arena(p, teams=args.teams, ticks=args.ticks, tick_ms=args.tick_ms, round_s=args.round_s,
                      scenario=kind, seed=sd, opponents=args.opponents, opponent_cmds=args.opponent_cmd,
                      server=args.server, secret=args.secret)
        log.info("arena seed %d (%s): loc %s, scor %s", sd, kind, r.get("rank"), r.get("score"))
        penalty = 0 if r.get("rank") and not r.get("classification") else 100_000   # DNQ = dezastru
        vals.append(r["score"] - penalty)
    return vals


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
    ap.add_argument("--mode", default="offline", choices=["offline", "auction", "arena"])
    ap.add_argument("--trials", type=int, default=100)
    ap.add_argument("--seeds", type=int, default=6, help="meciuri per evaluare (offline) / 2 recomandat în arenă")
    ap.add_argument("--ticks", type=int, default=50)
    ap.add_argument("--start", default=None, help="parametri de pornire (JSON)")
    ap.add_argument("--out", default="best_params.json")
    ap.add_argument("--teams", type=int, default=20)
    ap.add_argument("--tick-ms", type=int, default=500)
    ap.add_argument("--round-s", type=int, default=2)
    ap.add_argument("--vary-maps", action="store_true", help="arena: alternează hărțile contest/default/scarcity/random")
    ap.add_argument("--map", default="contest", help="arena: harta (contest = 40 de magazine, ca la concurs)")
    ap.add_argument("--opponents", default="dragon:5,naive:7,greedy:6", help="arena: amestecul de adversari")
    ap.add_argument("--opponent-cmd", action="append", default=[],
                    help="arena: adversar extern (ex. botul unui coleg); {key} {ticks} {server} se înlocuiesc")
    ap.add_argument("--server", default="http://127.0.0.1:8080")
    ap.add_argument("--secret", default="changeme-local")
    ap.add_argument("--no-optuna", action="store_true")
    ap.add_argument("--risk", type=float, default=0.3,
                    help="obiectiv = medie − risk × abatere standard (0 = doar media)")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    base = Params.load(args.start)
    space = dict(SPACE_PLAY)
    if args.mode == "arena":
        space.update(SPACE_AUCTION)
        space.update(SPACE_SUPPLY_REAL)
    elif args.mode == "auction":
        space = {k: v for k, v in SPACE_AUCTION.items() if not k.startswith("snipe_early")}
    seeds = list(range(1, args.seeds + 1))

    def robust(vals: list[float]) -> float:
        """Media minus o parte din abatere: preferăm setări bune constant, nu uneori foarte bune și
        alteori proaste (clasamentul adună scorurile din 3 runde)."""
        if len(vals) < 2:
            return vals[0] if vals else 0.0
        return statistics.mean(vals) - args.risk * statistics.pstdev(vals)

    def score(p: Params) -> float:
        if args.mode == "offline":
            return robust(evaluate_offline(p, seeds, args.ticks))
        if args.mode == "auction":
            from sim.auction_sim import evaluate as eval_auction
            r = eval_auction(p, seeds, args.ticks, vary_mix=True)
            vals = [o["me"]["surplus"] - (100_000 if o["me"]["stores"] == 0 else 0) for o in r["runs"]]
            return robust(vals)
        return robust(evaluate_arena(p, seeds, args))

    t0 = time.time()
    base_score = score(base)
    log.info("scor de pornire: %.0f", base_score)
    best = {"score": base_score, "params": base}
    # scriem mereu fișierul (cu parametrii de pornire), ca etapele următoare să poată porni din el
    base.save(args.out, {"score": base_score, "mode": args.mode, "baseline": base_score})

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
        log.info("nicio îmbunătățire față de start; %s conține parametrii de pornire", args.out)


if __name__ == "__main__":
    main()
