import os
import random
import sys
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

import db
import formats
from common import load_bracket_embed
from bracket import (
    BracketError,
    Match,
    build_feeder_index,
    bracket_order,
    final_match,
    is_bye,
    next_match_to_pick,
    resolvable_matches,
    resolve_all_slots,
)
from helpers import numbered
from labels import advance_text, round_name
from tournament_builder import close_registration

DOUBLE = formats.get("double_elim")


@pytest.fixture
def conn(tmp_path):
    conn = db.get_connection(tmp_path / "test.db")
    db.init_db(conn)
    yield conn
    conn.close()


def _matches_from_specs(specs) -> dict[int, Match]:
    """The draw as db would load it: ids are spec positions."""
    id_of = {spec.key: i for i, spec in enumerate(specs)}
    return numbered({
        i: Match(id=i, round=s.round, slot_index=s.slot_index, team_a_id=s.team_a, team_b_id=s.team_b,
                 feeds_into_match_id=id_of.get(s.winner_target), feeds_into_side=s.feeds_into_side,
                 loser_feeds_into_match_id=id_of.get(s.loser_feeds_into), loser_feeds_into_side=s.loser_feeds_into_side,
                 bracket=s.bracket)
        for i, s in enumerate(specs)
    })


@pytest.mark.parametrize("count", range(2, 18))
def test_every_entrant_needs_two_losses_to_go_out(count):
    """2n-2 games before the reset: every entrant but the champion loses twice, except the
    one the champion beats in the grand final, who loses only once if there's no reset."""
    matches = _matches_from_specs(DOUBLE.draw(list(range(1, count + 1))))
    games = [m for m in matches.values() if not is_bye(m)]
    assert len(games) == 2 * count - 1  # including the reset, which may not be needed
    feeders = build_feeder_index(list(matches.values()))
    # No losers' game is left with a side nobody can reach.
    for match in matches.values():
        if match.bracket == "L":
            assert set(feeders[match.id]) == {"A", "B"} and None not in feeders[match.id].values()


def _play(conn, tournament_id, rng, choose=None):
    """Record a winner for every ready match until the tournament completes. Returns the
    played games as (match, winner, loser)."""
    played = []
    while db.get_tournament(conn, tournament_id)["status"] == "in_progress":
        matches_by_id, feeders, _ = db.load_bracket(conn, tournament_id)
        outcomes = db.get_outcomes(conn, tournament_id)
        ready = resolvable_matches(matches_by_id, feeders, outcomes.winners.get, outcomes.decided)
        assert ready, "the tournament is stuck"
        match = min(ready, key=bracket_order)
        slots = resolve_all_slots(matches_by_id, outcomes.winners.get, feeders)
        teams = slots[match.id]
        winner = choose(match, teams) if choose else rng.choice(teams)
        db.record_result(conn, tournament_id, match.id, winner, 1)
        played.append((match, winner, teams[1] if winner == teams[0] else teams[0]))
    return played


def _drawn(conn, count, seeding="random", name=lambda i: f"P{i + 1}"):
    tournament_id = db.open_registration(conn, 1, "Double", 99, None, None, seeding, "double_elim")
    for i in range(count):
        db.register_entrant(conn, tournament_id, name(i), None)
    close_registration(conn, tournament_id, random.Random(count))
    db.set_tournament_status(conn, tournament_id, "in_progress")
    return tournament_id


@pytest.mark.parametrize("count", [2, 3, 4, 5, 6, 7, 8, 9, 12, 16])
@pytest.mark.parametrize("seed", range(4))
def test_a_played_through_double_elimination_ends_with_one_unbeaten_or_once_beaten_champion(conn, count, seed):
    tournament_id = _drawn(conn, count)
    played = _play(conn, tournament_id, random.Random(seed))
    losses = Counter(loser for _, _, loser in played)
    result, _, _ = db.load_final_results(conn, tournament_id)
    assert losses[result.champion] <= 1
    assert losses[result.runner_up] == 2 or (losses[result.runner_up] == 1 and played[-1][0].round == 1)
    assert all(losses[team] == 2 for team in db.get_teams(conn, tournament_id)
               if team not in (result.champion, result.runner_up))
    assert len(played) in (2 * count - 2, 2 * count - 1)
    # Nobody plays someone twice in a row, unless only the grand finals are left.
    for team in db.get_teams(conn, tournament_id):
        opponents = [(m, w if l == team else l) for m, w, l in played if team in (w, l)]
        for (_, first), (second_match, second) in zip(opponents, opponents[1:]):
            assert first != second or second_match.bracket == "GF" or count <= 3


def test_the_reset_is_only_played_when_the_losers_champion_wins_the_first_grand_final(conn):
    tournament_id = _drawn(conn, 4)
    # Side A of the grand final is the main-bracket champion; the losers' champion (B) wins.
    played = _play(conn, tournament_id, None, lambda match, teams: teams[1] if match.bracket == "GF" else teams[0])
    assert [m.bracket for m, _, _ in played[-2:]] == ["GF", "GF"]

    other = db.open_registration(conn, 1, "Other", 99, None, None, "random", "double_elim")
    for i in range(4):
        db.register_entrant(conn, other, f"Q{i + 1}", None)
    close_registration(conn, other, random.Random(0))
    db.set_tournament_status(conn, other, "in_progress")
    played = _play(conn, other, None, lambda match, teams: teams[0])
    assert played[-1][0].bracket == "GF" and played[-2][0].bracket != "GF"
    assert db.get_tournament(conn, other)["status"] == "completed"
    reset = final_match(db.get_matches(conn, other))
    assert reset.id in db.get_outcomes(conn, other).empty


def test_a_withdrawn_entrant_gives_walkovers_in_both_brackets(conn):
    tournament_id = _drawn(conn, 8)
    matches_by_id, feeders, teams_by_id = db.load_bracket(conn, tournament_id)
    quitter = next(iter(teams_by_id))
    db.withdraw_entrant(conn, tournament_id, quitter, "dropped", None)
    outcomes = db.get_outcomes(conn, tournament_id)
    first = next(m for m in matches_by_id.values() if m.bracket == "W" and m.round == 1
                 and quitter in (m.team_a_id, m.team_b_id))
    assert first.id in outcomes.walkovers
    # Their loss sends them into the losers' bracket, where they give another walkover once it's their turn.
    played = _play(conn, tournament_id, random.Random(1))
    assert quitter not in {team for _, w, l in played for team in (w, l)}
    outcomes = db.get_outcomes(conn, tournament_id)
    assert sum(1 for m in outcomes.walkovers if db.get_matches(conn, tournament_id)[m].bracket == "L") >= 1


def test_predictions_skip_a_reset_the_picks_dont_call_for():
    matches = _matches_from_specs(DOUBLE.draw([1, 2, 3, 4]))
    feeders = build_feeder_index(list(matches.values()))
    picks = {}
    while (match := next_match_to_pick(matches, picks, feeders)) is not None:
        slots = resolve_all_slots(matches, picks.get, feeders)
        picks[match.id] = slots[match.id][0]  # side A every time: the main-bracket champion wins the grand final
    assert final_match(matches).id not in picks
    assert len(picks) == 2 * 4 - 2


def test_round_names_and_where_the_loser_drops(conn):
    tournament_id = _drawn(conn, 4)
    matches_by_id, feeders, teams_by_id = db.load_bracket(conn, tournament_id)
    names = sorted({round_name(m) for m in matches_by_id.values()})
    assert names == ["Grand Final", "Grand Final reset", "Losers' Round 1", "Losers' Round 2", "Round 1", "Round 2"]
    first = min((m for m in matches_by_id.values() if m.bracket == "W"), key=bracket_order)
    db.record_result(conn, tournament_id, first.id, first.team_a_id, 1)
    outcomes = db.get_outcomes(conn, tournament_id)
    text = advance_text(first, first.team_a_id, matches_by_id, feeders, outcomes, teams_by_id, "Double")
    loser = teams_by_id[first.team_b_id]["name"]
    assert "advances to Round 2" in text and f"**{loser}** drops to Losers' Round 1." in text


def test_a_double_elimination_too_big_for_one_post_is_refused_at_close(conn):
    tournament_id = db.open_registration(conn, 1, "Big", 99, None, None, "random", "double_elim")
    for i in range(DOUBLE.max_entrants + 1):
        db.register_entrant(conn, tournament_id, f"P{i + 1}", None)
    with pytest.raises(BracketError, match="at most 20 entrants"):
        close_registration(conn, tournament_id, random.Random(0))
    assert db.get_tournament(conn, tournament_id)["status"] == "registration"


def test_the_biggest_double_elimination_fits_in_one_post_even_with_long_names(conn):
    tournament_id = _drawn(conn, DOUBLE.max_entrants, name=lambda i: f"Player {i + 1:02} " + "W" * 90)
    longest = 0

    def choose(match, teams):
        nonlocal longest
        embed = load_bracket_embed(conn, db.get_tournament(conn, tournament_id))
        longest = max(longest, len(embed.description))
        return teams[1]  # the lower side, so the losers' champion forces a reset

    _play(conn, tournament_id, random.Random(0), choose)
    assert longest <= 4096
