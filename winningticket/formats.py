"""What differs between tournament formats that have matches: how entrants are drawn into
them, when the tournament is over, who places, and what a correct pick is worth.

Pure logic, like bracket.py. Code that depends on the format asks get() for it rather than
assuming single elimination, so a format that isn't supported fails loudly.
"""

from __future__ import annotations

from typing import Optional, Protocol

from bracket import (
    FeederIndex,
    Match,
    MatchSpec,
    Outcomes,
    Podium,
    final_match,
    generate_tree,
    podium,
    round_points,
)
from seeding import seeded_pairs


class UnsupportedFormat(ValueError):
    pass


class Format(Protocol):
    name: str

    def draw(self, order: list[int], slide: bool = False) -> list[MatchSpec]: ...
    def is_complete(self, matches_by_id: dict[int, Match], outcomes: Outcomes) -> bool: ...
    def podium(self, matches_by_id: dict[int, Match], feeders_by_target: FeederIndex, outcomes: Outcomes) -> Podium: ...
    def points(self, match: Match) -> int: ...


class SingleElimination:
    name = "single_elim"

    def draw(self, order: list[int], slide: bool = False) -> list[MatchSpec]:
        """The matches for entrants in seed order (or a random order): the top seeds get
        any byes, and `slide` pairs the halves in order instead of best against worst."""
        return generate_tree(seeded_pairs(order, slide=slide))

    def is_complete(self, matches_by_id: dict[int, Match], outcomes: Outcomes) -> bool:
        """Whether the final has a winner or was called off."""
        return final_match(matches_by_id).id in outcomes.decided

    def podium(self, matches_by_id: dict[int, Match], feeders_by_target: FeederIndex, outcomes: Outcomes) -> Podium:
        return podium(matches_by_id, feeders_by_target, outcomes)

    def points(self, match: Match) -> int:
        return round_points(match)


_FORMATS: dict[str, Format] = {fmt.name: fmt for fmt in (SingleElimination(),)}


def get(name: Optional[str]) -> Format:
    """The format called `name` (a tournament's `format`). Raises UnsupportedFormat for any
    format this module doesn't know, such as a 5v5 event, which has no matches."""
    try:
        return _FORMATS[name]
    except KeyError:
        raise UnsupportedFormat(f"There's no match format called {name!r}.") from None
