from dataclasses import asdict, dataclass
import json
import logging
import os
import statistics
import time

from api_client import GameAPI

log = logging.getLogger("WorldState")

DEFAULT_STATE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "benjamin_state.json")


@dataclass
class FeatureFlags:
    """Feature flags gating every v11.1 improvement for clean A/B testing."""

    # Task 1 - Auction & Clock Sync
    auction_real_npv: bool = True            # 1.1: Real profit/tick * ticks valuation with p* clearing
    auction_hub_filler_plan: bool = True     # 1.2: Reserve ~13.5k for top hub + cheap slot-2 filler (<=17k)
    auction_firm_final_bid: bool = True      # 1.3: Single firm bid at ~250-350ms, rank prior, surplus target
    auction_bid_jitter: bool = True          # 1.4: Non-round jitter (+-1..+-97) to avoid ties
    auction_probe_enabled: bool = False      # 1.5: Optional 3500ms probe (off by default for A/B)
    clock_robust_sync: bool = True           # 1.6: Median + outlier-clamped clock offset & close-error log
    auction_rank_memory: bool = True         # 1.7: Inter-round rank price curve & close-loss rate

    # Task 2 - Pricing & Rating
    pricing_closed_loop_rating: bool = True  # 2.1: Closed-loop zone_avg_eff + live blend + residual check
    pricing_regime_policy: bool = True       # 2.2: Invest / Harvest / Capacity-bound per-store regimes
    pricing_analytic_rating_value: bool = True  # 2.3: Analytic dCustomers/dr rating value in beam & MILP
    pricing_eff_cost_and_slew: bool = True   # 2.4: eff_cost in beam eval + +-2/tick price slew limit
    pricing_ab_mode: bool = False            # 2.5: Optional A/B between our 2 stores (invest vs harvest)

    # Task 3.x - Buy Side
    buy_abundance_zero_bump: bool = True     # 3.x: bump=0 after tick 2 in abundance (>=1.25)
    buy_adaptive_safety_stock: bool = True   # 3.x: lower buf_targets & safety_factor when fill~1 & free cap

    def apply_overrides(self, overrides: dict[str, bool] | None):
        if not overrides:
            return
        for k, v in overrides.items():
            if hasattr(self, k):
                setattr(self, k, bool(v))

    @classmethod
    def from_env(cls) -> "FeatureFlags":
        flags = cls()
        raw = os.environ.get("SPICE_FLAGS", "").strip()
        if raw:
            for item in raw.split(","):
                if "=" in item:
                    k, v = item.split("=", 1)
                    k = k.strip()
                    if hasattr(flags, k):
                        setattr(flags, k, v.strip().lower() in ("1", "true", "yes", "on"))
        return flags


def extract_inventory_qty(inv_field) -> int:
    """Convert inventory field from API (int or list of item dicts) into an int."""
    if isinstance(inv_field, (int, float)):
        return int(inv_field)
    if isinstance(inv_field, list):
        return sum(int(item.get("quantity", 0)) for item in inv_field if isinstance(item, dict))
    return 0


class WorldState:
    def __init__(self, state_file: str = DEFAULT_STATE_PATH, flags: FeatureFlags | None = None):
        self.flags: FeatureFlags = flags if flags is not None else FeatureFlags.from_env()
        self.team_name = ""
        self.team_display_names = {}  # teamName -> displayName
        self.balance = 0
        self.net_worth = 0
        self.phase = "LOBBY"
        self.tick = 0
        self.playing_ticks = 500
        self.playing_ticks_explicit = False
        self.max_contract_fraction = 0.1
        self.demand_per_customer = 1.5
        self.elasticity_k = 3.0
        self.fulfillment_target = 0.8
        self.fulfillment_reward_scale = 0.02
        self.stockout_penalty_scale = 0.05
        self.rating_delta_scale = 0.05
        self.rating_floor = 0.5
        self.rating_ceiling = 5.0
        self.cancel_penalty_percent = 20.0

        self.suppliers = []
        self.wholesale_avg = 20.0
        self.lowest_supplier_price = 18.0
        self.reservation_price = 60.0

        self.zones = {}             # zone_id -> dict
        self.stores = {}            # store_id -> dict
        self.zone_stats = {}        # zone_key (id or name) -> dict live
        self.auction_settings = {}
        self.open_auctions = {}     # round_id -> dict
        self.contracts = {}         # contract_id -> dict
        self.store_value_score = {} # store_id -> economic score

        # v8 Clock Sync + v11.1 Robust Clock Sync (Task 1.6)
        self.clock_offset_ms: float = 0.0
        self._clock_samples_ms: list[float] = []
        self._clock_close_errors_ms: list[float] = []

        # v8 Rival Cash Tracking (from leaderboard + store ownership)
        self.rival_balances: dict[str, int] = {}

        # v8 Global Spy ("Spionul")
        self.prev_store_ratings: dict[int, float] = {}
        self.rival_status: dict[int, str] = {}        # storeId -> "selling" | "empty" | "idle"
        self.rival_est_price: dict[int, float] = {}   # storeId -> inferred price
        self.spy_zone_avg: dict[int, float] = {}      # zoneId -> inferred zone avg price

        # v11.1 Per-store fulfillment & sales tracking (Task 2.1 / 3.x)
        self.store_fulfillment_ema: dict[int, float] = {}
        self.store_last_units_sold: dict[int, int] = {}

        # v8 Inter-Round Memory + v11.1 Rank-Curve Memory (Task 1.7)
        self.state_file = state_file
        self.auction_cap_mult: float = 1.0
        self.supply_safety_factor: float = 1.25
        self._auction_target_misses: int = 0
        self._auction_overpays: int = 0
        self._shelf_ticks: int = 0
        self._overflow_ticks: int = 0
        self._stockout_ticks: int = 0
        self.rank_price_curve: dict[int, float] = {}   # value_rank (0-indexed) -> EMA final price
        self._round_rank_prices: list[tuple[int, int]] = []  # (rank, final_price) observed this game
        self.close_loss_rate: float = 0.0
        self._close_losses: int = 0
        self._bid_losses: int = 0
        self.store_value_ranks: dict[int, int] = {}    # store_id -> 0-indexed value rank
        self.last_spend_tick: int = -1
        self.tick_interval_ms: float = 1000.0
        self._local_contract_seq: int = 0
        self.load_inter_round_memory()

    def record_spend(self, cost: int):
        self.balance = max(0, int(self.balance) - int(cost))
        self.last_spend_tick = int(self.tick)

    def record_optimistic_contract(
        self,
        supplier_id: int,
        store_id: int,
        qty_per_tick: int,
        offered_price: int,
        duration_ticks: int,
        api_contract: dict | None = None,
    ):
        """Immediately record a newly created contract so fast-tick Wi-Fi rounds do not double-order."""
        now_m = time.monotonic()
        if isinstance(api_contract, dict) and (api_contract.get("id") or api_contract.get("contractId")):
            cid = api_contract.get("id") or api_contract.get("contractId")
            entry = dict(api_contract)
            entry.setdefault("id", cid)
            entry.setdefault("storeId", store_id)
            entry.setdefault("supplierId", supplier_id)
            entry.setdefault("quantityPerTick", qty_per_tick)
            entry.setdefault("offeredPrice", offered_price)
            entry.setdefault("durationTicks", duration_ticks)
            entry.setdefault("endTick", self.tick + duration_ticks)
            entry.setdefault("status", "QUEUED")
            self.contracts[cid] = entry
            return

        self._local_contract_seq += 1
        syn_id = -self._local_contract_seq
        self.contracts[syn_id] = {
            "id": syn_id,
            "storeId": store_id,
            "supplierId": supplier_id,
            "quantityPerTick": qty_per_tick,
            "offeredPrice": offered_price,
            "durationTicks": duration_ticks,
            "startTick": self.tick,
            "endTick": self.tick + duration_ticks,
            "status": "QUEUED",
            "_local_created_tick": self.tick,
            "_local_created_ts": now_m,
        }

    def reconcile_contracts_from_sse(self, contracts_list: list, expired_ids: list, cancelled_ids: list):
        for c in contracts_list:
            cid = c.get("id") or c.get("contractId")
            if cid is not None:
                self.contracts[cid] = c
                # Drop matching synthetic entry once server SSE confirms the real contract
                for scid in [k for k in self.contracts if isinstance(k, int) and k < 0]:
                    sc = self.contracts[scid]
                    if (
                        sc.get("storeId") == c.get("storeId")
                        and sc.get("supplierId") == c.get("supplierId")
                        and sc.get("quantityPerTick") == c.get("quantityPerTick")
                    ):
                        self.contracts.pop(scid, None)
                        break
        for cid in expired_ids + cancelled_ids:
            self.contracts.pop(cid, None)
        # Expire unmatched synthetic contracts only after enough time & ticks for SSE catchup
        now_m = time.monotonic()
        ttl_ticks = 4 if self.tick_interval_ms < 750.0 else 2
        for scid in [k for k in self.contracts if isinstance(k, int) and k < 0]:
            sc = self.contracts[scid]
            age_ticks = self.tick - int(sc.get("_local_created_tick", self.tick))
            age_s = now_m - float(sc.get("_local_created_ts", now_m))
            if age_ticks >= ttl_ticks and age_s >= 2.5:
                self.contracts.pop(scid, None)

    def server_now_ms(self) -> int:
        return int(time.time() * 1000.0 + self.clock_offset_ms)

    def add_clock_offset_sample(self, sample_ms: float, max_samples: int = 15, max_jump_ms: float = 2500.0):
        """Task 1.6: Robust median clock-offset estimator with outlier clamping."""
        if not (-86_400_000.0 <= sample_ms <= 86_400_000.0):
            return
        if self._clock_samples_ms:
            med = statistics.median(self._clock_samples_ms)
            # Clamp extreme outliers relative to running median once we have >= 3 samples
            if len(self._clock_samples_ms) >= 3 and abs(sample_ms - med) > max_jump_ms:
                sample_ms = med + (max_jump_ms if sample_ms > med else -max_jump_ms)
        self._clock_samples_ms.append(float(sample_ms))
        if len(self._clock_samples_ms) > max_samples:
            self._clock_samples_ms = self._clock_samples_ms[-max_samples:]
        self.clock_offset_ms = float(statistics.median(self._clock_samples_ms))

    def record_auction_close_error(self, ends_at_epoch_ms: int, local_close_ms: float, bid_ms_rem: float | None = None):
        """Task 1.6: Measure real clock error when a CLOSED event arrives (server closes at endsAtEpochMs)."""
        if ends_at_epoch_ms <= 0:
            return
        # Server emitted CLOSED right at/after endsAtEpochMs; local_close_ms includes SSE latency (~20-150ms)
        # So est_offset = endsAtEpochMs - local_close_ms (slightly negative bias by SSE latency)
        predicted_close_local = ends_at_epoch_ms - self.clock_offset_ms
        err_ms = local_close_ms - predicted_close_local
        self._clock_close_errors_ms.append(err_ms)
        if len(self._clock_close_errors_ms) > 20:
            self._clock_close_errors_ms = self._clock_close_errors_ms[-20:]
        if bid_ms_rem is not None:
            log.info(
                f"[CLOCK] Close timing: bid_ms_rem={bid_ms_rem:.0f}ms | "
                f"close_err={err_ms:+.0f}ms | clock_offset={self.clock_offset_ms:+.0f}ms"
            )
        if self.flags.clock_robust_sync and abs(err_ms) < 60_000.0:
            # Adjust sample by small SSE delivery estimate (~50ms) and feed median filter
            self.add_clock_offset_sample(ends_at_epoch_ms - (local_close_ms - 50.0))

    def expected_price_for_rank(self, rank: int, total_stores: int = 40, start_cash: int = 100_000) -> float:
        """
        Task 1.3 / 1.7: Expected final auction price for a store at 0-indexed value rank `rank`.
        Prior: top 8 = 73k-97k (scaled to start_cash), mid-tier tapers, weak stores = 400-17k.
        Blended with inter-round learned rank_price_curve when available.
        """
        scale = max(0.1, float(start_cash) / 100_000.0)
        n = max(1, int(total_stores))
        r = max(0, int(rank))
        frac = r / max(1.0, float(n - 1)) if n > 1 else 0.0

        # Empirical prior anchored at top-8 = 73k..97k on 40-store / 100k map
        if r < 8:
            prior = (97_000.0 - (r / 7.0) * 24_000.0) * scale
        elif frac < 0.50:
            t = (r - 7.0) / max(1.0, (0.50 * n) - 7.0)
            prior = (70_000.0 * (1.0 - t) + 22_000.0 * t) * scale
        elif frac < 0.75:
            t = (frac - 0.50) / 0.25
            prior = (22_000.0 * (1.0 - t) + 8_000.0 * t) * scale
        else:
            t = (frac - 0.75) / 0.25
            prior = (8_000.0 * (1.0 - t) + 1_200.0 * t) * scale

        if self.flags.auction_rank_memory and self.rank_price_curve:
            valid_curve = {
                k: v for k, v in self.rank_price_curve.items()
                if 0 <= k < n
            }
            learned = valid_curve.get(r)
            if learned is None:
                # Interpolate from nearest learned rank within +-2
                near = [valid_curve[k] for k in (r - 1, r + 1, r - 2, r + 2) if k in valid_curve]
                if near:
                    learned = sum(near) / len(near)
            if learned is not None and learned > 0:
                return 0.45 * prior + 0.55 * learned
        return prior

    def load_inter_round_memory(self):
        if not self.state_file or not os.path.exists(self.state_file):
            return
        try:
            with open(self.state_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.auction_cap_mult = max(0.75, min(1.25, float(data.get("auction_cap_mult", 1.0))))
            self.supply_safety_factor = max(1.08, min(1.35, float(data.get("supply_safety_factor", 1.25))))
            if self.flags.auction_rank_memory:
                raw_curve = data.get("rank_price_curve") or {}
                if isinstance(raw_curve, dict):
                    self.rank_price_curve = {
                        int(k): max(1.0, min(1_000_000.0, float(v)))
                        for k, v in raw_curve.items()
                        if str(k).isdigit() and isinstance(v, (int, float)) and v > 0
                    }
                self.close_loss_rate = max(0.0, min(1.0, float(data.get("close_loss_rate", 0.0))))
            log.info(
                f"Loaded inter-round memory: auction_cap_mult={self.auction_cap_mult:.2f}, "
                f"supply_safety_factor={self.supply_safety_factor:.2f}, "
                f"rank_curve_pts={len(self.rank_price_curve)}, close_loss_rate={self.close_loss_rate:.2f}"
            )
        except Exception as e:
            log.debug(f"Could not load inter-round memory: {e}")

    def save_inter_round_memory(self):
        if not self.state_file:
            return
        new_mult = self.auction_cap_mult
        if len(self.my_stores()) == 0 or self._auction_target_misses >= 2:
            new_mult = min(1.25, new_mult + 0.08)
        elif self._auction_overpays > 0 and self._auction_target_misses == 0:
            new_mult = max(0.75, new_mult - 0.05)

        new_safety = self.supply_safety_factor
        if self._shelf_ticks >= 10:
            overflow_rate = self._overflow_ticks / self._shelf_ticks
            stockout_rate = self._stockout_ticks / self._shelf_ticks
            if overflow_rate > 0.10:
                new_safety = max(1.10, new_safety - 0.08)
            elif stockout_rate > 0.15 and overflow_rate < 0.03:
                new_safety = min(1.30, new_safety + 0.05)

        # Task 1.7: update rank_price_curve EMA and close_loss_rate
        updated_curve = dict(self.rank_price_curve)
        if self.flags.auction_rank_memory and self._round_rank_prices:
            by_rank: dict[int, list[int]] = {}
            for rk, fp in self._round_rank_prices:
                if fp > 0:
                    by_rank.setdefault(int(rk), []).append(int(fp))
            for rk, prices in by_rank.items():
                avg_p = sum(prices) / len(prices)
                if rk in updated_curve:
                    updated_curve[rk] = round(0.55 * updated_curve[rk] + 0.45 * avg_p, 1)
                else:
                    updated_curve[rk] = round(avg_p, 1)

        if self._bid_losses > 0:
            round_close_rate = self._close_losses / self._bid_losses
            new_close_loss_rate = (
                round(0.5 * self.close_loss_rate + 0.5 * round_close_rate, 4)
                if self.close_loss_rate > 0
                else round(round_close_rate, 4)
            )
        else:
            new_close_loss_rate = round(self.close_loss_rate, 4)

        payload = {
            "auction_cap_mult": round(new_mult, 4),
            "supply_safety_factor": round(new_safety, 4),
            "last_net_worth": int(self.net_worth),
            "last_stores_owned": len(self.my_stores()),
        }
        if self.flags.auction_rank_memory:
            max_rk = max(len(self.stores), 40)
            payload["rank_price_curve"] = {
                str(k): v for k, v in sorted(updated_curve.items()) if 0 <= k < max_rk
            }
            payload["close_loss_rate"] = new_close_loss_rate
            payload["last_bid_losses"] = self._bid_losses
            payload["last_close_losses"] = self._close_losses
        try:
            with open(self.state_file, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
            log.info(f"Saved inter-round memory: {payload}")
        except Exception as e:
            log.debug(f"Could not save inter-round memory: {e}")

    def record_shelf_observation(self, store_id: int, inv_qty: int, shelf_cap: int):
        self._shelf_ticks += 1
        if shelf_cap > 0 and inv_qty >= shelf_cap:
            self._overflow_ticks += 1
        elif inv_qty == 0:
            self._stockout_ticks += 1

    def record_auction_round_result(self, auc: dict):
        if not auc:
            return
        leader = auc.get("currentLeader")
        high = int(auc.get("currentHighBid", 0) or 0)
        our_cap = int(auc.get("_our_cap", 0) or 0)
        our_last_bid = int(auc.get("_our_last_bid", 0) or 0)
        sid = auc.get("storeId")
        if not sid and auc.get("storeName"):
            for st_id, st in self.stores.items():
                if st.get("name") == auc.get("storeName"):
                    sid = st_id
                    break
        if self.flags.auction_rank_memory and sid is not None and sid in self.store_value_ranks and high > 0:
            self._round_rank_prices.append((self.store_value_ranks[sid], high))

        if leader and leader != self.team_name:
            if our_cap > 0 and high >= our_cap * 0.90:
                self._auction_target_misses += 1
            if self.flags.auction_rank_memory and our_last_bid > 0:
                self._bid_losses += 1
                if high < 1.3 * our_last_bid:
                    self._close_losses += 1
        elif leader == self.team_name and our_cap > 0 and high < our_cap * 0.65:
            # Won comfortably below cap; no overpay.
            pass
        elif leader == self.team_name and our_cap > 0 and high > our_cap * 0.92:
            # Check if we might have bid higher than needed
            runner_up = int(auc.get("_last_rival_bid", 0) or 0)
            if runner_up > 0 and high - runner_up > 8_000:
                self._auction_overpays += 1

    def load_initial(self, api: GameAPI):
        me = api.get_me()
        self.team_name = me["teamName"]
        self.balance = int(me["balance"])

        self.suppliers = api.get_suppliers()
        if self.suppliers:
            prices = [s["pricePerUnit"] for s in self.suppliers]
            self.wholesale_avg = sum(prices) / len(prices)
            self.lowest_supplier_price = min(prices)

        gs = api.get_game_state()
        self.update_from_game_state(gs, api)
        self.compute_store_potentials()

    def update_leaderboard(self, leaderboard: list):
        for row in leaderboard:
            tname = row.get("teamName")
            if not tname:
                continue
            bal = row.get("balance")
            if bal is not None:
                self.rival_balances[tname] = int(bal)
            if tname == self.team_name:
                if bal is not None:
                    srv_bal = int(bal)
                    # Guard against stale leaderboard snapshot inflating balance right after a local contract spend
                    guard_ticks = 2 if self.tick_interval_ms < 750.0 else 1
                    if self.last_spend_tick >= self.tick - guard_ticks and self.phase == "PLAYING":
                        self.balance = min(int(self.balance), srv_bal)
                    else:
                        self.balance = srv_bal
                self.net_worth = int(row.get("score", self.net_worth))

    def max_rival_cash_with_slots(self, max_stores: int) -> int | None:
        if not self.rival_balances:
            return None
        owned_counts: dict[str, int] = {}
        for st in self.stores.values():
            owner = st.get("owner")
            if owner:
                owned_counts[owner] = owned_counts.get(owner, 0) + 1
        eligible = [
            bal
            for tname, bal in self.rival_balances.items()
            if tname != self.team_name and owned_counts.get(tname, 0) < max_stores
        ]
        if not eligible:
            return None
        return max(eligible)

    def supply_demand_ratio(self) -> float:
        total_sup_cap = sum(int(s.get("capacityPerTick", 0) or 0) for s in self.suppliers)
        total_pop = sum(int(z.get("population", 0) or 0) for z in self.zones.values())
        est_demand = max(1.0, total_pop * self.demand_per_customer)
        if total_sup_cap <= 0:
            return 1.0
        return total_sup_cap / est_demand

    def update_zone_stats(self, zones_list: list):
        stockout_delta = -self.fulfillment_target * self.stockout_penalty_scale
        full_fill_delta = (1.0 - self.fulfillment_target) * self.fulfillment_reward_scale

        for z in zones_list:
            z_id = z.get("id") or z.get("zoneId")
            z_name = z.get("name") or z.get("zoneName")
            if z_id is not None:
                self.zone_stats[z_id] = z
            if z_name is not None:
                self.zone_stats[z_name] = z

            store_ids = []
            selling_deltas: list[tuple[int, float, float | None]] = []
            for st in z.get("stores", []):
                sid = st.get("storeId") or st.get("id")
                if sid is None:
                    continue
                store_ids.append(sid)
                new_r = float(st.get("rating", 3.0))
                prev_r = self.prev_store_ratings.get(sid)
                owner = st.get("owner") or st.get("ownerTeam")
                if sid in self.stores and owner:
                    self.stores[sid]["owner"] = owner

                if prev_r is not None and owner:
                    if new_r <= self.rating_floor + 1e-6 or new_r >= self.rating_ceiling - 1e-6:
                        pass  # Clamped at floor/ceiling; delta not informative
                    else:
                        delta = new_r - prev_r
                        if abs(delta - stockout_delta) < 1e-5:
                            self.rival_status[sid] = "empty"
                        elif abs(delta) < 1e-7:
                            self.rival_status[sid] = "idle"
                        else:
                            self.rival_status[sid] = "selling"
                            live_p = st.get("price")
                            selling_deltas.append((sid, delta, float(live_p) if live_p else None))
                self.prev_store_ratings[sid] = new_r

            # Reconstruct zone average price from selling stores if live prices are available or inferred
            if z_id is not None and selling_deltas:
                live_ps = [p for _, _, p in selling_deltas if p and p > 0]
                if live_ps:
                    self.spy_zone_avg[z_id] = sum(live_ps) / len(live_ps)
                elif z_id in self.spy_zone_avg:
                    zone_avg = self.spy_zone_avg[z_id]
                    inferred_ps = []
                    max_reasonable_p = self.reservation_price * 0.85
                    for sid, delta, _ in selling_deltas:
                        if abs(delta) >= 0.025:
                            continue
                        price_adj = delta - full_fill_delta
                        ratio = max(-0.30, min(0.30, price_adj / max(1e-6, self.rating_delta_scale)))
                        est_p = zone_avg * (1.0 - ratio)
                        if self.lowest_supplier_price + 1.0 <= est_p <= max_reasonable_p:
                            old_p = self.rival_est_price.get(sid)
                            self.rival_est_price[sid] = est_p if old_p is None else (0.5 * old_p + 0.5 * est_p)
                            inferred_ps.append(self.rival_est_price[sid])
                    if inferred_ps:
                        blended = 0.7 * zone_avg + 0.3 * (sum(inferred_ps) / len(inferred_ps))
                        self.spy_zone_avg[z_id] = max(
                            self.lowest_supplier_price + 1.0, min(max_reasonable_p, blended)
                        )

            if z_id in self.zones and store_ids:
                self.zones[z_id]["storeIds"] = store_ids
            elif z_name and store_ids:
                for wz in self.zones.values():
                    if wz.get("name") == z_name:
                        wz["storeIds"] = store_ids

    def update_from_game_state(self, gs: dict, api: GameAPI):
        self.phase = gs.get("phase", self.phase)
        raw_tick = gs.get("tick")
        if raw_tick is not None:
            self.tick = int(raw_tick)

        for key, attr, cast in [
            ("playingTicks", "playing_ticks", int),
            ("maxContractDurationFraction", "max_contract_fraction", float),
            ("demandPerCustomer", "demand_per_customer", float),
            ("demandElasticityK", "elasticity_k", float),
            ("fulfillmentTarget", "fulfillment_target", float),
            ("fulfillmentRewardScale", "fulfillment_reward_scale", float),
            ("stockoutPenaltyScale", "stockout_penalty_scale", float),
            ("ratingDeltaScale", "rating_delta_scale", float),
            ("ratingFloor", "rating_floor", float),
            ("ratingCeiling", "rating_ceiling", float),
            ("contractCancelPenaltyPercent", "cancel_penalty_percent", float),
        ]:
            val = gs.get(key)
            if isinstance(val, (int, float)) and val > 0:
                setattr(self, attr, cast(val))

        self.reservation_price = self.elasticity_k * self.wholesale_avg
        self.auction_settings = gs.get("auctionSettings") or self.auction_settings
        if isinstance(gs.get("teamDisplayNames"), dict):
            self.team_display_names.update(gs["teamDisplayNames"])
        if isinstance(gs.get("leaderboard"), list):
            self.update_leaderboard(gs["leaderboard"])

        gs_zones = gs.get("zones", [])
        if gs_zones:
            valid_zids = {z.get("id") or z.get("zoneId") for z in gs_zones}
            for old_zid in list(self.zones.keys()):
                if old_zid not in valid_zids:
                    self.zones.pop(old_zid, None)
                    self.zone_stats.pop(old_zid, None)
                    self.spy_zone_avg.pop(old_zid, None)
        for z in gs_zones:
            z_id = z.get("id") or z.get("zoneId")
            store_ids = z.get("storeIds") or [s["id"] for s in z.get("stores", [])]
            self.zones[z_id] = {
                "id": z_id,
                "name": z.get("name", f"Zone-{z_id}"),
                "population": int(z.get("population", 0)),
                "storeIds": store_ids,
            }

        gs_stores = gs.get("stores", [])
        if gs_stores:
            valid_sids = {st.get("id") or st.get("storeId") for st in gs_stores}
            for old_sid in list(self.stores.keys()):
                if old_sid not in valid_sids:
                    self.stores.pop(old_sid, None)
                    self.store_value_score.pop(old_sid, None)
                    self.store_value_ranks.pop(old_sid, None)
        for st in gs_stores:
            sid = st.get("id") or st.get("storeId")
            if sid not in self.stores:
                if "name" in st and "shelfCapacity" in st:
                    detail = st
                else:
                    try:
                        detail = api.get_store(sid)
                    except Exception:
                        detail = st
                zone_names = [
                    z.get("name") if isinstance(z, dict) else z
                    for z in (detail.get("zones") or detail.get("zoneNames") or [])
                ]
                zone_names = [zn for zn in zone_names if zn]
                if not zone_names:
                    zone_names = [z["name"] for z in self.zones.values() if sid in z.get("storeIds", [])]
                self.stores[sid] = {
                    "id": sid,
                    "name": detail.get("name", f"Store-{sid}"),
                    "shelfCapacity": int(detail.get("shelfCapacity", 500)),
                    "owner": st.get("owner"),
                    "rating": float(st.get("rating", 3.0)),
                    "inventory": extract_inventory_qty(st.get("inventory", 0)),
                    "price": 0,
                    "zoneNames": zone_names,
                }
                if zone_names:
                    for z in self.zones.values():
                        if z.get("name") in zone_names and sid not in z["storeIds"]:
                            z["storeIds"].append(sid)
            else:
                self.stores[sid]["owner"] = st.get("owner", self.stores[sid]["owner"])
                self.stores[sid]["rating"] = float(st.get("rating", self.stores[sid]["rating"]))
                if "inventory" in st:
                    self.stores[sid]["inventory"] = extract_inventory_qty(st["inventory"])

    def compute_store_potentials(self):
        for sid, st in self.stores.items():
            potential_demand = 0.0
            for z in self.zones.values():
                if sid in z["storeIds"] and len(z["storeIds"]) > 0:
                    potential_demand += (z["population"] * self.demand_per_customer) / len(z["storeIds"])
            self.store_value_score[sid] = min(st["shelfCapacity"], potential_demand)

    def my_stores(self) -> list:
        return [s for s in self.stores.values() if s.get("owner") == self.team_name]
