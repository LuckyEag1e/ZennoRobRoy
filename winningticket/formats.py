"""What differs between tournament formats that have matches: how entrants are drawn into
them, when the tournament is over, who places, and what a correct pick is worth.

Pure logic, like bracket.py. Code that depends on the format asks get() for it rather than
assuming single elimination, so a format that isn't supported fails loudly.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Protocol, Union

from bracket import (
    BracketError,
    FeederIndex,
    Match,
    MatchSpec,
    Outcomes,
    Podium,
    SpecKey,
    final_match,
    generate_tree,
    played_games,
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


class DoubleElimination:
    """Entrants are out after their second loss. Losers of the main bracket drop into a
    losers' bracket, and the two brackets' champions meet in the grand final. The
    losers'-bracket champion has to beat the other twice, so if they win the first grand
    final, a reset decides it."""

    name = "double_elim"
    # Its two trees have to fit in one embed (4096 characters) as the bracket fills in,
    # which holds up to this many entrants.
    max_entrants = 20

    def draw(self, order: list[int], slide: bool = False) -> list[MatchSpec]:
        """The main bracket is drawn as in single elimination, then the losers' bracket and
        the grand finals are added around it."""
        if len(order) > self.max_entrants:
            raise BracketError(f"double elimination takes at most {self.max_entrants} entrants, so the whole "
                               f"bracket fits in one post, and {len(order)} have signed up.")
        main = generate_tree(seeded_pairs(order, slide=slide))
        return main + _losers_bracket_and_finals(main)

    def is_complete(self, matches_by_id: dict[int, Match], outcomes: Outcomes) -> bool:
        """Whether the reset is decided: played, or settled as not needed (or called off)."""
        return final_match(matches_by_id).id in outcomes.decided

    def podium(self, matches_by_id: dict[int, Match], feeders_by_target: FeederIndex, outcomes: Outcomes) -> Podium:
        """The grand final that decided it gives the champion and runner-up, and whoever
        the losers'-bracket champion beat last is third."""
        loser_of = {match.id: loser for match, _, loser in played_games(matches_by_id, feeders_by_target, outcomes)}
        reset = final_match(matches_by_id)
        first_final = feeders_by_target[reset.id]["A"].match
        deciding = reset if reset.id not in outcomes.empty else first_final
        losers_final = feeders_by_target[first_final.id]["B"].match
        third = [loser_of[losers_final.id]] if losers_final.bracket == "L" and losers_final.id in loser_of else []
        return Podium(outcomes.winners.get(deciding.id), loser_of.get(deciding.id), third)

    def points(self, match: Match) -> int:
        """A correct pick is worth the round the game is played in, so later games count for more."""
        return match.played_round


# Where an entrant in the losers' bracket comes from: the loser of a main-bracket match, or
# the winner of a losers'-bracket match.
@dataclass(eq=False)
class _LosersMatch:
    round: int
    sources: tuple["_Source", "_Source"]
    collapsed_to: Optional["_Source"] = None  # when one side never gets anyone
    void: bool = False  # when neither does


@dataclass(frozen=True)
class _MainLoser:
    spec: MatchSpec


_Source = Union[_MainLoser, _LosersMatch]


def _losers_bracket_and_finals(main: list[MatchSpec]) -> list[MatchSpec]:
    """The losers' bracket and the two grand finals for a main bracket from generate_tree,
    linking the main bracket's losers into it. Its rounds alternate: the survivors play
    each other, then the next main round's losers drop in (in reverse order every other
    time, so they don't meet who they just beat). A main-bracket bye has no loser, so a
    losers' game that would get nobody from one is left out, and its other entrant goes
    straight on to the game after."""
    main_rounds = max(spec.round for spec in main)
    by_round = {r: sorted((s for s in main if s.round == r), key=lambda s: s.slot_index)
                for r in range(1, main_rounds + 1)}

    planned: list[_LosersMatch] = []
    survivors: list[_Source] = [_MainLoser(spec) for spec in by_round[1]]
    if main_rounds > 1:
        survivors = _play_off(survivors, 1, planned)
    for main_round in range(2, main_rounds + 1):
        dropping = [_MainLoser(spec) for spec in by_round[main_round]]
        if main_round % 2 == 0:
            dropping.reverse()
        losers_round = 2 * main_round - 2
        survivors = [_plan(losers_round, (survivor, drop), planned) for survivor, drop in zip(survivors, dropping)]
        if main_round < main_rounds:
            survivors = _play_off(survivors, losers_round + 1, planned)
    losers_champion = survivors[0] if main_rounds > 1 else _MainLoser(by_round[1][0])

    spec_of = _place_losers_matches(planned)
    first_final = MatchSpec(round=1, slot_index=0, bracket="GF", feeds_into_round=2, feeds_into_slot_index=0,
                            feeds_into_side="A", loser_feeds_into=("GF", 2, 0), loser_feeds_into_side="B")
    reset = MatchSpec(round=2, slot_index=0, bracket="GF")
    main_final = by_round[main_rounds][0]
    main_final.feeds_into_bracket, main_final.feeds_into_round = "GF", 1
    main_final.feeds_into_slot_index, main_final.feeds_into_side = 0, "A"
    _send(_resolved(losers_champion), first_final.key, "B", spec_of)
    return list(spec_of.values()) + [first_final, reset]


def _play_off(entrants: list[_Source], losers_round: int, planned: list[_LosersMatch]) -> list[_Source]:
    return [_plan(losers_round, (entrants[i], entrants[i + 1]), planned) for i in range(0, len(entrants), 2)]


def _plan(losers_round: int, sources: tuple[_Source, _Source], planned: list[_LosersMatch]) -> _LosersMatch:
    """A losers' game between two sources, marked as collapsed or void when a side can
    never have anyone, which is when it traces back to a main-bracket bye."""
    match = _LosersMatch(losers_round, sources)
    present = [source for source in map(_resolved, sources) if source is not None]
    if len(present) == 2:
        match.sources = tuple(present)
        planned.append(match)
    elif present:
        match.collapsed_to = present[0]
    else:
        match.void = True
    return match


def _resolved(source: _Source) -> Optional[_Source]:
    """Where an entrant from `source` really comes from, past any collapsed games, or None
    if nobody can come from it."""
    while isinstance(source, _LosersMatch) and source.collapsed_to is not None:
        source = source.collapsed_to
    if isinstance(source, _LosersMatch) and source.void:
        return None
    if isinstance(source, _MainLoser) and source.spec.round == 1 and None in (source.spec.team_a, source.spec.team_b):
        return None  # a bye has no loser
    return source


def _place_losers_matches(planned: list[_LosersMatch]) -> dict[int, MatchSpec]:
    """A spec for each losers' game that's played (by the id() of its plan), numbered
    round by round with no gaps, with each one's sources linked into it."""
    numbering = {old: new for new, old in enumerate(sorted({m.round for m in planned}), start=1)}
    spec_of = {}
    for losers_round in sorted(numbering):
        in_round = [m for m in planned if m.round == losers_round]
        for slot_index, match in enumerate(in_round):
            spec_of[id(match)] = MatchSpec(round=numbering[losers_round], slot_index=slot_index, bracket="L")
    for match in planned:
        for side, source in zip(("A", "B"), match.sources):
            _send(source, spec_of[id(match)].key, side, spec_of)
    return spec_of


def _send(source: _Source, target: SpecKey, side: str, spec_of: dict[int, MatchSpec]) -> None:
    """Point `source` at a side of the match `target`: a main-bracket match sends its
    loser there, and a losers' match its winner."""
    if isinstance(source, _MainLoser):
        source.spec.loser_feeds_into, source.spec.loser_feeds_into_side = target, side
        return
    spec = spec_of[id(source)]
    spec.feeds_into_bracket, spec.feeds_into_round, spec.feeds_into_slot_index = target
    spec.feeds_into_side = side


_FORMATS: dict[str, Format] = {fmt.name: fmt for fmt in (SingleElimination(), DoubleElimination())}


def get(name: Optional[str]) -> Format:
    """The format called `name` (a tournament's `format`). Raises UnsupportedFormat for any
    format this module doesn't know, such as a 5v5 event, which has no matches."""
    try:
        return _FORMATS[name]
    except KeyError:
        raise UnsupportedFormat(f"There's no match format called {name!r}.") from None
