use std::collections::HashMap;

use crate::models::{
    GameParams, RivalActivity, RivalContractEvent, RivalEstimate, Store, Zone, ZoneSpyInfo,
};

pub struct SpyEngine {
    pub prev_ratings: HashMap<i64, f64>,
    pub store_activity: HashMap<i64, RivalActivity>,
    pub rival_est_price: HashMap<i64, f64>,
    pub zone_avg: HashMap<i64, f64>,
    pub rivals: HashMap<String, RivalEstimate>,
    pub detected_contracts: Vec<RivalContractEvent>,
}

impl SpyEngine {
    pub fn new() -> Self {
        Self {
            prev_ratings: HashMap::new(),
            store_activity: HashMap::new(),
            rival_est_price: HashMap::new(),
            zone_avg: HashMap::new(),
            rivals: HashMap::new(),
            detected_contracts: Vec::new(),
        }
    }

    /// Update Spy 2.0 from leaderboard (`balance`, `score`, `totalRevenue`) and `zone-stats`.
    pub fn update(
        &mut self,
        tick: i32,
        my_team: &str,
        leaderboard: &[(String, i64, i64, i64)], // (team_name, balance, score, total_revenue)
        stores: &[Store],
        zones: &[Zone],
        params: &GameParams,
    ) -> (Vec<RivalEstimate>, Vec<ZoneSpyInfo>, Vec<(i64, RivalActivity)>) {
        let max_dur = ((params.playing_ticks as f64) * params.max_contract_fraction)
            .floor()
            .max(1.0) as i32;
        let refund_factor = (1.0 - params.cancel_penalty_percent / 100.0).max(0.1);

        let mut owned_stores_by_team: HashMap<String, Vec<&Store>> = HashMap::new();
        for st in stores {
            if let Some(owner) = &st.owner {
                owned_stores_by_team.entry(owner.clone()).or_default().push(st);
            }
        }

        // 1. Leaderboard fusion: detect new contracts & factorize 1-store revenues
        for (tname, bal, score, tot_rev) in leaderboard {
            let team_stores = owned_stores_by_team.get(tname).map(|v| v.as_slice()).unwrap_or(&[]);
            let stores_owned = team_stores.len() as i32;

            let entry = self.rivals.entry(tname.clone()).or_insert_with(|| RivalEstimate {
                team_name: tname.clone(),
                balance: *bal,
                score: *score,
                total_revenue: *tot_rev,
                prev_balance: *bal,
                prev_score: *score,
                prev_total_revenue: *tot_rev,
                stores_owned,
                inferred_price: None,
                inferred_units: None,
                expiry_waves: Vec::new(),
            });

            let prev_non_cash = entry.prev_score - entry.prev_balance;
            let curr_non_cash = *score - *bal;
            let delta_non_cash = curr_non_cash - prev_non_cash;
            let delta_rev = *tot_rev - entry.prev_total_revenue;

            // Detect new contract signed: non-cash assets jumped without matching revenue
            if tname != my_team && delta_non_cash > 200 && delta_rev == 0 {
                let est_cost = ((delta_non_cash as f64) / refund_factor).round() as i64;
                let est_end = (tick + max_dur).min(params.playing_ticks);
                entry.expiry_waves.push(est_end);
                entry.expiry_waves.retain(|&et| et > tick);
                self.detected_contracts.push(RivalContractEvent {
                    team_name: tname.clone(),
                    detected_tick: tick,
                    est_cost,
                    est_end_tick: est_end,
                });
            }

            // Factorize 1-store revenue: delta_rev = price * units_sold
            if team_stores.len() == 1 && delta_rev > 0 {
                let st = team_stores[0];
                let prev_r = self.prev_ratings.get(&st.id).copied().unwrap_or(st.rating);
                let d_r = st.rating - prev_r;
                if let Some((p, q)) = factorize_revenue(
                    delta_rev,
                    st.shelf_capacity,
                    params.lowest_supplier_price,
                    params.reservation_price,
                    d_r,
                    params,
                ) {
                    entry.inferred_price = Some(p);
                    entry.inferred_units = Some(q);
                    self.rival_est_price.insert(st.id, p as f64);
                }
            }

            entry.prev_balance = entry.balance;
            entry.prev_score = entry.score;
            entry.prev_total_revenue = entry.total_revenue;
            entry.balance = *bal;
            entry.score = *score;
            entry.total_revenue = *tot_rev;
            entry.stores_owned = stores_owned;
        }

        // 2. Classify store activity from zone-stats rating deltas
        let stockout_delta = -params.fulfillment_target * params.stockout_penalty_scale;
        let full_fill_delta = (1.0 - params.fulfillment_target) * params.fulfillment_reward_scale;
        let mut store_deltas: HashMap<i64, f64> = HashMap::new();
        let store_map: HashMap<i64, &Store> = stores.iter().map(|s| (s.id, s)).collect();

        for st in stores {
            if st.owner.is_none() {
                continue;
            }
            if let Some(&prev_r) = self.prev_ratings.get(&st.id) {
                let d = st.rating - prev_r;
                store_deltas.insert(st.id, d);
                let clamped = st.rating <= params.rating_floor + 1e-6
                    || st.rating >= params.rating_ceiling - 1e-6;
                if !clamped {
                    if (d - stockout_delta).abs() < 1e-5 {
                        self.store_activity.insert(st.id, RivalActivity::Empty);
                    } else if d.abs() < 1e-7 {
                        self.store_activity.insert(st.id, RivalActivity::Idle);
                    } else {
                        self.store_activity.insert(st.id, RivalActivity::Active);
                    }
                }
            }
            self.prev_ratings.insert(st.id, st.rating);
        }

        // 3. Reconstruct zone_avg from all active stores in each zone
        let default_avg = (params.reservation_price + (params.lowest_supplier_price as f64) * 1.1) * 0.5;
        let max_reasonable_p = params.reservation_price * 0.88;
        let min_reasonable_p = (params.lowest_supplier_price + 1) as f64;
        let mut zone_spy_out = Vec::with_capacity(zones.len());

        for z in zones {
            let mut active_sellers = 0i32;
            let mut empty_count = 0i32;
            let mut rival_rating_sum = 0.0f64;
            let mut known_prices: Vec<f64> = Vec::new();
            let mut active_deltas: Vec<(i64, f64)> = Vec::new();

            for &sid in &z.store_ids {
                if let Some(st) = store_map.get(&sid) {
                    if st.owner.is_none() {
                        continue;
                    }
                    let is_mine = st.owner.as_deref() == Some(my_team);
                    if !is_mine {
                        rival_rating_sum += st.rating;
                    }
                    match self.store_activity.get(&sid).copied().unwrap_or(RivalActivity::Active) {
                        RivalActivity::Empty => empty_count += 1,
                        RivalActivity::Idle => {}
                        RivalActivity::Active => {
                            active_sellers += 1;
                            if st.price > 0 {
                                known_prices.push(st.price as f64);
                            } else if let Some(&ep) = self.rival_est_price.get(&sid) {
                                known_prices.push(ep);
                            }
                            if let Some(&d) = store_deltas.get(&sid) {
                                if d.abs() < 0.03 {
                                    active_deltas.push((sid, d));
                                }
                            }
                        }
                    }
                }
            }

            let cur_avg = self.zone_avg.get(&z.id).copied().unwrap_or(default_avg);
            let mut new_avg = cur_avg;
            if !known_prices.is_empty() {
                let kp_avg = known_prices.iter().sum::<f64>() / (known_prices.len() as f64);
                new_avg = 0.5 * cur_avg + 0.5 * kp_avg;
            } else if !active_deltas.is_empty() && active_sellers >= 2 {
                // Infer from active stores' rating deltas around current zone_avg estimate
                let mut ests = Vec::new();
                for (sid, d) in active_deltas {
                    let price_adj = d - full_fill_delta;
                    let ratio = (price_adj / params.rating_delta_scale.max(1e-6)).clamp(-0.30, 0.30);
                    let est_p = cur_avg * (1.0 - ratio);
                    if est_p >= min_reasonable_p && est_p <= max_reasonable_p {
                        self.rival_est_price.insert(sid, est_p);
                        ests.push(est_p);
                    }
                }
                if !ests.is_empty() {
                    let mean_e = ests.iter().sum::<f64>() / (ests.len() as f64);
                    new_avg = 0.75 * cur_avg + 0.25 * mean_e;
                }
            }
            new_avg = new_avg.clamp(min_reasonable_p, max_reasonable_p);
            self.zone_avg.insert(z.id, new_avg);

            zone_spy_out.push(ZoneSpyInfo {
                zone_id: z.id,
                estimated_zone_avg: new_avg,
                active_sellers_count: active_sellers,
                empty_stores_count: empty_count,
                rival_rating_sum,
            });
        }

        let rivals_vec: Vec<RivalEstimate> = self.rivals.values().cloned().collect();
        let activity_vec: Vec<(i64, RivalActivity)> =
            self.store_activity.iter().map(|(&k, &v)| (k, v)).collect();

        (rivals_vec, zone_spy_out, activity_vec)
    }
}

fn factorize_revenue(
    delta_rev: i64,
    shelf_capacity: i64,
    min_sup_price: i64,
    reservation_price: f64,
    rating_delta: f64,
    params: &GameParams,
) -> Option<(i64, i64)> {
    let min_p = (min_sup_price + 1).max(1);
    let max_p = (reservation_price.floor() as i64).max(min_p);
    let mid_p = ((reservation_price + (min_sup_price as f64)) * 0.5).round() as i64;

    let mut best: Option<(i64, i64, i64)> = None; // (distance_to_mid, p, q)
    for p in min_p..=max_p {
        if delta_rev % p != 0 {
            continue;
        }
        let q = delta_rev / p;
        if q <= 0 || q > shelf_capacity * 2 {
            continue;
        }
        // Basic consistency with rating delta if negative stockout wasn't dominant
        if rating_delta > 0.004 && (p as f64) > reservation_price * 0.85 {
            continue;
        }
        let _ = params;
        let dist = (p - mid_p).abs();
        if best.map_or(true, |(bd, _, _)| dist < bd) {
            best = Some((dist, p, q));
        }
    }
    best.map(|(_, p, q)| (p, q))
}
