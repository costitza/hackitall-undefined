use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct GameParams {
    pub playing_ticks: i32,
    pub max_contract_fraction: f64,
    pub demand_per_customer: f64,
    pub demand_elasticity_k: f64,
    pub fulfillment_target: f64,
    pub fulfillment_reward_scale: f64,
    pub stockout_penalty_scale: f64,
    pub rating_delta_scale: f64,
    pub rating_floor: f64,
    pub rating_ceiling: f64,
    pub cancel_penalty_percent: f64,
    pub wholesale_avg: f64,
    pub lowest_supplier_price: i64,
    pub reservation_price: f64,
}

impl Default for GameParams {
    fn default() -> Self {
        Self {
            playing_ticks: 500,
            max_contract_fraction: 0.1,
            demand_per_customer: 1.5,
            demand_elasticity_k: 3.0,
            fulfillment_target: 0.8,
            fulfillment_reward_scale: 0.02,
            stockout_penalty_scale: 0.05,
            rating_delta_scale: 0.05,
            rating_floor: 0.5,
            rating_ceiling: 5.0,
            cancel_penalty_percent: 20.0,
            wholesale_avg: 20.0,
            lowest_supplier_price: 18,
            reservation_price: 60.0,
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Supplier {
    pub id: i64,
    pub price_per_unit: i64,
    pub capacity_per_tick: i64,
    pub used_capacity: i64,
    pub queued_quantity: i64,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub enum ContractStatus {
    QUEUED,
    ACTIVE,
    EXPIRED,
    CANCELLED,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Contract {
    pub id: i64,
    pub store_id: i64,
    pub supplier_id: i64,
    pub quantity_per_tick: i64,
    pub offered_price: i64,
    pub duration_ticks: i32,
    pub start_tick: Option<i32>,
    pub end_tick: i32,
    pub status: ContractStatus,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Zone {
    pub id: i64,
    pub name: String,
    pub population: i64,
    pub store_ids: Vec<i64>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Store {
    pub id: i64,
    pub name: String,
    pub shelf_capacity: i64,
    pub owner: Option<String>,
    pub rating: f64,
    pub inventory: i64,
    pub price: i64,
    pub zone_ids: Vec<i64>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum RivalActivity {
    Empty,
    Idle,
    Active,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RivalContractEvent {
    pub team_name: String,
    pub detected_tick: i32,
    pub est_cost: i64,
    pub est_end_tick: i32,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RivalEstimate {
    pub team_name: String,
    pub balance: i64,
    pub score: i64,
    pub total_revenue: i64,
    pub prev_balance: i64,
    pub prev_score: i64,
    pub prev_total_revenue: i64,
    pub stores_owned: i32,
    pub inferred_price: Option<i64>,
    pub inferred_units: Option<i64>,
    pub expiry_waves: Vec<i32>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ZoneSpyInfo {
    pub zone_id: i64,
    pub estimated_zone_avg: f64,
    pub active_sellers_count: i32,
    pub empty_stores_count: i32,
    pub rival_rating_sum: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct WorldSnapshot {
    pub team_name: String,
    pub tick: i32,
    pub balance: i64,
    pub net_worth: i64,
    pub params: GameParams,
    pub suppliers: Vec<Supplier>,
    pub zones: Vec<Zone>,
    pub stores: Vec<Store>,
    pub contracts: Vec<Contract>,
    pub rivals: Vec<RivalEstimate>,
    pub zone_spy: Vec<ZoneSpyInfo>,
    pub store_activity: Vec<(i64, RivalActivity)>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AuctionLot {
    pub round_id: i64,
    pub store_id: i64,
    pub store_name: String,
    pub shelf_capacity: i64,
    pub current_high_bid: i64,
    pub current_leader: Option<String>,
    pub ends_at_epoch_ms: i64,
    pub zone_ids: Vec<i64>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AuctionDecision {
    pub round_id: i64,
    pub max_bid: i64,
    pub offer_bid: i64,
    pub ev_buy_now: f64,
    pub ev_wait: f64,
    pub npv_estimate: f64,
    pub anti_dnq: bool,
    pub should_bid_now: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PlannedContractAction {
    pub kind: String, // "create" | "cancel"
    pub store_id: i64,
    pub supplier_id: i64,
    pub contract_id: i64,
    pub qty_per_tick: i64,
    pub offered_price: i64,
    pub duration_ticks: i32,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PlannedPriceAction {
    pub store_id: i64,
    pub price: i64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PlanResult {
    pub prices: Vec<PlannedPriceAction>,
    pub contracts: Vec<PlannedContractAction>,
    pub objective_score: f64,
    pub nodes_evaluated: usize,
    pub elapsed_ms: f64,
}
