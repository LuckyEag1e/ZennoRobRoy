"""Pure bracket logic: tree generation, slot derivation, scoring, pick-distribution stats.

No discord.py or sqlite3 imports here on purpose -- this module operates on plain
dataclasses/dicts so it can be unit tested without a database or a running bot.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Optional


class BracketError(ValueError):
    pass


SpecKey = tuple[str, int, int]  # (bracket, round, slot_index), which tells specs apart


@dataclass
class MatchSpec:
    """A match a format draws, before DB ids exist. Matches it feeds into are named by
    their SpecKey."""

    round: int
    slot_index: int
    team_a: Optional[int] = None  # stored teams, for a match no other match feeds into
    team_b: Optional[int] = None
    feeds_into_round: Optional[int] = None
    feeds_into_slot_index: Optional[int] = None
    feeds_into_side: Optional[str] = None  # 'A' or 'B'
    bracket: str = "W"
    feeds_into_bracket: Optional[str] = None  # None for the match's own bracket
    loser_feeds_into: Optional[SpecKey] = None
    loser_feeds_into_side: Optional[str] = None

    @property
    def key(self) -> SpecKey:
        return (self.bracket, self.round, self.slot_index)

    @property
    def winner_target(self) -> Optional[SpecKey]:
        if self.feeds_into_round is None:
            return None
        return (self.feeds_into_bracket or self.bracket, self.feeds_into_round, self.feeds_into_slot_index)


@dataclass
class Match:
    """A match as persisted in the DB (or an equivalent in-memory fixture)."""

    id: int
    round: int
    slot_index: int
    team_a_id: Optional[int] = None
    team_b_id: Optional[int] = None
    feeds_into_match_id: Optional[int] = None
    feeds_into_side: Optional[str] = None  # 'A' or 'B'
    # Where the loser goes, in formats that give losers another game.
    loser_feeds_into_match_id: Optional[int] = None
    loser_feeds_into_side: Optional[str] = None
    bracket: str = "W"  # which part of the tournament it's in: "W" is the main bracket
    # The round players see, which also sets the points. It differs from `round` (the tree
    # column) when byes meet: their match sits in round 2 of the tree but is both teams'
    # first game. Left unset until assign_played_rounds() numbers the whole tree.
    played_round: Optional[int] = None


@dataclass
class Feeder:
    """The match that fills one side of another, and whether its winner or its loser goes there."""

    match: Match
    takes: str  # 'winner' or 'loser'


FeederIndex = dict[int, dict[str, Optional[Feeder]]]
Slots = dict[int, tuple[Optional[int], Optional[int]]]  # match id -> (team on side A, team on side B)


@dataclass
class Podium:
    champion: Optional[int]
    runner_up: Optional[int]
    third_places: list[int]  # both semi-final losers: there's no third-place game


@dataclass
class UserScore:
    user_id: int
    points: int
    correct_picks: int
    possible_picks: int


@dataclass
class Outcomes:
    """How every decided match ended, worked out by settle() from what was recorded."""

    winners: dict[int, int]  # match id -> winner, for played games and walkovers
    walkovers: set[int]  # matches in `winners` won without a game
    skipped: set[int]  # matches someone called off with no winner
    empty: set[int]  # matches with nobody left to play them, after withdrawals or skips
    stale: list[int]  # recorded results and skips that no longer fit the bracket
    forfeits: set[int] = field(default_factory=set)  # walkovers recorded because a side never readied up

    @property
    def played(self) -> dict[int, int]:
        """Winners of games that were really played. Only these score picks or change ratings."""
        return {match_id: winner for match_id, winner in self.winners.items() if match_id not in self.walkovers}

    @property
    def decided(self) -> set[int]:
        return set(self.winners) | self.skipped | self.empty

    @property
    def from_withdrawals(self) -> set[int]:
        """Matches withdrawals settled with no game, which nothing recorded, so only
        reinstating undoes them: walkovers, and matches with nobody left."""
        return (self.walkovers - self.forfeits) | self.empty


WinnerLookup = Callable[[int], Optional[int]]


def is_bye(match: Match) -> bool:
    """A round-1 match with only one real team -- it auto-advances with no game played."""
    if match.round != 1:
        return False
    return (match.team_a_id is None) != (match.team_b_id is None)


def bye_team_id(match: Match) -> Optional[int]:
    """The sole team in a bye match, or None if `match` isn't a bye."""
    if not is_bye(match):
        return None
    return match.team_a_id if match.team_a_id is not None else match.team_b_id


def effective_winner(match: Match, winner_of: WinnerLookup) -> Optional[int]:
    """A match's winner for tree-advancement purposes: the automatic bye winner,
    or whatever `winner_of` reports (real results or a user's own predictions)."""
    bye_winner = bye_team_id(match)
    if bye_winner is not None:
        return bye_winner
    return winner_of(match.id)


def check_matchup_count(count: int) -> None:
    """A single-elimination bracket only works with a power-of-2 number of round-1 matchups."""
    if count < 1 or (count & (count - 1)) != 0:
        raise BracketError(
            f"{count} round-1 matchups given; the number of matchups must be a "
            f"power of 2 (1, 2, 4, 8, 16, 32, ...)"
        )


def assign_played_rounds(matches_by_id: dict[int, Match], feeders_by_target: FeederIndex) -> None:
    """Number each match by the round it's played in: one round after the later
    of its feeder games. A match with no feeders is played in its own round, except a bye,
    which has no game and gets 0."""
    numbered: dict[int, int] = {}

    def number(match: Match) -> int:
        if match.id not in numbered:
            feeders = [feeder.match for feeder in feeders_by_target.get(match.id, {}).values() if feeder is not None]
            if feeders:
                numbered[match.id] = 1 + max(number(feeder) for feeder in feeders)
            else:
                numbered[match.id] = 0 if is_bye(match) else match.round
        return numbered[match.id]

    for match in matches_by_id.values():
        match.played_round = number(match)


def byes_in_round(matches_by_id: dict[int, Match], round_num: int) -> list[Match]:
    """Matches whose winner (or, for a round-1 bye, whose only team) sits out `round_num`
    waiting for their next game, in bracket order. Only the main bracket has byes: in double
    elimination, waiting for the other bracket to catch up isn't one."""
    waiting = []
    for match in matches_by_id.values():
        next_match = matches_by_id.get(match.feeds_into_match_id)
        if (next_match is not None and match.bracket == next_match.bracket == "W"
                and match.played_round < round_num < next_match.played_round):
            waiting.append(match)
    return sorted(waiting, key=bracket_order)


def rounds(matches_by_id: dict[int, Match]) -> list[int]:
    return sorted({m.played_round for m in matches_by_id.values() if m.played_round >= 1})


# Which part of a tournament comes first among games played in the same round.
_BRACKET_RANK = {"W": 0, "L": 1, "GF": 2}


def bracket_order(match: Match) -> tuple[int, int, int, int]:
    """Sort key: earlier rounds first, then the main bracket before the losers' bracket,
    then top to bottom. In the main bracket that's the match's first round-1 row, which
    compares matches from different tree columns."""
    if match.bracket == "W":
        return (match.played_round, 0, match.slot_index << (match.round - 1), 0)
    return (match.played_round, _BRACKET_RANK[match.bracket], match.round, match.slot_index)


def final_match(matches_by_id: dict[int, Match]) -> Match:
    """The last match, which nothing feeds into: the final, or in double elimination the
    grand final reset."""
    return next(m for m in matches_by_id.values() if m.feeds_into_match_id is None)


def is_bracket_reset(match: Match) -> bool:
    """The second grand final of a double elimination. It's only played when the
    losers'-bracket champion (side B) wins the first, since it's their first loss."""
    return match.bracket == "GF" and match.round == 2


def deciding_match(matches_by_id: dict[int, Match], slots: Slots) -> Match:
    """The game that decides the champion: the final, or in double elimination the reset
    when it's needed and the first grand final otherwise."""
    final = final_match(matches_by_id)
    if is_bracket_reset(final) and None in slots[final.id]:
        return next(m for m in matches_by_id.values() if m.feeds_into_match_id == final.id)
    return final


def next_match_to_pick(matches_by_id: dict[int, Match], picks: dict[int, int],
                       feeders_by_target: FeederIndex) -> Optional[Match]:
    """The first match in bracket order that still needs a pick, or None once the bracket is
    complete. Deriving it from the picks (rather than counting steps) means a repeated or
    stale click can't skip a match. A match with no matchup in this bracket of picks, like
    a grand final reset the picks don't call for, needs no pick."""
    memo: Slots = {}
    for match in sorted(matches_by_id.values(), key=bracket_order):
        if is_bye(match) or match.id in picks:
            continue
        if None not in resolve_slot(match, matches_by_id, picks.get, feeders_by_target, memo):
            return match
    return None


def matches_in_round(matches_by_id: dict[int, Match], round_num: int) -> list[Match]:
    return sorted((m for m in matches_by_id.values() if m.played_round == round_num), key=bracket_order)


def generate_tree(team_pairs: list[tuple[Optional[int], Optional[int]]]) -> list[MatchSpec]:
    """Build the full single-elimination match tree from round-1 pairs.

    `team_pairs` is a list of (team_a_id, team_b_id) in top-to-bottom bracket
    order. Its length must be a power of two. Round r matches 2*i and 2*i+1
    feed into round r+1 match i (sides A and B respectively). Either side of a
    pair may be None to represent a bye -- the other team auto-advances.
    """
    check_matchup_count(len(team_pairs))

    all_specs: list[MatchSpec] = []
    current_round = [
        MatchSpec(round=1, slot_index=i, team_a=a, team_b=b)
        for i, (a, b) in enumerate(team_pairs)
    ]
    all_specs.extend(current_round)

    round_num = 1
    while len(current_round) > 1:
        next_round: list[MatchSpec] = []
        for i in range(0, len(current_round), 2):
            left = current_round[i]
            right = current_round[i + 1]
            next_slot_index = i // 2
            left.feeds_into_round = round_num + 1
            left.feeds_into_slot_index = next_slot_index
            left.feeds_into_side = "A"
            right.feeds_into_round = round_num + 1
            right.feeds_into_slot_index = next_slot_index
            right.feeds_into_side = "B"
            next_round.append(MatchSpec(round=round_num + 1, slot_index=next_slot_index))
        all_specs.extend(next_round)
        current_round = next_round
        round_num += 1

    return all_specs


def build_feeder_index(matches: list[Match]) -> FeederIndex:
    """Return {match_id: {'A': Feeder or None, 'B': Feeder or None}} for every match that
    another match feeds into."""
    index: FeederIndex = {}
    for m in matches:
        for target, side, takes in ((m.feeds_into_match_id, m.feeds_into_side, "winner"),
                                    (m.loser_feeds_into_match_id, m.loser_feeds_into_side, "loser")):
            if target is not None:
                index.setdefault(target, {"A": None, "B": None})[side] = Feeder(m, takes)
    return index



def resolve_slot(
    match: Match,
    matches_by_id: dict[int, Match],
    winner_of: WinnerLookup,
    feeders_by_target: FeederIndex,
    memo: Optional[Slots] = None,
) -> tuple[Optional[int], Optional[int]]:
    """Return (team_a_id, team_b_id) occupying this match, per `winner_of`.

    A side that no match feeds into holds the team stored on the match row, as round 1
    does. A fed side holds the feeder's winner or loser, as reported by `winner_of`, which
    the caller points at either real match_results or one user's own predictions. A grand
    final reset only holds anyone once side B has won the first grand final.
    """
    if memo is None:
        memo = {}
    if match.id not in memo and is_bracket_reset(match):
        first_final = feeders_by_target[match.id]["A"].match
        sides = resolve_slot(first_final, matches_by_id, winner_of, feeders_by_target, memo)
        winner = winner_of(first_final.id)
        memo[match.id] = (winner, sides[0]) if winner is not None and winner == sides[1] else (None, None)
    if match.id not in memo:
        feeders = feeders_by_target.get(match.id, {})
        stored = {"A": match.team_a_id, "B": match.team_b_id}
        memo[match.id] = tuple(
            stored[side] if feeders.get(side) is None
            else _fed_team(feeders[side], matches_by_id, winner_of, feeders_by_target, memo)
            for side in ("A", "B")
        )
    return memo[match.id]


def _fed_team(feeder: Feeder, matches_by_id: dict[int, Match], winner_of: WinnerLookup,
              feeders_by_target: FeederIndex, memo: Slots) -> Optional[int]:
    """The team a feeder sends on: its winner, or its loser once it has a winner."""
    winner = effective_winner(feeder.match, winner_of)
    if feeder.takes == "winner" or winner is None:
        return winner
    team_a, team_b = resolve_slot(feeder.match, matches_by_id, winner_of, feeders_by_target, memo)
    return {team_a: team_b, team_b: team_a}.get(winner)


def resolve_all_slots(
    matches_by_id: dict[int, Match],
    winner_of: WinnerLookup,
    feeders_by_target: FeederIndex,
) -> Slots:
    memo: Slots = {}
    for match in matches_by_id.values():
        resolve_slot(match, matches_by_id, winner_of, feeders_by_target, memo)
    return memo


def matches_with_both_teams(
    matches_by_id: dict[int, Match],
    slots: Slots,
) -> list[Match]:
    """Matches whose two teams are both known, in bracket order, whether or not they've been played."""
    known = [m for m in matches_by_id.values() if slots[m.id][0] is not None and slots[m.id][1] is not None]
    return sorted(known, key=bracket_order)


def settle(
    matches_by_id: dict[int, Match],
    feeders_by_target: FeederIndex,
    recorded: dict[int, int],
    skips: dict[int, tuple[Optional[int], Optional[int]]],
    withdrawn: set[int],
    forfeits: frozenset[int] = frozenset(),
) -> Outcomes:
    """Work out how every match ended from what was recorded: `recorded` winners (those in
    `forfeits` won because the other side never showed up), `skips` (each with the matchup
    it called off), and the `withdrawn` entrants.

    A match nobody recorded is still decided once both of its sides are settled and at
    least one is missing: the one entrant still playing wins by walkover, and a match
    with nobody left is empty. A recorded result is stale once its winner is no longer in
    the match, and a skip once the matchup has changed, which happens after an earlier
    result is changed or cleared. The bracket is walked in order, so each match is judged
    against what's left of the ones before it."""
    outcomes = Outcomes(winners={}, walkovers=set(), skipped=set(), empty=set(), stale=[])

    def side_settled(feeder: Optional[Feeder]) -> bool:
        return feeder is None or is_bye(feeder.match) or feeder.match.id in outcomes.decided

    for match in sorted(matches_by_id.values(), key=bracket_order):
        if is_bye(match):
            continue
        teams = resolve_slot(match, matches_by_id, outcomes.winners.get, feeders_by_target)
        if match.id in recorded:
            if recorded[match.id] in teams:
                outcomes.winners[match.id] = recorded[match.id]
                if match.id in forfeits:
                    outcomes.walkovers.add(match.id)
                    outcomes.forfeits.add(match.id)
                continue
            outcomes.stale.append(match.id)
        elif match.id in skips:
            if skips[match.id] == teams:
                outcomes.skipped.add(match.id)
                continue
            outcomes.stale.append(match.id)

        feeders = feeders_by_target.get(match.id, {})
        if not all(side_settled(feeders.get(side)) for side in ("A", "B")):
            continue
        present = [team for team in teams if team is not None and team not in withdrawn]
        if not present:
            outcomes.empty.add(match.id)
        elif len(present) == 1:
            outcomes.winners[match.id] = present[0]
            outcomes.walkovers.add(match.id)
    return outcomes


def later_matches(match: Match, matches_by_id: dict[int, Match]) -> list[Match]:
    """Every later match whose teams depend on how `match` ends, through its winner or its
    loser, earliest first."""
    later: dict[int, Match] = {}
    to_follow = [match]
    while to_follow:
        current = to_follow.pop()
        for target_id in (current.feeds_into_match_id, current.loser_feeds_into_match_id):
            if target_id is not None and target_id not in later:
                later[target_id] = matches_by_id[target_id]
                to_follow.append(later[target_id])
    return sorted(later.values(), key=bracket_order)


def next_opponent(
    match: Match,
    matches_by_id: dict[int, Match],
    feeders_by_target: FeederIndex,
    winner_of: WinnerLookup,
) -> Optional[int]:
    """Who this match's winner will face next, or None if that isn't decided yet.
    Only meaningful when the winner has a next match."""
    following = matches_by_id[match.feeds_into_match_id]
    team_a, team_b = resolve_slot(following, matches_by_id, winner_of, feeders_by_target)
    return team_b if match.feeds_into_side == "A" else team_a


def resolvable_matches(
    matches_by_id: dict[int, Match],
    feeders_by_target: FeederIndex,
    winner_of: WinnerLookup,
    existing_results: set[int],
) -> list[Match]:
    """Matches whose real teams are both known but have no result recorded yet."""
    slots = resolve_all_slots(matches_by_id, winner_of, feeders_by_target)
    return [m for m in matches_with_both_teams(matches_by_id, slots) if m.id not in existing_results]


def round_points(match: Match) -> int:
    """What a correct pick is worth in single elimination: it doubles each round."""
    return 2 ** (match.played_round - 1)


def compute_leaderboard(
    matches_by_id: dict[int, Match],
    results_by_match: dict[int, int],
    predictions_by_user: dict[int, dict[int, int]],
    points_for: Callable[[Match], int] = round_points,
) -> list[UserScore]:
    """Score every user's predictions against real results.

    `predictions_by_user` maps user_id -> {match_id: predicted_winner_team_id}.
    Scoring compares predicted winner vs actual winner at the same match_id
    (tree position) -- this is correct regardless of whether the user's own
    derived matchup at that slot matches reality, because the predict flow
    only ever lets a user choose between the two teams their own prior picks
    produced.
    """
    scores: list[UserScore] = []
    for user_id, preds in predictions_by_user.items():
        points = 0
        correct_picks = 0
        possible_picks = 0
        for match in matches_by_id.values():
            actual_winner = results_by_match.get(match.id)
            if actual_winner is None:
                continue
            predicted_winner = preds.get(match.id)
            if predicted_winner is None:
                continue
            possible_picks += 1
            if predicted_winner == actual_winner:
                points += points_for(match)
                correct_picks += 1
        scores.append(
            UserScore(
                user_id=user_id,
                points=points,
                correct_picks=correct_picks,
                possible_picks=possible_picks,
            )
        )

    scores.sort(key=lambda s: (-s.points, s.user_id))
    return scores


def pick_distribution(
    matches_by_id: dict[int, Match],
    predictions_by_user: dict[int, dict[int, int]],
    round_num: int,
    team_a_id: int,
    team_b_id: int,
) -> dict[int, int]:
    """Count how many users predicted each of team_a_id/team_b_id to win
    *some* match at `round_num` -- not a specific match_id, since different
    users' predicted brackets can place a team in different match_ids once
    round >= 2. Returns {team_id: count}, including zero counts for both.
    """
    round_match_ids = {m.id for m in matches_by_id.values() if m.played_round == round_num}
    counts = {team_a_id: 0, team_b_id: 0}
    for preds in predictions_by_user.values():
        for match_id, predicted_winner in preds.items():
            if match_id not in round_match_ids:
                continue
            if predicted_winner in counts:
                counts[predicted_winner] += 1
    return counts


def played_games(
    matches_by_id: dict[int, Match],
    feeders_by_target: FeederIndex,
    outcomes: Outcomes,
) -> list[tuple[Match, int, int]]:
    """(match, winner, loser) for every game that was really played, in bracket order.
    A result naming a team that isn't in its match is left out, since it has no loser."""
    slots = resolve_all_slots(matches_by_id, outcomes.winners.get, feeders_by_target)
    games = []
    for match in sorted(matches_by_id.values(), key=bracket_order):
        winner = outcomes.played.get(match.id)
        team_a, team_b = slots[match.id]
        if winner is not None and winner in (team_a, team_b) and None not in (team_a, team_b):
            games.append((match, winner, team_b if winner == team_a else team_a))
    return games


def podium(
    matches_by_id: dict[int, Match],
    feeders_by_target: FeederIndex,
    outcomes: Outcomes,
) -> Podium:
    """The final's winner and loser, and the losers of the games that fed into the final.
    Losing without playing (by walkover) doesn't earn a place."""
    loser_of = {match.id: loser for match, _, loser in played_games(matches_by_id, feeders_by_target, outcomes)}
    final = final_match(matches_by_id)
    semi_finals = [f.match for f in feeders_by_target.get(final.id, {}).values() if f is not None and not is_bye(f.match)]
    third_places = [loser_of[m.id] for m in semi_finals if m.id in loser_of]
    return Podium(outcomes.winners.get(final.id), loser_of.get(final.id), third_places)


def ranked_places(scores: list[UserScore]) -> list[tuple[int, UserScore]]:
    """(place, score) for every score, best first. Tied points share a place, and the next
    place is skipped for each extra player tied (1, 1, 3)."""
    placed = []
    for i, score in enumerate(scores):  # already sorted by points, highest first
        place = i + 1 if i == 0 or score.points != scores[i - 1].points else placed[-1][0]
        placed.append((place, score))
    return placed


def top_places(scores: list[UserScore], places: int = 3) -> list[tuple[int, UserScore]]:
    """The ranked_places within the top `places`. Nobody places with 0 points."""
    return [(place, score) for place, score in ranked_places(scores) if score.points > 0 and place <= places]
