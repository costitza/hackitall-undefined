use rayon::prelude::*;
use std::collections::{HashMap, HashSet};

use crate::models::{AuctionDecision, AuctionLot, WorldSnapshot};

/// Fast deterministic SplitMix64 PRNG for zero-overhead parallel Monte Carlo rollouts.
struct FastRng(u64);

impl FastRng {
    #[inline]
    fn next_u64(&mut self) -> u64 {
        self.0 = self.0.wrapping_add(0x9e3779b97f4a7c15);
        let mut z = self.0;
        z = (z ^ (z >> 30)).wrapping_mul(0xbf58476d1ce4e5b9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94d049bb133111eb);
        z ^ (z >> 31)
    }

    #[inline]
    fn next_f64(&mut self) -> f64 {
        ((self.next_u64() >> 11) as f64) * (1.0 / ((1u64 << 53) as f64))
    }

    #[inline]
    fn gen_range(&mut self, upper: usize) -> usize {
        if upper <= 1 {
            return 0;
        }
        (self.next_u64() as usize) % upper
    }
}

/// Compute real NPV for every store on the map accounting for zone share, cannibalization, and shelfCapacity.
pub fn compute_store_npvs(
    world: &WorldSnapshot,
    owned_or_leading_ids: &HashSet<i64>,
) -> HashMap<i64, f64> {
    let mut owned_per_zone: HashMap<i64, usize> = HashMap::new();
    for z in &world.zones {
        let cnt = z.store_ids.iter().filter(|id| owned_or_leading_ids.contains(id)).count();
        if cnt > 0 {
            owned_per_zone.insert(z.id, cnt);
        }
    }

    let zone_by_id: HashMap<i64, &crate::models::Zone> =
        world.zones.iter().map(|z| (z.id, z)).collect();
    let est_unit_margin = ((world.params.reservation_price - world.params.wholesale_avg) * 0.30).max(2.0);
    let t_ticks = (world.params.playing_ticks.max(100)) as f64;

    let mut npvs = HashMap::with_capacity(world.stores.len());
    for st in &world.stores {
        let mut raw_demand = 0.0f64;
        for &zid in &st.zone_ids {
            if let Some(z) = zone_by_id.get(&zid) {
                let n_m = z.store_ids.len().max(1) as f64;
                let mut share = ((z.population as f64) * world.params.demand_per_customer) / n_m;
                if let Some(&k) = owned_per_zone.get(&zid) {
                    if !owned_or_leading_ids.contains(&st.id) {
                        share *= if k == 1 { 0.55 } else { 0.35 };
                    }
                }
                raw_demand += share;
            }
        }
        if raw_demand <= 0.0 {
            raw_demand = (st.shelf_capacity as f64) * 0.5;
        }
        let eff_flow = raw_demand.min(st.shelf_capacity as f64);
        // Economic NPV scaled for auction market clearing (approx 4% of gross 500-tick revenue margin)
        let npv = eff_flow * est_unit_margin * t_ticks * 0.04;
        npvs.insert(st.id, npv.max(1_000.0));
    }
    npvs
}

/// Parallel Monte Carlo Optimal Stopping Solver for Auction Bidding (N=8,000 rollouts).
pub fn solve_auction_mc(
    world: &WorldSnapshot,
    open_auctions: &[AuctionLot],
    observed_market_ratio: f64,
    max_stores_per_team: i32,
    rtt_p90_ms: f64,
    now_ms: i64,
    cap_mult: f64,
) -> Option<AuctionDecision> {
    if open_auctions.is_empty() {
        return None;
    }

    let owned_count = world
        .stores
        .iter()
        .filter(|s| s.owner.as_deref() == Some(&world.team_name))
        .count() as i32;

    let mut leading_count = 0i32;
    let mut committed = 0i64;
    let mut owned_or_leading: HashSet<i64> = world
        .stores
        .iter()
        .filter(|s| s.owner.as_deref() == Some(&world.team_name))
        .map(|s| s.id)
        .collect();

    for auc in open_auctions {
        if auc.current_leader.as_deref() == Some(&world.team_name) {
            leading_count += 1;
            committed += auc.current_high_bid;
            owned_or_leading.insert(auc.store_id);
        }
    }

    let slots_left = max_stores_per_team - owned_count - leading_count;
    if slots_left <= 0 {
        return None;
    }

    let have_one = (owned_count + leading_count) >= 1;
    let working_reserve = if have_one { 8_000 } else { 18_000.min((world.balance as f64 * 0.20) as i64) };
    let cash_avail = (world.balance - committed - working_reserve).max(0);
    if cash_avail <= 0 {
        return None;
    }

    // Rival cash cap: never exceed max_rival_cash_with_free_slots + 1
    let mut owned_by_rival: HashMap<&str, i32> = HashMap::new();
    for st in &world.stores {
        if let Some(ref own) = st.owner {
            *owned_by_rival.entry(own.as_str()).or_insert(0) += 1;
        }
    }
    let max_rival_cash = world
        .rivals
        .iter()
        .filter(|r| r.team_name != world.team_name)
        .filter(|r| owned_by_rival.get(r.team_name.as_str()).copied().unwrap_or(0) < max_stores_per_team)
        .map(|r| r.balance)
        .max();

    let npvs = compute_store_npvs(world, &owned_or_leading);

    let unowned_stores: Vec<&crate::models::Store> =
        world.stores.iter().filter(|s| s.owner.is_none()).collect();
    let unowned_count = unowned_stores.len() as i32;
    let total_stores = world.stores.len().max(1) as f64;
    let elapsed_frac = 1.0 - ((unowned_count as f64) / total_stores);
    let anti_dnq = (owned_count + leading_count == 0) && (unowned_count <= 6);

    // Quality filter for Slot 1 so we don't waste Slot 1 on mediocre early lots
    let mut sorted_rem_npvs: Vec<f64> = unowned_stores
        .iter()
        .map(|s| npvs.get(&s.id).copied().unwrap_or(10_000.0))
        .collect();
    sorted_rem_npvs.sort_by(|a, b| b.partial_cmp(a).unwrap_or(std::cmp::Ordering::Equal));
    let slot1_frac = if elapsed_frac < 0.40 { 0.20 } else { 0.35 };
    let slot1_cut = if !sorted_rem_npvs.is_empty() {
        let idx = ((sorted_rem_npvs.len() as f64 * slot1_frac).ceil() as usize)
            .saturating_sub(1)
            .min(sorted_rem_npvs.len() - 1);
        sorted_rem_npvs[idx]
    } else {
        0.0
    };

    // Pick the soonest closing lot we are not already leading
    let mut candidates: Vec<&AuctionLot> = open_auctions
        .iter()
        .filter(|a| a.current_leader.as_deref() != Some(&world.team_name))
        .collect();
    candidates.sort_by_key(|a| a.ends_at_epoch_ms);

    let lot = *candidates.first()?;
    let lot_npv = npvs.get(&lot.store_id).copied().unwrap_or(15_000.0);

    // Skip weak Slot 1 lots early unless anti-DNQ
    if !have_one && !anti_dnq && unowned_count > 10 && lot_npv < slot1_cut {
        return None;
    }

    let remaining_npvs: Vec<f64> = unowned_stores
        .iter()
        .filter(|s| s.id != lot.store_id)
        .map(|s| npvs.get(&s.id).copied().unwrap_or(10_000.0))
        .collect();

    let rival_budgets: Vec<f64> = world
        .rivals
        .iter()
        .filter(|r| r.team_name != world.team_name)
        .filter(|r| owned_by_rival.get(r.team_name.as_str()).copied().unwrap_or(0) < max_stores_per_team)
        .map(|r| r.balance as f64)
        .collect();

    let m_ratio = observed_market_ratio.clamp(0.25, 1.15);
    let num_rollouts = 8_000usize;

    // Parallel Monte Carlo rollouts evaluating expected continuation value EV(wait)
    let ev_wait_sum: f64 = (0..num_rollouts)
        .into_par_iter()
        .map(|seed_idx| {
            let mut rng = FastRng((seed_idx as u64 + 1).wrapping_mul(6364136223846793005));
            if remaining_npvs.is_empty() {
                return 0.0;
            }
            let sample_k = remaining_npvs.len().min(12);
            let mut best_surplus = 0.0f64;
            let mut second_surplus = 0.0f64;
            let mut avail_c = cash_avail as f64;

            for _ in 0..sample_k {
                let idx = rng.gen_range(remaining_npvs.len());
                let v = remaining_npvs[idx];
                let noise = 0.78 + 0.44 * rng.next_f64();
                let mut clear_p = v * m_ratio * noise;
                if !rival_budgets.is_empty() {
                    let rb = rival_budgets[rng.gen_range(rival_budgets.len())];
                    clear_p = clear_p.min(rb);
                }
                if clear_p <= avail_c && v > clear_p {
                    let surplus = v - clear_p;
                    if surplus > best_surplus {
                        second_surplus = best_surplus;
                        best_surplus = surplus;
                        if slots_left == 1 {
                            avail_c -= clear_p;
                        }
                    } else if surplus > second_surplus {
                        second_surplus = surplus;
                    }
                }
            }
            if slots_left >= 2 {
                best_surplus + 0.5 * second_surplus
            } else {
                best_surplus
            }
        })
        .sum();

    let ev_wait = ev_wait_sum / (num_rollouts as f64);

    // Optimal stopping threshold: strong option preservation for Slot 1, agile for Slot 2
    let option_discount = if have_one { 0.45 } else { 0.85 };
    let mut b_max = if !have_one && !anti_dnq && unowned_count > 10 && lot_npv >= slot1_cut {
        // For top-tier Slot 1 targets, allow bidding up to full auction budget (82k * cap_mult)
        let mc_cap = ((lot_npv - ev_wait * 0.25) * cap_mult).round() as i64;
        mc_cap.max(((82_000.0 * cap_mult) as i64).min(cash_avail))
    } else {
        ((lot_npv - ev_wait * option_discount) * cap_mult).round() as i64
    };
    if have_one && elapsed_frac < 0.25 && unowned_count > 10 {
        b_max = b_max.min(8_000);
    }
    b_max = b_max.min(cash_avail);

    if anti_dnq {
        b_max = b_max.max(((world.balance - committed) as f64 * 0.65).round() as i64);
    }
    if let Some(rc) = max_rival_cash {
        if rc > 0 {
            b_max = b_max.min(rc + 1);
        }
    }
    b_max = b_max.min(world.balance - committed).max(0);

    let high = lot.current_high_bid;
    let ms_rem = (lot.ends_at_epoch_ms - now_ms) as f64;
    let snipe_trigger_ms = 140.0 + rtt_p90_ms;
    let step = ((b_max as f64) * 0.04).round().clamp(150.0, 800.0) as i64;

    let offer_bid = if ms_rem <= snipe_trigger_ms {
        let headroom = (b_max - high).max(0) as f64;
        let jump = if anti_dnq || (!have_one && b_max >= 50_000) {
            (headroom * 0.85).max((high as f64) * 0.40).max(2500.0)
        } else {
            (headroom * 0.65).max((high as f64) * 0.30).max(1200.0)
        } as i64;
        (high + jump.max(step)).min(b_max)
    } else {
        (high + step).max((b_max as f64 * 0.25) as i64).min(b_max)
    };

    let should_bid_now = offer_bid > high && ms_rem >= (rtt_p90_ms + 10.0) && ms_rem <= 3500.0;
    let ev_buy_now = lot_npv - (offer_bid as f64);

    Some(AuctionDecision {
        round_id: lot.round_id,
        max_bid: b_max,
        offer_bid,
        ev_buy_now,
        ev_wait,
        npv_estimate: lot_npv,
        anti_dnq,
        should_bid_now,
    })
}
