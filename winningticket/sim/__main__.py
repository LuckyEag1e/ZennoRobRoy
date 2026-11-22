"""python -m sim [--scenario NAME ...] [--seeds N | --seed N] [--transcript | --live]"""

from __future__ import annotations

import argparse
import asyncio
import faulthandler
import logging
import sys
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass

from sim.harness import Issue
from sim.scenarios import SCENARIOS, run_scenario


@dataclass
class RunResult:
    """What the report needs from one run. The Simulation itself can't leave its worker
    process, since it holds the loaded cogs."""

    steps: int
    issues: list[Issue]
    transcript: list[str]
    coverage: Counter
    commands: set[str]


# A run normally takes seconds. One still going after this long is probably stuck.
STALL_SECONDS = 120


def play_one(name: str, seed: int, live: bool = False, stall_seconds: float = STALL_SECONDS) -> RunResult:
    # The cogs log expected failures (like a missing channel) as warnings; keep the output to the results.
    logging.basicConfig(level=logging.ERROR)
    # A hang can block the event loop itself, so nothing in the run could report it. This
    # prints every thread's stack from outside the loop instead, again each period it stays stuck.
    faulthandler.dump_traceback_later(stall_seconds, repeat=True)
    try:
        sim = asyncio.run(run_scenario(SCENARIOS[name], seed, sys.stdout if live else None))
    finally:
        faulthandler.cancel_dump_traceback_later()
    return RunResult(sim.step, sim.issues, sim.transcript, sim.coverage, set(sim.commands))


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m sim", description="Play simulated tournaments against the real cogs.")
    parser.add_argument("--scenario", action="append", choices=sorted(SCENARIOS),
                        help="scenario to run (repeatable; default: all)")
    parser.add_argument("--seeds", type=int, default=5, help="how many seeds to run each scenario with (default: 5)")
    parser.add_argument("--seed", type=int, help="run just this one seed")
    parser.add_argument("--transcript", action="store_true", help="print every step, not only the problems")
    parser.add_argument("--live", action="store_true",
                        help="print every step as it happens, playing one run at a time; "
                             "a step that never finishes still shows where it started")
    parser.add_argument("--stall-after", type=float, default=STALL_SECONDS, metavar="SECONDS",
                        help="if a run takes longer than this, print where every thread is, and again "
                             f"each time that long passes (default: {STALL_SECONDS})")
    parser.add_argument("--coverage", action="store_true",
                        help="after the runs, show how often each command ran at each tournament stage")
    parser.add_argument("--list", action="store_true", help="list the scenarios and exit")
    args = parser.parse_args()

    if args.list:
        for scenario in SCENARIOS.values():
            print(f"{scenario.name:10} {scenario.description}")
        return 0

    seeds = [args.seed] if args.seed is not None else list(range(args.seeds))
    runs = [(name, seed) for name in args.scenario or sorted(SCENARIOS) for seed in seeds]
    total_issues = 0
    coverage = Counter()
    every_command = set()
    for (name, seed), result in zip(runs, _play_all(runs, args.live, args.stall_after)):
        total_issues += len(result.issues)
        coverage.update(result.coverage)
        every_command |= result.commands
        print(f"{name} seed {seed}: {result.steps} steps, {len(result.issues)} problem(s)", flush=True)
        if args.transcript and not args.live:
            print("\n".join(result.transcript))
        for issue in result.issues:
            print(f"  - {issue}")
    if args.coverage:
        print_coverage(coverage, every_command)
    return 1 if total_issues else 0


def _play_all(runs: list[tuple[str, int]], live: bool, stall_seconds: float):
    """Each run's result, in the order of `runs`."""
    if live:
        # One at a time in this process, so each run's steps print together as they happen.
        for name, seed in runs:
            print(f"== {name} seed {seed}", flush=True)
            yield play_one(name, seed, live=True, stall_seconds=stall_seconds)
        return
    # Each run has its own database and random seed, so they can play side by side and still
    # come out the same as when run alone. Results print in the same order either way.
    with ProcessPoolExecutor() as pool:
        yield from pool.map(play_one, *zip(*runs), [False] * len(runs), [stall_seconds] * len(runs))


def print_coverage(coverage: Counter, every_command: set[str]) -> None:
    stages = ["-", "registration", "setup", "predictions_open", "in_progress", "completed", "concluded"]
    print(f"\n{'command':26}" + "".join(f"{(stage if stage != '-' else 'no tournament')[:12]:>13}" for stage in stages))
    for command in sorted(every_command):
        counts = [coverage[(command, stage)] for stage in stages]
        print(f"/{command:25}" + "".join(f"{count or '.':>13}" for count in counts))


if __name__ == "__main__":
    sys.exit(main())
