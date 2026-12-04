# Dragon — botul pentru The Spice Rush (HackITall 2026)

Bot autonom care joacă singur un meci întreg: licitează pentru magazine, semnează contracte cu
furnizorii și stabilește prețurile la fiecare tick. Scris în **Python 3.10+, doar cu biblioteca standard**
(fără `pip install`). Optuna e opțional, doar pentru antrenor.

```powershell
cd dragon
py -3 bot.py --api-key alpha-key-0000000100000000000000 --playing-ticks 50
```

Pe serverul de concurs, **cu repornire automată** dacă botul cade din orice motiv:

```powershell
powershell -ExecutionPolicy Bypass -File .\concurs.ps1 -Server https://SERVER -ApiKey CHEIA -PlayingTicks 500
# cu parametrii de la antrenament:  ... -Params best_params.json
```

Varianta fără repornire automată:
`py -3 bot.py --server https://SERVER --api-key CHEIA --playing-ticks 500 --loop --log-file dragon.log`

---

## Cuprins

1. [Pe scurt: cum gândește botul](#1-pe-scurt-cum-gândește-botul)
2. [Structura folderului](#2-structura-folderului)
3. [Cum rulează: fazele și bucla principală](#3-cum-rulează-fazele-și-bucla-principală)
4. [Componentele, una câte una](#4-componentele-una-câte-una)
5. [Parametrii (`config.py`)](#5-parametrii-configpy)
6. [Testare](#6-testare)
7. [Meciuri pe serverul local și comparație cu alți boți](#7-meciuri-pe-serverul-local-și-comparație-cu-alți-boți)
8. [Antrenorul](#8-antrenorul)
9. [Opțiunile din linia de comandă](#9-opțiunile-din-linia-de-comandă)
10. [Checklist pentru concurs](#10-checklist-pentru-concurs)

---

## 1. Pe scurt: cum gândește botul

Scorul final e **averea netă**: cash + stocul rămas (evaluat la cel mai mic preț de furnizor) + valoarea
de rambursare a contractelor încă active. Botul maximizează exact asta, cu formulele serverului copiate
1:1 (`model.py`):

- **Licitație:** fiecare magazin are o valoare estimată în bani (profitul pe tot jocul). Botul licitează în
  ultimele milisecunde ale rundei, cu o sumă care depinde de cât de disputate sunt magazinele.
  Dacă sunt puține echipe, licitează puțin și selectiv. Dacă sunt multe, licitează agresiv. Niciodată nu
  rămâne fără niciun magazin (DNQ).
- **Prețuri:** la fiecare tick încearcă toate prețurile posibile, simulează exact cumpărăturile de la
  tick-ul următor și alege prețul cu cel mai mare câștig. Câștigul înseamnă bani încasați, plus valoarea
  stocului rămas, plus valoarea ratingului. Apoi verifică alegerea simulând 5 tick-uri înainte (MPC).
- **Marfă:** comandă exact cât va vinde, la timp ca livrările să nu aibă pauze, de la cel mai ieftin
  furnizor cu loc liber. Anulează imediat contractele rămase blocate în coadă.
- **Spionaj:** din ratingurile publice deduce prețul mediu al fiecărei zone și ce rivali au rămas fără marfă.

---

## 2. Structura folderului

```
dragon/
├── bot.py                 # punctul de pornire: faze, bucla principală, decizia de la fiecare tick
├── client.py              # comunicarea cu serverul: REST (keep-alive) + flux SSE + măsurarea latenței
├── state.py               # starea jocului construită din evenimente (fără decizii)
├── model.py               # formulele serverului copiate exact (cerere, stoc, rating, contracte)
├── config.py              # toți parametrii reglabili (se pot încărca din JSON)
├── strategies/
│   ├── common.py          # calcule comune: clienți pe zone, stoc proiectat, valoarea ratingului
│   ├── auction.py         # Bot 3 „Sniper-ul”: evaluarea magazinelor + licitare
│   ├── pricing.py         # Bot 1 „Dinamicul”: prețul fiecărui magazin la fiecare tick
│   ├── mpc.py             # Bot 6 „Strategul pe 5 pași”: simulare înainte pentru preț
│   ├── supply.py          # Bot 2 „Rechinul de Supply”: contractele cu furnizorii
│   └── spy.py             # Bot 5 „Spionul”: deducții din ratingurile publice
├── sim/                   # NU se folosește la concurs — doar pentru testare
│   ├── engine.py          # replica Python a motorului serverului
│   ├── maps.py            # harta Default + generator de hărți + arhive .zip pentru server
│   ├── offline.py         # meci complet fără server (rapid), contra adversari scriptați
│   ├── auction_sim.py     # simulator de licitație în formatul de concurs (40 magazine, 20 echipe, 2/echipă)
│   └── mock_server.py     # server HTTP+SSE fals, pentru test cap-coadă fără Java
├── trainer/               # NU se folosește la concurs — Bot 4 „Antrenorul”
│   ├── arena.py           # meciuri automate pe serverul local (Java)
│   ├── naive_bot.py       # adversar simplu pentru arenă
│   └── optimize.py        # caută cei mai buni parametri (Optuna sau căutare aleatoare)
├── tests/
│   ├── test_model.py      # formulele, verificate pe exemplele din GAME_MANUAL.md
│   └── test_auction.py    # evaluarea magazinelor, momentul ofertelor, licitarea după concurență
├── concurs.ps1            # pornirea pe concurs, cu repornire automată dacă botul cade
├── antrenament.ps1        # antrenamentul complet în 4 etape (simulatoare → arenă → validare)
├── run.ps1                # pornește botul (scurtătură)
└── meci_local.ps1         # pornește un meci în arenă (scurtătură)
```

La concurs rulează doar `bot.py`, `client.py`, `state.py`, `model.py`, `config.py` și `strategies/`.

---

## 3. Cum rulează: fazele și bucla principală

### Pornirea

`bot.py` citește de la server echipa, faza jocului, magazinele, zonele (cu populații), furnizorii și harta.
Din prețurile furnizorilor calculează **prețul de rezervare** `R = 3 × costul mediu` (≈ 65,6 pe harta
Default), la care nimeni nu mai cumpără, și **prețul-scut** (66): cel mai mic întreg ≥ R.

### Două fire de execuție

```
 Firul SSE (client.py)                         Bucla principală (bot.py), ~100×/secundă
 ─────────────────────                         ─────────────────────────────────────────
 conectat permanent la /stream    ──coadă──▶  1. ia evenimentele din coadă
 primește: auction, tick, market,             2. le trece în starea jocului (state.py)
 contracts, zone-stats, heartbeat             3. decide în funcție de fază
 se reconectează singur                       4. trimite cereri REST (oferte, prețuri, contracte)
```

### Fazele

| Fază | Ce face botul |
|---|---|
| **LOBBY** | Se identifică, se conectează la flux și așteaptă. Citește starea la 2 s. |
| **AUCTION** | La fiecare ~10 ms apelează `AuctionSniper.step()`. Recitește starea la 0,7 s (cine ce a câștigat, cash). |
| **Magazin câștigat** | Pune imediat prețul-scut, ca raftul gol să nu primească penalizare de rating. |
| **Trecerea în PLAYING** | Detectată în ~0,1 s după ultima rundă. Botul semnează primele contracte la **tick 0**, deci marfa ajunge la tick 2, cel mai devreme posibil. |
| **PLAYING** | O decizie completă la fiecare tick, după ce au sosit `tick` + `market` + `contracts` (sau după 0,2 s). |
| **FINISHED** | Afișează scorul final și clasamentul tuturor echipelor. Se oprește, sau cu `--loop` așteaptă jocul următor. |

### Decizia de la fiecare tick (`DragonBot.playing_step`)

1. **Furnizori:** citește capacitatea liberă a fiecăruia (`GET /suppliers`).
2. **Limita de durată** (doar prima dată): cere un contract imposibil. Serverul răspunde cu limita
   reală în mesaj (ex. 5 tick-uri), iar asta nu costă nimic.
3. **Spionul** actualizează ce știe despre rivali și prețurile din zone.
4. **Contractele blocate în coadă** se anulează (80% înapoi), iar acel furnizor e marcat ca aglomerat.
5. **Prețul** fiecărui magazin (`Pricer.decide`, verificat de MPC) se trimite la server doar dacă s-a schimbat.
6. **Marfa:** `SupplyManager.plan_store` comandă golul pentru tick-ul N+2.
7. Scrie în log linia de stare:
   `t=12/50 cash=… scor=… | Magazin: p=44 stoc=12->95 vând~80 q*=85 r=3.02 [grid] | 60 ms`
   (`stoc=acum->la cumpărături`, `vând~` = vânzări estimate, `q*` = ținta de vânzări pe tick, `r` = rating,
   între paranteze metoda care a ales prețul).

O decizie durează ~30–90 ms, mult sub intervalul dintre tick-uri.

---

## 4. Componentele, una câte una

### `client.py` — comunicarea cu serverul
- **REST cu conexiuni keep-alive** (una per fir de execuție): fără handshake la fiecare cerere, deci latență
  mică la licitație și la prețuri. Cererile idempotente (GET/PUT/DELETE) se retrimit automat dacă
  o conexiune a murit.
- **Măsoară latența** fiecărei cereri (mediana, percentila 90). Licitația o folosește ca să știe cu cât
  înainte de termen să trimită oferta.
- **SSE** într-un fir separat: citește evenimentele imediat ce sosesc (`read1`), se reconectează cu backoff.
- `localhost` → `127.0.0.1`: pe Windows, `localhost` încearcă întâi IPv6 și pierde ~2 s la fiecare cerere.
- Erorile serverului devin `ApiError`, cu codul regulii (`WRONG_PHASE`, `BID_TOO_LOW` etc.) și `Retry-After`.

### `state.py` — starea jocului
Ține tot ce știe botul, fără să ia decizii:
- magazinele (nume, proprietar, rating, raft, zonele deservite, sortate după id ca la server);
- zonele (populație), furnizorii, setările licitației, echipele din joc și cine e conectat în lobby;
- rundele de licitație și **diferența dintre ceasul nostru și al serverului** (pentru sniping);
- magazinele noastre (stoc, rating), contractele noastre, ratingurile tuturor de la tick-ul curent
  și de la cel precedent (pentru Spion);
- prețul nostru în vigoare la fiecare tick (pentru calculul exact al vânzărilor).

### `model.py` — formulele serverului
Copiate din `SimulationEngine.java` / `ContractService.java`, cu aceleași rotunjiri ca Java:
- clienții unui magazin într-o zonă = populație × rating / suma ratingurilor;
- cererea maximă = clienți × 1,5; cererea dorită = cererea maximă × (1 − preț / R);
- împărțirea stocului comun între zone (resturile la cele mai mari fracții);
- ratingul nou = rating + componenta de onorare a cererii (+0,004 la 100%, −0,04 la 0%) + componenta de
  preț (față de media zonei, ponderată cu vânzările);
- rambursarea la anulare, durata maximă a contractelor, durata optimă spre final, costul net pe unitate
  livrată, prețul optim cu stoc suficient `(R + c) / 2`.

Verificate pe exemplele din manual: ratingurile 3,013889 / 2,981778 ies identic.

### `strategies/common.py` — calcule comune
- `zone_views`: pentru un magazin al nostru, zonă cu zonă: câți clienți va avea la următoarele cumpărături
  (din ratingurile actuale, exact cum calculează serverul) și cât vând rivalii și la ce preț (de la Spion).
- `stock_next`: stocul de la cumpărăturile următoare = raft + livrările care sosesc înainte.
- `rating_value`: cât valorează în bani +1 punct de rating până la finalul jocului
  (clienți în plus × profit pe client × tick-uri rămase). E 0 dacă suntem singuri în zonă sau spre final.
- `replacement_cost`: cât costă de fapt o unitate livrată (contractul livrează D−1 tick-uri din D plătite).
- Durata jocului `T`: din `--playing-ticks` sau, dacă lipsește, dedusă din limita contractelor.

### `strategies/auction.py` — Bot 3 „Sniper-ul de Licitații”
**Valoarea unui magazin** = profitul estimat pe tot jocul:
`Σ zone (populație / nr. estimat de magazine deținute în zonă) × 1,5 × profit pe unitate de cerere × tick-uri × eficiență`.
Serverul nu trimite harta completă, așa că botul află zonele unui magazin abia când îi vine runda. Pentru
magazinele încă nelicitate presupune că se împart egal între zone, deci nu supraevaluează magazinele din
zone aglomerate.

**Prețul pieței se învață pe parcurs:** după fiecare rundă închisă, botul vede la cât s-a vândut magazinul
și calculează raportul preț/valoare. Rundele recente contează mai mult, pentru că spre final echipele se
umplu și prețurile scad. Înainte de prima rundă folosește o estimare a priori (18% din valoare).

**Oprire optimă:** botul compară magazinul curent cu ce ar obține dacă ar aștepta.
- Profitul net al unui magazin = valoare − prețul de piață.
- Dacă sare runda, mai are de umplut aceleași locuri din magazinele rămase. Câștigă doar o parte din
  rundele încercate (`p_win`), deci se așteaptă să ajungă cam la al `ceil(locuri / p_win)`-lea cel mai bun
  profit rămas.
- Pe magazinul curent plătește cel mult **valoare − acel profit de rezervă**. Sare peste magazinele slabe
  cât mai sunt multe bune, iar spre final, când nu mai are ce aștepta, devine singur agresiv.

**Oferta** = prețul de piață estimat × (1 + `overbid`), limitată de plafonul de mai sus, de bugetul pentru
magazine și de rezerva de cash pentru marfă. Botul trimite o ofertă „devreme” și una finală, în ultimele
~160 ms + latența măsurată (RTT p90 + marjă). Respectă cooldown-ul de 500 ms, `Retry-After` și
ZONE_PARALLEL.

**Cash-ul rivalilor:** în timpul licitației botul citește clasamentul public (`GET /leaderboard`, la ~1 s
și după fiecare rundă închisă), cu soldul fiecărei echipe. Serverul refuză orice ofertă peste soldul
echipei, deci cel mai mare sold dintre rivalii care **mai au loc liber** e un prag peste care nu poate trece
nimeni. Botul nu oferă niciodată mai mult de (prag + 1), iar atunci câștigul e garantat. Nu se iau în calcul
echipele cu 2 magazine, cele descalificate și cele absente din lobby care n-au licitat nimic.

**Mod „umplere”:** când mai are locuri libere și rămân puține runde (≤ locuri + 4), botul nu mai așteaptă
magazine mai bune. Oferă măcar 90% din plafon sau direct (prag + 1), dacă își permite câștigul garantat.
La 500 de tick-uri orice magazin aduce mult mai mult decât costă, deci un loc gol e cea mai mare pierdere.

**Anti-DNQ:** dacă în ultimele 3 runde nu are niciun magazin, licitează cât e nevoie. DNQ te pune sub
toate echipele în clasamentul general.

**Memorie între runde:** la începutul jocului botul salvează în `dragon_memory.json` cât a plătit piața pe
magazine (raportat la valoare). În runda următoare, pe același server și în aceeași zi, pornește de la
media dintre estimarea implicită și ce a văzut (`memory_weight` = 0,5). Testele de acasă nu influențează
concursul, pentru că memoria se aplică doar pe același server.

**Rezultat pe simulatorul de licitație** (40 de magazine, 20 de echipe, maxim 2 pe echipă, 4 amestecuri de
rivali, pe simulări nevăzute la antrenament): profitul net din licitație a crescut de la ~41k la ~67k pe
meci, iar locul mediu în licitație a urcat de la ~11 la ~6 din 20, fără niciun DNQ.

### `strategies/pricing.py` — Bot 1 „Dinamicul”
Pentru fiecare magazin, la fiecare tick, încearcă **toate prețurile întregi de la 1 la scut** și simulează
exact cumpărăturile de la tick-ul următor. Alege prețul cu cel mai mare:

```
încasări + unități rămase × valoarea unei unități + valoarea unui punct de rating × Δrating
```

- **Raft gol** → prețul-scut (≥ R): cererea dorită e exact 0, deci nu există penalizare.
  (`R − 1` ar lăsa 1–3 clienți și ar da −0,04.)
- **Stoc suficient** → ≈ (R + cost)/2 ≈ 45: maximizează profitul, nu încasările.
- **Stoc puțin** → urcă singur la prețul de *market-clearing* (vinde tot, cât mai scump, fără stockout).
- **Ultimul tick** → o unitate rămasă valorează doar prețul minim al furnizorilor (18), deci coboară cât
  trebuie ca să lichideze stocul.
- Calculează și **prețul de echilibru** (cu stoc nelimitat) și vânzările la acel preț. Asta e ținta de
  marfă pentru `supply.py`.

### `strategies/mpc.py` — Bot 6 „Strategul pe 5 pași”
Ia ~13 prețuri candidate (optimul de mai sus ± abateri, plus market-clearing) și pentru fiecare simulează
**următoarele 5 tick-uri**: livrările deja programate și cele pe care le va comanda, stocul, ratingul nou
după fiecare tick, clienții care se mută după rating. După primul pas alege greedy. Execută primul preț
din scenariul cu cea mai mare valoare finală. Ajută la goluri de livrare, final de joc și compromisul
dintre rating acum și bani acum.

### `strategies/supply.py` — Bot 2 „Rechinul de Supply”
- **Cantitatea:** vânzările estimate la prețul de echilibru × (1 + buffer) − stocul care rămâne
  − ce livrează deja contractele existente. Plafonată la raft (ce depășește raftul se aruncă, deși e plătit).
  Buffer-ul crește odată cu marja, după modelul „newsvendor”: când o vânzare pierdută costă mult (marjă
  mare, plus penalizarea de rating), merită mai mult stoc de siguranță.
- **Livrări fără pauze:** un contract semnat după tick-ul N livrează la N+2…endTick. Botul acoperă golul de
  la N+2, deci contractul nou începe exact când se termină cel vechi.
- **Furnizorul:** cel mai mic cost pe unitate livrată, cu capacitate liberă. Evită să pună toate comenzile
  la același furnizor.
- **Supralicitare:** +1 peste prețul listat la furnizorii ieftini și +2 în primele 2 tick-uri, când toți
  se înghesuie. Dacă un contract rămâne în coadă, se anulează imediat: la QUEUED primești 80% înapoi,
  pe când așteptarea pierde 1/D din livrări pe fiecare tick. Prima la acel furnizor crește apoi cu +1
  (o singură dată pe tick) și scade treptat când congestia trece.
- **Durata:** maximă permisă. Spre final, contractul se termină la **T+1**: rămâne activ la final, iar 80%
  din valoarea rămasă intră în scor, ceea ce e mai ieftin pe unitate decât să se termine fix la T. Ultimul
  contract util e la T−2. Spre final nu comandă mai mult decât se mai poate vinde.
- Comandă doar dacă prețul de vânzare acoperă costul pe unitate × 1,08 și păstrează un minim de cash.

### `strategies/spy.py` — Bot 5 „Spionul”
Din evenimentul public `zone-stats` (ratingul fiecărui magazin, la fiecare tick):
- Δrating = **−0,04 exact** → rivalul n-a vândut nimic deși avea cerere (raft gol);
  **Δ = 0 exact** → nu vinde (preț „parcat” ≥ R sau magazin nedeținut).
- La magazinele noastre știm exact vânzările și cererea, deci știm componenta de onorare a cererii.
  Restul din Δ e componenta de preț, din care rezultă **prețul mediu al zonei**.
  Testat: 40,6 estimat vs. 41,0 real.
- Estimează prețul fiecărui rival care vinde și detectează **zonele „solo”**, unde nu vinde nimeni altcineva.
  Acolo ratingul nu depinde de preț, deci botul poate cere prețul optim pur.
- Clienții unui rival cu raftul gol **nu vin la noi** (împărțirea se face după rating). Câștigul real e
  că rivalul nu mai intră în media de preț.

### `sim/` — simulatorul (doar pentru testare)
- `engine.py`: replica motorului serverului, cu aceeași ordine a pașilor dintr-un tick: livrări → coadă →
  expirări → cumpărături → rating → scor.
- `offline.py`: meci întreg fără server, Dragon contra boți scriptați („naivi” și „agresivi”). Durează
  câteva secunde.
- `auction_sim.py`: simulator de licitație cu ceas simulat și regulile exacte ale serverului (cooldown,
  starea publicată la 250 ms, termen strict, câștigătorul plătește oferta lui). Botul nostru (codul real)
  licitează contra a 5 stiluri de rivali: `cockson` (ultimele 2,5 s, +5%), `jumper` (o ofertă mare la
  final), `early` (o ofertă la început), `naive` (30% din cash) și copii `dragon`. Măsoară profitul net din
  licitație al fiecărei echipe (valoarea reală a magazinelor − prețul plătit) și DNQ-urile.
  `py -3 -m sim.auction_sim --seeds 20 --vary-mix`
- `mock_server.py`: server HTTP+SSE care imită API-ul real (licitație cu termene reale, tick-uri,
  evenimente). Testează botul cap-coadă prin rețea, fără Java.
- `maps.py`: harta Default, generatorul de hărți (`scarcity`, `crowded`, `sparse`, `rich`, `random`) și
  arhivele `.zip` în formatul cerut de `POST /admin/map/upload`.

### `trainer/` — Bot 4 „Antrenorul” (doar pentru testare)
- `arena.py`: meci automat pe serverul local. Creează echipele, încarcă harta, creează și publică jocul,
  pornește boții (Dragon + adversari), dă startul și citește clasamentul.
- `naive_bot.py`: adversar simplu (stil „naiv” sau „lacom”) pentru arenă.
- `optimize.py`: caută parametrii din `config.py` care dau scorul cel mai mare (vezi secțiunea 8).

---

## 5. Parametrii (`config.py`)

Toți parametrii reglabili sunt în clasa `Params`, grupați pe strategii. Cei mai importanți:

| Parametru | Implicit | Ce face |
|---|---|---|
| `price_ratio_prior` | 0,18 | Prețul pieței presupus (× valoarea) înainte de prima rundă închisă. |
| `ratio_decay` | 0,56 | Cât contează o rundă închisă mai veche față de una mai nouă. |
| `p_win` | 0,28 | Probabilitatea estimată să câștigăm o rundă încercată (regula de oprire). |
| `overbid` | 0,47 | Oferta finală = prețul de piață estimat × (1 + atât). |
| `max_value_frac` | 0,95 | Nu plătim peste atât din valoarea estimată (în afara modului anti-DNQ). |
| `value_efficiency` | 0,55 | Cât din profitul teoretic al unui magazin luăm în calcul la licitație. |
| `max_store_spend_frac` | 0,79 | Plafonul total pentru magazine, din cash-ul de start. |
| `desperate_conf` / `desperate_rounds` | 1,1 / 3 | Modul anti-DNQ. |
| `fill_rounds` / `fill_target_frac` | 4 / 0,9 | Modul „umplere”: când rămân puține runde și mai avem locuri libere. |
| `memory_weight` | 0,5 | Cât contează prețul pieței văzut în runda trecută. |
| `snipe_early_ms` / `snipe_final_ms` | 1800 / 160 | Când se trimit ofertele, înainte de termen (plus latența măsurată). |
| `rating_weight` | 1,13 | Cât contează ratingul în alegerea prețului. |
| `rating_horizon` | 80 | Pe câte tick-uri înainte se socotește câștigul dintr-un rating mai bun (într-un joc lung, nu pe tot jocul). |
| `contract_ticks_pref` | 20 | Durata dorită a contractelor (≤ limita serverului de 10% din joc). Dacă banii nu ajung, contractul se scurtează (până la `min_contract_ticks` = 3) înainte să se taie din cantitate. |
| `mpc_enabled` / `mpc_horizon` | da / 5 | Simularea înainte. |
| `supply_buffer` / `buffer_ref_margin` | 0,20 / 1,2 | Cât comandăm peste vânzările estimate, crescut sau scăzut după marjă. |
| `base_premium` / `first_wave_premium` / `premium_max` | 1 / 2 / 6 | Supralicitarea la furnizori. |
| `order_margin_min` | 1,08 | Comandăm doar dacă prețul acoperă costul × atât. |

Se pot suprascrie dintr-un fișier JSON: `py -3 bot.py ... --params best_params.json`. Câmpurile lipsă din
JSON rămân la valorile implicite.

---

## 6. Testare

```powershell
py -3 -m unittest discover -s tests -t .                 # 14 teste: formule, licitație, cash rivali, meci complet
py -3 -m sim.offline --ticks 50 --seed 1                  # meci offline contra boți scriptați
py -3 -m sim.offline --dragons 3 --naive 4 --aggressive 4 # mai mulți Dragon unul contra altuia
py -3 -m sim.offline --map scarcity --verbose             # altă hartă, cu log detaliat
py -3 -m sim.auction_sim --seeds 20 --vary-mix            # licitația în formatul de concurs
```

Test cap-coadă prin rețea, fără Java (în 2 terminale):

```powershell
py -3 -m sim.mock_server --port 8090 --ticks 30 --tick-ms 400 --round-s 1
py -3 bot.py --server http://127.0.0.1:8090 --api-key x --playing-ticks 30
```

---

## 6b. Robustețe și analiză

- **Repornire automată** (`concurs.ps1`): dacă procesul botului se oprește, e pornit din nou în ~2 s.
  La pornire își reface starea din server: magazine, contracte, ratinguri, prețuri. Testat: botul oprit la
  tick-ul 13 și repornit a continuat meciul și l-a câștigat.
- **Log CSV** (`--csv fișier.csv`, activ implicit în `concurs.ps1` ca `dragon_ticks.csv`): un rând pe tick
  și magazin, cu preț, stoc, vânzări estimate, ținta de marfă, rating, media de preț a zonei estimată, cash
  și scor. Se deschide în Excel ca să vezi exact unde a pierdut sau câștigat botul.

## 7. Meciuri pe serverul local și comparație cu alți boți

Serverul (din repo-ul SpiceRush, profilul local):

```powershell
cd C:\Users\Boy\SpiceRush\game-server
.\apache-maven-3.9.9\bin\mvn.cmd spring-boot:run "-Dspring-boot.run.profiles=local"
```

### Automat, cu arena

```powershell
cd dragon
py -3 -m trainer.arena --teams 20 --ticks 50 --tick-ms 500 --round-s 2 --map default `
  --opponent-cmd "python ../Cockson/pybot/bot.py --api-key {key} --playing-ticks {ticks}" `
  --opponent-cmd "python ../benjamin/version1/main.py --api-key {key}" `
  --opponents "dragon:5,naive:7,greedy:6"
```

- Fiecare `--opponent-cmd` ocupă un loc. `{key}`, `{ticks}` și `{server}` se înlocuiesc automat.
  `python` din comandă devine interpretorul care rulează arena. Scrie căile cu `/`.
- `--opponents` umple restul locurilor: `dragon` = variante Dragon (agresive / prudente), `naive`, `greedy`.
- `--map default|contest|scarcity|crowded|sparse|rich|random` (`contest` = 40 de magazine, ca la concurs), `--seed N`, `--auction-strategy ZONE_PARALLEL`.
- La final afișează JSON-ul cu `rank`, `score` și `margin_vs_best_other` (diferența față de cel mai bun
  adversar). Log-urile fiecărui bot sunt în `trainer/logs/` (`me.log` = Dragon).
- Scurtătură: `.\meci_local.ps1 -Teams 20 -Map scarcity`.

### Manual, câte un terminal pentru fiecare bot

1. Creezi jocul doar cu echipele demo 1–4 (Alpha–Delta), prin `POST /admin/game/init` + `publish`.
2. Pornești fiecare bot cu cheia lui: `alpha-key-…`, `beta-key-…`, `gamma-key-…`, `delta-key-…`.
3. Când toți apar „ready” pe `http://localhost:8080/admin/lobby.html`, apeși **Start Auction**.
4. Urmărești live pe `http://localhost:8080/player/index.html`, cu cheia
   `spectator00000000000000000000000`. Clasamentul final apare acolo și în terminalul Dragon.

Rezultatele variază de la un meci la altul: ordinea magazinelor la licitație, milisecundele la sniping,
ce magazine primește fiecare, coada la furnizori. Compară pe mai multe meciuri, nu pe unul singur.

---

## 8. Antrenorul

### Antrenamentul complet (recomandat): `antrenament.ps1`

```powershell
cd dragon
powershell -ExecutionPolicy Bypass -File .\antrenament.ps1              # toate cele 4 etape
powershell -ExecutionPolicy Bypass -File .\antrenament.ps1 -Etape 1,2   # doar simulatoarele (fără server)
powershell -ExecutionPolicy Bypass -File .\antrenament.ps1 -Etape 3,4   # doar pe serverul local
```

Antrenamentul rulează pe **condițiile de concurs**: ~500 de tick-uri, runde de licitație de 10 s,
40 de magazine, maxim 2 pe echipă, ~20 de echipe (`-Ticks`, `-RundaConcurs` le schimbă).

| Etapa | Ce reglează | Unde | Durată | Rezultat |
|---|---|---|---|---|
| 1. Licitația | toți parametrii de licitație | simulatorul de licitație (40 magazine, 20 echipe, 4 amestecuri de rivali) | ~35–45 min | `etapa1_licitatie.json` |
| 2. Jocul | prețuri, rating, durata contractelor, buffer, MPC | simulatorul offline, meciuri de 500 de tick-uri | ~40–50 min | `etapa2_joc.json` |
| 3. Arena | licitația + supralicitarea la furnizori, fin | serverul real, 20 de echipe (Cockson, Benjamin, variante Dragon, boți simpli), harta `contest`, runde de 3 s ca să meargă mai repede | ~45–60 min | `best_params.json` |
| 4. Validarea | — | 4 meciuri reale cu runde de 10 s, în care joacă și `DRAGON (tu)` cu `best_params.json`, și `Dragon-implicit` | ~45 min | `validare.txt` |

- Fiecare etapă pornește din rezultatul celei dinainte (`--start`). Fișierul de ieșire se scrie mereu,
  chiar dacă etapa nu găsește nimic mai bun.
- Scriptul instalează Optuna dacă lipsește (căutare mai inteligentă). Fără el folosește căutarea aleatoare.
- **Obiectiv robust:** nota unei încercări = media scorurilor − 0,3 × abaterea lor (`--risk`). Antrenorul
  preferă setări bune constant, nu setări care uneori câștigă mult și alteori pierd mult, pentru că
  clasamentul adună scorurile din 3 runde.
- În arenă joacă automat **cele mai noi versiuni ale colegilor**: `Cockson/v2` și `benjamin/version4`
  (sau cele vechi, dacă cele noi lipsesc). Ele doar sunt pornite ca adversari, nu sunt modificate.
- Etapele 3–4 cer serverul local pornit. Poți opri oricând cu Ctrl+C: cel mai bun rezultat găsit e deja salvat.
- La final, dacă în `validare.txt` `DRAGON (tu)` iese constant peste `Dragon-implicit`, folosește
  `py -3 bot.py ... --params best_params.json`. Dacă nu, rămâi la valorile din `config.py`.

### Etapele, manual

```powershell
py -3 -m trainer.optimize --mode auction --trials 150 --seeds 16 --out etapa1_licitatie.json
py -3 -m trainer.optimize --mode offline --trials 100 --seeds 8 --start etapa1_licitatie.json --out etapa2_joc.json
py -3 -m trainer.optimize --mode arena --trials 15 --seeds 2 --teams 20 --vary-maps --start etapa2_joc.json --out best_params.json `
   --opponent-cmd "python ../Cockson/pybot/bot.py --api-key {key} --playing-ticks {ticks}" `
   --opponent-cmd "python ../benjamin/version1/main.py --api-key {key}"
```

- **auction:** simulatorul de licitație în formatul de concurs (câteva secunde pe evaluare). Alternează
  4 amestecuri de rivali, ca să nu se potrivească pe un singur stil. Valorile implicite din `config.py`
  vin de aici.
- **offline:** meciuri pe simulator (câteva secunde fiecare). Reglează prețurile, marfa și MPC-ul. Nu
  atinge supralicitarea la furnizori, pentru că adversarii scriptați nu concurează pe marfă.
- **arena:** meciuri reale pe serverul local (~2–3 minute fiecare), inclusiv cu boții colegilor
  (`--opponent-cmd`). Reglează și licitația, și supralicitarea. Un DNQ e penalizat cu −100.000.
  Hărți: `--map contest` (implicit) sau `--vary-maps`.

### Comparație directă între două seturi de parametri

```powershell
py -3 -m trainer.arena --teams 20 --map contest --params best_params.json --compare implicit.json
```

`--compare fișier.json` adaugă în același meci o copie Dragon cu acei parametri (`Dragon-<nume fișier>`).
Ambele joacă pe aceeași hartă, contra acelorași adversari, deci comparația e cinstită.

Adversarii din simulatoare sunt presupuneri, așa că parametrii găsiți doar acolo se pot potrivi prea bine
pe ei. De aceea etapele 3–4 se fac pe serverul real.

## 9. Opțiunile din linia de comandă

| Opțiune | Implicit | Descriere |
|---|---|---|
| `--server` | `http://localhost:8080` | Adresa serverului. |
| `--api-key` | (obligatoriu) | Cheia echipei. |
| `--playing-ticks` | 500 | **Durata jocului în tick-uri** (concurs ~500). Pentru meciurile locale de test dă valoarea lor (ex. 50). |
| `--params` | — | Fișier JSON cu parametri (de la antrenor). |
| `--loop` | oprit | După FINISHED așteaptă jocul următor (cele 3 runde). |
| `--no-mpc` | — | Dezactivează simularea înainte. |
| `--log-level` / `--log-file` | INFO / — | Nivelul de detaliu / salvarea log-ului într-un fișier. |
| `--memory` | `dragon_memory.json` | Fișierul de memorie între runde (`--memory ""` îl dezactivează). |
| `--csv` | — | Log CSV de analiză (un rând pe tick și magazin). |
| `--elasticity-k`, `--demand-per-customer`, `--fulfillment-target`, `--fulfillment-reward`, `--stockout-penalty`, `--rating-delta-scale`, `--cancel-penalty-pct`, `--max-contract-fraction` | valorile serverului | Doar dacă organizatorii schimbă setările jocului. |

---

## 10. Checklist pentru concurs

1. `--server` și `--api-key` de la organizatori, `--playing-ticks` = durata anunțată a rundei
   (~500 de tick-uri). De ea depind valoarea magazinelor la licitație, durata contractelor și finalul.
2. Pornește botul **în LOBBY**, înainte de licitație, cu `concurs.ps1`: are `--loop`, deci rămâne pornit
   pentru toate cele 3 runde, și repornire automată dacă procesul cade.
3. Dacă organizatorii anunță alte setări (k, cerere/client, rating, penalizare, fracția de durată a
   contractelor), dă-le prin flag-urile din secțiunea 9.
4. Urmărește linia `t=…` din log: preț, stoc, vânzări estimate, ținta de marfă, rating și durata deciziei.
5. Între runde poți schimba parametrii (`--params`) și reporni botul înainte de lobby-ul următor.
