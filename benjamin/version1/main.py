import argparse
import logging

from api_client import GameAPI
from world_state import WorldState
from strategies.auction_strategy import AuctionStrategy
from strategies.trading_strategy import TradingStrategy
from sse_listener import SSEListener

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] [%(levelname)s] %(message)s",
)


def main():
    parser = argparse.ArgumentParser(description="The Spice Rush — Modular Python Bot")
    parser.add_argument("--server", default="http://localhost:8080", help="Server URL")
    parser.add_argument("--api-key", required=True, help="Team API Key")
    args = parser.parse_args()

    api = GameAPI(args.server, args.api_key)
    world = WorldState()
    auction_strat = AuctionStrategy(api, world)
    trading_strat = TradingStrategy(api, world)

    listener = SSEListener(api, world, auction_strat, trading_strat)
    listener.run()


if __name__ == "__main__":
    main()