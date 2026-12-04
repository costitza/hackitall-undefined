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

- **Licitație:** evaluează fiecare magazin (populația zonelor ÷ concurenți × marja de profit × ticks rămase). O ofertă „devreme” (~1,8 s) și una finală trimisă în funcție de latența măsurată. Suma depinde de cât de disputate sunt magazinele (sloturi libere ale echipelor ÷ runde rămase): când ajung pentru toți, licitează selectiv și ieftin, dar își umple mereu ambele sloturi.
- **Prețuri:** preț „parcat” peste prețul de rezervare până vine marfa (fără penalizare de stockout); apoi prețul care maximizează profitul, urcat automat când stocul e mic; ușor sub media concurenței (dedusă din schimbarea ratingului).
- **Contracte (v2):** livrări fără goluri (acoperă exact tick-ul N+2). +2 peste preț la start, prima crește la furnizorii aglomerați, comenzile se împart pe furnizori, contractele blocate se anulează și se înlocuiesc în același tick. Durata maximă permisă (în jocurile lungi costul suplimentar scade de la 25% la ~2%).
- **Final:** contractele de la final se termină la T+1 (80% din rest intră în scor); nu comandă marfă care nu se mai poate vinde; în ultimul tick stocul se vinde până la valoarea lui de scor.
- **Rețea:** conexiune HTTP persistentă (fără handshake la fiecare cerere) și măsurarea latenței.

Versiunea veche e păstrată în `..\boti\cockson_v1` ca să le poți compara în turneu.

## Atenție pe Windows

`localhost` trece întâi prin IPv6 și pierde ~2 s la fiecare request. Clientul îl înlocuiește automat cu `127.0.0.1`.
