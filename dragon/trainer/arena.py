"""Arena pe serverul LOCAL: un meci complet (licitație + joc) cu botul nostru contra unui amestec de
adversari, pe harta aleasă. Totul automat prin API-ul de organizator.

    python -m trainer.arena --teams 20 --ticks 50 --tick-ms 500 --round-s 2 --map default
    python -m trainer.arena --map scarcity --params best_params.json --opponents "dragon:5,naive:7,greedy:7"
    python -m trainer.arena --opponent-cmd "python ../Cockson/pybot/bot.py --api-key {key} --playing-ticks {ticks}"

Necesită serverul pornit cu profilul local (admin secret `changeme-local`).
Cheile echipelor create de arenă se țin în trainer/arena_keys.json (serverul local le pierde la restart;
arena le recreează automat).
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import random
import shlex
import subprocess
import sys
import tempfile
import time
import uuid

from client import ApiError, Client
from config import Params
from sim.maps import SCENARIOS, generate_map, map_zip

log = logging.getLogger("arena")
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
KEYS_FILE = os.path.join(HERE, "arena_keys.json")


class Admin:
    def __init__(self, server: str, secret: str):
        self.c = Client(server, "", admin_secret=secret, timeout=15)

    def get(self, path):
        return self.c.request("GET", path, admin=True)

    def post(self, path, body=None):
        return self.c.request("POST", path, body, admin=True)

    def upload_map(self, zip_bytes: bytes) -> int:
        boundary = uuid.uuid4().hex
        body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"map.zip\"\r\n"
                f"Content-Type: application/zip\r\n\r\n").encode() + zip_bytes + f"\r\n--{boundary}--\r\n".encode()
        r = self.c.request("POST", "/admin/map/upload", admin=True, raw_body=body,
                           content_type=f"multipart/form-data; boundary={boundary}")
        return int(r["mapId"])


def ensure_teams(admin: Admin, n: int) -> list[dict]:
    """Întoarce n echipe {id, name, key}, create/reparate la nevoie."""
    keys = {}
    if os.path.exists(KEYS_FILE):
        with open(KEYS_FILE, encoding="utf-8") as f:
            keys = json.load(f)
    existing = {t["name"]: t for t in admin.get("/admin/teams") if not t.get("spectator")}
    out = []
    names = [f"Arena {i:02d}" for i in range(1, n + 1)]
    missing = [nm for nm in names if nm not in existing]
    for i in range(0, len(missing), 30):
        for t in admin.post("/admin/teams/named-bulk", {"names": missing[i:i + 30]}):
            keys[t["name"]] = t["apiKey"]
            existing[t["name"]] = {"id": t["id"], "name": t["name"]}
    for nm in names:
        if nm not in keys:                       # echipa există dar am pierdut cheia
            t = admin.post(f"/admin/teams/{existing[nm]['id']}/reset-key")
            keys[nm] = t["apiKey"]
        out.append({"id": int(existing[nm]["id"]), "name": nm, "key": keys[nm]})
    with open(KEYS_FILE, "w", encoding="utf-8") as f:
        json.dump(keys, f, indent=2)
    return out


def perturbed(base: Params, rnd: random.Random, style: str) -> Params:
    """Variante ale botului nostru ca adversari (mai agresiv / mai prudent)."""
    p = Params(**{k: v for k, v in base.__dict__.items()})
    if style == "aggressive":
        p.bid_conf, p.bid_conf_top, p.max_store_spend_frac = 0.8, 1.0, 0.8
        p.base_premium, p.first_wave_premium = 2, 3
    elif style == "cheap":
        p.bid_conf, p.bid_conf_top, p.max_store_spend_frac = 0.35, 0.5, 0.45
    p.rating_weight *= rnd.uniform(0.5, 1.5)
    p.supply_buffer = rnd.uniform(0.0, 0.25)
    return p


def run_arena(params: Params, teams: int = 20, ticks: int = 50, tick_ms: int = 500, round_s: int = 2,
              scenario: str = "default", seed: int = 0, opponents: str = "dragon:5,naive:7,greedy:7",
              opponent_cmds: list[str] | None = None, server: str = "http://127.0.0.1:8080",
              secret: str = "changeme-local", auction_strategy: str | None = None, keep_logs: bool = True) -> dict:
    admin = Admin(server, secret)
    rnd = random.Random(seed)
    roster = ensure_teams(admin, teams)
    status = admin.get("/admin/status")
    if status.get("gameId") and str(status.get("gameStatus")) in ("AUCTION", "PLAYING"):
        admin.post(f"/admin/game/{status['gameId']}/cancel")
        time.sleep(0.5)
    map_id = None
    if scenario != "default":
        map_id = admin.upload_map(map_zip(generate_map(scenario, seed)))
    body = {"name": f"arena {scenario} {seed}", "tickIntervalMs": tick_ms, "playingTicks": ticks,
            "auctionRoundDurationSeconds": round_s, "startingBalance": 100000,
            "participatingTeamIds": [t["id"] for t in roster], "mapId": map_id}
    if auction_strategy:
        body["auctionStrategy"] = auction_strategy
    gid = admin.post("/admin/game/init", body)["gameId"]
    admin.post(f"/admin/game/{gid}/publish")

    logdir = os.path.join(HERE, "logs")
    os.makedirs(logdir, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix="arena_")
    py = sys.executable
    procs = []

    def launch(cmd: list[str], name: str):
        f = open(os.path.join(logdir, f"{name}.log"), "w", encoding="utf-8")
        procs.append((subprocess.Popen(cmd, cwd=ROOT, stdout=f, stderr=subprocess.STDOUT), f, name))

    me = roster[0]
    ppath = os.path.join(tmp, "me.json")
    params.save(ppath)
    launch([py, "-u", "bot.py", "--server", server, "--api-key", me["key"], "--playing-ticks", str(ticks),
            "--params", ppath], "me")
    slots = roster[1:]
    plan = []
    for part in opponents.split(","):
        if ":" in part:
            kind, n = part.split(":")
            plan += [kind.strip()] * int(n)
    cmds = list(opponent_cmds or [])
    k = 0                                         # index în plan (fără sloturile cu comenzi externe)
    for i, t in enumerate(slots):
        if cmds:
            cmd = cmds.pop(0).format(key=t["key"], ticks=ticks, server=server, python="python")
            parts = shlex.split(cmd.replace("\\", "/"))
            # „python” din comandă = același interpretor care rulează arena (evită shim-uri stricate)
            if parts and parts[0].lower() in ("python", "python3", "py", "python.exe"):
                parts[0] = py
            if "--server" not in parts:
                parts += ["--server", server]
            launch(parts, f"opp{i:02d}-cmd")
            continue
        kind = plan[k] if k < len(plan) else "naive"
        k += 1
        if kind == "dragon":
            pp = perturbed(params, rnd, rnd.choice(["aggressive", "cheap", "same"]))
            path = os.path.join(tmp, f"opp{i}.json")
            pp.save(path)
            launch([py, "-u", "bot.py", "--server", server, "--api-key", t["key"], "--playing-ticks", str(ticks),
                    "--params", path, "--log-level", "WARNING"], f"opp{i:02d}-dragon")
        else:
            style = "greedy" if kind == "greedy" else "naive"
            launch([py, "-u", "-m", "trainer.naive_bot", "--server", server, "--api-key", t["key"],
                    "--bid-frac", f"{rnd.uniform(0.1, 0.45):.2f}", "--margin", f"{rnd.uniform(1.1, 1.8):.2f}",
                    "--qty", str(rnd.randint(10, 80)), "--style", style], f"opp{i:02d}-{style}")
    # așteptăm conectarea tuturor
    deadline = time.time() + 60
    while time.time() < deadline:
        lobby = admin.get("/admin/lobby")
        ids = {t["id"] for t in roster}
        connected = sum(1 for t in lobby.get("teams", []) if t.get("id") in ids and t.get("connected"))
        if connected >= len(roster):
            break
        time.sleep(1)
    admin.post(f"/admin/game/{gid}/start-auction")
    n_stores = len(generate_map(scenario, seed)["stores"]) if scenario != "default" else 24
    budget = n_stores * (round_s + 1) + ticks * tick_ms / 1000 + 60
    end = time.time() + budget
    for p, f, _ in procs:
        try:
            p.wait(timeout=max(1, end - time.time()))
        except subprocess.TimeoutExpired:
            p.kill()
        f.close()
    for p, f, _ in procs:
        if p.poll() is None:
            p.kill()
    lb = Client(server, me["key"]).leaderboard()
    rows = lb if isinstance(lb, list) else lb.get("leaderboard") or lb.get("entries") or []
    rows = sorted(rows, key=lambda e: -int(e.get("score") or 0))
    rank, score, cls = None, 0, None
    for i, e in enumerate(rows, 1):
        if e.get("teamName") == me["name"]:
            rank, score, cls = i, int(e.get("score") or 0), e.get("classificationStatus")
    best_other = max((int(e.get("score") or 0) for e in rows if e.get("teamName") != me["name"]), default=0)
    return {"rank": rank, "score": score, "classification": cls, "teams": len(rows),
            "margin_vs_best_other": score - best_other, "game_id": gid}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--server", default="http://127.0.0.1:8080")
    ap.add_argument("--secret", default="changeme-local")
    ap.add_argument("--teams", type=int, default=20)
    ap.add_argument("--ticks", type=int, default=50)
    ap.add_argument("--tick-ms", type=int, default=500)
    ap.add_argument("--round-s", type=int, default=2)
    ap.add_argument("--map", default="default", choices=SCENARIOS)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--params", default=None)
    ap.add_argument("--opponents", default="dragon:5,naive:7,greedy:7")
    ap.add_argument("--opponent-cmd", action="append", default=[],
                    help="comandă pentru un adversar extern; {key} {ticks} {server} se înlocuiesc")
    ap.add_argument("--auction-strategy", default=None, choices=[None, "SEQUENTIAL", "ZONE_PARALLEL"])
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    r = run_arena(Params.load(a.params), a.teams, a.ticks, a.tick_ms, a.round_s, a.map, a.seed, a.opponents,
                  a.opponent_cmd, a.server, a.secret, a.auction_strategy)
    print(json.dumps(r, indent=2))


if __name__ == "__main__":
    main()
