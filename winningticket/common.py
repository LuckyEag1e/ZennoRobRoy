"""Shared helpers used by multiple cogs: tournament lookup, autocomplete, match and winner pickers."""

from __future__ import annotations

import logging
import os
import sqlite3
import time
from dataclasses import dataclass
from typing import Awaitable, Callable, Iterable

import discord
from discord import app_commands

import db
from bracket import Match, resolve_all_slots
from embeds import render_bracket_embed
from labels import (CUSTOM_EMOJI_SETTINGS, bracket_notes, matchup_label, name_taken_message, team_label,
                    wrong_format_message)
from lobby_flow import lobby_signups_message

log = logging.getLogger("winningticket")

# A post further up its channel than this many messages has scrolled out of view.
POST_IN_VIEW = 5

def bot_plays_for_testing() -> bool:
    """With BOT_PLAYS_FOR_TESTING=1 in .env, an organizer can sign the bot itself up with
    `/registration add`, and it readies up for its called matches, so one person can test
    a coordinated tournament. Never turn it on for real tournaments."""
    return os.environ.get("BOT_PLAYS_FOR_TESTING") == "1"


# Discord's limit on options in one select menu.
MAX_SELECT_OPTIONS = 25

# Discord ignores default_permissions on subcommands, so admin subcommands inside a group
# that members also use (/tournament, /match, /help) check the permission when run instead.
requires_manage_server = app_commands.checks.has_permissions(manage_guild=True)


@dataclass
class TournamentSession:
    """A loaded tournament bracket carried between the steps of a button/select flow."""

    tournament_id: int
    tournament_name: str
    matches_by_id: dict[int, Match]
    feeders_by_target: dict
    teams_by_id: dict

    @classmethod
    def load(cls, conn: sqlite3.Connection, tournament: sqlite3.Row) -> TournamentSession:
        return cls(tournament["id"], tournament["name"], *db.load_bracket(conn, tournament["id"]))


async def resolve_tournament(
    interaction: discord.Interaction, conn: sqlite3.Connection, name: str, needs_bracket: bool = True,
    formats: tuple[str, ...] = db.BRACKET_FORMATS,
) -> sqlite3.Row | None:
    """Fetch a tournament by name for this guild, or send an ephemeral error and return None.
    A tournament still taking sign-ups has no bracket yet, so it's an error too unless the
    command passes needs_bracket=False because it works without one. So is a tournament
    whose format isn't in `formats`: bracket commands are the default, and commands that
    also work for 5v5 events say so."""
    tournament = db.get_tournament_by_name(conn, interaction.guild_id, name)
    if tournament is not None and tournament["format"] not in formats:
        await interaction.response.send_message(wrong_format_message(tournament), ephemeral=True)
        return None
    if tournament is None:
        if db.get_concluded_tournament_by_name(conn, interaction.guild_id, name) is not None:
            message = f"**{name}** has concluded. `/history` shows its bracket, seeding and leaderboard."
        else:
            message = f"No tournament named '{name}' found in this server."
        await interaction.response.send_message(message, ephemeral=True)
        return None
    if needs_bracket and tournament["status"] == "registration":
        message = (
            f"**{name}** is still taking sign-ups, so it has no bracket yet. "
            f"`/registration entrants name:{name}` shows who's in"
        )
        # Only organizers can close sign-ups, so only they are pointed at the command.
        message += ", and `/registration close` draws the bracket." if interaction.permissions.manage_guild else "."
        await interaction.response.send_message(message, ephemeral=True)
        return None
    return tournament


def _matching_choices(names: Iterable[str], current: str) -> list[app_commands.Choice[str]]:
    return [
        app_commands.Choice(name=n, value=n)
        for n in names
        if current.lower() in n.lower()
    ][:MAX_SELECT_OPTIONS]


def _tournament_choices(interaction: discord.Interaction, current: str,
                        status: str | None = None) -> list[app_commands.Choice[str]]:
    conn = db.get_connection()
    try:
        names = db.get_tournament_names(conn, interaction.guild_id, status)
    finally:
        conn.close()
    return _matching_choices(names, current)


async def tournament_name_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    return _tournament_choices(interaction, current)


async def registration_name_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    """Only tournaments still in registration."""
    return _tournament_choices(interaction, current, "registration")


async def signup_name_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    """Tournaments taking sign-ups, including 5v5 events whose waitlist still takes them."""
    conn = db.get_connection()
    try:
        names = db.get_signup_tournament_names(conn, interaction.guild_id)
    finally:
        conn.close()
    return _matching_choices(names, current)


def _entrant_choices(interaction: discord.Interaction, current: str,
                     find_tournament: Callable[[sqlite3.Connection, int, str], sqlite3.Row | None],
                     offer: Callable[[sqlite3.Row], bool] = lambda team: True,
                     ) -> list[app_commands.Choice[str]]:
    """Entrants in the tournament picked in the same command's `tournament` option, which
    `find_tournament` looks up by name, limited to those `offer` accepts."""
    tournament_name = getattr(interaction.namespace, "tournament", None)
    if not tournament_name:
        return []
    conn = db.get_connection()
    try:
        tournament_row = find_tournament(conn, interaction.guild_id, tournament_name)
        teams_by_id = db.get_teams(conn, tournament_row["id"]) if tournament_row is not None else {}
    finally:
        conn.close()
    return _matching_choices((team["name"] for team in teams_by_id.values() if offer(team)), current)


async def team_name_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    return _entrant_choices(interaction, current, db.get_tournament_by_name)


async def playing_entrant_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    """Entrants who haven't left, for withdrawing."""
    return _entrant_choices(interaction, current, db.get_tournament_by_name, lambda team: not team["withdrawn"])


async def withdrawn_entrant_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    """Entrants who dropped out, were withdrawn or were disqualified, for reinstating."""
    return _entrant_choices(interaction, current, db.get_tournament_by_name, lambda team: bool(team["withdrawn"]))


async def concluded_tournament_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    """Concluded tournaments, newest first, which every other command's autocomplete leaves out."""
    conn = db.get_connection()
    try:
        tournaments = db.get_concluded_tournaments(conn, interaction.guild_id)
    finally:
        conn.close()
    return _matching_choices((t["name"] for t in tournaments), current)


async def any_tournament_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    """Every tournament, concluded ones last."""
    conn = db.get_connection()
    try:
        names = db.get_tournament_names(conn, interaction.guild_id)
        names += [t["name"] for t in db.get_concluded_tournaments(conn, interaction.guild_id)]
    finally:
        conn.close()
    return _matching_choices(names, current)


async def any_entrant_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    return _entrant_choices(interaction, current, db.get_tournament_by_name_any_status)


async def resolve_concluded_tournament(interaction: discord.Interaction, conn: sqlite3.Connection,
                                       name: str) -> sqlite3.Row | None:
    """A concluded tournament by name, or None after saying why not."""
    tournament = db.get_concluded_tournament_by_name(conn, interaction.guild_id, name)
    if tournament is None:
        if db.get_tournament_by_name(conn, interaction.guild_id, name) is not None:
            message = f"**{name}** hasn't concluded yet. `/tournament bracket` and `/tournament leaderboard` show it."
        else:
            message = f"No concluded tournament named '{name}' in this server."
        await interaction.response.send_message(message, ephemeral=True)
    return tournament


async def refuse_taken_name(interaction: discord.Interaction, conn: sqlite3.Connection, name: str) -> bool:
    """True, after saying why, if a tournament in this server already has `name`."""
    existing = db.get_tournament_by_name_any_status(conn, interaction.guild_id, name)
    if existing is None:
        return False
    await interaction.response.send_message(name_taken_message(existing), ephemeral=True)
    return True


def signups_message(tournament: sqlite3.Row, entrants: int) -> str:
    """The sign-ups announcement as the tournament now stands. It's posted when sign-ups
    open and rewritten as people sign up and when sign-ups close, so the channel gets one
    message that stays current instead of a post per sign-up."""
    name = tournament["name"]
    if tournament["format"] == "lobbies":
        return lobby_signups_message(tournament, entrants)
    if tournament["status"] != "registration":
        return f"📝 Sign-ups for **{name}** are closed."
    closes_at = tournament["registration_closes_at"]
    closing = (
        f"Sign-ups close <t:{int(db.from_db_time(closes_at).timestamp())}:R>."
        if closes_at is not None else "An organizer will close sign-ups."
    )
    kind = ", a double-elimination bracket: you're out after two losses" if tournament["format"] == "double_elim" else ""
    return (f"📝 Sign-ups are open for **{name}**{kind}! Run `/register tournament:{name}` to enter. {closing} "
            f"**{entrants}** entered so far.")


async def in_view(channel: discord.abc.Messageable, message_id: int, if_unreadable: bool = False) -> bool:
    """Whether a message is still among its channel's latest few, where people see it
    without scrolling up. `if_unreadable` is the answer when the bot can't read the
    channel's history."""
    try:
        async for message in channel.history(limit=POST_IN_VIEW):
            if message.id == message_id:
                return True
    except discord.HTTPException:
        return if_unreadable
    return False


async def edit_signups_message(client: discord.Client, tournament: sqlite3.Row, content: str,
                               remove_buttons: bool = False) -> None:
    """Rewrite a tournament's sign-ups announcement, if it has one the bot can still find."""
    channel = client.get_channel(tournament["channel_id"]) if tournament["channel_id"] is not None else None
    if channel is None or tournament["announcement_message_id"] is None:
        return
    content = with_custom_emojis(client, content)
    changes = {"content": content, "view": None} if remove_buttons else {"content": content}
    try:
        await channel.get_partial_message(tournament["announcement_message_id"]).edit(**changes)
    except discord.HTTPException:
        log.warning("Couldn't update the sign-ups message for tournament %s", tournament["id"])


def load_bracket_embed(conn: sqlite3.Connection, tournament: sqlite3.Row) -> discord.Embed:
    """The tournament's real bracket as it stands, with every result recorded so far."""
    matches_by_id, feeders, teams_by_id = db.load_bracket(conn, tournament["id"])
    outcomes = db.get_outcomes(conn, tournament["id"])
    slots = resolve_all_slots(matches_by_id, outcomes.winners.get, feeders)
    return render_bracket_embed(
        tournament["name"], tournament["status"], matches_by_id, feeders, slots, outcomes.winners, teams_by_id,
        bracket_notes(matches_by_id, slots, outcomes, teams_by_id),
    )


async def announce(interaction: discord.Interaction, public: str, private: str, ping: bool = True) -> None:
    """Reply `private` to whoever ran the command, and post `public` in the channel. If the
    post fails, they're told what it would have said. Without `ping`, users mentioned in
    `public` show by name but aren't notified."""
    await interaction.response.send_message(private, ephemeral=True)
    if await send_public(interaction.channel, public, ping) is None:
        await interaction.followup.send(f"This couldn't be posted in the channel:\n{public}", ephemeral=True)


async def send_public(channel: discord.abc.Messageable | None, text: str, ping: bool = True,
                      view: discord.ui.View | None = None,
                      notify: Iterable[int] | None = None) -> discord.Message | None:
    """Post `text` in `channel`, or return None if there's no channel or Discord refused.
    Without `ping`, users mentioned in `text` show by name but aren't notified. With
    `notify`, only those users are."""
    if channel is None:
        return None
    if notify is not None:
        allowed = discord.AllowedMentions(everyone=False, roles=False,
                                          users=[discord.Object(id=user_id) for user_id in notify])
    else:
        allowed = None if ping else discord.AllowedMentions.none()
    try:
        return await channel.send(text, view=view, allowed_mentions=allowed)
    except discord.HTTPException:
        log.exception("Couldn't post in channel %s", getattr(channel, "id", channel))
        return None


class MemberCooldown:
    """When each member last did something, kept only in memory, for limits like "once a
    minute". Nothing is written down, so it can't be traced back to anyone later."""

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self._last: dict[tuple[int, int], float] = {}

    def seconds_left(self, interaction: discord.Interaction) -> float:
        last = self._last.get((interaction.guild_id, interaction.user.id), float("-inf"))
        return last + self.seconds - time.monotonic()

    def record(self, interaction: discord.Interaction) -> None:
        now = time.monotonic()
        self._last = {key: when for key, when in self._last.items() if now - when < self.seconds}
        self._last[(interaction.guild_id, interaction.user.id)] = now

    def clear(self) -> None:
        self._last.clear()


async def turn_away_if_banned(interaction: discord.Interaction) -> bool:
    """True if an admin has banned this member, after telling them so where Discord
    allows a reply (it doesn't for autocomplete)."""
    if interaction.guild_id is None:
        return False
    conn = db.get_connection()
    try:
        banned = db.is_banned(conn, interaction.guild_id, interaction.user.id)
    finally:
        conn.close()
    if banned and interaction.type != discord.InteractionType.autocomplete:
        await interaction.response.send_message(
            "An admin has blocked you from using WinningTicket in this server.", ephemeral=True
        )
    return banned


class BotView(discord.ui.View):
    """Base for every view the bot sends, so a member banned while one is open can't keep using it."""

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return not await turn_away_if_banned(interaction)


class BotModal(discord.ui.Modal):
    """Base for every form the bot opens, so a member banned while one is open can't send it."""

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return not await turn_away_if_banned(interaction)


def outdated_pick_message(now: db.MatchNow | None, teams: tuple[int, int]) -> str | None:
    """Why a match picked from a menu opened earlier can't be saved any more, or None if
    it still can. `teams` are the two teams the menu showed."""
    if now is None:
        return "That tournament no longer exists."
    if now.status == "concluded":
        # Saving would also reset its status, since a decided final means "completed".
        return "That tournament has concluded, so its results can't change any more."
    if set(now.teams) != set(teams):
        return "This matchup has changed since the menu was opened, because an earlier result was edited. Run the command again."
    return None


MatchCallback = Callable[[discord.Interaction, Match], Awaitable[None]]
WinnerCallback = Callable[[discord.Interaction, int, int], Awaitable[None]]


class MatchPicker(BotView):
    """A select menu of matches that pages through them, since Discord caps a menu at 25
    options and a large bracket has more matches than that."""

    def __init__(self, matches: list[Match], slots: dict, teams_by_id: dict, on_pick: MatchCallback,
                 decided: set[int] = frozenset(), timeout: int = 300) -> None:
        super().__init__(timeout=timeout)
        self.matches = matches
        self.slots = slots
        self.teams_by_id = teams_by_id
        self.on_pick = on_pick
        self.decided = decided
        self.page = 0
        self.page_count = (len(matches) + MAX_SELECT_OPTIONS - 1) // MAX_SELECT_OPTIONS
        self._show_page()

    def _show_page(self) -> None:
        self.clear_items()
        start = self.page * MAX_SELECT_OPTIONS
        options = []
        for match in self.matches[start:start + MAX_SELECT_OPTIONS]:
            label = matchup_label(match, self.slots, self.teams_by_id)
            if match.id in self.decided:
                label += " (has result)"
            options.append(discord.SelectOption(label=label[:100], value=str(match.id)))
        placeholder = "Select a match..."
        if self.page_count > 1:
            placeholder = f"Select a match (page {self.page + 1} of {self.page_count})..."
        select = discord.ui.Select(placeholder=placeholder, options=options)
        select.callback = self._picked
        self.add_item(select)

        if self.page_count > 1:
            for label, step in (("Previous", -1), ("Next", 1)):
                button = discord.ui.Button(label=label, style=discord.ButtonStyle.secondary,
                                           disabled=not 0 <= self.page + step < self.page_count)
                button.callback = self._turn_page(step)
                self.add_item(button)

    def _turn_page(self, step: int):
        async def turn(interaction: discord.Interaction) -> None:
            self.page += step
            self._show_page()
            await interaction.response.edit_message(view=self)
        return turn

    async def _picked(self, interaction: discord.Interaction) -> None:
        selected_id = int(interaction.data["values"][0])
        match = next(m for m in self.matches if m.id == selected_id)
        await self.on_pick(interaction, match)


class WinnerPicker(BotView):
    """One button per team in a match; calls on_pick(interaction, winner_id, loser_id)."""

    def __init__(self, team_a: int, team_b: int, teams_by_id: dict, on_pick: WinnerCallback,
                 timeout: int = 300) -> None:
        super().__init__(timeout=timeout)
        for winner, loser in ((team_a, team_b), (team_b, team_a)):
            button = discord.ui.Button(label=team_label(teams_by_id, winner)[:80], style=discord.ButtonStyle.success)
            button.callback = self._make_callback(on_pick, winner, loser)
            self.add_item(button)

    @staticmethod
    def _make_callback(on_pick: WinnerCallback, winner: int, loser: int):
        async def pick(interaction: discord.Interaction) -> None:
            await on_pick(interaction, winner, loser)
        return pick


def with_custom_emojis(client: discord.Client, text: str) -> str:
    """`text` with each standard emoji that .env pairs with one of the server's custom emojis
    (labels.CUSTOM_EMOJI_SETTINGS) swapped for it. One the bot can't see stays standard."""
    for emoji, setting in CUSTOM_EMOJI_SETTINGS.items():
        name = os.environ.get(setting)
        custom = discord.utils.get(client.emojis, name=name) if name and emoji in text else None
        if custom is not None:
            text = text.replace(emoji, str(custom))
    return text
