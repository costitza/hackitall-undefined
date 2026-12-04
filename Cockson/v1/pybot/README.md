# pybot — bot Spice Rush în Python

Doar biblioteca standard Python 3.10+ (fără `pip install`).

```powershell
cd pybot
python bot.py --api-key alpha-key-0000000100000000000000 --playing-ticks 50
```

Pe alt server: `--server https://SERVER --api-key CHEIA --playing-ticks N` (N = durata jocului de la organizatori).
Opțiuni utile: `--log-level DEBUG`, `--bid-confidence 0.5`, `--undercut 0.03`, `--snipe-ms 2500`.

| Fișier | Ce face |
|---|---|
| `bot.py` | Bucla principală: citește evenimentele, apelează strategia la momentul potrivit |
| `client.py` | Apeluri REST + stream-ul SSE (thread separat, reconectare automată) |
| `state.py` | Starea jocului construită din evenimente (magazine, zone, contracte, licitații) |
| `model.py` | Formulele serverului: cerere, preț de rezervare, preț optim |
| `strategy.py` | Deciziile: licitație, prețuri, contracte, final de joc |

## Strategia pe scurt

- **Licitație:** evaluează fiecare magazin (populația zonelor ÷ concurenți × marja de profit × ticks rămase), licitează doar în ultimele ~2,5 s ale rundei, păstrează cash pentru marfă.
- **Prețuri:** preț „parcat” peste prețul de rezervare până vine marfa (fără penalizare de stockout); apoi prețul care maximizează profitul, urcat automat când stocul e mic; ușor sub media concurenței (dedusă din schimbarea ratingului).
- **Contracte:** prezice cererea din ratingurile publice, reînnoiește la timp, alege cel mai ieftin furnizor cu capacitate liberă, anulează contractele rămase în coadă.
- **Final:** contractele se termină exact la ultimul tick; în ultimul tick stocul se vinde până la valoarea lui de scor.

## Atenție pe Windows

`localhost` trece întâi prin IPv6 și pierde ~2 s la fiecare request. Clientul îl înlocuiește automat cu `127.0.0.1`.
