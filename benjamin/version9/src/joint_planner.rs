use rayon::prelude::*;
use std::collections::{BTreeSet, HashMap};
use std::time::Instant;

use crate::exact_sim::{allocate_stock_across_zones, contract_cancel_value, java_round};
use crate::models::{
    Contract, ContractStatus, GameParams, PlanResult, PlannedPriceAction, Store, WorldSnapshot,
    Zone, ZoneSpyInfo,
};

#[derive(Clone)]
struct JointNode {
    cash: i64,
    inventories: Vec<i64>,
    ratings: Vec<f64>,
    contracts: Vec<Contract>,
    first_prices: Vec<i64>,
    score: f64,
}

#[inline]
fn concave_rating_weight(rating: f64, ticks_left: i32, cash_survival: bool) -> f64 {
    if ticks_left <= 12 {
        return 0.0;
    }
    if cash_survival {
        return 0.15;
    }
    // Faster harvest taper above 3.85 so high-rating stores monetize margin instead of pricing at 30-31
    if rating < 2.5 {
        0.95
    } else if rating < 3.85 {
        0.55
    } else if rating < 4.25 {
        0.25
    } else if rating < 4.65 {
        0.08
    } else {
        0.0
    }
}

fn estimate_store_zone_demand(
    _store: &Store,
    rating: f64,
    zones: &[&Zone],
    zone_spy_map: &HashMap<i64, &ZoneSpyInfo>,
    params: &GameParams,
) -> (f64, Vec<(i64, f64, f64, i32)>) {
    // Returns (max_demand, [(zone_id, max_demand_z, zone_avg, active_sellers)])
    let mut total_max_dem = 0.0f64;
    let mut info = Vec::with_capacity(zones.len());
    let default_avg = (params.reservation_price + (params.lowest_supplier_price as f64) * 1.1) * 0.5;

    for z in zones {
        let spy = zone_spy_map.get(&z.id);
        let rival_r_sum = spy.map(|s| s.rival_rating_sum).unwrap_or_else(|| {
            ((z.store_ids.len().saturating_sub(1)) as f64) * 3.0
        });
        let sum_r = rival_r_sum + rating;
        let customers = if sum_r > 0.0 {
            java_round((z.population as f64) * (rating / sum_r)) as f64
        } else {
            0.0
        };
        let max_dem_z = java_round(customers * params.demand_per_customer) as f64;
        total_max_dem += max_dem_z;
        let z_avg = spy.map(|s| s.estimated_zone_avg).unwrap_or(default_avg);
        let active_sellers = spy.map(|s| s.active_sellers_count).unwrap_or(z.store_ids.len() as i32);
        info.push((z.id, max_dem_z, z_avg, active_sellers));
    }

    (total_max_dem, info)
}

fn build_price_candidates(
    store: &Store,
    available_stock: i64,
    rating: f64,
    zones: &[&Zone],
    zone_spy_map: &HashMap<i64, &ZoneSpyInfo>,
    params: &GameParams,
    ticks_left: i32,
) -> Vec<i64> {
    let res_p = params.reservation_price;
    let ceil_r = res_p.ceil() as i64;
    if available_stock <= 0 {
        // Park at ceil(R) when shelf+deliveries == 0 -> willingDemand == 0 -> zero stockout penalty!
        return vec![ceil_r.max(1)];
    }
    let mut min_p = if ticks_left > 12 {
        (params.lowest_supplier_price + 2).max(1)
    } else {
        (params.lowest_supplier_price + 1).max(1)
    };
    let max_p = (ceil_r - 1).max(min_p);

    let (max_dem, z_info) = estimate_store_zone_demand(store, rating, zones, zone_spy_map, params);
    // Avoid suicidal prices below physical shelf clearing price in mid-game (prevents R4 128 stockouts at p=30)
    if ticks_left > 12 && max_dem > (store.shelf_capacity as f64) && store.shelf_capacity > 0 {
        let p_shelf_floor = (res_p * (1.0 - (store.shelf_capacity as f64) / max_dem).max(0.0)).round() as i64;
        min_p = min_p.max((p_shelf_floor - 1).min(max_p));
    }
    let mut cands = BTreeSet::new();

    // Grid step=2 between min_p and max_p
    let mut p = min_p;
    while p <= max_p {
        cands.insert(p);
        p += 2;
    }
    cands.insert(max_p);

    // Analytical clearing price to empty available stock without stockout penalty
    if max_dem > 0.0 && available_stock > 0 {
        let p_clear = (res_p * (1.0 - (available_stock as f64) / max_dem).max(0.0)).floor() as i64;
        for offset in -1..=2 {
            cands.insert((p_clear + offset).clamp(min_p, max_p));
        }
    }

    // Zone-average relative pricing (accumulation vs margin harvesting)
    let avg_z: f64 = if !z_info.is_empty() {
        z_info.iter().map(|x| x.2).sum::<f64>() / (z_info.len() as f64)
    } else {
        (res_p + (params.lowest_supplier_price as f64)) * 0.5
    };
    let avg_i = avg_z.round() as i64;
    for off in [-2, -1, 0, 3, 6] {
        cands.insert((avg_i + off).clamp(min_p, max_p));
    }

    // Margin-harvesting points for high rating / monopoly zones
    cands.insert(((res_p * 0.65).round() as i64).clamp(min_p, max_p));
    cands.insert(((res_p * 0.75).round() as i64).clamp(min_p, max_p));

    // Include ceil(R) (stop selling) for liquidation
    if ticks_left <= 12 {
        cands.insert(ceil_r.max(1));
    }

    cands.into_iter().collect()
}

fn simulate_my_store_one_tick(
    store: &Store,
    inv_start: i64,
    rating_start: f64,
    price: i64,
    contracts: &[Contract],
    next_tick: i32,
    zones: &[&Zone],
    zone_spy_map: &HashMap<i64, &ZoneSpyInfo>,
    params: &GameParams,
) -> (i64, i64, f64, f64) {
    // Returns (revenue, inv_end, new_rating, rating_gain_customers_factor)
    let mut inv = inv_start;
    for c in contracts {
        if c.store_id == store.id && c.status == ContractStatus::ACTIVE {
            let start = c.start_tick.unwrap_or(next_tick);
            if start < next_tick && next_tick <= c.end_tick {
                inv = (inv + c.quantity_per_tick).min(store.shelf_capacity);
            }
        }
    }

    let res_p = params.reservation_price;
    let (_, z_info) = estimate_store_zone_demand(store, rating_start, zones, zone_spy_map, params);

    let mut zone_demands: Vec<(i64, i64)> = Vec::with_capacity(z_info.len());
    for &(zid, max_dem_z, _, _) in &z_info {
        let willing = if price <= 0 || (price as f64) >= res_p || res_p <= 0.0 {
            0
        } else {
            java_round(max_dem_z * (1.0 - (price as f64) / res_p).max(0.0)).max(0)
        };
        zone_demands.push((zid, willing));
    }

    let alloc = allocate_stock_across_zones(inv, &zone_demands);
    let mut total_willing = 0i64;
    let mut total_sold = 0i64;
    let mut weighted_price_delta_sum = 0.0f64;

    for (idx, &(zid, willing)) in zone_demands.iter().enumerate() {
        total_willing += willing;
        let avail_z = *alloc.get(&zid).unwrap_or(&0);
        let sold_z = willing.min(avail_z);
        if sold_z > 0 {
            total_sold += sold_z;
            inv -= sold_z;
            let (_, _, z_avg, active_sellers) = z_info[idx];
            // Local monopoly bonus: if Spy 2.0 says active_sellers <= 1, priceAdjustment == 0!
            if active_sellers >= 2 && z_avg > 0.0 {
                let local_delta = ((z_avg - (price as f64)) / z_avg) * params.rating_delta_scale;
                weighted_price_delta_sum += (sold_z as f64) * local_delta;
            }
        }
    }

    let rev = price.max(0) * total_sold;
    let fulfillment_adj = if total_willing > 0 {
        let gap = ((total_sold as f64) / (total_willing as f64)) - params.fulfillment_target;
        let scale = if gap >= 0.0 {
            params.fulfillment_reward_scale
        } else {
            params.stockout_penalty_scale
        };
        gap * scale
    } else {
        0.0
    };
    let price_adj = if total_sold > 0 {
        weighted_price_delta_sum / (total_sold as f64)
    } else {
        0.0
    };
    let new_rating = (rating_start + fulfillment_adj + price_adj)
        .clamp(params.rating_floor, params.rating_ceiling);

    // Compute marginal customer value per rating point
    let mut customers_per_rating = 0.0f64;
    for z in zones {
        let r_sum = zone_spy_map
            .get(&z.id)
            .map(|s| s.rival_rating_sum)
            .unwrap_or(((z.store_ids.len().saturating_sub(1)) as f64) * 3.0);
        let tot = r_sum + new_rating;
        if tot > 0.0 {
            customers_per_rating += (z.population as f64) * r_sum / (tot * tot);
        }
    }

    (rev, inv, new_rating, customers_per_rating)
}

/// Parallel Anytime Joint Multi-Store Price Beam Search.
pub fn solve_joint_plan(
    world: &WorldSnapshot,
    time_budget_ms: f64,
    horizon: usize,
    beam_width: usize,
) -> PlanResult {
    let t_start = Instant::now();
    let my_stores: Vec<&Store> = world
        .stores
        .iter()
        .filter(|s| s.owner.as_deref() == Some(&world.team_name))
        .collect();

    if my_stores.is_empty() {
        return PlanResult {
            prices: Vec::new(),
            contracts: Vec::new(),
            objective_score: 0.0,
            nodes_evaluated: 0,
            elapsed_ms: t_start.elapsed().as_secs_f64() * 1000.0,
        };
    }

    let ticks_left = (world.params.playing_ticks - world.tick).max(1);
    let max_depth = horizon.min(ticks_left as usize).max(1);
    let cash_survival = world.balance < 15_000 && world.tick <= 20;

    let zone_by_id: HashMap<i64, &Zone> = world.zones.iter().map(|z| (z.id, z)).collect();
    let zone_spy_map: HashMap<i64, &ZoneSpyInfo> =
        world.zone_spy.iter().map(|s| (s.zone_id, s)).collect();

    let zones_by_store: Vec<Vec<&Zone>> = my_stores
        .iter()
        .map(|st| st.zone_ids.iter().filter_map(|zid| zone_by_id.get(zid).copied()).collect())
        .collect();

    let init_invs: Vec<i64> = my_stores.iter().map(|s| s.inventory).collect();
    let init_rats: Vec<f64> = my_stores.iter().map(|s| s.rating).collect();

    // Endgame exact liquidation clearing (ticks_left <= 12): sell all remaining shelf + incoming deliveries
    // at highest profitable price instead of leaving 250+ unsold units valued at wholesale at tick 499!
    if ticks_left <= 12 {
        let res_p = world.params.reservation_price;
        let ceil_r = (res_p.ceil() as i64).max(1);
        let min_liq_p = (world.params.lowest_supplier_price + 1).max(1);
        let max_liq_p = (ceil_r - 1).max(min_liq_p);
        let mut end_prices = Vec::with_capacity(my_stores.len());
        for (si, st) in my_stores.iter().enumerate() {
            let mut rem_deliv = 0i64;
            for t in (world.tick + 1)..=world.params.playing_ticks {
                for c in &world.contracts {
                    if c.store_id == st.id
                        && c.status == ContractStatus::ACTIVE
                        && c.start_tick.unwrap_or(t) < t
                        && c.end_tick >= t
                    {
                        rem_deliv += c.quantity_per_tick;
                    }
                }
            }
            let total_avail = init_invs[si] + rem_deliv;
            let next_deliv: i64 = world
                .contracts
                .iter()
                .filter(|c| {
                    c.store_id == st.id
                        && c.status == ContractStatus::ACTIVE
                        && c.start_tick.unwrap_or(world.tick + 1) < world.tick + 1
                        && c.end_tick >= world.tick + 1
                })
                .map(|c| c.quantity_per_tick)
                .sum();
            let avail_now = (init_invs[si] + next_deliv).min(st.shelf_capacity);
            if avail_now <= 0 {
                end_prices.push(PlannedPriceAction { store_id: st.id, price: ceil_r });
                continue;
            }
            let (max_dem, _) = estimate_store_zone_demand(st, init_rats[si], &zones_by_store[si], &zone_spy_map, &world.params);
            let mut best_p = max_liq_p;
            let mut best_val = -1.0f64;
            let inv_salvage = world.params.lowest_supplier_price as f64;
            for p in min_liq_p..=max_liq_p {
                let willing_per_tick = java_round(max_dem * (1.0 - (p as f64) / res_p).max(0.0)).max(0);
                let total_sold = total_avail.min(willing_per_tick * (ticks_left as i64));
                let leftover = (total_avail - total_sold).max(0);
                let val = (total_sold as f64) * (p as f64) + (leftover as f64) * inv_salvage;
                if val > best_val {
                    best_val = val;
                    best_p = p;
                }
            }
            end_prices.push(PlannedPriceAction { store_id: st.id, price: best_p });
        }
        return PlanResult {
            prices: end_prices,
            contracts: Vec::new(),
            objective_score: 0.0,
            nodes_evaluated: my_stores.len(),
            elapsed_ms: t_start.elapsed().as_secs_f64() * 1000.0,
        };
    }

    // Precompute capacity-bound flag per store: extra rating has 0 value when max_dem(p_mid) > shelf_capacity!
    let p_mid_ref = 0.5 * (world.params.reservation_price + (world.params.lowest_supplier_price as f64));
    let is_cap_bound: Vec<bool> = my_stores
        .iter()
        .enumerate()
        .map(|(si, st)| {
            let (md, _) = estimate_store_zone_demand(st, init_rats[si], &zones_by_store[si], &zone_spy_map, &world.params);
            let dem_mid = md * (1.0 - p_mid_ref / world.params.reservation_price.max(1.0)).max(0.0);
            dem_mid > (st.shelf_capacity as f64)
        })
        .collect();

    let mut nodes_evaluated = 0usize;
    let contracts = &world.contracts;
    let cash = world.balance;
    let ref_margin = ((world.params.reservation_price - (world.params.lowest_supplier_price as f64) * 1.1) * 0.45).max(3.0);

    // Depth 0: jointly branch over per-store price candidates
    let mut top_prices_per_store: Vec<Vec<i64>> = Vec::with_capacity(my_stores.len());
    for (si, st) in my_stores.iter().enumerate() {
        let deliv: i64 = contracts
            .iter()
            .filter(|c| {
                c.store_id == st.id
                    && c.status == ContractStatus::ACTIVE
                    && c.start_tick.unwrap_or(world.tick + 1) < world.tick + 1
                    && c.end_tick >= world.tick + 1
            })
            .map(|c| c.quantity_per_tick)
            .sum();
        let avail = (init_invs[si] + deliv).min(st.shelf_capacity);
        let cands = build_price_candidates(
            st,
            avail,
            init_rats[si],
            &zones_by_store[si],
            &zone_spy_map,
            &world.params,
            ticks_left,
        );
        let mut scored_p: Vec<(f64, i64)> = cands
            .into_iter()
            .map(|p| {
                let (rev, inv_e, new_r, cpr) = simulate_my_store_one_tick(
                    st,
                    init_invs[si],
                    init_rats[si],
                    p,
                    contracts,
                    world.tick + 1,
                    &zones_by_store[si],
                    &zone_spy_map,
                    &world.params,
                );
                let tv = if !is_cap_bound[si] && (p as f64) >= (world.params.lowest_supplier_price as f64) * 1.10 + 2.0 {
                    let r_w = concave_rating_weight(init_rats[si], ticks_left, cash_survival);
                    let to_cap = ((5.0 - init_rats[si]).max(0.0) / 0.008).min(75.0);
                    let eff_h = ((ticks_left - 1).max(0) as f64).min(to_cap);
                    (new_r - init_rats[si]) * cpr * world.params.demand_per_customer * ref_margin * eff_h * r_w
                } else {
                    0.0
                };
                let inv_v = (inv_e * world.params.lowest_supplier_price) as f64;
                (rev as f64 + inv_v + tv, p)
            })
            .collect();
        scored_p.sort_by(|a, b| b.0.partial_cmp(&a.0).unwrap_or(std::cmp::Ordering::Equal));
        let take_n = match my_stores.len() {
            1 => 14,
            2 => 7,
            3 => 4,
            _ => 3,
        };
        top_prices_per_store.push(scored_p.into_iter().take(take_n).map(|x| x.1).collect());
    }

    let mut price_combos: Vec<Vec<i64>> = vec![Vec::new()];
    for plist in &top_prices_per_store {
        let mut next_combos = Vec::with_capacity(price_combos.len() * plist.len());
        for combo in &price_combos {
            for &p in plist {
                let mut c = combo.clone();
                c.push(p);
                next_combos.push(c);
                if next_combos.len() >= 192 {
                    break;
                }
            }
            if next_combos.len() >= 192 {
                break;
            }
        }
        price_combos = next_combos;
    }

    let mut root_branches: Vec<JointNode> = Vec::with_capacity(price_combos.len());
    for p_vec in price_combos {
        let mut sim_cash = cash;
        let mut next_invs = Vec::with_capacity(my_stores.len());
        let mut next_rats = Vec::with_capacity(my_stores.len());
        let mut tv_sum = 0.0f64;

        for (si, st) in my_stores.iter().enumerate() {
            let (rev, inv_e, new_r, cpr) = simulate_my_store_one_tick(
                st,
                init_invs[si],
                init_rats[si],
                p_vec[si],
                contracts,
                world.tick + 1,
                &zones_by_store[si],
                &zone_spy_map,
                &world.params,
            );
            sim_cash += rev;
            next_invs.push(inv_e);
            next_rats.push(new_r);
            if !is_cap_bound[si] && (p_vec[si] as f64) >= (world.params.lowest_supplier_price as f64) * 1.10 + 2.0 {
                let r_w = concave_rating_weight(init_rats[si], ticks_left, cash_survival);
                let to_cap = ((5.0 - init_rats[si]).max(0.0) / 0.008).min(75.0);
                let eff_h = ((ticks_left - 1).max(0) as f64).min(to_cap);
                tv_sum += (new_r - init_rats[si]) * cpr * world.params.demand_per_customer * ref_margin * eff_h * r_w;
            }
        }
        nodes_evaluated += 1;

        let inv_unit_val = if ticks_left <= 12 {
            ((world.params.lowest_supplier_price as f64) * 0.85).round() as i64
        } else {
            world.params.lowest_supplier_price
        };
        let inv_val: i64 = next_invs.iter().map(|&iv| iv * inv_unit_val).sum();
        let c_val: i64 = contracts
            .iter()
            .filter(|c| matches!(c.status, ContractStatus::ACTIVE | ContractStatus::QUEUED))
            .map(|c| contract_cancel_value(c, world.tick + 1, world.params.cancel_penalty_percent))
            .sum();

        root_branches.push(JointNode {
            cash: sim_cash,
            inventories: next_invs,
            ratings: next_rats,
            contracts: contracts.clone(),
            first_prices: p_vec,
            score: ((sim_cash + inv_val + c_val) as f64) + tv_sum,
        });
    }

    root_branches.sort_by(|a, b| b.score.partial_cmp(&a.score).unwrap_or(std::cmp::Ordering::Equal));
    let mut beam: Vec<JointNode> = root_branches.into_iter().take(beam_width).collect();

    // Anytime deeper beam expansion (depths 1 .. max_depth) respecting strict time_budget_ms
    let budget_limit = (time_budget_ms * 0.88).max(5.0);
    for depth in 1..max_depth {
        if t_start.elapsed().as_secs_f64() * 1000.0 >= budget_limit || beam.is_empty() {
            break;
        }
        let next_tick = world.tick + 1 + (depth as i32);
        let rem_ticks = (world.params.playing_ticks - next_tick + 1).max(0);

        let expanded: Vec<JointNode> = beam
            .par_iter()
            .flat_map(|node| {
                let mut local_out = Vec::new();
                // Early exit inside rayon worker if budget exceeded
                if t_start.elapsed().as_secs_f64() * 1000.0 >= budget_limit {
                    return local_out;
                }
                let mut top_ps: Vec<Vec<i64>> = Vec::with_capacity(my_stores.len());
                for (si, st) in my_stores.iter().enumerate() {
                    let deliv: i64 = node
                        .contracts
                        .iter()
                        .filter(|c| {
                            c.store_id == st.id
                                && c.status == ContractStatus::ACTIVE
                                && c.start_tick.unwrap_or(next_tick) < next_tick
                                && c.end_tick >= next_tick
                        })
                        .map(|c| c.quantity_per_tick)
                        .sum();
                    let avail = (node.inventories[si] + deliv).min(st.shelf_capacity);
                    let mut cands = build_price_candidates(
                        st,
                        avail,
                        node.ratings[si],
                        &zones_by_store[si],
                        &zone_spy_map,
                        &world.params,
                        rem_ticks,
                    );
                    let deep_cap = match my_stores.len() {
                        1..=2 => 4,
                        3 => 3,
                        _ => 2,
                    };
                    if cands.len() > deep_cap {
                        // Keep key representative candidates for deep rollout speed
                        let mut picked = if deep_cap >= 3 {
                            vec![cands[0], cands[cands.len() / 2], cands[cands.len() - 1]]
                        } else {
                            vec![cands[0], cands[cands.len() - 1]]
                        };
                        if let Some(&prev_p) = node.first_prices.get(si) {
                            picked.push(prev_p);
                        }
                        picked.sort_unstable();
                        picked.dedup();
                        picked.truncate(deep_cap);
                        cands = picked;
                    }
                    top_ps.push(cands);
                }

                let mut combos: Vec<Vec<i64>> = vec![Vec::new()];
                for plist in &top_ps {
                    let mut nxt = Vec::with_capacity(combos.len() * plist.len());
                    for cb in &combos {
                        for &p in plist {
                            let mut v = cb.clone();
                            v.push(p);
                            nxt.push(v);
                            if nxt.len() >= 48 {
                                break;
                            }
                        }
                        if nxt.len() >= 48 {
                            break;
                        }
                    }
                    combos = nxt;
                }

                for p_vec in combos {
                    if t_start.elapsed().as_secs_f64() * 1000.0 >= budget_limit {
                        break;
                    }
                    let mut sim_cash = node.cash;
                    let mut next_invs = Vec::with_capacity(my_stores.len());
                    let mut next_rats = Vec::with_capacity(my_stores.len());
                    let mut tv_sum = 0.0f64;

                    let ref_margin = ((world.params.reservation_price - (world.params.lowest_supplier_price as f64) * 1.1) * 0.45).max(3.0);
                    for (si, st) in my_stores.iter().enumerate() {
                        let (rev, inv_e, new_r, cpr) = simulate_my_store_one_tick(
                            st,
                            node.inventories[si],
                            node.ratings[si],
                            p_vec[si],
                            &node.contracts,
                            next_tick,
                            &zones_by_store[si],
                            &zone_spy_map,
                            &world.params,
                        );
                        sim_cash += rev;
                        next_invs.push(inv_e);
                        next_rats.push(new_r);
                        if !is_cap_bound[si] && (p_vec[si] as f64) >= (world.params.lowest_supplier_price as f64) * 1.10 + 2.0 {
                            let r_w = concave_rating_weight(node.ratings[si], rem_ticks, cash_survival);
                            let to_cap = ((5.0 - node.ratings[si]).max(0.0) / 0.008).min(75.0);
                            let eff_h = ((rem_ticks - 1).max(0) as f64).min(to_cap);
                            tv_sum += (new_r - init_rats[si]) * cpr * world.params.demand_per_customer * ref_margin * eff_h * r_w;
                        }
                    }
                    let inv_unit_val = if ticks_left <= 12 {
                        ((world.params.lowest_supplier_price as f64) * 0.85).round() as i64
                    } else {
                        world.params.lowest_supplier_price
                    };
                    let inv_val: i64 = next_invs.iter().map(|&iv| iv * inv_unit_val).sum();
                    let c_val: i64 = node
                        .contracts
                        .iter()
                        .filter(|c| matches!(c.status, ContractStatus::ACTIVE | ContractStatus::QUEUED))
                        .map(|c| {
                            if c.id < 0 {
                                let rem = (c.end_tick - next_tick).max(0) as i64;
                                c.offered_price * c.quantity_per_tick * rem
                            } else {
                                contract_cancel_value(c, next_tick, world.params.cancel_penalty_percent)
                            }
                        })
                        .sum();

                    local_out.push(JointNode {
                        cash: sim_cash,
                        inventories: next_invs,
                        ratings: next_rats,
                        contracts: node.contracts.clone(),
                        first_prices: node.first_prices.clone(),
                        score: ((sim_cash + inv_val + c_val) as f64) + tv_sum,
                    });
                }
                local_out
            })
            .collect();

        if !expanded.is_empty() {
            nodes_evaluated += expanded.len();
            let mut sorted = expanded;
            sorted.sort_by(|a, b| b.score.partial_cmp(&a.score).unwrap_or(std::cmp::Ordering::Equal));
            beam = sorted.into_iter().take(beam_width).collect();
        }
    }

    let best = beam.into_iter().next();
    let (prices, objective_score) = match best {
        Some(b) => {
            let ps = my_stores
                .iter()
                .enumerate()
                .map(|(i, st)| PlannedPriceAction {
                    store_id: st.id,
                    price: b.first_prices[i],
                })
                .collect();
            (ps, b.score)
        }
        None => {
            let fallback_p = ((world.params.reservation_price * 0.5).round() as i64).max(1);
            let ps = my_stores
                .iter()
                .map(|st| PlannedPriceAction {
                    store_id: st.id,
                    price: fallback_p,
                })
                .collect();
            (ps, 0.0)
        }
    };

    PlanResult {
        prices,
        contracts: Vec::new(),
        objective_score,
        nodes_evaluated,
        elapsed_ms: t_start.elapsed().as_secs_f64() * 1000.0,
    }
}
