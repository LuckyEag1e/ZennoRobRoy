import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

import formats
from bracket import Match, build_feeder_index, later_matches, resolve_all_slots, settle
from helpers import numbered


def _winner_and_loser_tree():
    """Two first-round games; the winners meet in match 3 and the losers in match 4."""
    return numbered({
        1: Match(id=1, round=1, slot_index=0, team_a_id=10, team_b_id=20, feeds_into_match_id=3,
                 feeds_into_side="A", loser_feeds_into_match_id=4, loser_feeds_into_side="A"),
        2: Match(id=2, round=1, slot_index=1, team_a_id=30, team_b_id=40, feeds_into_match_id=3,
                 feeds_into_side="B", loser_feeds_into_match_id=4, loser_feeds_into_side="B"),
        3: Match(id=3, round=2, slot_index=0),
        4: Match(id=4, round=2, slot_index=0, bracket="L"),
    })


def test_a_loser_feed_sends_the_loser_once_the_feeder_has_a_winner():
    matches = _winner_and_loser_tree()
    feeders = build_feeder_index(list(matches.values()))
    assert feeders[4]["A"].takes == "loser"
    slots = resolve_all_slots(matches, {1: 10}.get, feeders)
    assert slots[3] == (10, None)
    assert slots[4] == (20, None)
    slots = resolve_all_slots(matches, {1: 10, 2: 40}.get, feeders)
    assert slots[4] == (20, 30)


def test_a_withdrawn_loser_gives_a_walkover_in_the_match_they_drop_into():
    matches = _winner_and_loser_tree()
    feeders = build_feeder_index(list(matches.values()))
    outcomes = settle(matches, feeders, {1: 10, 2: 40}, {}, withdrawn={20})
    assert outcomes.winners[4] == 30 and 4 in outcomes.walkovers


def test_later_matches_follow_the_loser_too():
    matches = _winner_and_loser_tree()
    assert [m.id for m in later_matches(matches[1], matches)] == [3, 4]


def test_a_match_with_stored_teams_in_a_later_round_is_played_in_that_round():
    matches = numbered({7: Match(id=7, round=3, slot_index=0, team_a_id=1, team_b_id=2, bracket="RR")})
    assert matches[7].played_round == 3
    assert resolve_all_slots(matches, {}.get, build_feeder_index(list(matches.values())))[7] == (1, 2)


def test_single_elimination_draws_seeds_into_a_tree():
    specs = formats.get("single_elim").draw([1, 2, 3, 4])
    assert [(s.team_a, s.team_b) for s in specs if s.round == 1] == [(1, 4), (2, 3)]
    assert len(specs) == 3


def test_a_format_with_no_matches_is_refused():
    with pytest.raises(formats.UnsupportedFormat):
        formats.get("lobbies")
