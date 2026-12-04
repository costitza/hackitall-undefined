import argparse
import logging

from api_client import GameAPI
from world_state import WorldState
from strategies.auction_strategy import AuctionStrategy
from strategies.beam_trading_strategy import BeamTradingStrategy
from sse_listener import SSEListener

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] [%(levelname)s] %(message)s",
)


def main():
    parser = argparse.ArgumentParser(description="The Spice Rush — Version 4 (FastSimulator + Beam Search + EXP3)")
    parser.add_argument("--server", default="http://localhost:8080", help="Server URL")
    parser.add_argument("--api-key", required=True, help="Team API Key")
    parser.add_argument("--horizon", type=int, default=5, help="Beam search lookahead ticks")
    parser.add_argument("--beam-width", type=int, default=6, help="Beam width per tick")
    parser.add_argument("--name", default="v4", help="Display name set in LOBBY (empty to skip)")
    parser.add_argument("--playing-ticks", type=int, default=0, help="Known total playing ticks (0 = auto-detect)")
    args = parser.parse_args()

    api = GameAPI(args.server, args.api_key)
    if args.name:
        api.set_display_name(args.name)
    world = WorldState()
    if args.playing_ticks > 0:
        world.playing_ticks = args.playing_ticks
        world.playing_ticks_explicit = True
    auction_strat = AuctionStrategy(api, world)
    trading_strat = BeamTradingStrategy(api, world, horizon=args.horizon, beam_width=args.beam_width)

    listener = SSEListener(api, world, auction_strat, trading_strat)
    listener.run()


if __name__ == "__main__":
    main()
