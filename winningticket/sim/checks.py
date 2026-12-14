"""What the simulation checks after every step. Each check returns a list of problems as
plain strings; the harness records them against the step that caused them."""

from __future__ import annotations

import re
import sqlite3

import discord

import coordination
import db
import formats
import lobbies
import lobby_db
from bracket import resolve_all_slots
from sim.discord_fakes import FakeMessage

# Discord's limits, past which it rejects a message outright.
CONTENT_LIMIT = 2000
EMBED_TOTAL_LIMIT = 6000
EMBED_TITLE_LIMIT = 256
EMBED_DESCRIPTION_LIMIT = 4096
EMBED_FIELDS_LIMIT = 25
FIELD_NAME_LIMIT = 256
FIELD_VALUE_LIMIT = 1024
BUTTON_LABEL_LIMIT = 80
SELECT_OPTIONS_LIMIT = 25
SELECT_LABEL_LIMIT = 100


def message_problems(message: FakeMessage) -> list[str]:
    problems = []
    if message.deleted:
        return problems
    if not message.content and not message.embeds and message.view is None:
        problems.append("empty message (Discord rejects these)")
    if message.content and len(message.content) > CONTENT_LIMIT:
        problems.append(f"content is {len(message.content)} characters (limit {CONTENT_LIMIT})")
    for embed in message.embeds:
        problems += _embed_problems(embed)
    if message.view is not None:
        problems += _view_problems(message.view)
    return problems


def _embed_problems(embed: discord.Embed) -> list[str]:
    problems = []
    if len(embed) > EMBED_TOTAL_LIMIT:
        problems.append(f"embed totals {len(embed)} characters (limit {EMBED_TOTAL_LIMIT})")
    if embed.title and len(embed.title) > EMBED_TITLE_LIMIT:
        problems.append(f"embed title is {len(embed.title)} characters")
    if embed.description and len(embed.description) > EMBED_DESCRIPTION_LIMIT:
        problems.append(f"embed description is {len(embed.description)} characters")
    if len(embed.fields) > EMBED_FIELDS_LIMIT:
        problems.append(f"embed has {len(embed.fields)} fields")
    for embed_field in embed.fields:
        if not embed_field.name or not str(embed_field.name).strip():
            problems.append("embed field with an empty name")
        elif len(embed_field.name) > FIELD_NAME_LIMIT:
            problems.append(f"embed field name is {len(embed_field.name)} characters")
        if not embed_field.value or not str(embed_field.value).strip():
            problems.append(f"embed field '{embed_field.name}' has an empty value")
        elif len(embed_field.value) > FIELD_VALUE_LIMIT:
            problems.append(f"embed field '{embed_field.name}' value is {len(embed_field.value)} characters")
    return problems


def _view_problems(view: discord.ui.View) -> list[str]:
    problems = []
    for item in view.children:
        if isinstance(item, discord.ui.Button) and item.label and len(item.label) > BUTTON_LABEL_LIMIT:
            problems.append(f"button label is {len(item.label)} characters")
        if isinstance(item, discord.ui.Select):
            if not item.options:
                problems.append("select menu with no options")
            if len(item.options) > SELECT_OPTIONS_LIMIT:
                problems.append(f"select menu has {len(item.options)} options")
            for option in item.options:
                if len(option.label) > SELECT_LABEL_LIMIT:
                    problems.append(f"select option label is {len(option.label)} characters")
    return problems


def organizer_commands_named(message: FakeMessage, organizer_commands: set[str]) -> list[str]:
    """Organizer commands a public message mentions. Public posts shouldn't point
    players at commands they can't use."""
    if not message.public or message.deleted:
        return []
    text = message.text()
    return [
        f"public message names organizer command /{name}"
        for name in sorted(organizer_commands)
        if re.search(rf"/{re.escape(name)}(?![\w-])", text)
    ]


def _call_problems(conn: sqlite3.Connection, tournament: sqlite3.Row, outcomes) -> list[str]:
    """What's wrong with the tournament's called matches: each must be undecided, still
    between the sides it called, readied by both before it starts (unless a side has no
    account), and started before it holds a room."""
    name = tournament["name"]
    problems = []
    matches_by_id, feeders, _ = db.load_bracket(conn, tournament["id"])
    slots = resolve_all_slots(matches_by_id, outcomes.winners.get, feeders)
    for call in db.get_calls(conn, tournament["id"]):
        match_id = call["match_id"]
        teams = (call["team_a_id"], call["team_b_id"])
        if match_id in outcomes.decided:
            problems.append(f"'{name}' still has a call on decided match {match_id}")
        elif set(slots[match_id]) != set(teams):
            problems.append(f"'{name}' has a call on match {match_id} for a matchup that changed")
        if call["room_id"] is not None and call["started_at"] is None:
            problems.append(f"'{name}' gave match {match_id} a room before it started")
        if (call["started_at"] is not None and coordination.needs_ready_up(conn, teams)
                and db.get_ready_teams(conn, match_id) != set(teams)):
            problems.append(f"'{name}' started match {match_id} before both sides were ready")
    return problems


def _room_problems(conn: sqlite3.Connection, guild_id: int) -> list[str]:
    """A room plays one match at a time, across every tournament in the server."""
    held = [row["room_id"] for row in conn.execute(
        """SELECT c.room_id FROM match_calls c JOIN matches m ON m.id = c.match_id
           JOIN tournaments t ON t.id = m.tournament_id WHERE t.guild_id = ? AND c.room_id IS NOT NULL""",
        (guild_id,))]
    return [f"room {room} is held by {held.count(room)} matches at once"
            for room in sorted(set(held)) if held.count(room) > 1]


def _lobby_problems(conn: sqlite3.Connection, tournament: sqlite3.Row) -> list[str]:
    """What should always hold for a 5v5 event: captains are on their own team and have an
    account, nobody is in two places or still placed after leaving, and the event is
    completed exactly when every lobby has its result."""
    name = tournament["name"]
    problems = []
    drawn = lobby_db.get_lobbies(conn, tournament["id"])
    if tournament["status"] == "registration":
        return [f"'{name}' is still in registration but has lobbies"] if drawn else []
    signups = {s.team_id: s for s in lobby_db.get_signups(conn, tournament["id"])}
    waitlist = lobby_db.get_waitlist(conn, tournament["id"])
    placed = [player for lobby in drawn for player in lobby.players]
    for player in set(placed) & set(waitlist):
        problems.append(f"'{name}': {signups[player].name} is both in a lobby and on the waitlist")
    for player in placed + waitlist:
        if signups[player].withdrawn:
            problems.append(f"'{name}': {signups[player].name} left but still holds a place")
    for lobby in drawn:
        for side in lobby_db.SIDES:
            team = lobby.teams[side]
            if len(team.players) > lobbies.MAX_LOBBY // 2:
                problems.append(f"'{name}' lobby {lobby.number} team {side} has {len(team.players)} players")
            if team.captain is not None and team.captain not in team.players:
                problems.append(f"'{name}' lobby {lobby.number} team {side}'s captain isn't on the team")
            elif team.captain is not None and signups[team.captain].user_id is None:
                problems.append(f"'{name}' lobby {lobby.number} team {side}'s captain has no account")
        entries = lobby_db.get_entries(conn, lobby.id)
        if entries and not lobby_db.races_over(lobby, lobby_db.get_finished_sides(conn, lobby.id)):
            problems.append(f"'{name}' lobby {lobby.number} has points entered before both captains finished")
    finished = bool(drawn) and all(lobby_db.get_result(conn, lobby.id) is not None for lobby in drawn)
    if tournament["status"] == "in_progress" and finished:
        problems.append(f"'{name}' has every lobby's result but is still in_progress")
    if tournament["status"] in ("completed", "concluded") and not finished:
        problems.append(f"'{name}' is {tournament['status']} but a lobby has no result")
    return problems


def database_problems(conn: sqlite3.Connection, guild_id: int) -> list[str]:
    problems = []
    for tournament in conn.execute("SELECT * FROM tournaments WHERE guild_id = ?", (guild_id,)):
        name, status = tournament["name"], tournament["status"]
        if tournament["format"] == "lobbies":
            problems += _lobby_problems(conn, tournament)
            continue
        matches_by_id, _, _ = db.load_bracket(conn, tournament["id"])
        if status == "registration":
            if matches_by_id:
                problems.append(f"'{name}' is still in registration but has {len(matches_by_id)} matches")
            continue
        if not matches_by_id:
            problems.append(f"'{name}' is {status} but has no bracket")
            continue
        finals = [m for m in matches_by_id.values() if m.feeds_into_match_id is None]
        if tournament["format"] == "single_elim" and len(finals) != 1:
            problems.append(f"'{name}' has {len(finals)} matches with nothing after them (expected one final)")
            continue
        outcomes = db.get_outcomes(conn, tournament["id"])
        if outcomes.stale:
            problems.append(f"'{name}' has results or skips that no longer fit the bracket: {outcomes.stale}")
        complete = formats.get(tournament["format"]).is_complete(matches_by_id, outcomes)
        if status in ("setup", "predictions_open") and outcomes.played:
            problems.append(f"'{name}' is {status} but already has {len(outcomes.played)} results")
        if status in ("completed", "concluded") and not complete:
            problems.append(f"'{name}' is {status} but not every match it needs is decided")
        voted = {row["match_id"] for row in conn.execute(
            "SELECT r.match_id FROM result_reports r JOIN matches m ON m.id = r.match_id WHERE m.tournament_id = ?",
            (tournament["id"],))}
        if voted & outcomes.decided:
            problems.append(f"'{name}' still has players' votes on decided matches: {sorted(voted & outcomes.decided)}")
        if status == "in_progress" and complete:
            problems.append(f"'{name}' has every match it needs decided but is still in_progress")
        problems += _call_problems(conn, tournament, outcomes)
    problems += _room_problems(conn, guild_id)
    for row in conn.execute("SELECT id FROM feedback WHERE trim(message) = ''"):
        problems.append(f"blank feedback #{row['id']} was stored")
    return problems
