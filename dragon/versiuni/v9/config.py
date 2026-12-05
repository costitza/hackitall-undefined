"""Toți parametrii reglabili ai botului, într-un singur loc.

Antrenorul (trainer/optimize.py) caută valori mai bune și le salvează în JSON; botul le încarcă cu
`--params best_params.json`. Orice câmp lipsă din JSON rămâne la valoarea implicită de aici.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, fields


@dataclass
class Params:
    # ------------------------------------------------ Bot 3: licitație („Sniper-ul”)
    # Valorile implicite de mai jos sunt găsite de antrenor pe simulatorul de licitație (40 de magazine,
    # 20 de echipe, 2 / echipă, 4 amestecuri de rivali) și verificate pe simulări nevăzute.
    # Regula de oprire optimă: plătim pe magazinul curent cel mult valoare − profitul pe care l-am
    # obține așteptând un magazin următor; ținta ofertei = prețul de piață învățat + o marjă.
    price_ratio_prior: float = 0.18   # raportul preț/valoare presupus înainte să vedem vreo rundă închisă
    ratio_memory: int = 10            # câte runde închise recente folosim ca să învățăm prețul pieței
    ratio_decay: float = 0.56         # cât contează o rundă mai veche față de una mai nouă
    p_win: float = 0.28               # probabilitatea să câștigăm o rundă pe care o încercăm
    overbid: float = 0.47             # oferta finală = prețul de piață estimat × (1 + atât)
    max_value_frac: float = 0.95      # nu plătim niciodată peste atât din valoarea estimată (fără mod disperat)
    desperate_conf: float = 1.10      # fără niciun magazin spre final: DNQ e mai rău decât orice preț
    desperate_target_frac: float = 0.85  # în modul disperat oferta finală e măcar atât din plafon
    desperate_rounds: int = 3         # câte runde înainte de final intrăm în modul disperat
    fill_rounds: int = 4              # mod „umplere”: locuri libere și ≤ locuri + atâtea runde rămase
    fill_target_frac: float = 0.90    # ... oferta finală e măcar atât din plafon (sau câștigul garantat)
    memory_weight: float = 0.5        # cât contează prețul pieței văzut în runda trecută (fișierul de memorie)
    value_efficiency: float = 0.55    # cât din profitul teoretic realizăm efectiv (ramp-up, concurență)
    own_fill: float = 0.90            # ce fracție din magazine estimăm că vor fi deținute
    reserve_ticks: float = 0.9        # cash păstrat pentru marfă: × un ciclu de contract per magazin
    reserve_contract_ticks: int = 8   # ... un „ciclu” = un contract de atâtea tick-uri (nu limita serverului)
    max_store_spend_frac: float = 0.79  # plafon total pentru magazine (din cash-ul de start)
    snipe_early_ms: int = 1800        # prima ofertă (dacă nu conducem) cu atât înainte de final
    snipe_final_ms: int = 160         # ultima ofertă: latență + atât înainte de final
    snipe_safety_ms: int = 90         # marjă suplimentară peste latența măsurată
    open_frac: float = 0.46           # oferta devreme = atât × ținta (nu dezvăluim tot de la început)
    bid_step_frac: float = 0.06       # pasul minim față de oferta curentă
    bid_step_min: int = 50
    early_shot: bool = True           # trimitem și oferta „devreme”
    # v4 — ținte: cele mai bune magazine din toată harta (după valoare), fixate din lobby (storeIds).
    # La 500 de tick-uri un magazin de top aduce de 10–20 de ori cât costă: contează să-l prindem, nu prețul.
    target_frac: float = 0.15         # topul ăsta din toate magazinele = ținte
    target_min: int = 4               # măcar atâtea ținte
    target_conf: float = 0.90         # nu plătim peste atât din valoarea estimată a unei ținte
    target_cash_frac: float = 0.68    # cel mult atât din cash-ul de start pe o țintă
    target_cash_max: float = 0.80     # v5: plafonul pe ținte poate urca până la atât dacă pierdem ținte scump
    target_cash_step: float = 0.04    # v5: ... cu atât după fiecare țintă pierdută aproape de plafon
    target_bid_frac: float = 1.0      # oferta finală pe o țintă = atât × plafon (plic închis la final)
    reserve_cash: int = 25000         # cash păstrat oricum pentru marfă după licitație
    fill_reserve_frac: float = 0.4    # ... în modul umplere / disperat păstrăm doar atât din rezervă
    bargain_frac: float = 0.10        # până prindem o țintă, pe alte magazine dăm cel mult atât × cash-ul de start
    avoid_shared_zone: bool = True    # nu cumpărăm un al doilea magazin în zonele primului
    shared_target_frac: float = 0.5   # ... o țintă care are zonă comună cu al nostru: plafon redus
    second_reserve_frac: float = 0.4  # după țintă, pentru al doilea magazin păstrăm doar atât din rezervă
    bid_jitter: float = 0.03          # sumele scad cu până la atât, diferit per echipă (fără egaluri între clone)
    grab_frac: float = 0.06           # magazin fără nicio ofertă: îl luăm la final cu cel mult atât × cash-ul de start
    grab_value_frac: float = 0.5      # ... dacă valorează măcar atât × mediana magazinelor rămase
    target_wait_ratio: float = 1.4    # (v4–v5; în v6 decizia „acum sau aștept” folosește șansa de câștig)
    # v6 — licitație „anti-țintă”
    target_cash_top: float = 0.85     # ținta nr. 1 (>= top_premium_ratio × următoarea): până la atât din cash
    top_premium_ratio: float = 1.5
    target_cash_hard: float = 0.85    # plafonul maxim când urcăm peste ofertele văzute la rivali
    reserve_cash_min: int = 15000     # rezerva minimă de marfă când luăm ținta nr. 1
    learn_over: float = 0.04          # oferim cu atât peste maximul oferit de rivali pe ținte
    p_win_prior: float = 0.55         # șansa de a câștiga o țintă când n-am văzut încă oferte pe ținte
    p_win_above: float = 0.80         # ... când plafonul nostru e peste maximul rivalilor
    p_win_below: float = 0.35         # ... când e sub
    top_value_mult: float = 12.0      # v9: țintă de top și dacă valorează >= atâtea ori cash-ul de start
    few_strong: int = 2               # v9: dacă doar atâtea echipe ne pot depăși ...
    p_win_few: float = 0.70           # ... șansa e cel puțin atât
    wait_margin: float = 1.15          # așteptăm o țintă mai bună dacă șansă × valoare > atât × valoarea de acum
    cap_jitter: float = 0.0           # plafonul scade aleator cu până la atât (fix pe un joc)
    snipe_jitter_ms: int = 40         # oferta finală pleacă cu până la atâtea ms mai devreme, aleator
    adapt_discard_max: float = 0.03   # v8: peste atâta marfă aruncată (÷ vândută) -> stoc mai mic în runda următoare
    adapt_stockout_max: float = 0.08  # v8: peste atâtea tick-uri cu raft gol -> stoc mai mare
    adapt_cost_ratio: float = 1.30    # v8: cost mediu > atât × cel mai ieftin furnizor -> marjă cerută mai mare
    adapt_cancel_max: float = 0.02    # v8: pierderi din anulări > atât din vânzări -> așteptăm mai mult
    parasite_enabled: bool = False    # al doilea magazin în zona țintei unui rival (îi luăm clienți)
    parasite_frac: float = 0.15       # ... plătim pe el până la atât × cash-ul de start    # sărim o țintă dacă mai urmează una de atâtea ori mai valoroasă

    # ------------------------------------------------ Bot 1: prețuri („Dinamicul”)
    rating_horizon: int = 80          # pe câte tick-uri înainte socotim câștigul dintr-un rating mai bun
    rating_weight: float = 1.13        # multiplicator pe valoarea unui punct de rating
    default_rival_price_frac: float = 0.62   # prețul rivalilor (× R) până îl deducem din rating
    rating_war_enabled: bool = False  # v6 (opțional): ratingul valorează mai mult în zonele țintelor rivale
    rating_war_mult: float = 1.5      # ... de atâtea ori (prețul coboară puțin acolo, media zonei scade)
    rival_avg_ema: float = 0.9        # netezirea estimării prețului mediu al zonei
    solo_zone_ticks: int = 2          # câte tick-uri fără semnal de preț => zona e „solo”

    # ------------------------------------------------ Bot 6: MPC („Strategul pe 5 pași”)
    mpc_enabled: bool = True
    mpc_horizon: int = 5
    mpc_offsets: tuple = (-10, -6, -3, -2, -1, 1, 2, 3, 6, 10)

    # ------------------------------------------------ Bot 2: aprovizionare („Rechinul”)
    contract_ticks_pref: int = 50     # durata dorită a unui contract (≤ limita serverului). Lung = mai ieftin
                                      # pe unitate (D/(D−1)), scurt = mai flexibil și mai puțin cash blocat
    min_contract_ticks: int = 3       # dacă nu ne permitem durata dorită, scurtăm contractul până la atât
    supply_buffer: float = 0.15       # comandăm cu atât peste vânzările estimate (la marja de referință)
    buffer_ref_margin: float = 1.2    # marja (preț − cost) / cost la care buffer-ul e exact supply_buffer
    base_premium: int = 1             # supralicitare peste prețul listat la furnizorii ieftini
    premium_max: int = 6              # maxim după congestie repetată
    first_wave_premium: int = 2       # prima la tick 0–1 (cursa pentru furnizorul ieftin)
    spread_penalty: float = 0.6       # cât de mult evităm să comandăm tot de la același furnizor
    cheap_tier: int = 1               # „ieftin” = listat <= minim + atât
    min_qty_frac: float = 0.10        # cantitatea minimă a unui contract (× ținta)
    min_qty_abs: int = 3
    cash_buffer: int = 1500           # nu coborâm cash-ul sub atât prin contracte
    order_margin_min: float = 1.08    # comandăm doar dacă prețul de vânzare > cost unitar × atât
    congestion_memory: int = 6        # câte tick-uri ținem minte un furnizor congestionat
    chunk_frac: float = 0.35          # v4: un contract ia cel mult atât din capacitatea furnizorului
    bump_step: int = 1                # v5: cu cât crește prima la un furnizor după o anulare
    stuck_shrink: float = 0.6         # v5: bucăți mai mici la furnizorii care ne blochează des
    poor_cash: int = 20000            # v5: sub atâta cash nu anulăm imediat contractele blocate
    poor_wait: int = 4                # v5: ... ci așteptăm până la atâtea tick-uri
    queued_cash_frac: float = 0.6     # v5: nu comandăm cât peste atât din bani stau în contracte neactivate
    stuck_cover: float = 0.5          # v5: un contract blocat în coadă contează doar pe jumătate în acoperire
    live_contract_soft: int = 200     # v5: peste atâtea contracte vii comandăm mai rar și mai mult odată
    ladder_enabled: bool = True       # v6: aprovizionare în trepte (bază lungă + completări scurte)
    ladder_base_frac: float = 0.75    # v6: baza = atât din vânzările estimate, cu contracte lungi
    ladder_long_min: int = 15         # v6: un contract „lung” are măcar atâtea tick-uri
    ladder_short_ticks: int = 12       # v6: completările se fac cu contracte de atâtea tick-uri
    open_lock_cash: int = 30000       # v6: la start, cu cel puțin atâta cash ...
    open_lock_extra: float = 0.20     # ... baza pe termen lung crește cu atât (prindem capacitatea ieftină)
    expensive_margin_min: float = 1.40  # v6: marfa de la furnizori scumpi doar dacă prețul > cost × atât
    end_cheap_ticks: int = 60         # v6: în ultimele atâtea tick-uri cumpărăm doar marfă ieftină
    marginal_weight: float = 0.7      # v6: cât contează costul real recent față de cel mai ieftin furnizor
    cancel_patience: float = 1.0      # v9: așteptăm ~patience × 0,2 × durata contractului înainte de anulare
    cancel_window: int = 10           # v9: ... și cel mult max_cancels_window anulări pe furnizor în atâtea tick-uri
    max_cancels_window: int = 2
    clear_memory: int = 25            # v9: cât ținem minte prețul care intră la un furnizor
    keep_frac: float = 0.75           # v4: contract blocat păstrat cât mai poate livra >= atât din durată
    stuck_risk: float = 0.2           # v4: penalizare (× rata de blocare) la alegerea furnizorului

    # ------------------------------------------------ Bot 5: spionul
    spy_enabled: bool = True
    spy_decay: float = 0.03           # v4: cât revine pe tick o estimare neverificată spre valoarea implicită
    spy_min_rival_share: float = 0.25 # v4: învățăm prețul rivalilor doar dacă ei vând măcar atât cât noi × asta
    idle_reset_ticks: int = 3         # v4: marfă nevândută atâtea tick-uri la preț >= R -> reset estimări
    price_floor_cost: bool = True     # v4: nu vindem sub costul de înlocuire al unei unități

    @classmethod
    def load(cls, path: str | None) -> "Params":
        p = cls()
        if not path:
            return p
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        data = data.get("params", data)
        names = {f.name: f for f in fields(cls)}
        for k, v in data.items():
            if k in names:
                cur = getattr(p, k)
                if isinstance(cur, tuple):
                    v = tuple(v)
                elif isinstance(cur, bool):
                    v = bool(v)
                elif isinstance(cur, int):
                    v = int(round(v))
                elif isinstance(cur, float):
                    v = float(v)
                setattr(p, k, v)
        return p

    def save(self, path: str, extra: dict | None = None):
        d = asdict(self)
        d["mpc_offsets"] = list(self.mpc_offsets)
        out = {"params": d}
        if extra:
            out.update(extra)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(out, f, indent=2)
