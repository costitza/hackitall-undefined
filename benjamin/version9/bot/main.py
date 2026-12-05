import argparse
import logging
import os
import sys

V9_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if V9_ROOT not in sys.path:
    sys.path.insert(0, V9_ROOT)

from bot.api_client import GameAPI
from bot.sse_listener import SSEListener
from bot.world_state import DEFAULT_STATE_PATH, USING_RUST_CORE, WorldState

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] [%(levelname)s] %(message)s",
)
log = logging.getLogger("BenjaminV9")


def main():
    parser = argparse.ArgumentParser(
        description="The Spice Rush — Benjamin v9 (Rust/PyO3 + Rayon Monte Carlo Auction & Joint Planner)"
    )
    parser.add_argument("--server", default="http://localhost:8080", help="Server URL")
    parser.add_argument("--api-key", required=True, help="Team API Key")
    parser.add_argument(
        "--time-budget-ratio",
        type=float,
        default=0.35,
        help="Fraction of measured tick interval allocated to Anytime Beam Search",
    )
    parser.add_argument("--horizon", type=int, default=12, help="Max lookahead ticks")
    parser.add_argument("--beam-width", type=int, default=48, help="Beam width per tick")
    parser.add_argument("--name", default="benjamin-v9", help="Display name set in LOBBY (empty to skip)")
    parser.add_argument("--playing-ticks", type=int, default=0, help="Known total playing ticks (0 = auto-detect)")
    parser.add_argument("--state-file", default=DEFAULT_STATE_PATH, help="Inter-round state JSON file")
    args = parser.parse_args()

    log.info(f"Starting Benjamin v9 | backend={'rust(benjamin_core)' if USING_RUST_CORE else 'python-fallback'}")
    api = GameAPI(args.server, args.api_key)
    if args.name:
        api.set_display_name(args.name)

    world = WorldState(state_file=args.state_file)
    if args.playing_ticks > 0:
        world.playing_ticks = args.playing_ticks
        world.playing_ticks_explicit = True

    listener = SSEListener(
        api,
        world,
        time_budget_ratio=args.time_budget_ratio,
        horizon=args.horizon,
        beam_width=args.beam_width,
    )
    listener.run()


if __name__ == "__main__":
    main()
