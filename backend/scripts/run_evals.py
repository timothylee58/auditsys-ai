#!/usr/bin/env python
"""Evaluate precomputed fixtures or run the current RAG pipeline against a user's documents."""

import argparse
import asyncio
import sys
from pathlib import Path
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.evals.ragas_runner import DEFAULT_CONFIG_PATH, DEFAULT_DATASET_PATH, run_eval_suite


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--live", action="store_true", help="Generate answers from indexed evidence"
    )
    parser.add_argument(
        "--user-id", type=UUID, help="Supabase user whose evidence the live graph searches"
    )
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET_PATH)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    args = parser.parse_args()
    if args.live != (args.user_id is not None):
        parser.error("--live and --user-id must be supplied together")

    result = await run_eval_suite(
        dataset_path=args.dataset,
        config_path=args.config,
        use_live_agent=args.live,
        user_id=str(args.user_id) if args.user_id else None,
    )
    print(f"{result.mode} evaluation using {result.scoring_method}")
    print(result.summary())
    return 1 if result.passed is False else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
