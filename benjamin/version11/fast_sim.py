from dataclasses import dataclass, field
import math
from typing import Dict, List, Tuple


@dataclass
class SimZone:
    zone_id: int
    population: int
    rival_rating_sum: float
    rival_count: int
    rival_avg_price: float


@dataclass
class SimContract:
    qty_per_tick: int
    offered_price: int
    end_tick: int
    duration_ticks: int
    start_tick: int | None = None
    status: str = "ACTIVE"  # "ACTIVE" or "QUEUED"


@dataclass
class SimStoreState:
    tick: int
    cash: float
    inventory: int
    rating: float
    shelf_capacity: int
    contracts: List[SimContract] = field(default_factory=list)


@dataclass
class SimParams:
    reservation_price: float = 60.0
    lowest_supplier_price: float = 18.0
    demand_per_customer: float = 1.5
    fulfillment_target: float = 0.8
    fulfillment_reward_scale: float = 0.02
    stockout_penalty_scale: float = 0.05
    rating_delta_scale: float = 0.05
    rating_floor: float = 0.5
    rating_ceiling: float = 5.0
    cancel_penalty_percent: float = 20.0


def allocate_stock_across_zones(stock: int, zone_demands: List[Tuple[int, int]]) -> Dict[int, int]:
    """
    Split shared store inventory across zones proportional to willingDemand.
    Whole units first, leftovers to largest fractional shares, ties to lower zone_id.
    """
    if stock <= 0 or not zone_demands:
        return {zid: 0 for zid, _ in zone_demands}

    total_demand = sum(d for _, d in zone_demands)
    if total_demand <= 0:
        return {zid: 0 for zid, _ in zone_demands}

    if stock >= total_demand:
        return {zid: d for zid, d in zone_demands}

    alloc: Dict[int, int] = {}
    remainders: List[Tuple[float, int]] = []
    used = 0

    for zid, d in zone_demands:
        exact = stock * (d / total_demand)
        whole = int(math.floor(exact))
        alloc[zid] = whole
        used += whole
        remainders.append((exact - whole, -zid))

    leftover = stock - used
    remainders.sort(reverse=True)
    for i in range(min(leftover, len(remainders))):
        zid = -remainders[i][1]
        alloc[zid] += 1

    return alloc


def contract_cancel_value(c: SimContract, current_tick: int, cancel_penalty_percent: float) -> float:
    if c.status == "QUEUED":
        if current_tick >= c.end_tick:
            return 0.0
        rem_ticks = c.duration_ticks
    elif c.status == "ACTIVE":
        start = c.start_tick if c.start_tick is not None else current_tick
        rem_ticks = max(0, c.duration_ticks - (current_tick - start))
    else:
        return 0.0

    rem_cost = c.offered_price * c.qty_per_tick * rem_ticks
    orig_cost = c.offered_price * c.qty_per_tick * c.duration_ticks
    penalty = math.floor(rem_cost * (cancel_penalty_percent / 100.0))
    return float(max(0, min(orig_cost, rem_cost - penalty)))


def store_net_worth(state: SimStoreState, params: SimParams) -> float:
    inv_val = state.inventory * params.lowest_supplier_price
    contract_val = sum(
        contract_cancel_value(c, state.tick, params.cancel_penalty_percent)
        for c in state.contracts
        if c.status in ("ACTIVE", "QUEUED")
    )
    return state.cash + inv_val + contract_val


def simulate_store_tick(
    state: SimStoreState,
    zones: List[SimZone],
    price: int,
    params: SimParams,
    new_contract: SimContract | None = None,
    assume_activate_next_tick: bool = True,
    extra_delivery: int = 0,
) -> SimStoreState:
    """
    Advance one store by 1 tick following exact GAME_MANUAL.md tick order:
      1. Increment tick
      2. Deliver from contracts ACTIVE at start of tick (capped by shelf_capacity)
      3. Expire overdue QUEUED contracts, activate eligible QUEUED contracts
      4. Expire ACTIVE contracts at end_tick
      5. Shop across zones (allocation, sales, revenue)
      6. Re-rate (fulfillment + price comparison)
    """
    next_tick = state.tick + 1
    cash = state.cash
    contracts = [
        SimContract(
            qty_per_tick=c.qty_per_tick,
            offered_price=c.offered_price,
            end_tick=c.end_tick,
            duration_ticks=c.duration_ticks,
            start_tick=c.start_tick,
            status=c.status,
        )
        for c in state.contracts
    ]

    if new_contract is not None:
        upfront = new_contract.offered_price * new_contract.qty_per_tick * new_contract.duration_ticks
        cash -= upfront
        contracts.append(new_contract)

    # 2. Deliveries from contracts already ACTIVE at start of tick
    inv = state.inventory
    for c in contracts:
        if c.status == "ACTIVE" and c.end_tick >= next_tick:
            inv = min(state.shelf_capacity, inv + c.qty_per_tick)
    if extra_delivery > 0:
        inv = min(state.shelf_capacity, inv + extra_delivery)

    # 3. Expire overdue QUEUED, then activate QUEUED (deliver next tick)
    kept_contracts: List[SimContract] = []
    for c in contracts:
        if c.status == "QUEUED":
            if next_tick >= c.end_tick:
                continue  # expired
            if assume_activate_next_tick:
                c.status = "ACTIVE"
                c.start_tick = next_tick
            kept_contracts.append(c)
        elif c.status == "ACTIVE":
            # 4. Expire ACTIVE at end_tick (already delivered on this tick)
            if next_tick < c.end_tick:
                kept_contracts.append(c)

    # 5. Shop
    zone_demands: List[Tuple[int, int]] = []
    zone_map: Dict[int, SimZone] = {}
    for z in zones:
        zone_map[z.zone_id] = z
        sum_ratings = z.rival_rating_sum + state.rating
        customers = round(z.population * (state.rating / sum_ratings)) if sum_ratings > 0 else 0
        max_demand = round(customers * params.demand_per_customer)
        if price >= params.reservation_price or params.reservation_price <= 0:
            willing = 0
        else:
            willing = round(max_demand * max(0.0, 1.0 - (price / params.reservation_price)))
        zone_demands.append((z.zone_id, max(0, willing)))

    alloc = allocate_stock_across_zones(inv, zone_demands)

    total_willing = 0
    total_sold = 0
    weighted_price_delta_sum = 0.0

    for zid, willing in zone_demands:
        total_willing += willing
        sold_z = min(willing, alloc.get(zid, 0))
        if sold_z <= 0:
            continue
        total_sold += sold_z
        inv -= sold_z
        cash += price * sold_z

        z = zone_map[zid]
        if z.rival_count >= 1 and z.rival_avg_price > 0:
            # Approximate units-sold-weighted zone average using rival_avg_price
            # and our own sale at `price`.
            # Rival units estimated proportional to rival_rating_sum / state.rating.
            rival_units_est = sold_z * (z.rival_rating_sum / max(0.1, state.rating))
            denom_units = sold_z + rival_units_est
            zone_avg = (sold_z * price + rival_units_est * z.rival_avg_price) / denom_units
            if zone_avg > 0:
                local_delta = ((zone_avg - price) / zone_avg) * params.rating_delta_scale
                weighted_price_delta_sum += sold_z * local_delta

    # 6. Re-rate
    fulfillment_adj = 0.0
    if total_willing > 0:
        gap = (total_sold / total_willing) - params.fulfillment_target
        scale = params.fulfillment_reward_scale if gap >= 0 else params.stockout_penalty_scale
        fulfillment_adj = gap * scale

    price_adj = (weighted_price_delta_sum / total_sold) if total_sold > 0 else 0.0
    new_rating = max(params.rating_floor, min(params.rating_ceiling, state.rating + fulfillment_adj + price_adj))

    return SimStoreState(
        tick=next_tick,
        cash=cash,
        inventory=inv,
        rating=new_rating,
        shelf_capacity=state.shelf_capacity,
        contracts=kept_contracts,
    )
