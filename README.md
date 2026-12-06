# The Spice Rush - HackITall 2026

## Structura repository-ului

```text
.
├── Cockson/
│   ├── v16/pybot/      # Botul principal (Cockson v16 / redenumit Moto pentru prezentare si concurs, Python stdlib)
│   └── v1..v15, OG/, harti_pentru_colegi/  # Iteratii anterioare si suite de harti
├── benjamin/
│   ├── version9/       # Varianta hibrida Python + Rust (PyO3)
│   ├── version11/      # Varianta cu MILP + beam search
│   └── version1..10/   # Iteratii anterioare
├── dragon/             # Botii Dragon, simulator offline, arena locala si personas
├── competitors/        # Boti baseline pentru comparatii
├── harti/              # Generatoare si definitii de harti
├── map-renderer/       # Vizualizare harti
└── scriptrunners/      # Scripturi de turneu local/live, generatoare de harti si configuratii echipe
```

Structura interna a lui **Cockson v16** (`Cockson/v16/pybot/`):
- `bot.py` - bucla principala si gestionarea evenimentelor
- `client.py` - client HTTP persistent + stream SSE cu reconectare
- `state.py` - starea jocului (magazine, zone, contracte, licitatii)
- `model.py` - formulele de cerere, pret de rezervare si cost unitar
- `piata.py` - modelul statistic al preturilor de licitatie pe rang
- `economy.py` - estimarea continua a ofertei vs cererii pe harta
- `memorie.py` - persistenta observatiilor intre meciuri (JSON atomic)
- `strategy.py` - deciziile de licitatie, pricing, contracte si endgame

## Ideile principale (Cockson v16 / Moto)

Sectiunea de mai jos descrie ideile principale implementate in **Cockson v16** (`Cockson/v16/pybot/`), redenumit **Moto** pentru prezentare si concurs. Botul este scris integral in Python standard library (fara dependente externe).

### 1. Licitatie cu model de piata pe rang (`piata.py`, `strategy.py`)
- Estimeaza valoarea fiecarui magazin pe baza populatiei zonelor, concurentei, `shelfCapacity`, marjei si numarului de tick-uri, tinand cont de canibalizarea pe aceeasi zona.
- Construieste o distributie a pretului de inchidere in functie de rangul magazinului, combinand un prior din meciuri reale, memoria turneului si rundele deja inchise in meciul curent.
- Planifica perechea de magazine pe sloturile disponibile si trimite oferte finale decisive calculate din latenta masurata, fara reduceri artificiale de plafon pe tintele de top.

### 2. Economic Intelligence (`economy.py`)
- Masoara continuu raportul dintre capacitatea furnizorilor si cererea din harta (`rho_struct`, `rho_oper`) si rata reala de activare a contractelor.
- Calculeaza un indice continuu de lipsa (`sigma` intre 0 si 1) si distribuie marfa intre magazine prin water-filling, adaptand automat agresivitatea la aprovizionare si preturi.

### 3. Pricing si valoarea ratingului (`strategy.py`, `model.py`)
- Parcheaza magazinele goale peste pretul de rezervare (`R`) pana la prima livrare, evitand penalizarea de stockout.
- Estimeaza media zonei si eficacitatea reala a pretului asupra ratingului (`price_efficacy`) direct din variatia observata a ratingului.
- Alege pretul maximizand profitul imediat plus valoarea marginala a ratingului pe orizontul ramas; in final de joc lichideaza stocul raportat la valoarea lui de scor.

### 4. Aprovizionare si protectie la anulari (`strategy.py`)
- Inlantuie contractele fara goluri de livrare (acoperind tick-ul `N+2`), imparte comenzile pe furnizori si ajusteaza prima de pret pe furnizorii aglomerati.
- Foloseste durate eficiente in jocurile lungi si opreste comenzile nevandabile in apropierea finalului.
- Limiteaza anularile in pierdere (penalizare 20%): anuleaza un contract din coada pentru cash doar dupa o asteptare minima (`cash_cancel_wait`) si cel mult un contract pe tick, incepand cu cel mai vechi.

### 5. Memorie inter-runda (`memorie.py`)
- Salveaza intre meciuri preturile de inchidere pe rang, eficacitatea observata a pretului si eventualele blocaje de cash la start, ajustand automat rezerva de cash si modelul de piata in runda urmatoare.

## Rulare

```bash
# Cockson v16 (un singur bot)
cd Cockson/v16/pybot
python3 -u bot.py --server http://HOST:8081 --api-key=API_KEY --playing-ticks 500

# Turneu live multi-bot (Cockson v16/v15/v9 + Benjamin + Dragon)
# Cheile API se pun in scriptrunners/.env.live (ignorat de git) sau se dau prin variabile de mediu / --key-*
bash scriptrunners/run_live_5benjamins.sh --server http://HOST:8081 --ticks 500 --rounds 0
```
