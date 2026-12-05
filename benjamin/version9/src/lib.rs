pub mod auction_mc;
pub mod exact_sim;
pub mod joint_planner;
pub mod models;
pub mod spy;

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use std::collections::HashMap;
use std::sync::Mutex;

use crate::auction_mc::solve_auction_mc;
use crate::exact_sim::WorldSimState;
use crate::joint_planner::solve_joint_plan;
use crate::models::{AuctionLot, Contract, GameParams, Store, Supplier, WorldSnapshot, Zone};
use crate::spy::SpyEngine;

#[pyclass]
pub struct SpyTracker {
    inner: Mutex<SpyEngine>,
}

#[pymethods]
impl SpyTracker {
    #[new]
    pub fn new() -> Self {
        Self {
            inner: Mutex::new(SpyEngine::new()),
        }
    }

    pub fn update_json(
        &self,
        py: Python<'_>,
        tick: i32,
        my_team: String,
        leaderboard_json: String,
        stores_json: String,
        zones_json: String,
        params_json: String,
    ) -> PyResult<String> {
        let lb: Vec<(String, i64, i64, i64)> = serde_json::from_str(&leaderboard_json)
            .map_err(|e| PyValueError::new_err(format!("Invalid leaderboard JSON: {e}")))?;
        let stores: Vec<Store> = serde_json::from_str(&stores_json)
            .map_err(|e| PyValueError::new_err(format!("Invalid stores JSON: {e}")))?;
        let zones: Vec<Zone> = serde_json::from_str(&zones_json)
            .map_err(|e| PyValueError::new_err(format!("Invalid zones JSON: {e}")))?;
        let params: GameParams = serde_json::from_str(&params_json)
            .map_err(|e| PyValueError::new_err(format!("Invalid params JSON: {e}")))?;

        let out_json = py.allow_threads(|| {
            let mut eng = self.inner.lock().expect("SpyTracker mutex poisoned");
            let (rivals, zone_spy, store_activity) =
                eng.update(tick, &my_team, &lb, &stores, &zones, &params);
            serde_json::json!({
                "rivals": rivals,
                "zone_spy": zone_spy,
                "store_activity": store_activity,
            })
            .to_string()
        });
        Ok(out_json)
    }
}

#[pyfunction]
pub fn simulate_tick_json(
    py: Python<'_>,
    tick: i32,
    team_cash_json: String,
    stores_json: String,
    zones_json: String,
    suppliers_json: String,
    contracts_json: String,
    params_json: String,
) -> PyResult<String> {
    let team_cash: HashMap<String, i64> = serde_json::from_str(&team_cash_json)
        .map_err(|e| PyValueError::new_err(format!("Invalid team_cash JSON: {e}")))?;
    let stores: Vec<Store> = serde_json::from_str(&stores_json)
        .map_err(|e| PyValueError::new_err(format!("Invalid stores JSON: {e}")))?;
    let zones: Vec<Zone> = serde_json::from_str(&zones_json)
        .map_err(|e| PyValueError::new_err(format!("Invalid zones JSON: {e}")))?;
    let suppliers: Vec<Supplier> = serde_json::from_str(&suppliers_json)
        .map_err(|e| PyValueError::new_err(format!("Invalid suppliers JSON: {e}")))?;
    let contracts: Vec<Contract> = serde_json::from_str(&contracts_json)
        .map_err(|e| PyValueError::new_err(format!("Invalid contracts JSON: {e}")))?;
    let params: GameParams = serde_json::from_str(&params_json)
        .map_err(|e| PyValueError::new_err(format!("Invalid params JSON: {e}")))?;

    let out = py.allow_threads(|| {
        let mut sim = WorldSimState {
            tick,
            team_cash,
            stores,
            zones,
            suppliers,
            contracts,
            params,
        };
        let res = sim.step_tick();
        let store_results: Vec<serde_json::Value> = res
            .into_iter()
            .map(|r| {
                serde_json::json!({
                    "store_id": r.store_id,
                    "willing_demand": r.willing_demand,
                    "sold": r.sold,
                    "revenue": r.revenue,
                    "fulfillment_adj": r.fulfillment_adj,
                    "price_adj": r.price_adj,
                    "new_rating": r.new_rating,
                })
            })
            .collect();
        serde_json::json!({
            "tick": sim.tick,
            "team_cash": sim.team_cash,
            "stores": sim.stores,
            "contracts": sim.contracts,
            "results": store_results,
        })
        .to_string()
    });
    Ok(out)
}

#[pyfunction]
pub fn solve_auction_mc_json(
    py: Python<'_>,
    world_json: String,
    open_auctions_json: String,
    observed_market_ratio: f64,
    max_stores_per_team: i32,
    rtt_p90_ms: f64,
    now_ms: i64,
    cap_mult: f64,
) -> PyResult<String> {
    let world: WorldSnapshot = serde_json::from_str(&world_json)
        .map_err(|e| PyValueError::new_err(format!("Invalid world JSON: {e}")))?;
    let open_auctions: Vec<AuctionLot> = serde_json::from_str(&open_auctions_json)
        .map_err(|e| PyValueError::new_err(format!("Invalid open_auctions JSON: {e}")))?;

    let out = py.allow_threads(|| {
        let decision = solve_auction_mc(
            &world,
            &open_auctions,
            observed_market_ratio,
            max_stores_per_team,
            rtt_p90_ms,
            now_ms,
            cap_mult,
        );
        serde_json::to_string(&decision).unwrap_or_else(|_| "null".to_string())
    });
    Ok(out)
}

#[pyfunction]
pub fn solve_joint_plan_json(
    py: Python<'_>,
    world_json: String,
    time_budget_ms: f64,
    horizon: usize,
    beam_width: usize,
) -> PyResult<String> {
    let world: WorldSnapshot = serde_json::from_str(&world_json)
        .map_err(|e| PyValueError::new_err(format!("Invalid world JSON: {e}")))?;

    let out = py.allow_threads(|| {
        let res = solve_joint_plan(&world, time_budget_ms, horizon, beam_width);
        serde_json::to_string(&res).unwrap_or_else(|_| "{}".to_string())
    });
    Ok(out)
}

#[pymodule]
fn benjamin_core(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<SpyTracker>()?;
    m.add_function(wrap_pyfunction!(simulate_tick_json, m)?)?;
    m.add_function(wrap_pyfunction!(solve_auction_mc_json, m)?)?;
    m.add_function(wrap_pyfunction!(solve_joint_plan_json, m)?)?;
    Ok(())
}
