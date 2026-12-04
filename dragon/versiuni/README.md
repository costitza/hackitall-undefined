# Versiunile botului Dragon

Fiecare folder e o copie completă și independentă a botului, gata de rulat. Conține doar fișierele care
rulează la concurs: `bot.py`, `client.py`, `state.py`, `model.py`, `config.py`, `strategies/`.
Simulatoarele, antrenorul și testele rămân în rădăcina `dragon`.

Rulare (din folderul `dragon`):

```powershell
py -3 versiuni\v2\bot.py --api-key CHEIA --playing-ticks 50       # meci local demo
py -3 versiuni\v2\bot.py --server https://SERVER --api-key CHEIA --playing-ticks 500 --loop --log-file dragon.log
```

Comparație între versiuni în arenă: botul din rădăcină joacă drept `DRAGON`, iar o versiune din acest
folder intră ca adversar cu nume propriu:

```powershell
py -3 -m trainer.arena --teams 4 --map default --ticks 50 --tick-ms 500 --round-s 2 `
  --opponent-cmd "Dragon-v2::python versiuni/v2/bot.py --api-key {key} --playing-ticks {ticks}" `
  --opponents "naive:2"
```

| Versiune | Data | Ce s-a schimbat |
|---|---|---|
| **v1** | 2026-12-04 | Botul complet: licitație cu oprire optimă, prag din cash-ul rivalilor, mod „umplere”, anti-DNQ, memorie între runde; prețuri cu grilă + MPC + rating; aprovizionare cu contracte la tick+1; spion; log CSV. Identic cu botul din rădăcina `dragon` la această dată. |
| **v2** | 2026-12-04 | API nou de la organizatori: `GET /game/state` trimite la fiecare zonă `storeIds`. Botul află **zonele tuturor magazinelor încă din LOBBY**, nu doar pe măsură ce vin rundele de licitație, și evaluează corect fiecare magazin de la prima rundă. Lista exactă are prioritate față de zonele din runde sau din hartă. Pe serverul vechi, fără `storeIds`, botul merge ca v1. În simulatorul de licitație (500 tick-uri, 20 echipe, 40 magazine, 24 de meciuri): profit net din licitație +6% (1,74M → 1,85M), plătit în medie 58,0k → 50,8k, loc mediu 3,04 → 2,75, DNQ 0. |
