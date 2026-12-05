#!/usr/bin/env python3
"""Unified CLI launcher for all 7 competitor bot ideologies."""

import argparse
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from base_bot import CompetitorAPI, CompetitorRunner, CompetitorWorld
from bots import BOT_REGISTRY

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] [%(levelname)s] %(message)s",
)


def main():
    parser = argparse.ArgumentParser(description="SpiceRush Competitor Bot Runner")
    parser.add_argument("--bot", required=True, choices=sorted(BOT_REGISTRY.keys()), help="Bot ideology")
    parser.add_argument("--server", default="http://localhost:8080", help="Server URL")
    parser.add_argument("--api-key", required=True, help="Team API Key")
    parser.add_argument("--name", default="", help="Display name override")
    args = parser.parse_args()

    api = CompetitorAPI(args.server, args.api_key)
    api.set_display_name(args.name or args.bot)
    world = CompetitorWorld()
    strat = BOT_REGISTRY[args.bot](api, world)
    CompetitorRunner(api, world, strat).run()


if __name__ == "__main__":
    main()
