use std::collections::HashMap;

use crate::models::{Contract, ContractStatus, GameParams, Store, Supplier, Zone};

#[inline]
pub fn java_round(x: f64) -> i64 {
    if x >= 0.0 {
        (x + 0.5).floor() as i64
    } else {
        (x - 0.5).ceil() as i64
    }
}

/// Split shared store inventory across zones proportional to willingDemand.
/// Whole units first, leftovers to largest fractional shares, ties to lower zone_id.
pub fn allocate_stock_across_zones(stock: i64, zone_demands: &[(i64, i64)]) -> HashMap<i64, i64> {
    let mut alloc = HashMap::with_capacity(zone_demands.len());
    if stock <= 0 || zone_demands.is_empty() {
        for &(zid, _) in zone_demands {
            alloc.insert(zid, 0);
        }
        return alloc;
    }

    let total_demand: i64 = zone_demands.iter().map(|&(_, d)| d.max(0)).sum();
    if total_demand <= 0 {
        for &(zid, _) in zone_demands {
            alloc.insert(zid, 0);
        }
        return alloc;
    }

    if stock >= total_demand {
        for &(zid, d) in zone_demands {
            alloc.insert(zid, d.max(0));
        }
        return alloc;
    }

    let mut remainders: Vec<(f64, i64)> = Vec::with_capacity(zone_demands.len());
    let mut used: i64 = 0;

    for &(zid, d) in zone_demands {
        let exact = (stock as f64) * ((d.max(0) as f64) / (total_demand as f64));
        let whole = exact.floor() as i64;
        alloc.insert(zid, whole);
        used += whole;
        remainders.push((exact - (whole as f64), zid));
    }

    // Largest fractional shares first; ties broken by ascending zone_id
    remainders.sort_by(|a, b| {
        b.0.partial_cmp(&a.0)
            .unwrap_or(std::cmp::Ordering::Equal)
            .then_with(|| a.1.cmp(&b.1))
    });

    let leftover = (stock - used).max(0) as usize;
    for i in 0..leftover.min(remainders.len()) {
        let zid = remainders[i].1;
        *alloc.entry(zid).or_insert(0) += 1;
    }

    alloc
}

pub fn contract_cancel_value(c: &Contract, current_tick: i32, cancel_penalty_percent: f64) -> i64 {
    let rem_ticks: i64 = match c.status {
        ContractStatus::QUEUED => {
            if current_tick < c.end_tick {
                c.duration_ticks.max(0) as i64
            } else {
                0
            }
        }
        ContractStatus::ACTIVE => {
            let start = c.start_tick.unwrap_or(current_tick);
            (c.duration_ticks - (current_tick - start)).max(0) as i64
        }
        ContractStatus::EXPIRED | ContractStatus::CANCELLED => return 0,
    };

    let rem_cost = c.offered_price * c.quantity_per_tick * rem_ticks;
    let orig_cost = c.offered_price * c.quantity_per_tick * (c.duration_ticks.max(0) as i64);
    let penalty = ((rem_cost as f64) * (cancel_penalty_percent / 100.0)).floor() as i64;
    (rem_cost - penalty).clamp(0, orig_cost)
}

pub fn compute_net_worth(
    cash: i64,
    stores: &[Store],
    team_name: &str,
    contracts: &[Contract],
    current_tick: i32,
    params: &GameParams,
) -> i64 {
    let inv_value: i64 = stores
        .iter()
        .filter(|s| s.owner.as_deref() == Some(team_name))
        .map(|s| s.inventory * params.lowest_supplier_price)
        .sum();

    let contract_value: i64 = contracts
        .iter()
        .filter(|c| matches!(c.status, ContractStatus::ACTIVE | ContractStatus::QUEUED))
        .map(|c| contract_cancel_value(c, current_tick, params.cancel_penalty_percent))
        .sum();

    cash + inv_value + contract_value
}

#[derive(Debug, Clone)]
pub struct WorldSimState {
    pub tick: i32,
    pub team_cash: HashMap<String, i64>,
    pub stores: Vec<Store>,
    pub zones: Vec<Zone>,
    pub suppliers: Vec<Supplier>,
    pub contracts: Vec<Contract>,
    pub params: GameParams,
}

#[derive(Debug, Clone)]
pub struct StoreTickResult {
    pub store_id: i64,
    pub willing_demand: i64,
    pub sold: i64,
    pub revenue: i64,
    pub fulfillment_adj: f64,
    pub price_adj: f64,
    pub new_rating: f64,
}

impl WorldSimState {
    /// Advance the entire simulated world by 1 tick following exact server rules (Steps 1-6).
    pub fn step_tick(&mut self) -> Vec<StoreTickResult> {
        // Step 1: tick += 1
        self.tick += 1;
        let t = self.tick;

        let store_idx_by_id: HashMap<i64, usize> =
            self.stores.iter().enumerate().map(|(i, s)| (s.id, i)).collect();
        let sup_idx_by_id: HashMap<i64, usize> =
            self.suppliers.iter().enumerate().map(|(i, s)| (s.id, i)).collect();

        // Step 2: Deliver from ACTIVE contracts (startTick < tick <= endTick), capped by shelf_capacity
        for c in &self.contracts {
            if c.status == ContractStatus::ACTIVE {
                let start = c.start_tick.unwrap_or(t);
                if start < t && t <= c.end_tick {
                    if let Some(&s_idx) = store_idx_by_id.get(&c.store_id) {
                        let st = &mut self.stores[s_idx];
                        st.inventory = (st.inventory + c.quantity_per_tick).min(st.shelf_capacity);
                    }
                }
            }
        }

        // Step 3: Expire QUEUED with endTick <= tick; activate eligible QUEUED by offeredPrice DESC
        for c in &mut self.contracts {
            if c.status == ContractStatus::QUEUED && c.end_tick <= t {
                c.status = ContractStatus::EXPIRED;
            }
        }

        let mut queued_indices: Vec<usize> = self
            .contracts
            .iter()
            .enumerate()
            .filter(|(_, c)| c.status == ContractStatus::QUEUED)
            .map(|(i, _)| i)
            .collect();
        queued_indices.sort_by(|&a, &b| {
            self.contracts[b]
                .offered_price
                .cmp(&self.contracts[a].offered_price)
                .then_with(|| self.contracts[a].id.cmp(&self.contracts[b].id))
        });

        for idx in queued_indices {
            let sup_id = self.contracts[idx].supplier_id;
            let qty = self.contracts[idx].quantity_per_tick;
            if let Some(&sup_i) = sup_idx_by_id.get(&sup_id) {
                let rem_cap = self.suppliers[sup_i].capacity_per_tick - self.suppliers[sup_i].used_capacity;
                if qty <= rem_cap {
                    self.suppliers[sup_i].used_capacity += qty;
                    self.contracts[idx].status = ContractStatus::ACTIVE;
                    self.contracts[idx].start_tick = Some(t);
                }
            }
        }

        // Step 4: Expire ACTIVE contracts with endTick <= tick and release supplier capacity
        for c in &mut self.contracts {
            if c.status == ContractStatus::ACTIVE && c.end_tick <= t {
                c.status = ContractStatus::EXPIRED;
                if let Some(&sup_i) = sup_idx_by_id.get(&c.supplier_id) {
                    self.suppliers[sup_i].used_capacity =
                        (self.suppliers[sup_i].used_capacity - c.quantity_per_tick).max(0);
                }
            }
        }

        // Step 5: Shopping per zone
        let res_p = self.params.reservation_price;
        let mut store_zone_willing: Vec<Vec<(i64, i64)>> = vec![Vec::new(); self.stores.len()];

        for z in &self.zones {
            let mut sum_eligible_ratings = 0.0;
            let mut eligible: Vec<usize> = Vec::new();
            for &sid in &z.store_ids {
                if let Some(&si) = store_idx_by_id.get(&sid) {
                    if self.stores[si].owner.is_some() {
                        sum_eligible_ratings += self.stores[si].rating;
                        eligible.push(si);
                    }
                }
            }
            if sum_eligible_ratings <= 0.0 {
                continue;
            }
            for si in eligible {
                let st = &self.stores[si];
                let customers = java_round((z.population as f64) * (st.rating / sum_eligible_ratings));
                let max_demand = java_round((customers as f64) * self.params.demand_per_customer);
                let willing = if st.price <= 0 || (st.price as f64) >= res_p || res_p <= 0.0 {
                    0
                } else {
                    java_round((max_demand as f64) * (1.0 - (st.price as f64) / res_p).max(0.0))
                };
                store_zone_willing[si].push((z.id, willing.max(0)));
            }
        }

        // Allocate stock across zones per store and record sales per (zone, store)
        let mut zone_sales: HashMap<i64, Vec<(usize, i64, i64)>> = HashMap::new(); // zid -> [(store_idx, sold, price)]
        let mut store_total_willing = vec![0i64; self.stores.len()];
        let mut store_total_sold = vec![0i64; self.stores.len()];
        let mut store_revenue = vec![0i64; self.stores.len()];

        for si in 0..self.stores.len() {
            if self.stores[si].owner.is_none() {
                continue;
            }
            let zw = &store_zone_willing[si];
            let alloc = allocate_stock_across_zones(self.stores[si].inventory, zw);
            let price = self.stores[si].price;

            for &(zid, willing) in zw {
                store_total_willing[si] += willing;
                let avail_z = *alloc.get(&zid).unwrap_or(&0);
                let sold_z = willing.min(avail_z);
                if sold_z > 0 {
                    store_total_sold[si] += sold_z;
                    self.stores[si].inventory -= sold_z;
                    let rev = price * sold_z;
                    store_revenue[si] += rev;
                    zone_sales.entry(zid).or_default().push((si, sold_z, price));
                }
            }
            if let Some(owner) = &self.stores[si].owner {
                *self.team_cash.entry(owner.clone()).or_insert(0) += store_revenue[si];
            }
        }

        // Step 6: Re-rate per store
        let mut store_weighted_delta_sum = vec![0.0f64; self.stores.len()];
        for (_zid, sales_list) in &zone_sales {
            if sales_list.len() < 2 {
                continue;
            }
            let total_units: i64 = sales_list.iter().map(|&(_, s, _)| s).sum();
            let total_rev: i64 = sales_list.iter().map(|&(_, s, p)| s * p).sum();
            if total_units <= 0 || total_rev <= 0 {
                continue;
            }
            let zone_avg = (total_rev as f64) / (total_units as f64);
            for &(si, sold_z, price) in sales_list {
                let local_delta = ((zone_avg - (price as f64)) / zone_avg) * self.params.rating_delta_scale;
                store_weighted_delta_sum[si] += (sold_z as f64) * local_delta;
            }
        }

        let mut results = Vec::new();
        for si in 0..self.stores.len() {
            if self.stores[si].owner.is_none() {
                continue;
            }
            let willing = store_total_willing[si];
            let sold = store_total_sold[si];
            let fulfillment_adj = if willing > 0 {
                let gap = ((sold as f64) / (willing as f64)) - self.params.fulfillment_target;
                let scale = if gap >= 0.0 {
                    self.params.fulfillment_reward_scale
                } else {
                    self.params.stockout_penalty_scale
                };
                gap * scale
            } else {
                0.0
            };

            let price_adj = if sold > 0 {
                store_weighted_delta_sum[si] / (sold as f64)
            } else {
                0.0
            };

            let new_rating = (self.stores[si].rating + fulfillment_adj + price_adj)
                .clamp(self.params.rating_floor, self.params.rating_ceiling);
            self.stores[si].rating = new_rating;

            results.push(StoreTickResult {
                store_id: self.stores[si].id,
                willing_demand: willing,
                sold,
                revenue: store_revenue[si],
                fulfillment_adj,
                price_adj,
                new_rating,
            });
        }

        results
    }
}
