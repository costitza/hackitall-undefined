# Benjamin - The Spice Rush

Boti Python (si o varianta hibrida Python + Rust) pentru jocul **The Spice Rush**, testati contra motorului de joc **SpiceRush** (faze `LOBBY` -> `AUCTION` -> `PLAYING` -> `FINISHED`, comunicare prin REST + stream SSE `/stream`).

## Structura directorului

```text
benjamin/
├── version11/      # Varianta principala curenta (MILP Receding-Horizon cu HiGHS + Beam Search + upgrade-uri LAN/v9/v7)
├── version10/      # Receding-Horizon MILP (highspy) + Beam Search si simulator exact
├── version9/       # Varianta hibrida Python + Rust (PyO3 + rayon: Monte Carlo auction, Joint Planner, Spy 2.0)
├── version8/       # Licitatie NPV + anti-DNQ, sincronizare ceas, Global Spy, memorie inter-runda, Beam Search
├── version6..7/    # Licitatie VORP, inversie algebrica a pretului zonei, shadow-price pe rating si Beam Search
├── version4..5/    # Simulator exact (fast_sim.py), Beam Search, EXP3 bandit; v5 adauga optimal-stopping & newsvendor
├── version1..3/    # Primele iteratii modulare Python (licitatie euristica si TradingStrategy reactiva)
└── .venv/          # Mediu virtual Python comun (highspy, numpy, requests, maturin, pytest, benjamin_core)
```

Structura interna a lui **Benjamin v11** (`benjamin/version11/`):
- `main.py` - punctul de intrare CLI (`--server`, `--api-key`, `--horizon`, `--beam-width`, `--playing-ticks`, `--state-file`, `--flags`)
- `api_client.py` - client REST cu sesiune HTTP persistenta si gestionare erori (`GameAPI`, `APIError`)
- `sse_listener.py` - stream SSE cu reconectare si sincronizare de faze/tick-uri (`SSEListener`)
- `world_state.py` - starea jocului, sincronizarea ceasului, Global Spy, memorie inter-runda (`benjamin_state.json`) si `FeatureFlags`
- `fast_sim.py` - simulator local exact pe tick al magazinului (`SimZone`, `SimContract`, `SimStoreState`, `simulate_store_tick`)
- `bandit.py` - bandit adversarial `EXP3Bandit` (pastrat din iteratiile v4-v5)
- `strategies/auction_strategy.py` - evaluare NPV, plan hub+filler, sniping calibrat pe RTT p90 si jitter anti-egalitate
- `strategies/milp_supply.py` - planificator comun de aprovizionare multi-magazin (`RecedingHorizonSupplyPlanner` pe `highspy`)
- `strategies/beam_trading_strategy.py` - optimizare pret cu Beam Search, regimuri invest/harvest, inversie algebrica si fallback de aprovizionare
- `tests/` - teste unitare (`test_milp_supply.py`, `test_v11_tasks.py`)

Structura interna a lui **Benjamin v9** (`benjamin/version9/`):
- `bot/` - stratul Python (`main.py`, `api_client.py`, `sse_listener.py`, `world_state.py`, `supply_manager.py`, `py_core.py` fallback)
- `src/` - nucleul nativ Rust (`Cargo.toml`, `pyproject.toml`, `lib.rs`, `models.rs`, `exact_sim.rs`, `auction_mc.rs`, `joint_planner.rs`, `spy.rs`)
- `tests/` - teste de paritate Python/Rust si strategii (`test_rust_parity.py`, `test_strategies.py`)

## Ideile principale (Benjamin v11 & v9)

### 1. Licitatie cu NPV real, plan Hub+Filler si sniping calibrat (`auction_strategy.py`, `auction_mc.rs`)
- In faza `AUCTION`, magazinele sunt evaluate prin NPV real pe durata jocului (`playingTicks`), tinand cont de populatia zonelor, concurenta, canibalizarea in aceeasi zona si `shelfCapacity` (`compute_npv_caps`).
- Planul **Hub + Filler** din `version11` rezerva capital pentru un magazin principal ("hub") si limiteaza slotul 2 la un magazin secundar ieftin, pastrand lichiditate pentru primele contracte de aprovizionare.
- Masoara latenta REST (`measure_rtt_p90_ms`) si sincronizeaza ceasul cu serverul pentru a trimite oferta decisiva aproape de inchiderea rundei, cu jitter non-rotund pentru a evita egalitatile si protectie anti-DNQ.
- In `version9`, modulul `auction_mc.rs` ruleaza simulari Monte Carlo paralele (cu `rayon`) peste scenariile de licitatie.

### 2. Aprovizionare comuna prin MILP Receding-Horizon (`milp_supply.py`)
- In `PLAYING`, contractele cu furnizorii se platesc integral in avans, au durata limitata (`floor(playingTicks * maxContractDurationFraction)`), stau `QUEUED` pana prind capacitate si penalizeaza anularea (implicit 20%), iar marfa peste `shelfCapacity` se pierde.
- `version10` si `version11` modeleaza toate magazinele simultan pe un orizont glisant (implicit pana la 30 de tick-uri) in **HiGHS** (`highspy`), folosind o aproximare concava pe segmente a cererii (`build_concave_price_segments`).
- Respecta capacitatea furnizorilor (inclusiv expirarile contractelor `ACTIVE`), limita de raft (zero overflow), fluxul de cash pe tick si valoarea de lichidare/anulare la final de joc, executand doar comenzile de la `t=0` si oferind fallback pe strategia din `version8` daca solverul nu e disponibil.

### 3. Pricing si Beam Search cu simulator exact (`beam_trading_strategy.py`, `fast_sim.py`, `joint_planner.rs`)
- `fast_sim.py` (si `exact_sim.rs` in `version9`) replica regulile motorului de joc (alocare proportionala a stocului pe zone, cerere elastica fata de pretul de rezervare, vanzari si actualizare rating).
- `BeamTradingStrategy` cauta pe un orizont de lookahead (`--horizon`, `--beam-width`) secventa de preturi care maximizeaza profitul imediat plus valoarea marginala a ratingului (`rating_terminal_value`).
- `version11` adauga politici per regim (**Invest**, **Harvest**, **Capacity-bound**), limitare de variatie a pretului pe tick (slew limit) si lichidare calculata spre finalul meciului.
- `version9` foloseste `joint_planner.rs` pentru planificare comuna Anytime Beam Search in Rust sub buget de timp (`--time-budget-ratio`).

### 4. Global Spy, inversie algebrica si control adaptiv (`world_state.py`, `spy.rs`)
- Din variatia observata a ratingului propriu si a evenimentelor `zone-stats` / `leaderboard`, botii estimeaza pretul mediu al concurentilor din zona (`infer_zone_avg_price`) si activitatea rivalilor (`selling`, `empty`, `idle`).
- `version11` combina estimarea closed-loop a pretului zonei cu flag-uri de configurare (`FeatureFlags`, `--flags` / `SPICE_FLAGS`) pentru testare A/B intre variante.

### 5. Memorie inter-runda si evolutie `version1` -> `version11`
- Incepand cu `version8`, botii salveaza intre runde curbe de pret la licitatie pe rang si statistici de inchidere intr-un fisier JSON (`--state-file`).
- Evolutia acopera trecerea de la euristici simple (`version1`..`version3`) la simulator + Beam Search + EXP3 (`version4`..`version5`), inversie algebrica & VORP (`version6`..`version7`), NPV + Global Spy + memorie (`version8`), accelerare nativa Rust/PyO3 (`version9`) si optimizare MILP cu HiGHS (`version10`..`version11`).

## Rulare

```bash
# Benjamin v11 (un singur bot)
benjamin/.venv/bin/python -u benjamin/version11/main.py \
  --server http://HOST:8081 --api-key API_KEY --playing-ticks 500

# Compilare modul Rust pentru Benjamin v9 (optional; fara el foloseste py_core.py)
cd benjamin/version9
../.venv/bin/maturin develop --release
../.venv/bin/python -u bot/main.py --server http://HOST:8081 --api-key API_KEY --playing-ticks 500

# Teste unitare (ex. version11 si version9)
benjamin/.venv/bin/pytest benjamin/version11/tests benjamin/version9/tests

# Turneu live / local multi-bot cu benjamini (din radacina repo-ului)
bash scriptrunners/run_live_5benjamins.sh --server http://HOST:8081 --ticks 500 --rounds 0
bash scriptrunners/run_tournament_v9.sh --server http://localhost:8080 --ticks 500
```
