"""Strategia botului: licitație, prețuri, aprovizionare, final de joc.

v2 (după comparația cu Dragon):
- Aprovizionare fără goluri: prima +2 la start, prima crește la furnizorii aglomerați în loc să-i
  evităm, comenzile se împart pe furnizori, contractele se înlănțuiesc exact (acoperim tick-ul N+2),
  spre final contractele se termină la T+1 (80% din rest intră în scor), nu comandăm marfă nevandabilă.
- Fără plafonul de 20 de ticks la contracte: în jocurile lungi folosim durata maximă (cost ~2% în plus,
  nu 25% ca la 5 ticks).
- Licitație: ofertă „devreme” (~1,8 s) + ofertă finală calculată din latența măsurată; suma depinde
  de cât de disputate sunt magazinele (sloturi libere ale echipelor ÷ runde rămase). Când sunt destule
  magazine pentru toți, licităm selectiv și ieftin; ne asigurăm totuși că umplem ambele sloturi.
"""
from __future__ import annotations

import logging
import math
import re
import time
from dataclasses import dataclass

import hashlib
import json

from client import ApiError, Client
from economy import Economy
from memorie import Memorie
from model import best_duration, best_price, jround, reservation_price, unit_cost, willing
from piata import Piata
from state import GameState

log = logging.getLogger("strategy")


@dataclass
class Config:
    playing_ticks: int | None = None   # durata jocului (de la organizatori); None = dedusă
    default_ticks: int = 500           # fără --playing-ticks: durata presupusă până aflăm limita de contract (concurs: ~500)
    k: float = 3.0                     # demandElasticityK (default server)
    dpc: float = 1.5                   # cerere per client (default server)
    fulfillment_target: float = 0.8
    fulfillment_reward: float = 0.02
    rating_delta_scale: float = 0.05
    cancel_penalty_pct: int = 20
    # --- licitație
    bid_confidence: float = 0.55       # ce fracție din valoarea estimată plătim pe un magazin obișnuit
    bid_confidence_top: float = 0.80   # ... pe unul din topul celor rămase
    top_quantile: float = 0.30         # ce înseamnă „top”
    value_efficiency: float = 0.80     # cât din profitul teoretic realizăm efectiv
    own_fill: float = 0.90             # ce fracție din magazine vor fi deținute
    max_store_spend_frac: float = 0.65 # plafon total pe magazine, din cash-ul de start
    reserve_cycles: float = 1.3        # cash păstrat pentru marfă: × un ciclu de contract per magazin
    snipe_early_ms: int = 1800         # prima ofertă, cu atât înainte de final
    snipe_final_ms: int = 130          # oferta finală: latența + atât înainte de final
    snipe_safety_ms: int = 70          # v12: game7 hostat: RTT ~70-150 ms, rivalii aterizează la 1-250 ms (era 90)
    final_frac_hot: float = 0.85       # oferta finală (× plafon) când magazinele sunt disputate
    final_frac_cold: float = 0.12      # ... când sunt destule pentru toți
    open_frac: float = 0.12            # prima ofertă când n-a licitat nimeni (× plafon)
    push_frac: float = 0.35            # oferta „devreme” pe magazinele dorite (× prețul corect pentru noi)
    wait_discount: float = 0.5         # cât ne bazăm pe câștigul din rundele următoare (rivalii aleg și ei)
    default_price_ratio: float = 0.4   # cât din valoare plătește piața, până avem date
    scarcity_lo: float = 0.6           # sloturi libere ÷ runde rămase sub care e „belșug”
    scarcity_hi: float = 1.2           # ... peste care e „criză”
    selectivity: float = 0.4           # în belșug licităm doar pe topul ăsta al magazinelor rămase
    # --- aprovizionare
    supply_buffer: float = 0.12        # comandăm cu atât peste vânzările estimate
    base_premium: int = 1              # +1 peste prețul listat la furnizorii ieftini (activare înaintea altora)
    first_wave_premium: int = 2        # la tick 0–1 toți se înghesuie la cel mai ieftin
    premium_max: int = 4
    congestion_memory: int = 6         # câte ticks ținem minte un furnizor aglomerat
    spread_penalty: float = 0.6        # cât evităm să comandăm tot de la același furnizor
    order_margin_min: float = 1.08     # comandăm doar dacă prețul de vânzare > cost unitar × atât
    cash_buffer: int = 1500
    v8_cash_floor: bool = False        # True = pragul vechi (pentru --v8)
    cash_min_qty: int = 3              # cash puțin: comandăm și cantități mici (orice unitate vândută de ~2,5× costul)
    min_short_dur: int = 6             # cash puțin: nu scurtăm contractele sub atât (D=2 costă dublu pe unitate)
    keep_frac: float = 0.75            # contract blocat: îl păstrăm cât mai poate livra ≥ atâta din durată
    stuck_loss_short: float = 0.30     # cât pierdem (din cost) dacă un contract scurt rămâne blocat
    stuck_loss_long: float = 0.10      # ... unul lung (așteptăm, nu anulăm)
    long_game_ticks: int = 200         # de aici jocul e „lung”
    supply_buffer_long: float = 0.30   # stoc de siguranță în jocurile lungi (cozile pot întârzia)
    live_contract_soft: int = 200      # serverul refuză peste 256 contracte vii: peste atât comandăm mai rar
    long_spend_frac: float = 0.80      # în jocurile lungi magazinul contează enorm: cheltuim mai mult pe el
    endgame_ticks: int = 10            # ultimele atâtea ticks: prețul golește stocul (nu mai contează ratingul)
    # --- ținte (v2): magazinele cele mai profitabile le luăm chiar și scump — ROI-ul e de ~10x
    target_frac: float = 0.25          # topul ăsta din magazinele hărții (după valoare) sunt „ținte” (~10 din 40)
    target_conf: float = 0.90          # nu plătim peste atât din valoarea estimată a unei ținte
    # --- modul „roi” (implicit): două magazine bune la prețul pieței, nu unul scump + unul slab.
    # Din 9 licitații cu toți boții: locurile 1-5 s-au vândut cu ~42k (mediana), locurile 21-40 cu ~33k,
    # deși valorează de ~3 ori mai puțin. Randamentul e în a lua DOUĂ magazine din top, nu unul.
    auction_mode: str = "clasic"       # "clasic" (implicit) sau "roi" (două bune; mai slab în reluare)
    roi_good_frac: float = 0.30        # „bune” = topul ăsta din toată harta (12 din 40)
    roi_price_prior: float = 0.43      # prețul așteptat al unui magazin bun (× cash-ul de start), până învățăm
    roi_working: int = 15000           # cash păstrat la start pentru marfă (vânzările îl refac repede)
    roi_great: float = 1.30            # magazin excepțional: valoarea ≥ atât × mediana celor bune rămase
    roi_conf: float = 0.90             # nu plătim peste atât din valoarea estimată
    roi_final_ms: int = 50             # oferta finală: latența + atât înainte de închidere (Benjamin v6: ~150)
    roi_bargain_frac: float = 0.70     # cu un loc liber: chilipir doar dacă valorează atât × mediana bunelor rămase
    roi_jump: float = 1.15             # oferta finală ≥ atât × oferta curentă
    roi_last_rounds: int = 6           # în ultimele runde luăm cel mai bun magazin rămas, dacă avem loc
    target_pick: int = 2               # cât mai vin multe ținte, plătim scump doar pe primele atâtea dintre ele
    reserve_slot_targets: int = 2      # ultimul loc îl ținem pentru o țintă cât mai vin cel puțin atâtea
    own_working_frac: float = 0.5      # din capitalul de lucru al magazinelor deja deținute păstrăm atât (ele produc și singure)
    target_over: float = 1.15          # oferta finală pe o țintă = nivelul de închidere al pieței × atât
    target_reserve: int = 22000        # cash păstrat oricum pentru marfă: sub ~20k la start botul se blochează
                                       # sute de ticks (contracte mici blocate în coadă, anulate cu -20%)
    # țintă excepțională: valorează ≥ great_ratio × orice alt magazin rămas -> păstrăm doar great_reserve de marfă.
    # Turneul 41976 (17 boți): magazinul nr. 1 (pool 388/453, ~2× următorul) l-a luat Dragon v7 cu 81-84k, iar noi ne
    # opream la 78k (100k − 22k); Dragon v7 a câștigat turneul din el. Banii de marfă lipsă costă ~25-50k la start.
    great_ratio: float = 1.35
    great_reserve: int = 12000
    clear_prior: float = 0.45          # nivelul de închidere presupus (× cash-ul de start) până vedem runde
    # --- umplere: rundele pe care nu licitează nimeni (cu 20 de echipe ~40% din magazine rămân nevândute)
    filler_cap_frac: float = 0.15      # cel mult atât (× cash-ul de start) pe un magazin de umplere
    cheap_second_frac: float = 0.12    # cu cash sub rezerva de marfă tot putem oferi atât (× soldul) pe un magazin ieftin
    filler_bid: int = 2000             # oferta de bază, la final, când nu licitează nimeni
    filler_q2: float = 0.25            # cu 2 locuri libere: orice magazin peste percentila asta a valorilor
    filler_q1: float = 0.40            # cu 1 loc liber (și ținta deja luată / nicio țintă rămasă)
    # --- stări de licitație
    regime_window: int = 6             # câte runde închise recente privim
    belsug_unsold: float = 0.5         # „belșug”: cel puțin atâtea din ele au rămas fără câștigător
    belsug_q2: float = 0.15            # ... atunci umplem mai ușor (percentila minimă, 2 locuri libere)
    belsug_q1: float = 0.30            # ... și cu 1 loc liber
    # --- prețuri și rating
    # --- v8: inteligența economică (comutatoare pentru ablație)
    econ_auction: bool = True          # valoarea magazinelor ține cont de cât de multă marfă există pe hartă
    econ_cancel: bool = True           # anularea după valoare, cu formula exactă de rambursare a serverului
    econ_supply: bool = True           # contract după congestia furnizorului, primă și preț după indicele de lipsă σ
    stuck_weight: float = 0.85         # v14: cât contează un contract blocat în coadă (era 0.5 -> comenzi duble + anulări)
    cash_cancel_wait: int = 4          # v16: un contract din coadă îl anulăm pentru cash abia după atâtea tick-uri de așteptare
    cash_cancel_per_tick: int = 1      # v16: și cel mult atâtea pe tick (turneu 23303, joc 6: 137 de anulări, raft gol 131 tick-uri)
    keep_value: float = 2.5            # o livrare rămasă valorează atât × prețul plătit (sub 1,2 anulăm prea devreme)
    cong_qty_cut: float = 0.5          # la un furnizor unde ne rămân contractele în coadă cerem mai puțin (intră întreg)
    sigma_premium: float = 2.0         # prima în plus la furnizorii ieftini când σ = 1
    stock_shadow: float = 0.3          # cât urcă valoarea unei unități de pe raft spre R când σ = 1
    undercut: float = 0.03             # (nefolosit din v4: prețul ține cont direct de valoarea ratingului)
    stockout_penalty: float = 0.05     # stockoutPenaltyScale (default server)
    rating_horizon: float = 0.6        # ce parte din ticks rămase contăm că ține câștigul de rating
    # --- v9: licitație după planul pe sloturi (model de piață pe rang + memorie); preț după efectul realizat
    auction_v9: bool = True
    # cash păstrat după ambele magazine. 85475: Dragon allin-top a câștigat meci1 rămânând cu ~7k (91k + 2k),
    # Cockson a condus la t100 în meci2 cu 10,8k; cu 12k nu ajungeam la 88-90k pe magazinele de top.
    v9_reserve: int = 8000
    v9_fill_frac: float = 0.1          # final cu un loc liber: plătim până la atât (× cash de start) pe un magazin
                                       # peste mediana celor rămase
    v9_hot_rounds: int = 8             # final de licitație: cu cel mult atâtea runde rămase și mai multe locuri
                                       # libere decât magazine, oferim direct plafonul (nu mai vine nimic ieftin)
    v9_match_w: float = 1.5            # ponderea unei runde din meciul curent în modelul pieței (prior: 0,35)
    v9_reserve_second: int = 3000      # rezerva când avem deja un magazin: al doilea valorează mult mai mult decât cash-ul
    premium_free_frac: float = 0.5     # furnizor cu peste atâta capacitate liberă: fără prima de bază (n-are coadă)
    price_soldout: bool = True         # raftul s-a golit tick-ul trecut: nu mai coborâm prețul pentru rating
    v9_mem_reserve: bool = False       # memoria NU mai ridică rezerva (în 40538 ne-a costat al doilea magazin)
    v9_options: int = 40               # câte magazine viitoare intră în valoarea așteptării
    v9_order_surplus: bool = True      # ordinea încercărilor: după surplus (True) sau după câștigul așteptat
    v9_fallback_q: float = 0.75        # dacă ratăm tot, rămânem cu un magazin de pe poziția asta (din cele rămase)
    v9_big_frac: float = 0.35          # plafon peste atât × cash-ul de start = țintă: o ofertă decisivă, la final
    price_eff: bool = True             # efectul prețului asupra ratingului se învață din ce se realizează
    # 85475, 6 magazine Cockson: din câștigul de rating promis de formulă s-a realizat −0,28..0,52 (medie ~0,07):
    # vânzările noastre intră în media zonei, deci media ne urmează prețul și subcotarea nu aduce rating.
    eff_prior: float = 0.15
    eff_prior_obs: float = 8.0         # cât cântărește prior-ul (tick-uri cu o abatere de 5% de la media zonei)
    memory_path: str | None = None


class Strategy:
    def __init__(self, cfg: Config, client: Client, state: GameState):
        self.cfg = cfg
        self.c = client
        self.s = state
        self.great_logged: set[int] = set()      # rundele în care am anunțat deja o țintă excepțională
        self.max_dur: int | None = None          # limita reală de durată a contractelor (aflată în PLAYING)
        self.current_price: dict[int, int] = {}  # storeId -> prețul setat acum
        self.price_used: dict[int, int] = {}     # storeId -> prețul folosit în tick-ul abia simulat
        self.zone_avg: dict[int, float] = {}     # storeId -> media de preț estimată a concurenței
        self.sold: dict[int, int] = {}           # storeId -> vânzări în ultimul tick
        # aprovizionare
        self.bump: dict[int, int] = {}           # supplierId -> primă suplimentară după congestie
        self.congested_at: dict[int, int] = {}   # supplierId -> ultimul tick cu un contract blocat
        self.cancelled: set[int] = set()
        self.ordered_now: dict[int, int] = {}
        self.stuck_rate: dict[int, float] = {}   # supplierId -> cât de des ne rămân contractele în coadă
        self.outcome_seen: set[int] = set()
        self.cash_blocked: set[int] = set()      # magazinele fără bani de marfă (până la reset, în playing_step:
                                                 # anularea de la începutul tick-ului vede încă tick-ul trecut)
        self.rating_speed: dict[int, float] = {} # storeId -> viteza ratingului (EMA pe tick)
        # licitație
        self.bid_blocked_until = 0.0
        self.last_bid_at = 0.0
        self.shots: dict[int, dict] = {}         # roundId -> {"early": bool, "final": int}
        self.rival_cash: dict[str, int] = {}     # echipă -> sold (din clasamentul public)
        self.rivals_at = 0.0
        self.seen_closed: set[int] = set()
        self.price_ratios: list[float] = []      # preț plătit ÷ valoarea estimată, pe magazinele vândute
        self.clear_prices: list[int] = []        # prețurile absolute la care s-au închis rundele
        self.target_set: set[str] | None = None  # cele mai bune magazine din toată harta (fixate la început)
        self.regime = "normal"                   # starea licitației: normal / belșug / goana
        self.bidders_seen: set[str] = set()      # echipele pe care le-am văzut licitând măcar o dată
        self.start_cash = 0
        self.economy = Economy(self)             # v8: raportul marfă/cerere al hărții, estimat continuu
        # v9: memorie între meciuri, modelul pieței, eficacitatea prețului asupra ratingului
        self.mem = Memorie(cfg.memory_path)
        self.piata: Piata | None = None
        self.v9_rank: dict[str, float] = {}      # magazin -> rang (0 = cel mai bun), fixat la începutul licitației
        self.v9_seen: set[int] = set()           # rundele închise trecute deja în modelul pieței
        self.v9_cache: dict[tuple, tuple] = {}
        self.v9_ctx: tuple | None = None
        self.v9_logged: set[tuple] = set()
        self.match_key: str | None = None
        self.eff0 = self.mem.eficacitate(cfg.eff_prior) if cfg.price_eff else 1.0
        self.eff_stats: dict[int, tuple[float, float]] = {}  # storeId -> (Σ realizat×așteptat, Σ așteptat²)
        self.exp_set: dict[int, float | None] = {}   # abaterea relativă față de media zonei, la prețul pus acum
        self.exp_used: dict[int, float | None] = {}  # ... la prețul folosit în tick-ul abia simulat
        self.zero_resid: dict[int, int] = {}     # tick-uri curate la rând fără niciun efect de preț pe rating
        self.blocked_ticks = 0                   # tick-uri din primele 60 fără cash de marfă
        self.auction_saved = False
        self.game_saved = False
        self.last_choice: float | None = None    # media zonei folosită la ultimul choose_price (None = fără efect)
        if cfg.memory_path:
            b = self.mem.blocat_start()
            if b is not None and cfg.v9_mem_reserve:
                # rezerva de după licitație se ajustează după cât am stat fără marfă la start în meciurile trecute
                old = cfg.v9_reserve
                cfg.v9_reserve = int(min(20000, max(8000, cfg.v9_reserve + 400 * (b - 3))))
                log.info("Memorie: %.1f tick-uri fără cash de marfă la start -> rezervă %d (era %d)",
                         b, cfg.v9_reserve, old)
            log.info("Memorie %s: %s | eficacitatea prețului asupra ratingului: prior %.2f",
                     cfg.memory_path, self.mem.rezumat(), self.eff0)

    # =============================================================== utilitare
    @property
    def T(self) -> int:
        """Numărul total de ticks din PLAYING."""
        return max(self.base_T(), self.s.tick + 2)   # jocul încă merge după estimare: o prelungim din mers

    def base_T(self) -> int:
        """Durata jocului: din --playing-ticks dacă se potrivește cu limita de contract măsurată, altfel din limită.

        Serverul limitează contractele la floor(durată × fracție); la noi fracția e 0.1 (implicit în server: 1.0).
        O limită d înseamnă deci un joc de 10·d … 10·d+9 tick-uri (sau exact d la fracția 1.0).
        """
        c, d = self.cfg.playing_ticks, self.max_dur
        if not d:
            # Înainte de PLAYING limita nu se poate afla. Fără --playing-ticks presupunem durata concursului: cu 50
            # (jocul local implicit) licitația evalua magazinele de 10 ori mai ieftin și pierdea tot topul.
            return c or self.cfg.default_ticks
        if not c:
            # limita d = durată × fracție; fracția e 0,1 la noi și 1,0 implicit în server -> 10·d sau d;
            # alegem varianta mai apropiată de durata presupusă
            c0 = self.cfg.default_ticks
            return min((10 * d, d), key=lambda x: abs(math.log(max(1, x) / c0)))
        if c and (c == d or 10 * d <= c <= 10 * d + 9):
            return c
        if c and d > c:
            return d                                 # limita nu poate depăși jocul: fracția e ~1.0
        return 10 * d                                # varianta prudentă: încheiem jocul curat puțin mai devreme

    def cap_duration(self) -> int:
        return self.max_dur or max(2, int(self.T * 0.1))

    @property
    def long_game(self) -> bool:
        return self.T >= self.cfg.long_game_ticks

    def R(self) -> float:
        return reservation_price(self.s.suppliers, self.cfg.k) if self.s.suppliers else 0.0

    def min_listed(self) -> int:
        return min((sp["pricePerUnit"] for sp in self.s.suppliers), default=1)

    def refresh_suppliers(self):
        try:
            self.s.suppliers = self.c.suppliers() or self.s.suppliers
        except ApiError as e:
            log.warning("GET /suppliers a eșuat: %s", e)

    # =============================================================== LICITAȚIE
    def own_probability(self) -> float:
        """Probabilitatea ca un magazin încă nelicitat să ajungă deținut de cineva (din licitație: cu 20 de echipe
        ~40% rămân nevândute); cele închise fără câștigător nu mai concurează niciodată cu noi."""
        s, cfg = self.s, self.cfg
        n_stores = max(1, len(s.store_info))
        max_stores = int(s.auction_settings.get("maxStoresPerTeam") or 2)
        teams = max(1, len(s.roster) or s.roster_size or 20)
        own_prob = min(1.0, teams * max_stores * cfg.own_fill / n_stores)
        sold, dead = self.auction_outcomes()
        closed_n = len(sold) + len(dead)
        return (len(sold) + 5 * own_prob) / (closed_n + 5)

    def plan_cost(self) -> float:
        """Costul pe unitate livrată al mărfii pentru un contract de durată maximă (+ prima de bază)."""
        cap = self.cap_duration()
        return (self.min_listed() + self.cfg.base_premium) * cap / max(1, cap - 1)

    def unconstrained_sales(self, name: str) -> float:
        """Vânzările pe tick ale magazinului la prețul optim (R + cost)/2, fără limită de marfă (doar raftul)."""
        R, cost = self.R(), self.plan_cost()
        if R <= cost:
            return 0.0
        sales = self.store_pool(name) * (1.0 - (R + cost) / (2.0 * R))
        shelf = self.s.store_shelf.get(name) or 0
        return min(sales, shelf) if shelf else sales

    def store_value(self, name: str) -> tuple[float, float]:
        """(profit estimat pe tot jocul, cash pentru un ciclu de contracte la acest magazin)."""
        s, cfg = self.s, self.cfg
        R = self.R()
        if R <= 0:
            return 0.0, 0.0
        pool = self.store_pool(name)
        cap = self.cap_duration()
        offer = self.min_listed() + cfg.base_premium
        cost = offer * cap / max(1, cap - 1)
        if R <= cost:
            return 0.0, 0.0
        p = (R + cost) / 2.0
        sales = pool * (1.0 - p / R)
        profit_tick = (p - cost) * sales
        shelf = s.store_shelf.get(name) or 0
        if shelf and sales > shelf:
            profit_tick *= shelf / sales
            sales = shelf
        if cfg.econ_auction and pool > 0:
            # v8: marfa hărții se împarte între toate magazinele deținute. Când nu ajunge, un magazin nu poate
            # vinde peste plafonul L, oricât de mulți clienți ar avea: vinde L la prețul la care cererea = L
            # (mai mare decât optimul). Diferența dintre un magazin de top și unul mediu se micșorează.
            L = self.economy.level()
            if sales > L:
                p_l = min(R, R * (1.0 - L / pool))
                sales = L
                profit_tick = max(0.0, (p_l - cost) * sales)
        value = profit_tick * max(0, self.T - 2) * cfg.value_efficiency
        working = sales * offer * min(cap, 10)
        return value, working

    def store_pool(self, name: str) -> float:
        """Cererea maximă (la preț 0) pe tick a magazinului, cu cota estimată din zonele lui."""
        s, cfg = self.s, self.cfg
        n_stores = max(1, len(s.store_info))
        n_zones = max(1, len(s.zone_pop))
        own_prob = self.own_probability()
        sold, dead = self.auction_outcomes()
        known = [z for z in s.store_zones.values() if z]
        zones_per_store = sum(len(z) for z in known) / len(known) if known else 1.2
        members_avg = max(1.0, zones_per_store * n_stores / n_zones)
        all_known = len(known) >= 0.9 * n_stores
        zones = s.store_zones.get(name) or []
        pool = 0.0
        if zones:
            for z in zones:
                # Concurenții din zonă: magazinele deja cumpărate de alții contează sigur, cele nevândute
                # doar cu probabilitatea de a fi cumpărate; magazinele încă necunoscute, estimate din medie.
                others = [n for n, zs in s.store_zones.items() if z in zs and n != name and n not in dead]
                owned_by_rivals = sum(1 for n in others if (s.store_info.get(n) or {}).get("owner") or n in sold)
                unsold = len(others) - owned_by_rivals
                unknown = 0.0 if all_known else max(0.0, members_avg - 1 - len(others))
                mine = sum(1 for n in others if (s.store_info.get(n) or {}).get("owner") == s.team_name)
                expected = 1.0 + owned_by_rivals + (unsold + unknown) * own_prob
                share = 1.0 / expected
                if mine:
                    # Magazinul nou ar lua clienți și de la al nostru din zonă: contează doar câștigul net.
                    share = (mine + 1) / expected - mine / max(1.0, expected - 1.0)
                pool += s.zone_pop.get(z, 0) * cfg.dpc * max(0.0, share)
        else:  # zonele magazinului nu sunt încă cunoscute: folosim media
            avg_pop = sum(s.zone_pop.values()) / n_zones if s.zone_pop else 0
            pool = avg_pop * zones_per_store * cfg.dpc / (1.0 + (members_avg - 1) * own_prob)
        return pool

    def effective(self, v: float) -> float:
        """Valoarea plafonată la cât poate plăti realist o echipă (cash-ul de start × fracția de licitație)."""
        start = self.start_cash or int((self.s.auction_settings or {}).get("startingBalance") or 100_000)
        frac = self.cfg.long_spend_frac if self.long_game else self.cfg.max_store_spend_frac
        return min(v, start * frac)

    def update_regime(self, max_stores: int, slots: int, rounds_left: int, open_rounds: list[dict]):
        """Starea licitației, din ce s-a întâmplat în rundele recente.

        belșug — multe runde se închid fără câștigător: magazinele se iau ieftin, umplem mai ușor.
        goana  — rivalii activi (cei văzuți licitând) au, cu noi, mai multe locuri libere decât runde rămase:
                 fiecare rundă va fi disputată și prețurile urcă spre final (Dragonii au dat 72k pe ultimele 3);
                 nu mai așteptăm ceva mai bun.
        """
        s, cfg = self.s, self.cfg
        for r in s.rounds.values():
            if r.get("currentLeader") and r["currentLeader"] not in ("?", s.team_name):
                self.bidders_seen.add(r["currentLeader"])
        closed = sorted((r for r in s.rounds.values() if r.get("status") == "CLOSED"),
                        key=lambda r: int(r["roundId"]))[-cfg.regime_window:]
        unsold = sum(1 for r in closed if not r.get("currentLeader"))
        free = self.rival_free_slots(max_stores, open_rounds)
        active = {n: f for n, f in free.items() if n in self.bidders_seen} if self.bidders_seen else free
        demand = sum(active.values()) + max(0, slots)
        new = "normal"
        if slots > 0 and rounds_left > 0 and demand >= rounds_left and len(closed) >= 3:
            new = "goana"
        elif len(closed) >= 3 and unsold >= cfg.belsug_unsold * len(closed):
            new = "belșug"
        if new != self.regime:
            log.info("Licitația trece în starea „%s” (runde rămase %d, locuri libere active %d, nevândute recent %d/%d)",
                     new, rounds_left, demand, unsold, len(closed))
            self.regime = new

    def is_filler(self, name: str, value: float, values: dict, slots: int, remaining: list[str]) -> bool:
        """Merită să luăm ieftin magazinul ăsta dacă nu-l vrea nimeni?

        Cu 2 locuri libere: da, dacă nu e printre cele mai slabe (al doilea loc rămâne pentru o țintă).
        Cu 1 loc liber: doar dacă avem deja o țintă sau nu mai vine nicio țintă, și magazinul e cel puțin mediu.
        """
        cfg, s = self.cfg, self.s
        if slots <= 0 or not values:
            return False
        vals = sorted(v[0] for v in values.values())
        q = lambda f: vals[min(len(vals) - 1, int(f * len(vals)))]
        belsug = self.regime == "belșug"
        if slots >= 2:
            return value >= q(cfg.belsug_q2 if belsug else cfg.filler_q2)
        tset = self.target_set or set()
        mine = {n for _, n in s.my_stores()}
        have_target = bool(mine & tset)
        targets_left = any(n in tset for n in remaining if n != name)
        return (have_target or not targets_left) and value >= q(cfg.belsug_q1 if belsug else cfg.filler_q1)

    def auction_outcomes(self) -> tuple[set[str], set[str]]:
        """(magazine vândute, magazine închise fără niciun câștigător) din rundele închise."""
        sold, unsold = set(), set()
        for r in self.s.rounds.values():
            if r.get("status") != "CLOSED":
                continue
            name = r.get("storeName")
            if r.get("currentLeader") or (self.s.store_info.get(name) or {}).get("owner"):
                sold.add(name)
            else:
                unsold.add(name)
        return sold, unsold

    def scarcity(self, max_stores: int, my_slots: int, rounds_left: int) -> float:
        """0 = destule magazine pentru toți (licităm ieftin), 1 = mai multă cerere decât magazine."""
        s, cfg = self.s, self.cfg
        rivals = [n for n in s.roster if n != s.team_name]
        owned: dict[str, int] = {}
        for info in s.store_info.values():
            if info.get("owner"):
                owned[info["owner"]] = owned.get(info["owner"], 0) + 1
        rival_slots = sum(max(0, max_stores - owned.get(n, 0)) for n in rivals) if rivals else 40
        rho = (rival_slots + my_slots) / max(1, rounds_left)
        return min(1.0, max(0.0, (rho - cfg.scarcity_lo) / max(1e-6, cfg.scarcity_hi - cfg.scarcity_lo)))

    def auction_step(self):
        s, cfg = self.s, self.cfg
        now = time.monotonic()
        settings = s.auction_settings or {}
        # v12: serverul măsoară cooldown-ul la sosire; cu jitter, două oferte la 515 ms pot sosi la <500 ms.
        jit = max(40.0, self.c.latency.pct(0.9, 120.0) - self.c.latency.pct(0.1, 80.0))
        cooldown = (int(settings.get("bidCooldownMs") or 500) + 15 + jit) / 1000.0
        self.keep_warm(now)
        if now < self.bid_blocked_until or now - self.last_bid_at < cooldown:
            return
        if s.balance > self.start_cash:
            self.start_cash = s.balance           # cash-ul de start se primește la începutul licitației
        max_stores = int(settings.get("maxStoresPerTeam") or 2)
        min_bid = int(settings.get("minBid") or 1)
        max_bid = int(settings.get("maxBid") or 1_000_000)
        dur_ms = 1000 * int(settings.get("roundDurationSeconds") or 10)

        owned = len(s.my_stores())
        open_rounds = [r for r in s.rounds.values() if r.get("status") == "OPEN"]
        leading = [r for r in open_rounds if r.get("currentLeader") == s.team_name]
        slots = max_stores - owned - len(leading)
        if slots <= 0 or not open_rounds:
            return
        leading_total = sum(int(r.get("currentHighBid") or 0) for r in leading)
        spent = max(0, self.start_cash - s.balance)
        spend_frac = cfg.long_spend_frac if self.long_game else cfg.max_store_spend_frac
        store_budget = spend_frac * (self.start_cash or s.balance) - spent - leading_total

        self.economy.update()
        values = {name: self.store_value(name) for name in s.store_info}
        works = sorted((w for _, w in values.values()), reverse=True)
        typical_work = works[len(works) // 3] if works else 10_000
        # În jocurile lungi banii de marfă se refac repede din vânzări: păstrăm o rezervă mai mică.
        reserve = cfg.reserve_cycles * (0.6 if self.long_game else 1.0)
        cash_avail = s.balance - leading_total - reserve * typical_work * max_stores

        closed = {r.get("storeName") for r in s.rounds.values() if r.get("status") != "OPEN"}
        remaining = [n for n, info in s.store_info.items() if not info.get("owner") and n not in closed]
        remaining_vals = sorted((values[n][0] for n in remaining), reverse=True)
        rounds_left = len(remaining)
        # Trebuie să umplem sloturile: dacă au rămas prea puține runde, licităm pe tot ce vine.
        must_fill = rounds_left <= slots + 1
        desperate = owned + len(leading) == 0 and rounds_left <= max(4, slots)
        scarcity = self.scarcity(max_stores, slots, rounds_left)
        final_frac = cfg.final_frac_cold + (cfg.final_frac_hot - cfg.final_frac_cold) * scarcity
        if must_fill or desperate:
            final_frac = max(final_frac, cfg.final_frac_hot)

        self.refresh_rivals(now)
        self.learn_prices(values)
        ratio = self.price_ratio()                       # cât din valoarea efectivă plătește piața, în medie
        rival_slots = self.rival_free_slots(max_stores, open_rounds)

        self.update_regime(max_stores, slots, rounds_left, open_rounds)

        rtt90 = self.c.latency.pct(0.95, 150.0)      # v12: coada mai lungă a latenței
        # v12: la primele runde n-avem încă estimări bune de ceas/latență (Gilded Pavilion, runda 1: NO_OPEN_ROUND)
        if len(getattr(s, "_offset_samples", ())) < 3 or len(self.c.latency.samples) < 5:
            rtt90 += 100.0
        rtt50 = self.c.latency.pct(0.5, 80.0)
        server_now = s.server_now_ms() + rtt50 / 2.0
        final_window = cfg.snipe_final_ms + rtt90 + cfg.snipe_safety_ms
        early_window = min(cfg.snipe_early_ms, max(final_window + 600, dur_ms * 0.6))

        if cfg.auction_mode == "roi":
            self.roi_step(values, remaining, slots, leading_total, open_rounds, rival_slots, min_bid, max_bid,
                          server_now, rtt90, cooldown, dur_ms, must_fill or desperate)
            return

        v9 = self.v9_ready(values)
        start = self.start_cash or s.balance
        cands = []
        for r in open_rounds:
            if r.get("currentLeader") == s.team_name:
                continue
            name = r.get("storeName")
            if r.get("zoneNames") and name not in s.store_zones:
                s.store_zones[name] = list(r["zoneNames"])
            value = self.store_value(name)[0]
            if v9 and not (desperate or must_fill):
                # v9: plafonul = prețul la care e totuna dacă luăm magazinul ăsta sau păstrăm locul și banii
                # pentru cele care urmează (planul pe sloturi, cu șansele din modelul pieței).
                high = int(r.get("currentHighBid") or 0)
                free_rivals = [n for n, free in rival_slots.items() if free > 0]
                ceiling_all = max((self.rival_cash.get(n, math.inf) for n in free_rivals), default=0)
                cap = self.v9_cap(name, value, slots, s.balance - leading_total, remaining, values, ceiling_all)
                cap = int(min(cap, max_bid, s.balance - leading_total))
                # doar pentru ultimul loc: cu 2 locuri, plafonul întreg pe primul magazin ar lăsa al doilea fără bani
                hot_end = (slots == 1 and rounds_left <= cfg.v9_hot_rounds
                           and sum(rival_slots.values()) + slots >= rounds_left)
                if hot_end and cfg.v9_fill_frac > 0 and remaining_vals                         and value >= remaining_vals[len(remaining_vals) // 2] - 1e-6:
                    # Final de licitație cu un loc liber: un magazin peste mediana celor rămase, la preț mic, e mai sigur
                    # decât să așteptăm ultimele magazine de top, care se vând la 85-93k (log 48678 meci2: am sărit
                    # magazinele de rang 12-23 vândute cu ~3k și am plătit 69k pe rangul 26 în runda 39).
                    cap = max(cap, int(min(cfg.v9_fill_frac * start, self.v9_spendable(s.balance - leading_total),
                                           max_bid)))
                if cap < max(min_bid, high + 1):
                    continue
                ceiling = max((self.rival_cash.get(n, math.inf) for n in free_rivals
                               if n != r.get("currentLeader")), default=0)
                big = cap >= cfg.v9_big_frac * start
                q_amt = self.v9_best_bid(name, high, max(50, int(high * 0.06)), cap, ceiling)
                if hot_end:
                    # Toate magazinele rămase se vor lua, iar rivalii cu loc liber licitează disperat: oferta „optimă”
                    # din modelul pieței (prețuri de la începutul licitației) e prea mică. Log 3177: am oferit 61k din
                    # plafonul de 72k pe ultimul magazin bun, Cockson v8 a dat 66k, am rămas cu un singur magazin.
                    q_amt = max(q_amt, cap)
                left = int(r["endsAtEpochMs"]) - server_now
                cands.append((value - high, r, cap, high, left, ceiling, big, value, big, not big, max(1, q_amt)))
                continue
            filler = self.is_filler(name, value, values, slots, remaining) and not (desperate or must_fill)
            skip_normal = False
            # goana: magazinele rămase se vor lua toate, deci nu mai așteptăm unul mai bun (peste mediană)
            goana_take = self.regime == "goana" and bool(remaining_vals)                 and value >= remaining_vals[len(remaining_vals) // 2] - 1e-6
            if not (desperate or must_fill or goana_take) and scarcity < 0.5 and remaining_vals:
                # belșug: luăm doar dintre cele mai bune rămase, vin oricum altele ieftine
                k = max(slots, int(len(remaining_vals) * cfg.selectivity)) - 1
                if value < remaining_vals[min(k, len(remaining_vals) - 1)] - 1e-6:
                    if not filler:
                        continue
                    skip_normal = True
            top_cut = remaining_vals[max(0, int(len(remaining_vals) * cfg.top_quantile) - 1)] if remaining_vals else 0
            conf = cfg.bid_confidence_top if value >= top_cut else cfg.bid_confidence
            # Primul slot: pe un magazin de top dintr-un joc lung acceptăm o parte mai mare din buget,
            # al doilea magazin vine oricum mai ieftin spre finalul licitației (2 magazine per echipă).
            first_share = 0.8 if (self.long_game and value >= top_cut) else 0.6
            budget = store_budget if slots == 1 else store_budget * first_share
            avail = cash_avail
            if desperate or must_fill:
                conf = max(conf, 1.4 if desperate else 1.0)
                budget = max(budget, 0.85 * s.balance - leading_total)
                avail = max(avail, 0.85 * s.balance - leading_total)
            cap = int(min(value * conf, budget, avail, max_bid, s.balance - leading_total))
            # Merită acum sau așteptăm? Comparăm cu ce am câștiga probabil din rundele următoare.
            wait = 0.0
            if not (desperate or must_fill or goana_take):
                # Profitul net al unui magazin viitor = valoarea lui − prețul de piață. Prețul e plafonat
                # de cash (valoarea efectivă), nu proporțional cu valoarea: într-un joc lung un magazin cu
                # 2 zone valorează mult peste unul cu o zonă, dar costă aproape la fel.
                future = sorted((max(0.0, values[n][0] - ratio * self.effective(values[n][0])) * cfg.wait_discount
                                 for n in remaining if n != name), reverse=True)
                wait = future[slots - 1] if len(future) >= slots else 0.0
                cap = min(cap, int(value - wait))
            # Ținte: cele mai profitabile magazine rămase. Le vrem chiar și scump (diferența de profit
            # pe tot jocul e de zeci de ori mai mare decât diferența de preț), păstrând bani de marfă.
            target = False
            if self.target_set is None and s.store_info                     and sum(1 for n in s.store_info if s.store_zones.get(n)) >= 0.9 * len(s.store_info):
                # Ținta se fixează o dată, din TOATĂ harta (zonele vin din storeIds): altfel, spre finalul
                # licitației, „topul celor rămase” ajunge să includă magazine mediocre plătite scump.
                kt0 = math.ceil(cfg.target_frac * len(s.store_info))
                self.target_set = set(sorted(values, key=lambda n: -values[n][0])[:kt0])
                log.info("Ținte (%d): %s", kt0, ", ".join(sorted(self.target_set)))
            have_target = bool({n for _, n in s.my_stores()} & (self.target_set or set()))
            if not (desperate or must_fill or have_target) and remaining_vals and name in (self.target_set or ()):
                kt = max(slots, math.ceil(cfg.target_frac * len(s.store_info)))
                target = value >= remaining_vals[min(kt, len(remaining_vals)) - 1] - 1e-6
                # Devreme, cât mai vin multe ținte, plătim scump doar pe cele mai bune dintre ele: o țintă
                # mediocră luată în runda 1 ne închide locul pentru cele de top, care vin mai târziu și mai ieftin.
                rem_t = sorted((values[n][0] for n in remaining if n in self.target_set), reverse=True)
                if target and len(rem_t) > cfg.target_pick + 1:
                    target = value >= rem_t[cfg.target_pick - 1] - 1e-6
            # Ultimul loc liber rămâne pentru o țintă cât timp mai vin ținte (în afară de goană / final).
            if (slots == 1 and not target and not have_target and self.target_set and not (desperate or must_fill)
                    and sum(1 for n in remaining if n in self.target_set and n != name) >= cfg.reserve_slot_targets):
                continue
            targets_after = [n for n in remaining if n in (self.target_set or ()) and n != name]
            if (not target and not have_target and len(targets_after) >= cfg.reserve_slot_targets
                    and not (desperate or must_fill)):
                # Un magazin obișnuit cumpărat devreme nu are voie să mănânce banii unei ținte: altfel ajungem
                # la țintele de top cu ~35k, când ele se vând cu 42-45k.
                need = cfg.target_over * self.clear_level() + max(cfg.target_reserve,
                                                                  max(values[n][1] for n in targets_after))
                cap = min(cap, int(s.balance - leading_total - need))
            floor = cfg.target_reserve
            if target:
                # O singură țintă mare: plafonul vine din cash, nu dintr-un procent fix. Păstrăm doar banii
                # de marfă ai magazinului ăstuia (+ o parte din ai celor deținute deja).
                own_working = sum(values[n][1] for _, n in s.my_stores() if n in values)
                others = [values[n][0] for n in remaining if n != name and n in values]
                great = bool(others) and value >= cfg.great_ratio * max(others)
                if great:
                    floor = cfg.great_reserve
                    if int(r["roundId"]) not in self.great_logged:
                        self.great_logged.add(int(r["roundId"]))
                        log.info("Țintă excepțională %s: valoare %.0f ≥ %.2f × următorul (%.0f) -> rezervă de marfă %d",
                                 name, value, cfg.great_ratio, max(others), floor)
                    reserve = max(floor, cfg.own_working_frac * own_working)   # marfa lui se plătește din vânzările lui
                else:
                    reserve = max(floor, values[name][1] + cfg.own_working_frac * own_working)
                tcap = min(value * cfg.target_conf,
                           s.balance - leading_total - reserve,
                           value - wait,          # tot trebuie să bată ce am câștiga așteptând (contează în jocuri scurte)
                           max_bid)
                cap = max(cap, int(tcap))
            # Umplere: un magazin pe care altfel nu l-am licita, dar care merită luat ieftin dacă nu-l vrea nimeni.
            fill_only = False
            high = int(r.get("currentHighBid") or 0)
            if filler and not target and (skip_normal or cap < max(min_bid, high + 1)):
                start = self.start_cash or s.balance
                cap, fill_only = int(min(start * cfg.filler_cap_frac, value * 0.5)), True
            elif skip_normal:
                continue
            if self.long_game and not (desperate or must_fill):
                # în orice caz rămânem cu bani de marfă: un magazin fără marfă nu produce nimic
                # (dar un al doilea magazin luat aproape gratis rămâne posibil: după o țintă de 78k rămânem cu ~22k,
                # iar fără excepția asta plafonul era 0 și rundele nevândute treceau pe lângă noi)
                cap = min(cap, int(max(s.balance - leading_total - floor,
                                       cfg.cheap_second_frac * (s.balance - leading_total))))
            if cap < max(min_bid, high + 1):
                continue
            # Cât poate oferi cel mai bogat rival care mai are loc (nu contează cel care conduce deja).
            ceiling = max((self.rival_cash.get(n, math.inf) for n, free in rival_slots.items()
                           if free > 0 and n != r.get("currentLeader")), default=0)
            left = int(r["endsAtEpochMs"]) - server_now
            cands.append((value - high, r, cap, high, left, ceiling, value >= top_cut, value - wait, target,
                          fill_only, 0))
        cands.sort(key=lambda x: -x[0])
        level = self.clear_level()
        for idx, (_, r, cap, high, left, ceiling, wanted, fair, target, filler, q_amt) in enumerate(cands[:slots]):
            rid = int(r["roundId"])
            sh = self.shots.setdefault(rid, {"early": False, "final": 0})
            if left < rtt90 / 2.0 + 25:
                continue                                    # oferta n-ar mai ajunge la timp
            step = max(50, int(high * 0.06))
            stagger = idx * cooldown * 1000.0               # runde paralele: câte o ofertă la un cooldown
            if filler:
                if not (left <= final_window + stagger and sh["final"] < 3):
                    continue                                # umplerea: doar la final, fără să ne arătăm
                if q_amt:
                    amount, kind = min(cap, max(high + step, min_bid, q_amt)), "plan"
                else:
                    amount, kind = min(cap, max(cfg.filler_bid, high + step, min_bid)), "umplere"
            elif target and left <= cfg.roi_final_ms + rtt90 + 40 + stagger and sh["final"] < 3:
                # O singură șansă reală, cât mai aproape de închidere (Benjamin v6 oferă la ~150 ms și sare
                # cu ~18%): oferim decisiv peste oferta curentă și peste prețul obișnuit al unui magazin bun.
                # v9: „prețul obișnuit” vine din modelul pieței pentru rangul magazinului (nu din ultimele runde).
                # v15: o singură șansă și nimeni nu mai poate răspunde -> oferim plafonul întreg, ca Cockson v9.
                # Turneu 6529 (logurile Costitza): v12/v14 au oferit 30000-75000 sub plafon pe ținte și au primit
                # BID_TOO_LOW; v9 a oferit plafonul (76469, 78000) pe aceleași magazine și le-a luat.
                amount = cap
                kind = "țintă"
            elif target and left <= final_window + stagger:
                continue                                    # așteptăm momentul ofertei finale pe țintă
            elif left <= final_window + stagger and sh["final"] < 3:
                amount, kind = min(cap, max(high + step, int(final_frac * cap))), "final"
                # v15: pe cele mai bune magazine rămase (câte locuri avem) oferta finală e decisivă, nu final_frac.
                # Joc 7: Ashen Market s-a luat cu 79144 la 132 ms; v12 a oferit 25000 (final_frac rece).
                best_k = remaining_vals[:max(1, slots)]
                v_here = (values.get(r.get("storeName")) or (0.0,))[0]
                if best_k and v_here >= best_k[-1] - 1e-6:
                    amount = max(amount, cap)
                    kind = "final+"
            elif not sh["early"] and left <= early_window + stagger:
                amount = min(cap, max(min_bid, int(cfg.open_frac * cap)) if high == 0 else high + step)
                kind = "early"
                if wanted and not target:
                    # „Împingem” prețul doar la magazinele pe care le vrem oricum și doar până la o sumă
                    # la care ar fi tot o afacere bună: dacă nu ne depășește nimeni, câștigăm ieftin.
                    amount = min(cap, max(amount, int(cfg.push_frac * min(cap, fair))))
                    kind = "push"
            else:
                continue
            # Niciun rival cu loc liber nu poate oferi peste soldul lui: nu plătim mai mult decât trebuie.
            if ceiling < math.inf:
                amount = min(amount, max(ceiling, high) + 1)
            amount = max(amount, high + 1, min_bid)
            if amount > cap:
                continue
            if self.place_bid(r, amount, cap, kind, left):
                if kind in ("final", "final+", "țintă", "umplere", "plan"):
                    sh["final"] += 1
                else:
                    sh["early"] = True
            return                                          # o singură încercare per cooldown

    def good_set(self, values: dict) -> set[str]:
        """Magazinele „bune”: topul hărții după valoare, fixat o dată ce știm zonele (aproape) tuturor."""
        s = self.s
        if self.target_set is None and s.store_info and \
                sum(1 for n in s.store_info if s.store_zones.get(n)) >= 0.9 * len(s.store_info):
            k = max(4, math.ceil(self.cfg.roi_good_frac * len(s.store_info)))
            self.target_set = set(sorted(values, key=lambda n: -values[n][0])[:k])
            log.info("Magazine bune (%d): %s", k, ", ".join(sorted(self.target_set, key=lambda n: -values[n][0])))
        return self.target_set or set()

    def good_price(self, good: set[str]) -> float:
        """Cât se plătește de obicei pe un magazin bun: mediana rundelor închise pe magazine bune (apriori)."""
        start = self.start_cash or 100_000
        xs = sorted(int(r.get("currentHighBid") or 0) for r in self.s.rounds.values()
                    if r.get("status") == "CLOSED" and r.get("storeName") in good
                    and r.get("currentLeader") not in (None, self.s.team_name) and r.get("currentHighBid"))
        prior = self.cfg.roi_price_prior * start
        if len(xs) < 3:
            return prior
        med = xs[len(xs) // 2]
        return (3 * prior + len(xs) * med) / (3 + len(xs))

    def roi_step(self, values, remaining, slots, leading_total, open_rounds, rival_slots, min_bid, max_bid,
                 server_now, rtt90, cooldown, dur_ms, forced):
        """Două magazine bune la prețul pieței.

        * cu 2 locuri: pe un magazin bun oferim cât ne lasă bani și de al doilea (cash − marfă − prețul unui bun);
          un magazin excepțional (mult peste celelalte bune rămase) îl luăm și scump, al doilea vine ieftin;
        * cu 1 loc: pe un magazin bun, tot ce avem în afară de banii de marfă;
        * magazine obișnuite: doar dacă nu mai vin destule bune sau suntem în ultimele runde;
        * o singură ofertă, la final, direct la plafon (rivalii nu mai pot răspunde, cooldown 500 ms).
        """
        s, cfg = self.s, self.cfg
        good = self.good_set(values)
        if not good:
            return
        p_good = self.good_price(good)
        reserve = cfg.roi_working + 0.5 * sum(values[n][1] for _, n in s.my_stores() if n in values)
        rounds_left = len(remaining)
        final_window = cfg.roi_final_ms + rtt90 + 40
        cands = []
        for r in open_rounds:
            if r.get("currentLeader") == s.team_name:
                continue
            name = r.get("storeName")
            if r.get("zoneNames") and name not in s.store_zones:
                s.store_zones[name] = list(r["zoneNames"])
            value, _ = values.get(name) or self.store_value(name)
            good_after = sorted((values[n][0] for n in remaining if n in good and n != name), reverse=True)
            free = s.balance - leading_total - reserve
            late = forced or rounds_left <= cfg.roi_last_rounds + slots or len(good_after) < slots
            if name in good:
                kind = "bun"
                if slots >= 2 and len(good_after) >= 2:
                    med = good_after[len(good_after) // 2]
                    if value >= cfg.roi_great * med:
                        kind, cap = "excepțional", free - cfg.filler_bid * 2      # al doilea: unul ieftin
                    else:
                        cap = free - p_good                                       # rămân bani de un al doilea bun
                else:
                    cap = free
                cap = min(cap, value * cfg.roi_conf)
            elif late:
                kind, cap = "rămas", min(max(free, cfg.filler_bid * 3), value * cfg.roi_conf)
            elif len(good_after) < 2 * slots or value >= cfg.roi_bargain_frac * good_after[len(good_after) // 2]:
                # chilipir: nimeni nu-l vrea, îl luăm pe nimic (banii pentru magazinele bune rămân aproape întregi)
                kind, cap = "chilipir", cfg.filler_bid * 2
            else:
                continue
            cap = int(min(cap, max_bid, s.balance - leading_total))
            high = int(r.get("currentHighBid") or 0)
            if cap < max(min_bid, high + 1):
                continue
            ceiling = max((self.rival_cash.get(n, math.inf) for n, f in rival_slots.items()
                           if f > 0 and n != r.get("currentLeader")), default=0)
            left = int(r["endsAtEpochMs"]) - server_now
            cands.append((value, r, cap, high, left, ceiling, kind))
        cands.sort(key=lambda x: -x[0])
        for idx, (value, r, cap, high, left, ceiling, kind) in enumerate(cands[:slots]):
            rid = int(r["roundId"])
            sh = self.shots.setdefault(rid, {"early": False, "final": 0})
            stagger = idx * cooldown * 1000.0
            if left < rtt90 / 2.0 + 25 or left > final_window + stagger or sh["final"] >= 2:
                continue
            step = max(50, int(high * 0.06))
            if kind == "chilipir":
                amount = max(cfg.filler_bid, high + step)
            else:
                # peste ce e acum și peste prețul obișnuit al unui magazin bun, fără să sărim direct la plafon
                amount = max(high + step, int(cfg.roi_jump * high), int(p_good) if kind != "rămas" else 0)
            if ceiling < math.inf:
                amount = min(amount, max(ceiling, high) + 1)  # niciun rival cu loc nu poate plăti mai mult
            amount = max(amount, high + 1, min_bid)
            if amount > cap:
                continue
            if self.place_bid(r, amount, cap, kind, left):
                sh["final"] += 1
            return

    def refresh_rivals(self, now: float):
        """Soldul fiecărei echipe (clasament public). O echipă nu poate oferi mai mult decât are."""
        if now - self.rivals_at < 0.5:
            return
        self.rivals_at = now
        try:
            rows = self.c.leaderboard() or []
        except ApiError:
            return
        if isinstance(rows, dict):
            rows = rows.get("leaderboard") or rows.get("entries") or []
        self.rival_cash = {e["teamName"]: int(e.get("balance") or 0) for e in rows
                           if e.get("teamName") and e["teamName"] != self.s.team_name}

    def rival_free_slots(self, max_stores: int, open_rounds: list[dict]) -> dict[str, int]:
        owned: dict[str, int] = {}
        for info in self.s.store_info.values():
            if info.get("owner"):
                owned[info["owner"]] = owned.get(info["owner"], 0) + 1
        for r in open_rounds:                     # cine conduce o rundă deschisă are un loc ocupat
            if r.get("currentLeader"):
                owned[r["currentLeader"]] = owned.get(r["currentLeader"], 0) + 1
        names = set(self.s.roster or []) | set(self.rival_cash)
        return {n: max(0, max_stores - owned.get(n, 0)) for n in names if n != self.s.team_name}

    def learn_prices(self, values: dict):
        """Câte procente din valoarea estimată s-au plătit pe magazinele deja vândute."""
        for rid, r in self.s.rounds.items():
            if rid in self.seen_closed or r.get("status") != "CLOSED":
                continue
            self.seen_closed.add(rid)
            v = self.effective(values.get(r.get("storeName"), (0, 0))[0])
            price = int(r.get("currentHighBid") or 0)
            if r.get("currentLeader") and v > 0 and price > 0:
                self.price_ratios.append(min(1.5, price / v))
            if r.get("currentLeader") and price > 0:
                self.clear_prices.append(price)

    def clear_level(self) -> float:
        """Cât se plătește pe un magazin disputat: percentila 80 din rundele închise (apriori până avem 3)."""
        start = self.start_cash or int((self.s.auction_settings or {}).get("startingBalance") or 100_000)
        prior = self.cfg.clear_prior * start
        xs = sorted(self.clear_prices[-15:])
        if len(xs) < 3:
            return max([prior] + xs)
        return xs[min(len(xs) - 1, int(0.8 * len(xs)))]

    def price_ratio(self) -> float:
        xs = sorted(self.price_ratios[-12:])
        return xs[len(xs) // 2] if xs else self.cfg.default_price_ratio

    # ======================================================= v9: planul de licitație
    def map_key(self) -> str:
        """Amprenta hărții: identifică meciul în memorie (un restart în același meci nu dublează observațiile)."""
        s = self.s
        sig = sorted((n, sorted(map(str, s.store_zones.get(n, [])))) for n in s.store_info)
        pops = sorted((str(z), p) for z, p in s.zone_pop.items())
        return hashlib.md5(json.dumps([sig, pops], ensure_ascii=False).encode()).hexdigest()[:12]

    def v9_ready(self, values: dict) -> bool:
        """Modelul pieței pornește când știm zonele (aproape) tuturor magazinelor; rangurile se fixează o dată."""
        s, cfg = self.s, self.cfg
        if not cfg.auction_v9:
            return False
        if self.piata is None:
            if not s.store_info or sum(1 for n in s.store_info if s.store_zones.get(n)) < 0.9 * len(s.store_info):
                return False
            self.match_key = self.map_key()
            order = sorted(s.store_info, key=lambda n: -values.get(n, (0.0, 0.0))[0])
            self.v9_rank = {n: (i + 0.5) / len(order) for i, n in enumerate(order)}
            mem_obs = self.mem.market_obs(exclude=self.match_key)
            self.piata = Piata(mem_obs=mem_obs)
            log.info("v9: modelul pieței pornit (prior 85475 + %d runde din memorie)", len(mem_obs))
        self.v9_learn()
        return True

    def v9_learn(self):
        """Rundele închise intră în modelul pieței (o rundă fără câștigător = magazinul se lua pe nimic)."""
        start = self.start_cash or 100_000
        for rid, r in self.s.rounds.items():
            if rid in self.v9_seen or r.get("status") != "CLOSED":
                continue
            self.v9_seen.add(rid)
            rank = self.v9_rank.get(r.get("storeName"))
            if rank is None:
                continue
            price = int(r.get("currentHighBid") or 0)
            self.piata.add(rank, price / start if r.get("currentLeader") and price > 0 else 0.0005, w=self.cfg.v9_match_w)

    def v9_spendable(self, budget: float) -> float:
        """Cât putem oferi din buget: păstrăm rezerva de marfă, dar un magazin aproape gratis rămâne posibil."""
        reserve = self.cfg.v9_reserve
        if self.s.my_stores():
            # Avem deja un magazin: rămânem la unul singur doar dacă pierdem toate rundele rămase, ceea ce costă
            # sute de mii; câteva mii mai puțin cash de marfă la start costă puțin (se recuperează în câteva tick-uri).
            reserve = min(reserve, self.cfg.v9_reserve_second)
        return max(budget - reserve, self.cfg.cheap_second_frac * budget, 0.0)

    def v9_p1(self, lim: float, cands: list, excl: frozenset, ceiling: float, fb: float, start: float):
        """Valoarea așteptată a unui loc liber dacă oferim cel mult `lim` pe magazinele care urmează.

        Pentru fiecare magazin alegem oferta (de pe grilă) cu cel mai bun câștig așteptat = șansa × (valoare − plată);
        încercăm cele mai bune 4 pe rând (dacă îl ratăm pe unul, rămâne următorul), iar dacă le ratăm pe toate rămânem
        cu un magazin slab de la final (fb)."""
        opts = []
        for n, v in cands:
            if n in excl:
                continue
            best = None
            for x, f, pay in self.piata.table(self.v9_rank.get(n, 0.5)):
                lvl = x * start
                if lvl > lim:
                    break
                if lvl > ceiling:                     # niciun rival cu loc liber nu are atâția bani
                    f, pay = 1.0, min(pay, (ceiling + 1) / start)
                g = f * (v - pay * start)
                if best is None or g > best[0]:
                    best = (g, f, v - pay * start)
            if best and best[0] > 0:
                opts.append((best[0], best[1], best[2], n))
        # încercăm magazinele în ordinea surplusului (cel mai bun întâi); dacă îl ratăm, rămâne următorul
        opts.sort(key=lambda o: -o[2] if self.cfg.v9_order_surplus else -o[0])
        ev, miss = 0.0, 1.0
        for _, f, sur, _n in opts[:self.cfg.v9_options]:
            ev += miss * f * sur
            miss *= 1.0 - f
        best = max(opts)[3] if opts else None
        return ev + miss * self.v9_fallback_value(fb, lim, ceiling, start), best

    def v9_p2(self, budget: float, cands: list, ceiling: float, fb: float, start: float) -> float:
        """Două locuri libere: împărțim bugetul între un magazin mare și unul ieftin (cel mai bun raport)."""
        best = None
        for frac in (0.02, 0.04, 0.07, 0.1, 0.15, 0.25, 0.35, 0.5):
            small = frac * start
            if small > self.v9_spendable(budget):
                break
            big_ev, top = self.v9_p1(self.v9_spendable(budget - small), cands, frozenset(), ceiling, fb, start)
            small_ev, _ = self.v9_p1(small, cands, frozenset({top}) if top else frozenset(), ceiling, fb, start)
            if best is None or big_ev + small_ev > best:
                best = big_ev + small_ev
        if best is None:
            best = self.v9_p1(self.v9_spendable(budget), cands, frozenset(), ceiling, fb, start)[0]
        return best

    def v9_fallback(self, cands: list, start: float) -> tuple[float, float] | None:
        """Magazinul slab care ne rămâne dacă ratăm tot: (rang, valoare)."""
        if not cands:
            return None
        vs = sorted(cands, key=lambda x: -x[1])
        n, v = vs[min(len(vs) - 1, int(self.cfg.v9_fallback_q * len(vs)))]
        return self.v9_rank.get(n, 0.5), v

    def v9_fallback_value(self, fb, lim: float, ceiling: float, start: float) -> float:
        """Cât valorează rezerva cu banii rămași: șansa să-l luăm cu cel mult `lim` × (valoare − plată)."""
        if not fb or lim <= 0:
            return 0.0
        rank, v = fb
        f = 1.0 if lim > ceiling else self.piata.cdf(rank, lim / start)
        pay = min(lim, self.piata.quantile(rank, 0.5) * start)
        return f * max(0.0, v - pay)

    def v9_cap(self, name: str, value: float, slots: int, budget: float, remaining: list, values: dict,
               ceiling: float) -> float:
        """Plafonul pentru magazinul ăsta = cât putem plăti ca planul „îl luăm” să rămână la fel de bun ca planul
        „îl lăsăm și păstrăm locul și banii pentru cele care urmează”."""
        cfg = self.cfg
        start = float(self.start_cash or 100_000)
        cands = [(n, values[n][0]) for n in remaining if n != name and n in values and values[n][0] > 0]
        k = min(slots, 2)
        ceil_key = int(min(ceiling, 1e7)) // 1000
        key = (name, int(value) // 1000, k, int(budget) // 500, tuple(sorted(n for n, _ in cands)), ceil_key,
               self.piata.version)
        hit = self.v9_cache.get(key)
        if hit is not None:
            self.v9_ctx = hit[1]
            return hit[0]
        if len(self.v9_cache) > 4000:
            self.v9_cache.clear()
        fb = self.v9_fallback(cands, start)
        hi = self.v9_spendable(budget)
        if k <= 1:
            lose = self.v9_p1(hi, cands, frozenset(), ceiling, fb, start)[0]
        else:
            lose = self.v9_p2(budget, cands, ceiling, fb, start)
        ctx = (value, k, budget, cands, ceiling, fb, start, lose)

        def gain(c: float) -> float:
            return self.v9_gain(ctx, c)
        if k <= 1:
            cap = min(value - lose, hi)
        else:
            if hi <= 0 or gain(0.0) < 0:
                cap = -1.0
            elif gain(hi) >= 0:
                cap = hi
            else:
                lo, up = 0.0, hi
                for _ in range(16):
                    mid = (lo + up) / 2
                    if gain(mid) >= 0:
                        lo = mid
                    else:
                        up = mid
                cap = lo
        self.v9_cache[key] = (cap, ctx)
        self.v9_ctx = ctx
        tag = (name, k, int(cap) // 2000)
        if cap > 0 and tag not in self.v9_logged:
            self.v9_logged.add(tag)
            log.info("PLAN %s: plafon %d (valoare %.0f, rang %.2f, %d locuri, fără el planul valorează %.0f)",
                     name, cap, value, self.v9_rank.get(name, 0.5), k, lose)
        return cap

    def v9_gain(self, ctx: tuple, c: float) -> float:
        """Cu cât e mai bun planul „îl luăm cu c” decât planul „îl lăsăm” (în bani, pe tot jocul)."""
        value, k, budget, cands, ceiling, fb, start, lose = ctx
        if k <= 1:
            return value - c - lose
        return value - c + self.v9_p1(self.v9_spendable(budget - c), cands, frozenset(), ceiling, fb, start)[0] - lose

    def v9_best_bid(self, name: str, high: int, step: int, cap: int, ceiling: float) -> int:
        """Suma cu cel mai mare câștig așteptat = P(câștigăm cu ea | prețul e deja ≥ oferta curentă) × avantaj.

        85475: din ofertele noastre pierdute la 320-450 ms înainte de final, prețul final a fost în mediană 1,9× oferta
        curentă de atunci (rivalii ofertează în ultimele ~300 ms): oferta curentă nu spune cât trebuie, deci e o
        licitație cu plic închis. Șansa vine din modelul pieței pentru rangul magazinului (condiționat de oferta
        curentă); un rival fără bani peste o sumă nu ne poate depăși."""
        ctx = self.v9_ctx
        start = float(self.start_cash or 100_000)
        rank = self.v9_rank.get(name, 0.5)
        lo = high + step
        if lo >= cap or ctx is None:
            return min(lo, cap)
        key = ("bid", name, high, cap, int(min(ceiling, 1e7)) // 1000, id(ctx), self.piata.version)
        hit = self.v9_cache.get(key)
        if hit is not None:
            return hit[0]
        f_hi = self.piata.cdf(rank, high / start) if high > 0 else 0.0
        amounts = {lo, cap} | {int(x * start) for x, _, _ in self.piata.table(rank) if lo < x * start < cap}
        if ceiling < math.inf and lo <= ceiling + 1 < cap:
            amounts.add(int(ceiling) + 1)
        best_a, best_ev = lo, -math.inf
        for a in sorted(amounts):
            f = 1.0 if a > ceiling else self.piata.cdf(rank, a / start)
            fc = 1.0 if f_hi >= 0.999 else max(0.0, (f - f_hi) / (1.0 - f_hi))
            ev = fc * self.v9_gain(ctx, a)
            if ev > best_ev:
                best_a, best_ev = a, ev
        self.v9_cache[key] = (int(best_a), None)
        return int(best_a)

    def auction_finished(self):
        """La începutul PLAYING: rundele licitației intră în memorie (modelul pieței din meciul următor)."""
        if self.auction_saved or not self.cfg.memory_path:
            return
        self.auction_saved = True
        s = self.s
        if not self.v9_rank:
            return
        self.match_key = self.match_key or self.map_key()
        start = self.start_cash or 100_000
        obs, won = [], []
        for r in s.rounds.values():
            rank = self.v9_rank.get(r.get("storeName"))
            if r.get("status") != "CLOSED" or rank is None:
                continue
            price = int(r.get("currentHighBid") or 0)
            p = round(price / start, 5) if r.get("currentLeader") and price > 0 else 0.0005
            obs.append([round(rank, 4), p])
            if r.get("currentLeader") == s.team_name:
                won.append([round(rank, 4), p])
        self.mem.actualizeaza(self.match_key, piata=obs, castigate=won, n_magazine=len(s.store_info),
                              cash_start=start)
        log.info("Memorie: am salvat %d runde ale licitației (am luat rangurile %s)", len(obs),
                 ", ".join(f"{x[0]:.2f}" for x in won) or "-")

    def game_finished(self):
        """La final: eficacitatea prețului, cât am stat fără marfă la start și rezultatul intră în memorie."""
        if self.game_saved or not self.cfg.memory_path:
            return
        self.game_saved = True
        s = self.s
        self.match_key = self.match_key or (self.map_key() if s.store_info else None)
        if not self.match_key:
            return
        num = sum(a for a, _ in self.eff_stats.values())
        den = sum(b for _, b in self.eff_stats.values())
        eff = round(max(0.0, min(1.0, num / den)), 3) if den >= 5 * 0.05 ** 2 else None
        board = s.leaderboard or []
        loc = next((i + 1 for i, e in enumerate(board) if e.get("teamName") == s.team_name), None)
        self.mem.actualizeaza(self.match_key, eficacitate=eff, blocat_start=self.blocked_ticks, scor=int(s.score or 0),
                              loc=loc, echipe=len(board))
        log.info("Memorie: eficacitate preț→rating %s, %d tick-uri fără marfă la start, loc %s/%d",
                 eff, self.blocked_ticks, loc, len(board))

    def keep_warm(self, now: float):
        """v12: conexiunea keep-alive se reface după 8 s nefolosită (+1 RTT la handshake, exact la oferta finală).
        Cât e o rundă deschisă, facem un GET ieftin dacă n-am mai vorbit cu serverul de ~5 s."""
        if now - getattr(self, "_warm_at", 0.0) < 4.0 or now - self.last_bid_at < 4.0:
            return
        ends = [int(r.get("endsAtEpochMs") or 0) for r in self.s.rounds.values() if r.get("status") == "OPEN"]
        if not ends or min(ends) - self.s.server_now_ms() < 2500:
            return                              # prea aproape de o ofertă finală: nu ocupăm conexiunea
        if time.monotonic() - getattr(self.c, "_last_used", 0.0) < 5.0:
            return
        self._warm_at = now
        try:
            self.c.me()
        except Exception:
            pass

    def place_bid(self, r: dict, amount: int, cap: int, kind: str, left: float) -> bool:
        self.last_bid_at = time.monotonic()
        try:
            self.c.bid(r["roundId"], amount)
            log.info("BID %-5s %s: %d (max %d, high %s, ~%.0f ms rămase, zone %s)", kind, r["storeName"],
                     amount, cap, r.get("currentHighBid"), left, r.get("zoneNames"))
            r["currentLeader"] = self.s.team_name  # optimist, până confirmă SSE
            r["currentHighBid"] = amount
            return True
        except ApiError as e:
            log.info("  (oferta %s respinsă cu ~%.0f ms rămase la trimitere)", kind, left)
            if e.status == 429:
                self.bid_blocked_until = time.monotonic() + (e.retry_after_ms or 500) / 1000.0
            m = re.search(r"current high bid of (\d+)", e.message)
            if m:
                r["currentHighBid"] = max(int(r.get("currentHighBid") or 0), int(m.group(1)))
                if r.get("currentLeader") in (None, self.s.team_name):
                    r["currentLeader"] = "?"
            log.info("bid %s respins pe %s (%d): %s", kind, r["storeName"], amount, e.code or e.message)
            return kind == "early"

    def park_prices(self):
        """Pe magazinele noi setăm un preț la care nu cumpără nimeni, până vine marfa.

        Fără preț, marfa s-ar da gratis; cu preț >= prețul de rezervare, cererea e 0,
        deci nu primim nici penalizare de stockout în primele ticks.
        """
        R = self.R()
        if R <= 0:
            return
        park = math.ceil(R) + 1
        for sid, name in self.s.my_stores():
            if sid not in self.current_price:
                self.set_price(sid, park, f"{name} (parcat până vine marfa)")

    def set_price(self, store_id: int, price: int, label: str = ""):
        price = max(1, int(price))
        if self.current_price.get(store_id) == price:
            return
        try:
            self.c.set_price(store_id, price)
            self.current_price[store_id] = price
            log.debug("preț %s -> %d", label or store_id, price)
        except ApiError as e:
            log.warning("setare preț %s eșuată: %s", label or store_id, e.message)

    # ================================================================= PLAYING
    def on_new_tick(self):
        """Apelat la sosirea evenimentului tick: ce preț a fost folosit în tick-ul abia simulat."""
        self.price_used = dict(self.current_price)
        self.exp_used = dict(self.exp_set)

    def playing_step(self):
        s = self.s
        stores = s.my_stores()
        if not stores:
            return
        self.refresh_suppliers()
        if not s.suppliers:
            return
        if self.max_dur is None:
            self.probe_max_duration(stores[0][0])
        self.learn_queue_outcomes()
        self.economy.update()
        self.cancel_stuck_contracts()
        self.ordered_now = {}                      # comenzile din acest tick (supplierId -> cantitate)
        self.cash_blocked = set()                  # magazinele la care n-am avut bani de marfă în acest tick
        for sid, _ in stores:
            self.observe(sid)
        # Întâi contractele (la preț egal, furnizorul îl activează pe cel trimis primul), apoi prețurile.
        # Cash-ul se împarte între magazine: primul nu are voie să-l consume pe tot.
        # Magazinul cu mai mulți clienți are prioritate și primește partea mai mare: cu cash puțin la start
        # (după un magazin de top luat scump), marfa merge întâi acolo unde se vinde cel mai mult.
        weights = {name: self.demand_weight(name) for _, name in stores}
        order = sorted(stores, key=lambda x: -weights[x[1]])
        spent = 0
        for i, (sid, name) in enumerate(order):
            rest = sum(weights[n] for _, n in order[i:])
            frac = weights[name] / rest
            share = (s.balance - spent) if i == len(order) - 1 else (s.balance - spent) * min(1.0, frac * 1.15)
            spent += self.supply_store(sid, name, int(share))
        if self.cash_blocked and s.tick <= 60:
            self.blocked_ticks += 1
        for sid, name in stores:
            self.price_store(sid, name)
        self.log_status(stores)

    def demand_weight(self, name: str) -> float:
        """Clienții probabili ai unui magazin deținut: populația fiecărei zone împărțită la magazinele cu
        proprietar din zonă (inclusiv ale noastre). Fără zone cunoscute: raftul."""
        s = self.s
        w = 0.0
        for z in s.store_zones.get(name) or []:
            owners = sum(1 for n, zs in s.store_zones.items() if z in zs and (s.store_info.get(n) or {}).get("owner"))
            w += s.zone_pop.get(z, 0) / max(1, owners)
        return max(1.0, w or float(s.store_shelf.get(name) or 100))

    def learn_queue_outcomes(self):
        """După prima șansă de activare aflăm dacă un contract a intrat sau a rămas în coadă.
        Ținem o rată de blocare per furnizor: o folosim la alegerea furnizorului și a primei."""
        s = self.s
        for c in s.contracts.values():
            cid = int(c["contractId"])
            if cid in self.outcome_seen:
                continue
            submitted = int(c["endTick"]) - int(c["durationTicks"])
            if s.contracts_tick < submitted + 1:
                continue
            self.outcome_seen.add(cid)
            stuck = 1.0 if c["status"] == "QUEUED" else 0.0
            self.economy.observe_activation(not stuck)
            sup = int(c["supplierId"])
            self.stuck_rate[sup] = 0.7 * self.stuck_rate.get(sup, 0.0) + 0.3 * stuck

    def probe_max_duration(self, store_id: int):
        """Aflăm limita de durată a contractelor cerând una imposibilă: serverul răspunde
        cu 400 și spune limita în mesaj, fără să ne coste nimic."""
        sup = min(self.s.suppliers, key=lambda x: x["pricePerUnit"])
        try:
            self.c.submit_contract(sup["id"], store_id, 1, sup["pricePerUnit"], 1_000_000_000)
            log.error("probe-ul de durată a fost acceptat?!")
        except ApiError as e:
            m = re.search(r"limit of (\d+) ticks", e.message)
            if m:
                self.max_dur = int(m.group(1))
                log.info("Durata maximă a contractelor: %d ticks (joc estimat: %d ticks)",
                         self.max_dur, self.T)
                if self.cfg.playing_ticks and self.base_T() != self.cfg.playing_ticks:
                    log.warning("--playing-ticks=%d nu se potrivește cu limita de %d ticks: folosim %d ticks",
                                self.cfg.playing_ticks, self.max_dur, self.base_T())
            else:
                log.warning("probe durată: răspuns neașteptat: %s", e.message)
                self.max_dur = max(2, int(self.T * 0.1))

    def stuck_waiting(self, c: dict) -> bool:
        """Contract în coadă care a ratat deja cel puțin o activare."""
        submitted = int(c["endTick"]) - int(c["durationTicks"])
        return c["status"] == "QUEUED" and self.s.contracts_tick >= submitted + 1

    def cancel_stuck_contracts(self):
        """Contract încă în coadă după prima șansă de activare: anularea dă 80% înapoi oricând,
        iar așteptarea pierde doar livrările din tick-urile trecute (endTick e fix).

        Îl păstrăm cât timp, dacă intră la tick-ul următor, ar mai livra ≥ keep_frac din durată:
        la contracte scurte (5 ticks) asta înseamnă anulare imediată, la cele lungi (50) așteptăm
        ~10 ticks în loc să pierdem 20% dintr-un contract mare."""
        if self.cfg.econ_cancel:
            return self.cancel_by_value()
        s = self.s
        N, T = s.tick, self.T
        for c in list(s.contracts.values()):
            cid = int(c["contractId"])
            if cid in self.cancelled or not self.stuck_waiting(c):
                continue
            D = int(c["durationTicks"])
            left = min(int(c["endTick"]), T) - (N + 1)
            if D > 0 and left / D >= self.cfg.keep_frac:
                sup = int(c["supplierId"])
                if self.congested_at.get(sup) != N:
                    self.bump[sup] = min(self.cfg.premium_max, self.bump.get(sup, 0) + 1)
                self.congested_at[sup] = N
                continue
            self.cancelled.add(cid)
            try:
                self.c.cancel_contract(cid)
            except ApiError as e:
                log.debug("anulare eșuată %d: %s", cid, e.message)
                continue
            sup = int(c["supplierId"])
            if self.congested_at.get(sup) != s.tick:  # o singură creștere per furnizor per tick
                self.bump[sup] = min(self.cfg.premium_max, self.bump.get(sup, 0) + 1)
            self.congested_at[sup] = s.tick
            log.info("Anulat contractul blocat %d la %s; prima acolo +%d", cid, c.get("supplierName"),
                     self.bump[sup])

    def mark_congested(self, sup: int):
        if self.congested_at.get(sup) != self.s.tick:  # o singură creștere a primei per furnizor per tick
            self.bump[sup] = min(self.cfg.premium_max, self.bump.get(sup, 0) + 1)
        self.congested_at[sup] = self.s.tick

    def last_delivery(self, c: dict) -> int:
        """Ultimul tick la care livrează un contract ACTIVE. Cu v8 îl anulăm cu un tick înainte de endTick (vezi
        cancel_by_value), deci planificăm marfa nouă de acolo, ca raftul să nu rămână gol."""
        e = int(c["endTick"])
        if self.cfg.econ_cancel and c["status"] == "ACTIVE" and e <= self.T:
            return e - 1
        return e

    def cancel_by_value(self):
        """v8: anulăm doar când rambursarea valorează mai mult decât ce mai aduce contractul.

        Rambursarea pe server (ContractRefundCalculator), cu penalizarea de 20%:
        * contract în coadă: 80% din costul ÎNTREG, oricât am aștepta, iar la endTick 0. Așteptarea e deci gratuită:
          dacă intră târziu și nu mai merită, îl anulăm atunci pentru aproape aceeași sumă. Îl anulăm doar dacă ar
          expira la tick-ul următor sau dacă magazinul a rămas fără bani de marfă (cash-ul blocat valorează mai mult).
        * contract activ: 80% × preț × cantitate × (durata − tick-uri de la activare), dar livrările se opresc la
          endTick. Un contract activat normal livrează D−1 tick-uri, iar cu un tick înainte de final rambursarea
          plătește 2 tick-uri pentru o livrare (1,6 > 1). Unul activat târziu are și mai multe tick-uri plătite fără
          livrare. Anulăm când rambursarea depășește livrările rămase × keep_value × preț.
        """
        s, cfg = self.s, self.cfg
        N, T = s.tick, self.T
        keep = 1.0 - cfg.cancel_penalty_pct / 100.0
        cash_cancels = 0
        # v16: la lipsă de cash anulăm întâi contractul care așteaptă de cel mai mult timp
        for c in sorted(s.contracts.values(), key=lambda c: int(c["endTick"]) - int(c["durationTicks"])):
            cid = int(c["contractId"])
            if cid in self.cancelled:
                continue
            e, D = int(c["endTick"]), int(c["durationTicks"])
            K = int(c["offeredPrice"]) * int(c["quantityPerTick"])
            sup = int(c["supplierId"])
            why = None
            if c["status"] == "QUEUED":
                if not self.stuck_waiting(c):
                    continue
                self.mark_congested(sup)
                if e <= N + 1:
                    why = "ar expira în coadă fără rambursare"
                elif int(c["storeId"]) in self.cash_blocked and cash_cancels < cfg.cash_cancel_per_tick                         and s.contracts_tick - (e - D) >= cfg.cash_cancel_wait:
                    # v16: așteptarea în coadă e gratuită (rambursarea rămâne 80% din tot); anularea pierde 20% și
                    # comanda nouă ajunge tot la coadă. Doar după câteva tick-uri și una pe tick.
                    why = "magazinul n-are cash de marfă"
                    cash_cancels += 1
            elif c["status"] == "ACTIVE" and c.get("startTick") is not None and e <= T:
                start = int(c["startTick"])
                refund = keep * K * max(0, D - (N - start))
                useful = 1.0
                if start - (e - D) >= 2:
                    # Activat târziu: între timp am comandat în altă parte (îl numărasem pe jumătate). Contează doar
                    # partea de care magazinul mai are nevoie; ce nu încape pe raft e plătit, dar nu se livrează.
                    useful = self.useful_frac(c)
                value = cfg.keep_value * K * useful * max(0, e - N)
                # v15: anulăm doar când chiar merită (useful < ~0,3) și suma contează; altfel penalizarea de 20% +
                # comanda nouă, scurtă și mai scumpă costă mai mult (turneu 6529: v14 a anulat 263 de contracte).
                if refund > value and refund >= 2000:
                    why = f"rambursare {refund:.0f} > livrările rămase {value:.0f}"
            if why is None:
                continue
            self.cancelled.add(cid)
            try:
                self.c.cancel_contract(cid)
            except ApiError as ex:
                log.debug("anulare eșuată %d: %s", cid, ex.message)
                continue
            log.info("Anulat contractul %d la %s: %s", cid, c.get("supplierName"), why)

    def useful_frac(self, c: dict) -> float:
        """Ce parte din livrările contractului c se va vinde: cererea pe tick (cu stocul de siguranță) minus ce
        aduc celelalte contracte ale magazinului, minus surplusul de pe raft împărțit pe durata rămasă."""
        s, cfg = self.s, self.cfg
        sid, q = int(c["storeId"]), int(c["quantityPerTick"])
        name = next((n for n, i in s.store_info.items() if int(i.get("id") or -1) == sid), None)
        cur = s.market.get(sid)
        R = self.R()
        if not name or not cur or R <= 0 or q <= 0:
            return 1.0
        p = self.current_price.get(sid) or (R + self.plan_unit_cost()) / 2.0
        buffer = cfg.supply_buffer_long if self.long_game else cfg.supply_buffer
        rate = willing(s.pool(name, cfg.dpc), p, R) * (1 + buffer)
        others = self.deliveries_at(sid, s.tick + 2) - (q if self.last_delivery(c) >= s.tick + 2 else 0)
        left = max(1, int(c["endTick"]) - s.tick)
        surplus = max(0.0, cur["usedShelfSpace"] - rate) / left
        return max(0.0, min(1.0, (rate - others - surplus) / q))

    def delivering_qty(self, contracts: dict, store_id: int, at_tick: int) -> int:
        """Cât livrează contractele ACTIVE la tick-ul `at_tick` (fără cele anulate de noi)."""
        return sum(c["quantityPerTick"] for c in contracts.values()
                   if c["storeId"] == store_id and c["status"] == "ACTIVE" and self.last_delivery(c) >= at_tick
                   and int(c["contractId"]) not in self.cancelled)

    def deliveries_at(self, store_id: int, t: int, include_queued: bool = False) -> int:
        """Câte unități vor livra contractele noastre la tick-ul t (cele din coadă abia de la N+2).

        Un contract blocat deja (a ratat o activare) contează doar pe jumătate: poate intra
        oricând, dar nu ne bazăm pe el ca să nu rămână raftul gol."""
        tot = 0.0
        for c in self.s.contracts.values():
            if c["storeId"] != store_id or self.last_delivery(c) < t or int(c["contractId"]) in self.cancelled:
                continue
            if c["status"] == "ACTIVE":
                tot += c["quantityPerTick"]
            elif include_queued and c["status"] == "QUEUED" and t >= self.s.tick + 2:
                tot += c["quantityPerTick"] * (self.cfg.stuck_weight if self.stuck_waiting(c) else 1.0)
        return int(tot)

    def observe(self, sid: int):
        """Calculăm cât am vândut în ultimul tick și estimăm prețul mediu al concurenței
        din schimbarea ratingului."""
        s, cfg = self.s, self.cfg
        prev, cur = s.prev_market.get(sid), s.market.get(sid)
        if not prev or not cur:
            return
        inv_prev, inv_now = prev["usedShelfSpace"], cur["usedShelfSpace"]
        delivered = min(cur["shelfCapacity"] - inv_prev, self.delivering_qty(s.prev_contracts, sid, s.tick))
        sold = max(0, inv_prev + delivered - inv_now)
        self.sold[sid] = sold
        p = self.price_used.get(sid)
        r0, r1 = prev["rating"], cur["rating"]
        self.rating_speed[sid] = 0.8 * self.rating_speed.get(sid, 0.0) + 0.2 * (r1 - r0)
        # Dacă a rămas marfă, am servit toată cererea: bonusul de fulfillment e cunoscut exact.
        if p and sold > 0 and inv_now > 0 and 0.5 < r1 < 5.0:
            fulfil = (1.0 - cfg.fulfillment_target) * cfg.fulfillment_reward
            adj = (r1 - r0) - fulfil
            if cfg.price_eff and 0.5 < r0 and r1 < 4.999:
                # v9: cât din efectul de preț prezis la prețul pus s-a realizat (panta prin origine, realizat/prezis)
                self.zero_resid[sid] = self.zero_resid.get(sid, 0) + 1 if abs(adj) <= 1e-7 else 0
                exp = self.exp_used.get(sid)
                if exp is not None and abs(exp) > 0.005:
                    num, den = self.eff_stats.get(sid, (0.0, 0.0))
                    self.eff_stats[sid] = (num + (adj / cfg.rating_delta_scale) * exp, den + exp * exp)
            if abs(adj) > 1e-7:
                ratio = adj / cfg.rating_delta_scale     # = (media − p) / media
                if ratio < 0.9:
                    avg = p / (1.0 - ratio)
                    old = self.zone_avg.get(sid)
                    self.zone_avg[sid] = avg if old is None else 0.6 * old + 0.4 * avg

    def premium(self, sup: dict) -> int:
        """Cât oferim peste prețul listat. Contractele se activează în ordinea prețului oferit."""
        cfg, N = self.cfg, self.s.tick
        cheap = sup["pricePerUnit"] <= self.min_listed() + 1
        prem = cfg.base_premium if cheap else 0
        cap = sup.get("capacityPerTick") or 0
        free = cap - (sup.get("usedCapacity") or 0) - (sup.get("queuedQuantity") or 0)
        if prem and cfg.premium_free_frac < 1 and N > 1 and cap > 0 and free >= cfg.premium_free_frac * cap:
            # Coada se activează după preț doar când capacitatea nu ajunge. Cu jumătate liberă nimeni nu ne
            # trece înainte: prima de bază ar fi bani dați degeaba (40538: +1 la 15-16, ~6% din costul mărfii).
            prem = 0
        if cheap and N <= 1:
            # La start toți se înghesuie la cei mai ieftini. Merită să plătim până aproape de prețul
            # alternativei (al treilea cel mai ieftin furnizor), ca să nu rămânem în coadă.
            listed = sorted(sp["pricePerUnit"] for sp in self.s.suppliers)
            alt = listed[min(2, len(listed) - 1)]
            prem = max(prem, cfg.first_wave_premium, min(cfg.premium_max, alt - sup["pricePerUnit"] - 1))
        if cheap and cfg.econ_supply:
            # v8: lipsă de marfă pe toată harta (σ continuu, nu un regim fix): coada se activează după preț
            prem += round(self.economy.sigma * cfg.sigma_premium)
        sid = int(sup["id"])
        last = self.congested_at.get(sid)
        if last is not None and N - last <= cfg.congestion_memory:
            prem += self.bump.get(sid, 0)
        elif self.bump.get(sid):
            self.bump[sid] -= 1                  # uităm treptat congestia
        return min(prem, cfg.premium_max)

    def plan_unit_cost(self) -> float:
        N = self.s.tick
        D = best_duration(N, self.T, self.cap_duration()) or 2
        return unit_cost(self.min_listed() + self.cfg.base_premium, N, D, self.T, self.cfg.cancel_penalty_pct)

    def price_store(self, sid: int, name: str):
        s, cfg = self.s, self.cfg
        R = self.R()
        cur = s.market.get(sid)
        if not cur or R <= 0:
            return
        N, T = s.tick, self.T
        inv = cur["usedShelfSpace"]
        delivery_next = min(cur["shelfCapacity"] - inv, self.delivering_qty(s.contracts, sid, N + 1))
        stock_next = inv + delivery_next
        if stock_next <= 0:
            self.set_price(sid, math.ceil(R) + 1, name)  # n-avem marfă: nimeni să nu vrea să cumpere
            return
        pool = s.pool(name, cfg.dpc)
        ticks_left = T - N
        # Ce valorează o unitate nevândută: costul de înlocuire, iar în ultimul tick doar
        # cât se numără la scor (cel mai mic preț de furnizor).
        unit_value = self.plan_unit_cost() if ticks_left > 1 else self.min_listed()
        if cfg.econ_supply and ticks_left > 1:
            # v8: prețul-umbră al stocului. Cu marfă puțină pe hartă (σ > 0) o unitate vândută azi greu se mai
            # înlocuiește: valorează mai mult decât costul ei, deci o vindem mai scump (raționalizare continuă).
            unit_value += self.economy.sigma * cfg.stock_shadow * max(0.0, R - unit_value)
        unit_value = min(unit_value, R - 1)
        self.exp_set[sid] = None
        if ticks_left <= cfg.endgame_ticks:
            p = self.endgame_price(sid, pool, R, stock_next, ticks_left)
        else:
            # Fără bani de marfă nouă, stocul de pe raft e singura sursă de cash: îl vindem la prețul cu cele mai
            # mari încasări. Altfel modelul de rating poate alege să nu vândă deloc (orice preț strică ratingul)
            # și rămânem blocați fără venit (meci3, Cockson 1: 140 de tick-uri la preț 66 cu marfă pe raft).
            self.last_choice = None
            # Raftul s-a golit tick-ul trecut (am vândut tot): marfa, nu prețul, ne limitează vânzările. Un preț mai
            # mic nu vinde nicio unitate în plus, doar le vinde mai ieftin (meci2 40538: 49 -> 40 în 14 tick-uri,
            # rating +0,02). Punem prețul la care cererea egalează stocul, care e și cel mai bun pentru onorare.
            sold_out = cfg.price_soldout and inv == 0 and (self.sold.get(sid) or 0) > 0
            p = self.choose_price(sid, name, pool, R, unit_value, stock_next, ticks_left,
                                  ignore_rating=sold_out or sid in getattr(self, "cash_blocked", ()))
            avg = self.last_choice
            # v14: cu raftul plin (stoc ≥ 1,5 × vânzările) un preț mult peste media zonei doar strică ratingul și lasă
            # marfă nevândută (meci 73589: 43-56 vs media ~40, ~310 buc rămase). Plafon: media + 5%.
            zavg = self.zone_avg.get(sid)
            if zavg and stock_next >= 1.5 * max(1, self.sold.get(sid) or 0) and p > zavg * 1.05:
                p = max(math.ceil(unit_value) + 1, math.ceil(zavg * 1.05))
            if avg:
                self.exp_set[sid] = (avg - p) / avg     # abaterea pe care o comparăm apoi cu efectul realizat
        self.set_price(sid, p, name)

    def endgame_price(self, sid: int, pool: int, R: float, stock_next: int, ticks_left: int) -> int:
        """Ultimele tick-uri: vindem tot stocul rămas la prețul nostru, nu la prețul furnizorului.

        La final, o unitate nevândută se numără la scor doar la cel mai mic preț de furnizor. Știm tot ce mai
        vine (raftul + livrările programate), deci alegem un singur preț pentru tick-urile rămase care
        maximizează: încasări + unități rămase × prețul furnizorului. Ratingul nu mai contează aproape deloc.
        """
        T, N = self.T, self.s.tick
        shelf = (self.s.market.get(sid) or {}).get("shelfCapacity") or 10 ** 9
        total = stock_next + sum(self.deliveries_at(sid, t) for t in range(N + 2, T + 1))
        floor_v = self.min_listed()
        best_p, best_v = math.ceil(R), -math.inf
        for p in range(floor_v + 1, math.ceil(R) + 1):
            w = willing(pool, p, R)
            # pe tick-ul următor vindem cel mult ce e pe raft; apoi cel mult cererea pe fiecare tick rămas
            sold = min(total, min(w, stock_next) + w * max(0, ticks_left - 1), min(shelf, w) * ticks_left)
            v = p * sold + (total - sold) * floor_v
            if v > best_v:
                best_p, best_v = p, v
        if ticks_left <= 3 or best_p < self.current_price.get(sid, best_p):
            log.info("final de joc: %d ticks rămase, de vândut ~%d buc -> preț %d", ticks_left, total, best_p)
        return best_p

    # ------------------------------------------------------------------ rating
    def rating_value(self, name: str, my_r: float, R: float, ticks_left: int) -> float:
        """Cât valorează în bani +1 punct de rating până la finalul jocului.

        Clienții se împart după rating doar în zonele cu mai multe magazine deținute: acolo
        +1 rating aduce pop × r_rivali / Σr² clienți în plus pe tick. Clienții luați de la celălalt magazin
        al nostru din aceeași zonă nu sunt un câștig. Singur în zonă (sau doar cu noi): valorează 0.
        """
        s, cfg = self.s, self.cfg
        extra = 0.0
        for z in s.store_zones.get(name, []):
            sum_r = rival_r = 0.0
            for other, zones in s.store_zones.items():
                owner = (s.store_info.get(other) or {}).get("owner")
                if z in zones and other != name and owner:
                    r = float((s.store_info.get(other) or {}).get("rating") or 3.0)
                    sum_r += r
                    if owner != s.team_name:
                        rival_r += r
            if rival_r <= 0:
                continue
            total = sum_r + my_r
            extra += s.zone_pop.get(z, 0) * rival_r / (total * total) * cfg.dpc
        if extra <= 0:
            return 0.0
        cost = self.plan_unit_cost()
        if R <= cost:
            return 0.0
        p = (R + cost) / 2.0
        profit_per_pool = (p - cost) * (1.0 - p / R)
        horizon = self.rating_horizon_ticks(my_r, ticks_left, None)
        return extra * profit_per_pool * horizon * cfg.rating_horizon

    def rating_horizon_ticks(self, my_r: float, ticks_left: int, speed: float | None) -> float:
        """Cât timp ne ține în față un punct de rating câștigat acum: până am fi ajuns oricum la
        plafonul de 5 cu viteza dată (minim 30 ticks, ca să merite să apărăm ratingul)."""
        cfg = self.cfg
        natural = cfg.fulfillment_reward * (1 - cfg.fulfillment_target)   # +0.004/tick cu raftul plin
        v = max(natural, speed or 0.0)
        return min(max(0, ticks_left - 1), max(30.0, (5.0 - my_r) / v))

    def rating_delta(self, price: int, wanted: int, sold: int, avg: float | None, competing: bool,
                     eff: float = 1.0) -> float:
        """Schimbarea de rating la acest preț, exact ca pe server (SimulationEngine.updateRatings).

        eff (v9): ce parte din efectul de preț se realizează. Media zonei include și vânzările noastre: când
        vindem noi majoritatea unităților, media ne urmează prețul și efectul real e mult mai mic decât formula."""
        cfg = self.cfg
        d = 0.0
        if wanted > 0:
            f = sold / wanted
            d += (f - cfg.fulfillment_target) * cfg.fulfillment_reward if f >= cfg.fulfillment_target \
                else -(cfg.fulfillment_target - f) * cfg.stockout_penalty
        if competing and avg and sold > 0:
            d += eff * (avg - price) / avg * cfg.rating_delta_scale
        return d

    def price_efficacy(self, sid: int) -> float:
        """v9: eficacitatea prețului asupra ratingului la magazinul ăsta (prior din memorie, apoi ce observăm)."""
        if not self.cfg.price_eff:
            return 1.0
        if self.zero_resid.get(sid, 0) >= 3:
            return 0.0                    # nimeni altcineva nu vinde în zonele noastre: prețul nu mișcă ratingul
        num, den = self.eff_stats.get(sid, (0.0, 0.0))
        n0 = self.cfg.eff_prior_obs * 0.05 ** 2
        return max(0.0, min(1.0, (num + self.eff0 * n0) / (den + n0)))

    def choose_price(self, sid: int, name: str, pool: int, R: float, unit_value: float,
                     stock: int | None, ticks_left: int, ignore_rating: bool = False) -> int:
        """Prețul cu cel mai mare câștig: bani acum + valoarea ratingului câștigat (sau pierdut).

        stock=None înseamnă marfă suficientă (folosit la planificarea contractelor).
        """
        s = self.s
        my_r = float((s.market.get(sid) or {}).get("rating") or (s.store_info.get(name) or {}).get("rating") or 3.0)
        rv = 0.0 if ignore_rating else self.rating_value(name, my_r, R, ticks_left)
        h0 = self.rating_horizon_ticks(my_r, ticks_left, None)
        avg = self.zone_avg.get(sid)
        if avg is None and rv > 0:
            avg = (R + self.plan_unit_cost()) / 2.0   # până o deducem, presupunem că rivalii stau la optim
        competing = rv > 0
        eff = self.price_efficacy(sid)
        self.last_choice = (avg if competing else None)
        best_p, best_v = math.ceil(R), -math.inf
        # nu vindem sub costul mărfii, oricât ar valora ratingul
        for p in range(max(1, math.ceil(unit_value) + 1), math.ceil(R) + 1):
            w = willing(pool, p, R)
            sold = w if stock is None else min(w, stock)
            d = self.rating_delta(p, w, sold, avg, competing, eff)
            d = max(0.5 - my_r, min(5.0 - my_r, d))     # ratingul e plafonat între 0,5 și 5
            # cu cât urcăm mai repede, cu atât ajungem mai devreme la 5 și avantajul ține mai puțin
            h = self.rating_horizon_ticks(my_r, ticks_left, d) if d > 0 else h0
            v = (p - unit_value) * sold + (rv * h / h0 if h0 > 0 else 0.0) * d
            if v > best_v:
                best_p, best_v = p, v
        return best_p

    def supply_store(self, sid: int, name: str, cash: int) -> int:
        """Semnează contracte ca livrările să nu aibă goluri. Întoarce cât a cheltuit."""
        s, cfg = self.s, self.cfg
        cur = s.market.get(sid)
        if not cur:
            return 0
        N, T = s.tick, self.T
        D = best_duration(N, T, self.cap_duration())
        if D < 2:
            return 0  # un contract nou n-ar mai apuca să livreze
        R = self.R()
        pool = s.pool(name, cfg.dpc)
        c_plan = self.plan_unit_cost()
        # comandăm pentru prețul pe care îl vom pune (inclusiv cel mai mic, ales pentru rating):
        # altfel cererea depășește marfa și pierdem rating la onorarea cererii
        p_plan = self.choose_price(sid, name, pool, R, c_plan, None, T - N)
        base = willing(pool, p_plan, R)
        shelf = cur["shelfCapacity"]
        buffer = cfg.supply_buffer_long if self.long_game else cfg.supply_buffer
        target = min(int(shelf * 0.9), math.ceil(base * (1 + buffer)))
        if target <= 0:
            return 0

        # Un contract semnat acum livrează prima dată la N+2: acoperim exact golul de atunci.
        cover = self.deliveries_at(sid, N + 2, include_queued=True)
        inv = cur["usedShelfSpace"]
        stock_next = inv + min(shelf - inv, self.deliveries_at(sid, N + 1))
        price_now = self.current_price.get(sid, p_plan)
        leftover = max(0, stock_next - willing(pool, price_now, R))
        need = min(target - cover - leftover, shelf - cover - leftover)
        if T - N <= 2 * self.cap_duration():
            # final de joc: nu comandăm mai mult decât se mai poate vinde
            future = sum(self.deliveries_at(sid, t, include_queued=True) for t in range(N + 2, T + 1))
            need = min(need, int(base * max(0, T - N - 1) - future - leftover))
        min_qty = max(3, int(0.08 * target))
        live = len(s.contracts)
        if live >= cfg.live_contract_soft:
            min_qty = max(min_qty, int(0.25 * target))   # aproape de limita de 256: comenzi mai rare, mai mari
        if need < min_qty:
            return 0

        # ce avem deja în coada fiecărui furnizor, inclusiv comenzile de acum ale celuilalt magazin
        pending: dict[int, int] = dict(self.ordered_now)
        for c in s.contracts.values():
            if c["status"] == "QUEUED" and int(c["contractId"]) not in self.cancelled:
                pending[c["supplierId"]] = pending.get(c["supplierId"], 0) + c["quantityPerTick"]

        def free(sup) -> int:
            return sup["capacityPerTick"] - (sup.get("usedCapacity") or 0) \
                - (sup.get("queuedQuantity") or 0) - pending.get(sup["id"], 0)

        offers = []
        stuck_loss = cfg.stuck_loss_long if D >= 20 else cfg.stuck_loss_short
        for sup in s.suppliers:
            offer = sup["pricePerUnit"] + self.premium(sup)
            ucost = unit_cost(offer, N, D, T, cfg.cancel_penalty_pct)
            mine_q = pending.get(sup["id"], 0)
            risk = cfg.spread_penalty * mine_q / max(1.0, free(sup) + mine_q)
            # cât de des ne-au rămas contractele în coada acestui furnizor (anulare/gol pe raft)
            risk += self.stuck_rate.get(int(sup["id"]), 0.0) * stuck_loss
            offers.append((ucost * (1.0 + risk), ucost, offer, sup))
        offers.sort(key=lambda x: (x[0], -free(x[3])))

        spent = 0
        for _, ucost, offer, sup in offers:
            if need < min_qty:
                break
            if ucost * cfg.order_margin_min > p_plan:
                break                                  # de aici încolo marfa e prea scumpă
            room = free(sup)
            if cfg.econ_supply:
                # Coada intră doar întreagă (remainingCapacity ≥ cantitate) și nu vedem cozile rivalilor: unde ne-au
                # rămas contractele blocat, o cerere mai mică intră în ce rămâne; restul îl ia furnizorul următor.
                room = int(room * (1.0 - cfg.cong_qty_cut * self.stuck_rate.get(int(sup["id"]), 0.0)))
            qty = min(need, room)
            if qty < min_qty:
                continue
            d = D
            budget = cash - spent - cfg.cash_buffer
            if offer * qty * d > budget:               # cash puțin: întâi scurtăm contractul, apoi cantitatea
                # dar nu sub min_short_dur: un contract de D ticks livrează D-1, deci la D=2 marfa costă dublu
                d = max(min(D, cfg.min_short_dur), min(d, budget // max(1, offer * qty)))
                if offer * qty * d > budget:
                    qty = budget // max(1, offer * d)
                    # Limitat de cash, nu de nevoie: o comandă mică e mult mai bună decât raft gol (vânzări pierdute
                    # și penalizare de rating). Înainte pragul 8% din țintă bloca start-ul ~25 de tick-uri.
                    if qty >= cfg.cash_min_qty and not self.cfg.v8_cash_floor:
                        min_qty = min(min_qty, cfg.cash_min_qty)
            if qty < min_qty:
                log.info("Nu mai avem cash pentru marfă la %s", name)
                self.cash_blocked.add(sid)
                break
            try:
                self.c.submit_contract(sup["id"], sid, qty, offer, d)
            except ApiError as e:
                lim = re.search(r"limit of (\d+) ticks", e.message)
                if lim:
                    self.max_dur = int(lim.group(1))
                    log.warning("limita de durată corectată la %d", self.max_dur)
                    return spent
                log.warning("contract respins la %s: %s", sup["name"], e.message)
                if "Insufficient balance" in e.message or e.status == 429:
                    break
                continue
            cost = offer * qty * d
            spent += cost
            need -= qty
            pending[sup["id"]] = pending.get(sup["id"], 0) + qty
            self.ordered_now[sup["id"]] = self.ordered_now.get(sup["id"], 0) + qty
            log.info("CONTRACT %s <- %s: %d/tick × %d ticks la %d (cost %d, %.2f/unitate livrată)",
                     name, sup["name"], qty, d, offer, cost, ucost)
        return spent

    def log_status(self, stores):
        s = self.s
        parts = []
        for sid, name in stores:
            m = s.market.get(sid) or {}
            avg = self.zone_avg.get(sid)
            parts.append(f"{name}: preț {self.current_price.get(sid)} stoc {m.get('usedShelfSpace')} "
                         f"vândut {self.sold.get(sid, '-')} rating {m.get('rating', 0):.3f}"
                         + (f" media~{avg:.1f}" if avg else "")
                         + (f" ef {self.price_efficacy(sid):.2f}" if self.cfg.price_eff else ""))
        log.info("tick %d/%d | cash %d | scor %d | %s", s.tick, self.T, s.balance, s.score, " | ".join(parts))
