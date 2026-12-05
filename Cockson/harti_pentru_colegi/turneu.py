"""Turneu pe serverul LOCAL între boții echipei: Cockson (pybot), Benjamin v1/v2, Dragon (+ un bot naiv).

Fiecare meci: creează jocul cu N echipe, pornește boții, pornește licitația, așteaptă finalul și
citește clasamentul. După toate meciurile afișează media pe fiecare bot.

    python turneu.py                                    # 12 echipe = 3 × fiecare bot, 1 meci
    python turneu.py --meciuri 5                        # 5 meciuri, media la final
    python turneu.py --boti "cockson:4,dragon:4,benjamin2:4"
    python turneu.py --ticks 100 --tick-ms 500 --runda-s 3
    python turneu.py --actualizeaza                     # recopiază boții colegilor din repo-ul GitHub

Boții colegilor rulează din copiile din D:\\SpiceRush-main\\SpiceRush-main\\boti (nu din folderul GitHub).
Botul Cockson rulează din D:\\SpiceRush-main\\SpiceRush-main\\pybot.
Necesită serverul pornit cu profilul local (secret de admin `changeme-local`).
Doar biblioteca standard Python. Boții lui Benjamin folosesc boti/benjamin/.venv (requests + sseclient-py).
"""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import shutil
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.request

AICI = os.path.dirname(os.path.abspath(__file__))
RADACINA = os.path.dirname(AICI)                       # D:\SpiceRush-main\SpiceRush-main
FISIER_CHEI = os.path.join(AICI, "chei_echipe.json")
VENV_BENJAMIN = os.path.join(RADACINA, "boti", "benjamin", ".venv", "Scripts", "python.exe")
REPO_GITHUB = r"C:\Users\Alex\Documents\GitHub\hackitall-undefined"

# Cum pornește fiecare bot. {py} {server} {key} {ticks} {memdir} {echipa} {nume} se înlocuiesc la pornire.
BOTI = {
    # Cockson v9: plan de licitație pe modelul pieței + memorie între meciurile turneului (ca Dragon v8/v9)
    "cockson":   {"nume": "Cockson", "cwd": "pybot",
                  "cmd": ["{py}", "-u", "bot.py", "--server", "{server}", "--api-key", "{key}",
                          "--playing-ticks", "{ticks}", "--memory", "{memdir}/memorie_{echipa}.json"]},
    # Cockson v8 înghețat (copie din pybot înainte de v9), pentru comparație cu botul curent
    "cockson8":  {"nume": "Cockson v8", "cwd": "boti/cockson_v8",
                  "cmd": ["{py}", "-u", "bot.py", "--server", "{server}", "--api-key", "{key}",
                          "--playing-ticks", "{ticks}"]},
    "cockson7":  {"nume": "Cockson v7", "cwd": "pybot",
                  "cmd": ["{py}", "-u", "bot.py", "--server", "{server}", "--api-key", "{key}",
                          "--playing-ticks", "{ticks}", "--v7"]},
    "cockson_v1": {"nume": "Cockson v1", "cwd": "boti/cockson_v1",
                   "cmd": ["{py}", "-u", "bot.py", "--server", "{server}", "--api-key", "{key}",
                           "--playing-ticks", "{ticks}"]},
    "benjamin1": {"nume": "Benjamin v1", "cwd": "boti/benjamin/version1", "venv": True,
                  "cmd": ["{py}", "-u", "main.py", "--server", "{server}", "--api-key", "{key}"]},
    "benjamin2": {"nume": "Benjamin v2", "cwd": "boti/benjamin/version2", "venv": True,
                  "cmd": ["{py}", "-u", "main.py", "--server", "{server}", "--api-key", "{key}"]},
    "benjamin3": {"nume": "Benjamin v3", "cwd": "boti/benjamin/version3", "venv": True,
                  "cmd": ["{py}", "-u", "main.py", "--server", "{server}", "--api-key", "{key}"]},
    "benjamin4": {"nume": "Benjamin v4", "cwd": "boti/benjamin/version4", "venv": True,
                  "cmd": ["{py}", "-u", "main.py", "--server", "{server}", "--api-key", "{key}", "--name", "", "--playing-ticks", "{ticks}"]},
    "benjamin5": {"nume": "Benjamin v5", "cwd": "boti/benjamin/version5", "venv": True,
                  "cmd": ["{py}", "-u", "main.py", "--server", "{server}", "--api-key", "{key}", "--name", "", "--playing-ticks", "{ticks}"]},
    "benjamin6": {"nume": "Benjamin v6", "cwd": "boti/benjamin/version6", "venv": True,
                  "cmd": ["{py}", "-u", "main.py", "--server", "{server}", "--api-key", "{key}", "--name", "", "--playing-ticks", "{ticks}"]},
    "benjamin7": {"nume": "Benjamin v7", "cwd": "boti/benjamin/version7", "venv": True,
                  "cmd": ["{py}", "-u", "main.py", "--server", "{server}", "--api-key", "{key}", "--name", "", "--playing-ticks", "{ticks}"]},
    # Benjamin v8: beam search + bandit care învață între meciuri; starea e separată pe echipă și ține cât un turneu
    "benjamin8": {"nume": "Benjamin v8", "cwd": "boti/benjamin/version8", "venv": True,
                  "cmd": ["{py}", "-u", "main.py", "--server", "{server}", "--api-key", "{key}", "--name", "",
                          "--playing-ticks", "{ticks}", "--state-file", "{memdir}/memorie_{echipa}.json"]},
    # Benjamin v9: beam search cu nucleu Rust (benjamin_core); fără el rulează varianta Python (bot/py_core.py)
    "benjamin9": {"nume": "Benjamin v9", "cwd": "boti/benjamin/version9", "venv": True,
                  "cmd": ["{py}", "-u", "-m", "bot.main", "--server", "{server}", "--api-key", "{key}", "--name", "",
                          "--playing-ticks", "{ticks}", "--state-file", "{memdir}/memorie_{echipa}.json"]},
    # Benjamin v10: beam search + aprovizionare MILP (highspy + numpy; fără ele, aprovizionarea veche)
    "benjamin10": {"nume": "Benjamin v10", "cwd": "boti/benjamin/version10", "venv": True,
                   "cmd": ["{py}", "-u", "main.py", "--server", "{server}", "--api-key", "{key}", "--name", "",
                           "--playing-ticks", "{ticks}", "--state-file", "{memdir}/memorie_{echipa}.json"]},
    # Dragon actual = versiunea v2 de pe GitHub (citește storeIds); memoria e separată pentru fiecare echipă
    "dragon":    {"nume": "Dragon", "cwd": "boti/dragon",
                  "cmd": ["{py}", "-u", "versiuni/v2/bot.py", "--server", "{server}", "--api-key", "{key}",
                          "--playing-ticks", "{ticks}", "--memory", "{memdir}/memorie_{echipa}.json"]},
    # Dragon v4 (preț corect pentru rating, spion reparat) și v5 (v4 + robustețe în războiul furnizorilor)
    "dragon4":   {"nume": "Dragon v4", "cwd": "boti/dragon",
                  "cmd": ["{py}", "-u", "versiuni/v4/bot.py", "--server", "{server}", "--api-key", "{key}",
                          "--playing-ticks", "{ticks}", "--memory", "{memdir}/memorie_{echipa}.json"]},
    "dragon5":   {"nume": "Dragon v5", "cwd": "boti/dragon",
                  "cmd": ["{py}", "-u", "versiuni/v5/bot.py", "--server", "{server}", "--api-key", "{key}",
                          "--playing-ticks", "{ticks}", "--memory", "{memdir}/memorie_{echipa}.json"]},
    # Dragon v6 de pe GitHub („dragon v6 ultimate”): licitație contra „toți pe ținta nr. 1”, robustețe la furnizori
    "dragon6":   {"nume": "Dragon v6", "cwd": "boti/dragon",
                  "cmd": ["{py}", "-u", "versiuni/v6/bot.py", "--server", "{server}", "--api-key", "{key}",
                          "--playing-ticks", "{ticks}", "--memory", "{memdir}/memorie_{echipa}.json"]},
    # Dragon v7 / v8 de pe GitHub; v8 („ultra”) învață între meciuri din fișierul de memorie al echipei
    "dragon7":   {"nume": "Dragon v7", "cwd": "boti/dragon",
                  "cmd": ["{py}", "-u", "versiuni/v7/bot.py", "--server", "{server}", "--api-key", "{key}",
                          "--playing-ticks", "{ticks}", "--memory", "{memdir}/memorie_{echipa}.json"]},
    "dragon8":   {"nume": "Dragon v8", "cwd": "boti/dragon",
                  "cmd": ["{py}", "-u", "versiuni/v8/bot.py", "--server", "{server}", "--api-key", "{key}",
                          "--playing-ticks", "{ticks}", "--memory", "{memdir}/memorie_{echipa}.json"]},
    # Dragon v9 de pe GitHub (ultima versiune a lui Dragon)
    "dragon9":   {"nume": "Dragon v9", "cwd": "boti/dragon",
                  "cmd": ["{py}", "-u", "versiuni/v9/bot.py", "--server", "{server}", "--api-key", "{key}",
                          "--playing-ticks", "{ticks}", "--memory", "{memdir}/memorie_{echipa}.json"]},
    # Dragon v17: o singură strategie (decizie all-in calculată + plan de licitație pe rang)
    "dragon17":  {"nume": "Dragon v17", "cwd": "boti/dragon",
                  "cmd": ["{py}", "-u", "versiuni/v17/bot.py", "--server", "{server}", "--api-key", "{key}",
                          "--playing-ticks", "{ticks}", "--memory", "{memdir}/memorie_{echipa}.json"]},
    # Dragon v2 fără MPC: prețuri doar din grilă (opțiunea --no-mpc a botului)
    "dragon_fara_mpc": {"nume": "Dragon fara MPC", "cwd": "boti/dragon",
                        "cmd": ["{py}", "-u", "versiuni/v2/bot.py", "--server", "{server}", "--api-key", "{key}",
                                "--playing-ticks", "{ticks}", "--memory", "{memdir}/memorie_{echipa}.json", "--no-mpc"]},
    # Dragon vechi = Dragonul cu care am jucat până acum (v1)
    "dragon_vechi": {"nume": "Dragon vechi", "cwd": "boti/dragon_vechi",
                     "cmd": ["{py}", "-u", "bot.py", "--server", "{server}", "--api-key", "{key}",
                             "--playing-ticks", "{ticks}", "--memory", "{memdir}/memorie_{echipa}.json"]},
    # Boții lui Costitza cu alte „ideologii” (competitors/), ca turneul să semene cu un concurs real
    # Warren: investitorul: licitează doar 12–32k pe magazine medii, păstrează cash, contracte lungi, preț stabil
    "warren": {"nume": "Warren", "cwd": "boti/competitors",
            "cmd": ["{py}", "-u", "run_bot.py", "--bot", "warren", "--server", "{server}", "--api-key", "{key}",
                    "--name", "{nume}"]},
    # Blitz: dumping: magazine cu raft mare (până la 68k), vinde la cost+3 primele 90 de ticuri, apoi scump
    "blitz": {"nume": "Blitz", "cwd": "boti/competitors",
           "cmd": ["{py}", "-u", "run_bot.py", "--bot", "blitz", "--server", "{server}", "--api-key", "{key}",
                   "--name", "{nume}"]},
    # Cartel: păstrează 65k cash și blochează furnizorii ieftini la tick 0 cu contracte de durată maximă și primă
    "cartel": {"nume": "Cartel", "cwd": "boti/competitors",
            "cmd": ["{py}", "-u", "run_bot.py", "--bot", "cartel", "--server", "{server}", "--api-key", "{key}",
                    "--name", "{nume}"]},
    # Shark: stă pe tușă primele 28% din runde, apoi ia 2 magazine la 12–38k; marjă mare, lichidare la final
    "shark": {"nume": "Shark", "cwd": "boti/competitors",
           "cmd": ["{py}", "-u", "run_bot.py", "--bot", "shark", "--server", "{server}", "--api-key", "{key}",
                   "--name", "{nume}"]},
    # Subsidizer: doar magazine din 2–3 zone (până la 76k), preț mai mare unde zona e monopol
    "subsidizer": {"nume": "Subsidizer", "cwd": "boti/competitors",
                "cmd": ["{py}", "-u", "run_bot.py", "--bot", "subsidizer", "--server", "{server}", "--api-key", "{key}",
                        "--name", "{nume}"]},
    # Surfer: contracte scurte la început, contracte lungi chiar înaintea valurilor de expirare
    "surfer": {"nume": "Surfer", "cwd": "boti/competitors",
            "cmd": ["{py}", "-u", "run_bot.py", "--bot", "surfer", "--server", "{server}", "--api-key", "{key}",
                    "--name", "{nume}"]},
    # Vulture: stoc-tampon 40%, urcă prețul la 0,82·R când vecinii rămân fără marfă
    "vulture": {"nume": "Vulture", "cwd": "boti/competitors",
             "cmd": ["{py}", "-u", "run_bot.py", "--bot", "vulture", "--server", "{server}", "--api-key", "{key}",
                     "--name", "{nume}"]},
    # Personas lui Dragon (trainer/personas): Dragon v8 cu alți parametri = alt stil de joc. Fără memoriile mem_*
    # pre-antrenate (fiecare echipă pornește de la zero, ca ceilalți boți). two-mid și ultra-sniper nu sunt aici: v8
    # le ignoră parametrii-cheie (codul lor n-a fost urcat pe GitHub).
    # Merge aproape all-in pe cel mai bun magazin (97% din cash), țintește doar topul 8%
    "p_allin_top": {"nume": "Dragon allin-top", "cwd": "boti/dragon",
        "cmd": ["{py}", "-u", "versiuni/v8/bot.py", "--server", "{server}", "--api-key", "{key}",
                "--playing-ticks", "{ticks}", "--memory", "{memdir}/memorie_{echipa}.json",
                "--params", "trainer/personas/allin-top.json"]},
    # Rezervă minimă, vrea două magazine foarte bune (al doilea doar peste 1,2 × mediana)
    "p_big_spender": {"nume": "Dragon big-spender", "cwd": "boti/dragon",
        "cmd": ["{py}", "-u", "versiuni/v8/bot.py", "--server", "{server}", "--api-key", "{key}",
                "--playing-ticks", "{ticks}", "--memory", "{memdir}/memorie_{echipa}.json",
                "--params", "trainer/personas/big-spender.json"]},
    # Ia imediat primul magazin bun (top 50%), nu așteaptă niciodată o țintă mai bună
    "p_early_grabber": {"nume": "Dragon early-grabber", "cwd": "boti/dragon",
        "cmd": ["{py}", "-u", "versiuni/v8/bot.py", "--server", "{server}", "--api-key", "{key}",
                "--playing-ticks", "{ticks}", "--memory", "{memdir}/memorie_{echipa}.json",
                "--params", "trainer/personas/early-grabber.json"]},
    # Stoc minim, contracte scurte, cash maxim la licitație
    "p_lean_supply": {"nume": "Dragon lean-supply", "cwd": "boti/dragon",
        "cmd": ["{py}", "-u", "versiuni/v8/bot.py", "--server", "{server}", "--api-key", "{key}",
                "--playing-ticks", "{ticks}", "--memory", "{memdir}/memorie_{echipa}.json",
                "--params", "trainer/personas/lean-supply.json"]},
    # Privește departe: rating pe 140 de tick-uri, MPC pe 8 pași (stil Benjamin)
    "p_long_horizon": {"nume": "Dragon long-horizon", "cwd": "boti/dragon",
        "cmd": ["{py}", "-u", "versiuni/v8/bot.py", "--server", "{server}", "--api-key", "{key}",
                "--playing-ticks", "{ticks}", "--memory", "{memdir}/memorie_{echipa}.json",
                "--params", "trainer/personas/long-horizon.json"]},
    # Licitează sus pe tot (chilipiruri până la 25%, magazine fără ofertă până la 20%)
    "p_overbidder": {"nume": "Dragon overbidder", "cwd": "boti/dragon",
        "cmd": ["{py}", "-u", "versiuni/v8/bot.py", "--server", "{server}", "--api-key", "{key}",
                "--playing-ticks", "{ticks}", "--memory", "{memdir}/memorie_{echipa}.json",
                "--params", "trainer/personas/overbidder.json"]},
    # Foarte răbdător: doar topul 5%, așteaptă mereu ținta cea mai bună
    "p_patient_top": {"nume": "Dragon patient-top", "cwd": "boti/dragon",
        "cmd": ["{py}", "-u", "versiuni/v8/bot.py", "--server", "{server}", "--api-key", "{key}",
                "--playing-ticks", "{ticks}", "--memory", "{memdir}/memorie_{echipa}.json",
                "--params", "trainer/personas/patient-top.json"]},
    # Preț mare, ignoră aproape ratingul (marjă maximă pe unitate)
    "p_premium_pricer": {"nume": "Dragon premium-pricer", "cwd": "boti/dragon",
        "cmd": ["{py}", "-u", "versiuni/v8/bot.py", "--server", "{server}", "--api-key", "{key}",
                "--playing-ticks", "{ticks}", "--memory", "{memdir}/memorie_{echipa}.json",
                "--params", "trainer/personas/premium-pricer.json"]},
    # Preț mic pentru rating și cotă de piață (rating × 2,5, rivali presupuși ieftini)
    "p_price_warrior": {"nume": "Dragon price-warrior", "cwd": "boti/dragon",
        "cmd": ["{py}", "-u", "versiuni/v8/bot.py", "--server", "{server}", "--api-key", "{key}",
                "--playing-ticks", "{ticks}", "--memory", "{memdir}/memorie_{echipa}.json",
                "--params", "trainer/personas/price-warrior.json"]},
    # Acaparează capacitatea furnizorilor ieftini la start (contracte lungi mari, prime mari)
    "p_supply_hog": {"nume": "Dragon supply-hog", "cwd": "boti/dragon",
        "cmd": ["{py}", "-u", "versiuni/v8/bot.py", "--server", "{server}", "--api-key", "{key}",
                "--playing-ticks", "{ticks}", "--memory", "{memdir}/memorie_{echipa}.json",
                "--params", "trainer/personas/supply-hog.json"]},
    # Personas noi (făcute de noi, tot pe Dragon v8): strategii pe care nu le acoperă cele 10 ale lui Dragon
    # Parazitul: al doilea magazin în zona țintei unui rival (până la 25% din cash), ca să-i ia clienții; rating mai valoros acolo
    "p_parasite": {"nume": "Dragon parasite", "cwd": "boti/dragon",
        "cmd": ["{py}", "-u", "versiuni/v8/bot.py", "--server", "{server}", "--api-key", "{key}",
                "--playing-ticks", "{ticks}", "--memory", "{memdir}/memorie_{echipa}.json",
                "--params", "trainer/personas/parasite.json"]},
    # Război de rating: în zonele țintelor rivale ratingul valorează de 2,5 ori mai mult (preț mai mic acolo), stoc mai mare ca să nu rămână niciodată cu raftul gol
    "p_rating_war": {"nume": "Dragon rating-war", "cwd": "boti/dragon",
        "cmd": ["{py}", "-u", "versiuni/v8/bot.py", "--server", "{server}", "--api-key", "{key}",
                "--playing-ticks", "{ticks}", "--memory", "{memdir}/memorie_{echipa}.json",
                "--params", "trainer/personas/rating-war.json"]},
    # Vânătorul de chilipiruri: nu intră în războiul pe magazinele de top (cel mult ~35% din cash pe unul), păstrează ~45k pentru marfă, ia magazinele pe care nu le vrea nimeni
    "p_bargain_hunter": {"nume": "Dragon bargain-hunter", "cwd": "boti/dragon",
        "cmd": ["{py}", "-u", "versiuni/v8/bot.py", "--server", "{server}", "--api-key", "{key}",
                "--playing-ticks", "{ticks}", "--memory", "{memdir}/memorie_{echipa}.json",
                "--params", "trainer/personas/bargain-hunter.json"]},
    # Costul minim: fără prime la furnizori, doar cel mai ieftin furnizor, contracte lungi fără trepte; acceptă să stea în coadă ca să plătească mai puțin pe unitate
    "p_cost_cutter": {"nume": "Dragon cost-cutter", "cwd": "boti/dragon",
        "cmd": ["{py}", "-u", "versiuni/v8/bot.py", "--server", "{server}", "--api-key", "{key}",
                "--playing-ticks", "{ticks}", "--memory", "{memdir}/memorie_{echipa}.json",
                "--params", "trainer/personas/cost-cutter.json"]},
    # Lunetistul tăcut: nu licitează deloc devreme (nu-și arată interesul), doar o ofertă în ultimele ~70 ms, direct la plafon
    "p_silent_sniper": {"nume": "Dragon silent-sniper", "cwd": "boti/dragon",
        "cmd": ["{py}", "-u", "versiuni/v8/bot.py", "--server", "{server}", "--api-key", "{key}",
                "--playing-ticks", "{ticks}", "--memory", "{memdir}/memorie_{echipa}.json",
                "--params", "trainer/personas/silent-sniper.json"]},
    "naiv":      {"nume": "Naiv", "cwd": "boti/dragon_vechi",
                  "cmd": ["{py}", "-u", "-m", "trainer.naive_bot", "--server", "{server}", "--api-key", "{key}"]},
}


class Admin:
    def __init__(self, server: str, secret: str):
        self.server, self.secret = server.rstrip("/").replace("://localhost", "://127.0.0.1"), secret

    def req(self, method: str, path: str, body=None):
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(self.server + path, data=data, method=method)
        r.add_header("X-Admin-Secret", self.secret)
        if data is not None:
            r.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(r, timeout=15) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"{method} {path} -> HTTP {e.code}: {e.read().decode(errors='replace')}") from None


from harti.generare import (DEFAULT_FURNIZORI, FISIER_CONTUR, MARFA_MAX, MARFA_MIN, TIPURI_HARTA, _yaml,  # noqa: F401
                            genereaza_harta, harta_colegi, harta_dragon, harta_pentru_meci, harta_zip, seteaza_marfa)


def incarca_harta(admin: "Admin", harta: dict) -> int:
    import uuid
    b = uuid.uuid4().hex
    corp = (f"--{b}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"harta.zip\"\r\n"
            f"Content-Type: application/zip\r\n\r\n").encode() + harta_zip(harta) + f"\r\n--{b}--\r\n".encode()
    r = urllib.request.Request(admin.server + "/admin/map/upload", data=corp, method="POST")
    r.add_header("X-Admin-Secret", admin.secret)
    r.add_header("Content-Type", f"multipart/form-data; boundary={b}")
    try:
        with urllib.request.urlopen(r, timeout=30) as resp:
            return int(json.loads(resp.read())["mapId"])
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"încărcarea hărții a eșuat: HTTP {e.code}: {e.read().decode(errors='replace')}") from None


def actualizeaza_boti(sursa: str):
    """Copiază (doar citind din repo) boții colegilor în D:\\...\\boti. Păstrează .venv-ul lui Benjamin."""
    ign = shutil.ignore_patterns("__pycache__", ".venv", ".idea", "logs", "*.log", "arena_keys.json", "*.pyc")
    for rel in tuple(os.path.join("benjamin", f"version{v}") for v in range(1, 11)) + ("dragon",):
        src, dst = os.path.join(sursa, rel), os.path.join(RADACINA, "boti", rel)
        if not os.path.isdir(src):
            print(f"  lipsește {src}, sar peste")
            continue
        if os.path.exists(dst):
            shutil.rmtree(dst)
        shutil.copytree(src, dst, ignore=ign)
        print(f"  actualizat {dst}")


def echipe_pentru(admin: Admin, cereri: dict[str, int]) -> dict[str, list[dict]]:
    """Pentru fiecare bot, echipele lui ({id, name, key}). Le creează la nevoie, cu numele botului."""
    chei = {}
    if os.path.exists(FISIER_CHEI):
        with open(FISIER_CHEI, encoding="utf-8") as f:
            chei = json.load(f)
    existente = {t["name"]: t for t in admin.req("GET", "/admin/teams") if not t.get("spectator")}
    nume = {b: [f"{BOTI[b]['nume']} {i}" for i in range(1, n + 1)] for b, n in cereri.items()}
    lipsa = [n for lst in nume.values() for n in lst if n not in existente]
    for i in range(0, len(lipsa), 30):
        for t in admin.req("POST", "/admin/teams/named-bulk", {"names": lipsa[i:i + 30]}):
            chei[t["name"]] = t["apiKey"]
            existente[t["name"]] = {"id": t["id"], "name": t["name"]}
    out = {}
    for b, lst in nume.items():
        out[b] = []
        for n in lst:
            if n not in chei:  # echipa există, dar nu-i știm cheia (ex. fișier șters): o resetăm
                chei[n] = admin.req("POST", f"/admin/teams/{existente[n]['id']}/reset-key")["apiKey"]
            out[b].append({"id": int(existente[n]["id"]), "name": n, "key": chei[n]})
    with open(FISIER_CHEI, "w", encoding="utf-8") as f:
        json.dump(chei, f, indent=2)
    return out


def opreste_jocurile_active(admin: Admin):
    for g in admin.req("GET", "/admin/games") or []:
        if str(g.get("status")) in ("CREATED", "AUCTION", "PLAYING"):
            print(f"  anulez jocul activ {g['gameId']} ({g.get('gameName')}, {g.get('status')})")
            admin.req("POST", f"/admin/game/{g['gameId']}/cancel")


# Memoria lui Dragon (v8 învață între meciuri) ține doar cât un turneu: altfel, după zeci de meciuri pe harta
# noastră, Dragon ar porni fiecare turneu antrenat pe ea, iar ceilalți boți nu (bias în favoarea lui).
DIR_MEMORIE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs", "memorie_dragon")


def comanda(bot: str, echipa: dict, server: str, ticks: int) -> tuple[list[str], str]:
    spec = BOTI[bot]
    py = VENV_BENJAMIN if spec.get("venv") and os.path.exists(VENV_BENJAMIN) else sys.executable
    cmd = [p.format(py=py, server=server, key=echipa["key"], ticks=ticks, memdir=DIR_MEMORIE,
                    echipa=echipa["name"].replace(" ", "_"), nume=echipa["name"]) for p in spec["cmd"]]
    return cmd, os.path.join(RADACINA, spec["cwd"])


def un_meci(admin: Admin, echipe: dict[str, list[dict]], a, nr: int) -> list[dict]:
    opreste_jocurile_active(admin)
    toate = [(b, t) for b, lst in echipe.items() for t in lst]
    random.shuffle(toate)  # ordinea de pornire diferă de la un meci la altul
    n_magazine = 24
    map_id = None
    harta, seed = None, None
    tip, marfa = None, 1.25
    if a.harta != "default" and 2 * len(toate) != 24:
        # 2 magazine per echipă, ca la concurs (20 de echipe -> 40 de magazine)
        seed = (a.seed or 0) * 1000 + nr
        tip, harta = harta_pentru_meci(a.seed or 0, nr, len(toate), a.harta, a.marfa, variat=a.variat)
        n_magazine = len(harta["stores"])
        marfa = harta["marfa"]
        map_id = incarca_harta(admin, harta)
    gid = admin.req("POST", "/admin/game/init", {
        "name": f"turneu {nr}", "tickIntervalMs": a.tick_ms, "playingTicks": a.ticks,
        "auctionRoundDurationSeconds": a.runda_s, "startingBalance": 100000,
        "participatingTeamIds": [t["id"] for _, t in toate], "mapId": map_id})["gameId"]
    admin.req("POST", f"/admin/game/{gid}/publish")
    desc_harta = f" (hartă {tip}{' ' + harta['arhetip'] if harta and harta.get('arhetip') else ''}, id {map_id}, marfă {marfa:.2f} × cererea)" if map_id else " (harta Default)"
    print(f"Meciul {nr}: joc {gid}, {len(toate)} echipe, {n_magazine} magazine{desc_harta}, "
          f"{a.ticks} ticks × {a.tick_ms} ms, runde de {a.runda_s} s")

    dir_log = os.path.join(a.dir_turneu, f"meci{nr}")
    os.makedirs(dir_log, exist_ok=True)
    for vechi in ("harta.json", "meci.json"):
        if os.path.exists(os.path.join(dir_log, vechi)):
            os.remove(os.path.join(dir_log, vechi))
    if harta:
        with open(os.path.join(dir_log, "harta.json"), "w", encoding="utf-8") as f:
            json.dump(harta, f)
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    procese = []
    for bot, t in toate:
        cmd, cwd = comanda(bot, t, a.server, a.ticks)
        f = open(os.path.join(dir_log, f"{t['name'].replace(' ', '_')}.log"), "w", encoding="utf-8")
        procese.append((subprocess.Popen(cmd, cwd=cwd, stdout=f, stderr=subprocess.STDOUT, env=env), f, t))

    ids = {t["id"] for _, t in toate}
    termen = time.time() + 60
    while True:
        lobby = admin.req("GET", "/admin/lobby")
        conectati = {t["id"] for t in lobby.get("teams", []) if t.get("connected")} & ids
        if len(conectati) >= len(ids):
            break
        if time.time() > termen:
            lipsa = [t["name"] for _, t in toate if t["id"] not in conectati]
            print(f"  ATENȚIE: nu s-au conectat în 60 s: {', '.join(lipsa)} (pornesc oricum)")
            break
        morti = [t["name"] for p, _, t in procese if p.poll() is not None]
        if morti:
            print(f"  ATENȚIE: s-au oprit înainte de start: {', '.join(morti)} (vezi log-urile)")
        time.sleep(1)
    admin.req("POST", f"/admin/game/{gid}/start-auction")
    print("  licitația a pornit; urmărește-l în http://localhost:8080/player/index.html (cheie spectator)")

    termen = time.time() + n_magazine * (a.runda_s + 2) + a.ticks * a.tick_ms / 1000 + 120
    status = None
    while time.time() < termen:
        status = str(admin.req("GET", f"/admin/game/{gid}/status").get("status"))
        if status in ("FINISHED", "CANCELLED"):
            break
        time.sleep(2)
    time.sleep(3)  # boții își scriu clasamentul final
    for p, f, _ in procese:
        if p.poll() is None:
            p.kill()
        f.close()
    if status != "FINISHED":
        print(f"  meciul nu s-a terminat (status {status})")
        return []

    rez = admin.req("GET", f"/admin/game/{gid}/results")
    bot_al = {t["name"]: b for b, t in toate}
    rows = []
    for s in rez.get("standings") or []:
        rows.append({"meci": nr, "loc": s["rank"], "echipa": s["teamName"], "bot": bot_al.get(s["teamName"], "?"),
                     "scor": int(s["finalScore"]), "magazine": int(s.get("ownedStores") or 0),
                     "vanzari": int(s.get("totalRevenue") or 0)})
    for r in rows:
        r["harta"] = tip or "default"
    rows.sort(key=lambda r: r["loc"])
    with open(os.path.join(dir_log, "meci.json"), "w", encoding="utf-8") as f:
        json.dump({"meci": nr, "joc": gid, "seed": seed, "harta": tip or "default", "marfa": round(marfa, 3), "ticks": a.ticks, "tick_ms": a.tick_ms, "runda_s": a.runda_s,
                   "echipe": {t["name"]: b for b, t in toate}, "clasament": rows,
                   "log_echipe": {t["name"]: f"{t['name'].replace(' ', '_')}.log" for _, t in toate},
                   "runde": runde_din_log_server(gid), "magazine": rez.get("stores") or []},
                  f, ensure_ascii=False, indent=1)
    for r in rows:
        print(f"  {r['loc']:>2}. {r['echipa']:<16} {r['scor']:>9,}  magazine {r['magazine']}  vânzări {r['vanzari']:>9,}")
    return rows


def runde_din_log_server(gid: int) -> list[dict]:
    """Rundele de licitație ale jocului, din logul serverului (din sesiunea curentă a serverului)."""
    import glob
    import gzip
    import re
    baza = os.path.join(RADACINA, "game-server", "logs", "game-server.log")
    linii: list[str] = []
    try:
        for f in sorted(glob.glob(baza + ".*.gz"), key=os.path.getmtime)[-2:]:
            with gzip.open(f, "rt", encoding="utf-8", errors="replace") as g:
                linii += g.read().splitlines()
        with open(baza, encoding="utf-8", errors="replace") as g:
            linii += g.read().splitlines()
    except OSError:
        return []
    start = max((i for i, l in enumerate(linii) if "Started RetailSimApplication" in l), default=0)
    rx = re.compile(rf"game={gid} .*auction round \d+ closing: store=(.+?) winner=(.+?) bid=(\d+)")
    return [{"store": m.group(1), "winner": m.group(2), "bid": int(m.group(3))}
            for l in linii[start:] if (m := rx.search(l))]


def rezumat(toate: list[dict], n_echipe: int):
    print("\n=== Rezumat pe boți (" + str(len({r['meci'] for r in toate})) + " meciuri) ===")
    print(f"{'Bot':<12} {'scor mediu':>11} {'min':>9} {'max':>9} {'loc mediu':>9} {'locul 1':>8} {'fără magazin':>13}")
    pe_bot: dict[str, list[dict]] = {}
    for r in toate:
        pe_bot.setdefault(r["bot"], []).append(r)
    linii = []
    for b, rs in pe_bot.items():
        sc = [r["scor"] for r in rs]
        linii.append((statistics.mean(sc), b, min(sc), max(sc), statistics.mean(r["loc"] for r in rs),
                      sum(r["loc"] == 1 for r in rs), sum(r["magazine"] == 0 for r in rs)))
    for media, b, mn, mx, loc, primul, fara in sorted(linii, reverse=True):
        print(f"{BOTI.get(b, {}).get('nume', b):<12} {media:>11,.0f} {mn:>9,} {mx:>9,} {loc:>9.1f}/{n_echipe:<2} "
              f"{primul:>6} {fara:>13}")
    tipuri = sorted({r.get("harta", "?") for r in toate})
    if len(tipuri) > 1:
        # Un bot bun pe toate tipurile de hartă e mai de încredere decât unul care câștigă doar pe una.
        print()
        print("Scor mediu pe tip de hartă:")
        print(f"{'Bot':<16}" + "".join(f"{t:>12}" for t in tipuri))
        for media, b, *_ in sorted(linii, reverse=True):
            cel = []
            for t in tipuri:
                sc = [r["scor"] for r in pe_bot[b] if r.get("harta") == t]
                cel.append(f"{statistics.mean(sc):>12,.0f}" if sc else f"{'-':>12}")
            print(f"{BOTI.get(b, {}).get('nume', b):<16}" + "".join(cel))


def main():
    ap = argparse.ArgumentParser(description="Turneu local între boții echipei")
    ap.add_argument("--server", default="http://127.0.0.1:8080")
    ap.add_argument("--secret", default="changeme-local")
    ap.add_argument("--boti", default="cockson:3,benjamin1:3,benjamin2:3,dragon:3",
                    help=f"bot:număr_echipe, separate prin virgulă. Boți: {', '.join(BOTI)}")
    ap.add_argument("--meciuri", type=int, default=1)
    ap.add_argument("--ticks", type=int, default=50)
    ap.add_argument("--tick-ms", type=int, default=1000)
    ap.add_argument("--runda-s", type=int, default=3)
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--harta", default="mix",
                    help="mix (implicit): meciurile alternează harta noastră, a lui Benjamin (scriptrunners), a "
                         "lui Dragon (contest) și unbiased (generatorul colegului, 7 arhetipuri), ca niciun bot să nu joace doar pe harta pe care a fost reglat; "
                         "noi/auto, colegi, dragon, unbiased: mereu același generator; o listă ca noi,unbiased se rotește; default: harta serverului (24 magazine)")
    ap.add_argument("--variat", action="store_true",
                    help="variație extra peste hărți (populații, furnizori, rafturi, așezarea magazinelor); "
                         "le face mai diverse, nu mai fidele hărții oficiale")
    ap.add_argument("--marfa", default="aleator",
                    help=f"aleator (implicit): capacitatea furnizorilor ÷ (populație × 1,5) trasă la întâmplare în "
                         f"{MARFA_MIN}–{MARFA_MAX}, la fel pentru toate generatoarele; natural: cum o dă generatorul "
                         f"(noi/colegi 1,25, dragon 0,16–0,72); un număr (ex. 0.5): fix; o listă (ex. 0.5,0.9,1.3): "
                         f"câte o valoare pe meci, ciclic")
    ap.add_argument("--pastreaza-memorie", action="store_true",
                    help="nu șterge memoria lui Dragon de la turneele anterioare (implicit: pornește de la zero)")
    ap.add_argument("--actualizeaza", action="store_true",
                    help="înainte de turneu, recopiază boții colegilor din repo-ul GitHub")
    ap.add_argument("--repo", default=REPO_GITHUB, help="de unde copiază --actualizeaza")
    a = ap.parse_args()
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    if a.seed is None:
        # Fără --seed, hărțile erau mereu aceleași (seed 1, 2, 3...): turneele repetate testau aceleași 3 hărți.
        # Acum fiecare turneu are hărți noi; seed-ul se afișează ca turneul să poată fi reluat identic.
        a.seed = random.SystemRandom().randint(1, 99_999)
    print(f"Seed turneu: {a.seed} (reluare identică: --seed {a.seed})")
    random.seed(a.seed)
    # Fiecare turneu are folderul lui de log-uri (logs/turneu_<data>_<ora>_seed<seed>), ca să nu le suprascriem.
    a.dir_turneu = os.path.join(AICI, "logs", f"turneu_{time.strftime('%Y%m%d_%H%M%S')}_seed{a.seed}")
    os.makedirs(a.dir_turneu, exist_ok=True)
    print(f"Log-uri: {a.dir_turneu}")
    if a.harta == "mix" and a.meciuri % len(TIPURI_HARTA):
        print(f"ATENȚIE: --harta mix cu {a.meciuri} meciuri: tipurile de hartă nu apar de același număr de ori "
              f"(noi/colegi/dragon/unbiased se rotesc). Pentru un turneu echilibrat folosește un multiplu de {len(TIPURI_HARTA)}.")

    if a.actualizeaza:
        print(f"Copiez boții colegilor din {a.repo}")
        actualizeaza_boti(a.repo)

    cereri = {}
    for parte in a.boti.split(","):
        bot, _, n = parte.strip().partition(":")
        if bot not in BOTI:
            sys.exit(f"Bot necunoscut: {bot}. Disponibili: {', '.join(BOTI)}")
        cereri[bot] = int(n or 1)
    if any(b.startswith("benjamin") for b in cereri) and not os.path.exists(VENV_BENJAMIN):
        print("ATENȚIE: lipsește boti/benjamin/.venv. Creează-l (din D:\\SpiceRush-main\\SpiceRush-main) cu:\n"
              "  python -m venv boti\\benjamin\\.venv\n"
              "  boti\\benjamin\\.venv\\Scripts\\python -m pip install requests sseclient-py")

    admin = Admin(a.server, a.secret)
    echipe = echipe_pentru(admin, cereri)
    n = sum(cereri.values())
    print(f"{n} echipe: " + ", ".join(f"{BOTI[b]['nume']} ×{k}" for b, k in cereri.items())
          + f" | {24 if a.harta == 'default' or n == 12 else 2 * n} magazine, max 2 pe echipă")
    if not a.pastreaza_memorie and os.path.isdir(DIR_MEMORIE):
        shutil.rmtree(DIR_MEMORIE)
    os.makedirs(DIR_MEMORIE, exist_ok=True)
    toate = []
    for nr in range(1, a.meciuri + 1):
        toate += un_meci(admin, echipe, a, nr)
        for cale in (os.path.join(AICI, "rezultate.json"), os.path.join(a.dir_turneu, "rezultate.json")):
            with open(cale, "w", encoding="utf-8") as f:
                json.dump(toate, f, indent=1, ensure_ascii=False)
    if toate:
        rezumat(toate, n)
        print(f"\nRezultate: {os.path.join(AICI, 'rezultate.json')} | log-uri: {a.dir_turneu}")


if __name__ == "__main__":
    main()
