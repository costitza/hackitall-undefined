import argparse
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "strategies"))

from api_client import GameAPI
from sse_listener import SSEListener
from strategies.auction_strategy import AuctionStrategy
from strategies.beam_trading_strategy import BeamTradingStrategy
from world_state import DEFAULT_STATE_PATH, FeatureFlags, WorldState

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] [%(levelname)s] %(message)s",
)


def main():
    parser = argparse.ArgumentParser(
        description="The Spice Rush — Benjamin v11 (Receding-Horizon MILP Supply + Beam Search + LAN/v9/v7 Upgrades)"
    )
    parser.add_argument("--server", default="http://localhost:8080", help="Server URL")
    parser.add_argument("--api-key", required=True, help="Team API Key")
    parser.add_argument("--horizon", type=int, default=5, help="Beam search lookahead ticks")
    parser.add_argument("--beam-width", type=int, default=6, help="Beam width per tick")
    parser.add_argument("--name", default="v11", help="Display name set in LOBBY (empty to skip)")
    parser.add_argument("--playing-ticks", type=int, default=0, help="Known total playing ticks (0 = auto-detect)")
    parser.add_argument("--state-file", default=DEFAULT_STATE_PATH, help="Inter-round state JSON file")
    parser.add_argument("--flags", default="", help="Comma-separated feature flag overrides, e.g. auction_probe_enabled=1,pricing_ab_mode=1")
    args = parser.parse_args()

    flags = FeatureFlags.from_env()
    if args.flags:
        overrides = {}
        for item in args.flags.split(","):
            if "=" in item:
                k, v = item.split("=", 1)
                overrides[k.strip()] = v.strip().lower() in ("1", "true", "yes", "on")
        flags.apply_overrides(overrides)

    api = GameAPI(args.server, args.api_key)
    if args.name:
        api.set_display_name(args.name)
    world = WorldState(state_file=args.state_file, flags=flags)
    if args.playing_ticks > 0:
        world.playing_ticks = args.playing_ticks
        world.playing_ticks_explicit = True
    auction_strat = AuctionStrategy(api, world)
    trading_strat = BeamTradingStrategy(api, world, horizon=args.horizon, beam_width=args.beam_width)

    listener = SSEListener(api, world, auction_strat, trading_strat)
    listener.run()


if __name__ == "__main__":
    main()
