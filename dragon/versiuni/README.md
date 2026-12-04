# Versiunile botului Dragon

Fiecare folder e o copie completă și independentă a botului, gata de rulat. Conține doar fișierele care
rulează la concurs: `bot.py`, `client.py`, `state.py`, `model.py`, `config.py`, `strategies/`.
Simulatoarele, antrenorul și testele rămân în rădăcina `dragon`.

Rulare (din folderul `dragon`):

```powershell
py -3 versiuni\v5\bot.py --api-key CHEIA --playing-ticks 50       # meci local demo
powershell -ExecutionPolicy Bypass -File .\concurs.ps1 -Server https://SERVER -ApiKey CHEIA -Versiune v5   # concurs
```

Meci cu multe copii (serverul Java local): `.\meci_v5.ps1` = 10 × Dragon v5 contra 10 × Cockson v4
(`-Dragoni`, `-Cocksoni`, `-Seed`, `-Versiune`). Fără Java, pe serverul de arenă Python (mai rapid):
`py -3 -m sim.arena_local --bot "Dragon-v5::python versiuni/v5/bot.py --api-key {key} --playing-ticks {ticks}" --bot "Cockson-v4::python ../Cockson/v4/pybot/bot.py --api-key {key} --playing-ticks {ticks}" --copies 12`.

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
| **v4** | 2026-12-04 | După analiza meciului pierdut cu Cockson v4. **Bug reparat:** un magazin vindea la preț 1 pentru rating, spionul deducea din asta că rivalii vând la ~1,7 și magazinul nu mai vindea deloc (480 de tick-uri în v1). Acum: prețul nu scade sub costul unei unități, media rivalilor se calculează scoțând vânzările noastre din media zonei, e ținută între cost și R și revine la valoarea implicită dacă nu se mai confirmă; plus o siguranță (marfă nevândută 3 tick-uri -> reset). **Licitație după valoare:** ținte = cele mai bune ~15% magazine din toată harta, fixate din lobby; pe ele oferta finală e mare (până la 68% din cash, plic închis în ultimele ~300 ms), restul doar chilipiruri până prindem o țintă; sărim o țintă dacă urmează una de 1,4× mai bună; magazine fără nicio ofertă luate aproape gratis la final; fără al doilea magazin în zonele primului; ~25k rezervă pentru marfă. **Aprovizionare:** contracte lungi (50 tick-uri) care țin capacitatea furnizorului, buffer 35%, contractele lungi blocate nu se mai anulează imediat, se ține minte ce furnizori ne blochează, contracte în bucăți (≤35% din capacitate), cash împărțit între magazine după profit. |
| **v5** | 2026-12-04 | v4 + robustețe în „războiul furnizorilor” (20 de echipe): cu cash puțin nu mai anulăm contractele blocate imediat (fiecare anulare pierde 20% și ducea la faliment), nu comandăm cât peste 60% din bani stau în contracte neactivate, contractele blocate contează pe jumătate, bucăți mai mici la furnizorii care ne blochează, limita de 256 de contracte vii respectată; plafonul pe ținte urcă singur (până la 80% din cash) dacă pierdem ținte la preț mare. |
| **v6** | 2026-12-05 | **Bug-uri:** modul „umplere” nu mai dă locul păstrat pentru o țintă care încă urmează (așa am pierdut S1-1 cu 7 s înainte de runda lui); pe runde fără nicio ofertă oferim puțin la final, oricare ar fi modul (nu 30k). **Licitație contra „toți pe ținta nr. 1”:** decizia „acum sau aștept” = șansa de câștig × valoarea țintei mai bune (din cash-ul rivalilor și ofertele lor pe ținte); plafon până la 85% din cash pe ținta nr. 1 (≥1,5× următoarea); oferim peste maximul arătat de rivali pe ținte (+4%); ofertele rivalilor pe ținte se țin minte între runde; plafon și moment al ofertei finale ușor aleatoare. **Aprovizionare:** în trepte (bază 75% cu contracte lungi + completări de 6 tick-uri), buffer 15%, marfă scumpă doar cu marjă ≥30%, în ultimele 60 de tick-uri doar marfă ieftină, la start mai multă capacitate ieftină blocată dacă avem cash. **Preț** după costul real al ultimei mărfi cumpărate. **Contabilitate** la final de joc în log (`CONTABILITATE | ...`). Opționale (oprite implicit): `parasite_enabled` (al doilea magazin în zona țintei unui rival), `rating_war_enabled`. |
| **v7** | 2026-12-05 | v6 + rating: (1) valoarea ratingului se socotește pe ~40% din jocul rămas (~200 de tick-uri la start, minim 40), nu pe 80 fix -> urcă mai repede la început, apoi preț optim; (2) la ratingul 5 botul îl apără: prețul urcă doar până unde bonusul din cererea servită acoperă penalizarea de preț (~8% peste media zonei); (3) în primele 100 de tick-uri stoc de siguranță +15% (un raft gol costă −0,04 rating pe tick). |
| **v8** | 2026-12-05 | v6 (care a bătut v7 în meciul de comparație) + **optimizat pentru suma pe 3 runde**: după fiecare rundă botul își salvează contabilitatea (marfă aruncată, rafturi goale, cost pe unitate, pierderi din anulări, câte magazine a avut) și în runda următoare, pe același server, se corectează singur (stoc mai mic/mai mare, marjă cerută mai mare la furnizorii scumpi, așteaptă mai mult înainte să anuleze, ia mai hotărât magazinele fără ofertă); reglajele se adună de la o rundă la alta. Mai puțin pariu la licitație (`wait_margin` 1,15: așteaptă o țintă mai bună doar cu avantaj clar), ca o rundă proastă să nu strice totalul. |

### Rezultate (server de arenă Python, harta de concurs, 500 de tick-uri, 20 de echipe)

| Meci | v5 | v4 | v2 | v1 | Cel mai bun Cockson v4 |
|---|---|---|---|---|---|
| seed 1: v4 + v2 + v1 + 12 × Cockson v4 + 5 naivi | — | **1.** 2,26M | 15. 0,26M | 6. 0,76M | 1,43M |
| seed 2: idem | — | **1.** 0,68M | 12. 0,21M | 9. 0,30M | 0,60M |
| seed 3: idem | — | **1.** 2,09M | 8. 1,16M | 9. 1,13M | 1,96M |
| seed 1: v5 + v4 + v2 + 12 × Cockson v4 + 5 naivi | **1.** 1,59M | 4. 0,97M | 7. 0,69M | — | 1,44M |
| seed 3: v5 + v4 + v2 + 12 × Cockson v4 + 5 naivi | **1.** 2,21M | 3. 2,09M | 5. 1,29M | — | 2,10M |
| 10 × v4 contra 10 × Cockson v4 (seed 2) | — | medie 0,45M, top 3 | — | — | medie 0,17M |
| 10 × v5 contra 10 × Cockson v4 (seed 2) | medie 0,38M, top 4, niciun faliment | — | — | — | medie 0,06M |

Un singur meci variază mult (ordinea licitației, cine prinde furnizorii la start): compară pe mai multe seed-uri.
