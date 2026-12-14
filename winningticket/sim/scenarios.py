"""Scenarios and the run that plays one from sign-ups to conclusion.

Real match results come from each entrant's hidden skill, so a run knows the true
champion and every true result. It checks the bot's final state against them.
"""

from __future__ import annotations

import random
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, TextIO

import discord

import db
from bracket import bracket_order, deciding_match, is_bye, resolve_all_slots, resolve_slot
from labels import team_label
from ratings import BASE_RATING, compute_ratings, entrant_rating
from seeding import seeded_pairs
from sim.actors import (
    CAREFUL,
    CASUAL,
    CHAOTIC,
    DILIGENT,
    SLOPPY,
    SPAMMER,
    Competence,
    Organizer,
    OrganizerStyle,
    Player,
    guessed_winner,
)
from cogs.tournament import render_live_post
from common import POST_IN_VIEW
from sim.discord_fakes import FakeAttachment, FakeCategory
from sim.harness import GUILD_ID, Simulation
from sim.lobby_event import LobbyEventRun

CONFIRM_BRACKET = "Confirm & Save Bracket"
# A spammer's burst: about as many commands as one person can fire before Discord slows them.
SPAM_BURST = 10
# The most new public messages one member should be able to cause in a burst; more fills the channel.
NOISE_LIMIT = 2
START_OVER = "Start Over"
# How many players agree to link their data when they first sign up.
AGREES_TO_LINK = 0.8

# Voice rooms in a coordinated scenario, and so how many matches are called at once.
MATCH_ROOMS = 2

# Rounds an organizer waits for players to report before recording results themselves.
ORGANIZER_PATIENCE = 3

# One per tournament in a scenario, since a concluded tournament's name can't be reused.
TOURNAMENT_NAMES = ["Spring Cup", "Summer Cup", "Autumn Cup", "Winter Cup"]

NAMES = [
    "Ace", "Blaze", "Comet", "Dash", "Echo", "Flint", "Gale", "Haze", "Iris", "Jinx", "Kite", "Lumen", "Mist",
    "Nova", "Onyx", "Pike", "Quill", "Rook", "Sage", "Tide", "Umber", "Vale", "Wren", "Xeno", "Yarrow", "Zephyr",
]


@dataclass(frozen=True)
class Scenario:
    name: str
    description: str
    players: tuple[tuple[Competence, int], ...]
    organizer: OrganizerStyle
    guests: int = 0               # entrants the organizer adds by name, with no Discord account
    entry: str = "signups"         # "signups", or "csv" for a bracket uploaded with /tournament create
    turns_per_stage: int = 3
    duplicate_names: bool = False  # two players share a display name
    crowded: bool = False          # players act at the same time, so their steps interleave
    simultaneous: bool = False     # and the bot handles their interactions at the same instant
    co_organizer: bool = False     # a second organizer records results alongside the first
    tournaments: int = 1           # played one after another by the same people, so later ones are seeded by rating
    format: str = "single_elim"    # "double_elim", or "lobbies" for a 5v5 event (sim/lobby_event.py)
    dropouts: bool = False         # as play starts, entrants drop out or are disqualified, and a game is called off
    self_reported: bool = False    # players report their own matches; organizers settle the rest
    coordinated: bool = False      # the bot calls matches into voice rooms, and players ready up


SCENARIOS = {
    scenario.name: scenario for scenario in [
        Scenario("smooth", "8 diligent players and a careful organizer: nothing should go wrong.",
                 ((DILIGENT, 8),), CAREFUL),
        Scenario("typical", "A realistic mix acting at the same time, with a couple of chaotic players.",
                 ((DILIGENT, 4), (CASUAL, 6), (CHAOTIC, 2)), CAREFUL, guests=1, duplicate_names=True, crowded=True, simultaneous=True),
        Scenario("chaos", "Mostly chaotic players at once, and two sloppy organizers recording results together.",
                 ((DILIGENT, 2), (CASUAL, 3), (CHAOTIC, 7)), SLOPPY, guests=2, duplicate_names=True,
                 crowded=True, simultaneous=True, co_organizer=True),
        Scenario("large", "40 players and 3 guests at once, for a 64-line bracket and long menus.",
                 ((DILIGENT, 10), (CASUAL, 25), (CHAOTIC, 5)), CAREFUL, guests=3, turns_per_stage=2, crowded=True, simultaneous=True),
        Scenario("spam", "Ordinary players at once, plus one member firing public-posting commands as fast as they can.",
                 ((CASUAL, 6), (SPAMMER, 1)), CAREFUL, guests=1, turns_per_stage=2, crowded=True, simultaneous=True),
        Scenario("csv", "8 named teams uploaded as a CSV, with two organizers recording results together.",
                 ((DILIGENT, 3), (CASUAL, 3), (CHAOTIC, 2)), SLOPPY, guests=8, entry="csv", co_organizer=True),
        Scenario("season", "Two tournaments in a row: a guest joins Discord in between, and the second is seeded by rating.",
                 ((DILIGENT, 4), (CASUAL, 3), (CHAOTIC, 1)), SLOPPY, guests=2, tournaments=2),
        Scenario("reported", "Players report their own results at once, a chaotic one sometimes falsely, and organizers settle disputes.",
                 ((DILIGENT, 3), (CASUAL, 3), (CHAOTIC, 2)), SLOPPY, guests=1, crowded=True, simultaneous=True,
                 self_reported=True),
        Scenario("coordinated", "Matches are called two at a time into voice rooms. Players ready up and report, and a few don't show.",
                 ((DILIGENT, 3), (CASUAL, 3), (CHAOTIC, 2)), SLOPPY, guests=1, crowded=True, simultaneous=True,
                 self_reported=True, coordinated=True),
        Scenario("dropouts", "As play starts, a player drops out, a guest is disqualified and a game is called off.",
                 ((DILIGENT, 4), (CASUAL, 4)), SLOPPY, guests=2, dropouts=True),
        Scenario("double_elim", "Double elimination at once: losers drop into a second bracket, players report "
                 "their own games, one drops out, a guest is disqualified and a game is called off.",
                 ((DILIGENT, 3), (CASUAL, 4), (CHAOTIC, 2)), SLOPPY, guests=2, crowded=True, simultaneous=True,
                 dropouts=True, self_reported=True, format="double_elim"),
        Scenario("lobbies", "A 5v5 event: 23 sign-ups, late ones on the waitlist, a dropout, missed check-ins, "
                 "tied and disputed reports, and one nobody answers.",
                 ((DILIGENT, 8), (CASUAL, 10), (CHAOTIC, 3)), SLOPPY, guests=2, format="lobbies"),
    ]
}


@dataclass
class TournamentRun:
    sim: Simulation
    scenario: Scenario
    rng: random.Random
    organizer: Organizer
    players: list[Player]
    name: str = "Spring Cup"
    tournament_id: Optional[int] = None
    co_organizer: Optional[Organizer] = None
    guest_skill: dict[str, float] = field(default_factory=dict)
    # The real winner of each match, by match id. Games are played by whoever really won
    # their way there, whatever the bot's bracket shows while a mistake is in it.
    real_winners: dict[int, int] = field(default_factory=dict)
    banned: Optional[Player] = None
    # Players who opted out when signing up, so they're entered under their name alone.
    name_only: set[int] = field(default_factory=set)
    # A guest from the last tournament who has since joined Discord, and the entrant name
    # the organizer links to them once they've agreed to it by signing up.
    newcomer: Optional[tuple[Player, str, str]] = None
    # Entrants who have left, and matches called off, which the real results play around.
    out: set[int] = field(default_factory=set)
    called_off: set[int] = field(default_factory=set)
    # For each called match, the entrants who never turn up for it, decided when it's first called.
    no_shows: dict[int, set[int]] = field(default_factory=dict)

    # -- reading the bot's state --------------------------------------------------------

    def _tournament(self, conn):
        if self.tournament_id is not None:
            return db.get_tournament(conn, self.tournament_id)
        return db.get_tournament_by_name(conn, GUILD_ID, self.name)

    def status(self) -> Optional[str]:
        conn = db.get_connection()
        try:
            tournament = self._tournament(conn)
            status = tournament["status"] if tournament else None
        finally:
            conn.close()
        self.sim.stage = status or "-"
        return status

    def is_registered(self, player: Player) -> bool:
        conn = db.get_connection()
        try:
            tournament = self._tournament(conn)
            if tournament is None:
                return False
            if player.user.id in self.name_only:
                entrant = db.get_team_by_name(conn, tournament["id"], player.user.display_name)
                return entrant is not None and not db.get_members_by_team(conn, tournament["id"])[entrant["id"]]
            return db.get_entrant_team_id(conn, tournament["id"], player.user.id) is not None
        finally:
            conn.close()

    def entrant_count(self) -> int:
        conn = db.get_connection()
        try:
            tournament = self._tournament(conn)
            return db.entrant_count(conn, tournament["id"]) if tournament else 0
        finally:
            conn.close()

    def has_predicted(self, player: Player) -> bool:
        conn = db.get_connection()
        try:
            return bool(db.get_user_predictions(conn, self.tournament_id, player.user.id))
        finally:
            conn.close()

    def _bracket(self):
        conn = db.get_connection()
        try:
            matches_by_id, feeders, teams_by_id = db.load_bracket(conn, self.tournament_id)
            return matches_by_id, feeders, teams_by_id, db.get_results(conn, self.tournament_id)
        finally:
            conn.close()

    def skill_of(self, team_id: int) -> float:
        conn = db.get_connection()
        try:
            team = db.get_teams(conn, self.tournament_id)[team_id]
            member = conn.execute("SELECT user_id FROM team_members WHERE team_id = ?", (team_id,)).fetchone()
        finally:
            conn.close()
        if member is None:
            return self.guest_skill[team["name"]]
        return next(p.skill for p in self.players if p.user.id == member["user_id"])

    async def tournament_name(self, player: Player, command: str, option: str = "tournament") -> str:
        """What a player puts in the tournament option: usually the autocomplete choice,
        sometimes their own typo."""
        await self.sim.autocomplete(player.user, command, option, self.name[:2])
        if self.rng.random() < player.competence.typo:
            return self.rng.choice([self.name.lower(), self.name[:-1], self.name + "s", self.name.replace(" ", "")])
        return self.name

    # -- things players do --------------------------------------------------------------

    async def register(self, player: Player, tournament: Optional[str] = None) -> None:
        """/register, answering the consent notice the first time. Someone who has agreed
        must never be asked again."""
        conn = db.get_connection()
        try:
            agreed_before = db.has_agreed(conn, GUILD_ID, player.user.id)
        finally:
            conn.close()
        reply = await self.sim.run(player.user, "register", tournament=tournament or self.name)
        message = reply.sent
        buttons = [item.label for item in message.view.children] if message is not None and message.view is not None else []
        if "Agree" not in buttons:
            return
        if agreed_before:
            self.sim._problem(f"{player.user.display_name} was asked for consent again after agreeing")
        await self.sim.click(player.user, message, "Agree" if player.agrees else "Opt Out")
        if not player.agrees and (message.content or "").startswith("✅"):
            self.name_only.add(player.user.id)
            self.guest_skill.setdefault(player.user.display_name, player.skill)

    async def predict(self, player: Player) -> None:
        reply = await self.sim.run(player.user, "predict", tournament=await self.tournament_name(player, "predict"))
        await self._fill_bracket(player, reply.sent)

    async def resume_bracket(self, player: Player) -> None:
        """Pick up a bracket they walked away from, which may be after predictions closed."""
        message, player.unfinished_bracket = player.unfinished_bracket, None
        await self.sim.narrate(f"{player.user.display_name} comes back to the bracket they left")
        await self._fill_bracket(player, message)

    async def _fill_bracket(self, player: Player, message) -> None:
        c, user = player.competence, player.user
        restarted = False
        _, _, teams_by_id, _ = self._bracket()
        team_by_label = {team_label(teams_by_id, team_id)[:80]: team_id for team_id in teams_by_id}
        while message is not None and message.view is not None:
            labels = [item.label for item in message.view.children if isinstance(item, discord.ui.Button)]
            if CONFIRM_BRACKET in labels:
                if not restarted and self.rng.random() < c.double_click:
                    restarted = True
                    clicked = await self.sim.click(user, message, START_OVER)
                    message = clicked.sent if clicked else None
                    continue
                await self.sim.click(user, message, CONFIRM_BRACKET)
                return
            if self.rng.random() < c.abandon / 4:
                await self.sim.narrate(f"{user.display_name} walks away from their bracket")
                player.unfinished_bracket = message
                return
            team_a, team_b = (team_by_label[label] for label in labels[:2])
            label = team_label(teams_by_id, guessed_winner(player, self, team_a, team_b, self.rng))[:80]
            clicked = await self.sim.click(user, message, label)
            if clicked is None:
                self.sim._problem(f"/predict showed no [{label}] button to click")
                return
            if self.rng.random() < c.double_click:
                await self.sim.click(user, message, label, late=True)
            message = clicked.sent

    async def report_result(self, player: Player) -> None:
        """Report their own match, from the Report Result button on its post when the bot
        started it (about half the time), or else with /match report. They name who really
        won, except that a player who goes off script sometimes claims a game they lost.
        They skip a matchup they never played, which shows up while an earlier result is wrong."""
        post = next((m for m in self.sim.visible_messages(player.user) if m.public and self._is_own_match_post(player, m)),
                    None)
        if post is not None and self.rng.random() < 0.5:
            reply = await self.sim.click(player.user, post, "Report Result")
        else:
            reply = await self.sim.run(player.user, "match report",
                                       tournament=await self.tournament_name(player, "match report"))
        message = reply.sent if reply is not None else None
        buttons = [item.label for item in message.view.children] if message is not None and message.view is not None else []
        if len(buttons) < 2:
            return
        matches_by_id, feeders, teams_by_id, results = self._bracket()
        label_to_team = {team_label(teams_by_id, team)[:80]: team for team in teams_by_id}
        shown = (label_to_team[buttons[0]], label_to_team[buttons[1]])
        # An organizer can change an earlier result while the menu is open, so the matchup
        # it shows may no longer be in the bracket.
        match = next((m for m in matches_by_id.values()
                      if set(resolve_slot(m, matches_by_id, results.get, feeders)) == set(shown)), None)
        if match is None or set(self._real_matchup(match.id, matches_by_id, feeders)) != set(shown):
            return
        winner = self._real_winner(match.id, matches_by_id, feeders)
        own = next(team for team in shown if self._is_players_team(player, team))
        if self.rng.random() < player.competence.off_script / 2:
            winner = own
        await self.sim.click(player.user, message, team_label(teams_by_id, winner)[:80])
        if self.rng.random() < player.competence.double_click:
            await self.sim.click(player.user, message, team_label(teams_by_id, winner)[:80], late=True)

    async def ready_up(self, player: Player) -> None:
        """Press Ready Up on the call for their match, unless they're one who doesn't show."""
        call = next((m for m in self.sim.visible_messages(player.user)
                     if m.public and player.user.mention in (m.content or "") and _post_button(m, "ready") is not None),
                    None)
        if call is None:
            return
        match_id = _post_button(call, "ready")
        if match_id not in self.no_shows:
            # Decided once, before anyone can know the match's real result, which plays around it.
            matches_by_id, feeders, _, _ = self._bracket()
            self.no_shows[match_id] = {
                team for team in self._real_matchup(match_id, matches_by_id, feeders) if team is not None
                and any(self._is_players_team(p, team) and self.rng.random() < p.competence.off_script / 2
                        for p in self.players)}
        own = next((team for team in self._call_teams(match_id) if self._is_players_team(player, team)), None)
        if player is self.banned and own is not None:
            self.no_shows[match_id].add(own)  # the bot won't let them ready up, so they forfeit
        if own not in self.no_shows[match_id]:
            await self.sim.click(player.user, call, "Ready Up")

    def _is_own_match_post(self, player: Player, message) -> bool:
        match_id = _post_button(message, "report")
        return match_id is not None and any(self._is_players_team(player, team) for team in self._call_teams(match_id))

    def _call_teams(self, match_id: int) -> tuple[int, int]:
        conn = db.get_connection()
        try:
            call = db.get_call(conn, match_id)
            return (call["team_a_id"], call["team_b_id"]) if call is not None else ()
        finally:
            conn.close()

    def _is_players_team(self, player: Player, team_id: int) -> bool:
        conn = db.get_connection()
        try:
            return player.user.id in db.team_member_ids(conn, team_id)
        finally:
            conn.close()

    async def let_time_pass(self) -> None:
        """Six minutes go by, as they would between rounds, so the bot's check warns about
        votes nobody answered and then gives them."""
        conn = db.get_connection()
        with conn:
            for table, column in (("result_reports", "reported_at"), ("match_posts", "warned_at"),
                                  ("match_calls", "called_at"), ("match_calls", "reminded_at")):
                conn.execute(f"UPDATE {table} SET {column} = strftime('%Y-%m-%dT%H:%M:%fZ', {column}, '-6 minutes')")
        conn.close()
        cog = self.sim.cogs["ResultsCog"]
        await self.sim.run_background("match check", lambda: cog.tend_matches.coro(cog))

    async def match_stats(self, player: Player) -> None:
        reply = await self.sim.run(player.user, "match stats",
                                   tournament=await self.tournament_name(player, "match stats"))
        message = reply.sent
        menu = _menu(message)
        if menu is not None:
            await self.sim.choose(player.user, message, self.rng.choice(menu.options).value)

    async def look_back(self, player: Player) -> None:
        """Look at a concluded tournament with /history, which only the asker should see."""
        command = f"history {self.rng.choice(['list', 'bracket', 'seeding', 'leaderboard'])}"
        if command == "history list":
            reply = await self.sim.run(player.user, command)
            listed = reply.sent.embed.description if reply.sent is not None and reply.sent.embed is not None else None
            if listed is not None and self.name not in listed:  # a banned player gets no list at all
                self.sim._problem(f"/history list doesn't include {self.name}")
        else:
            reply = await self.sim.run(player.user, command, tournament=await self.tournament_name(player, command))
        if reply.sent is not None and reply.sent.public:
            self.sim._problem(f"/{command} posted in the channel instead of replying privately")

    async def check_history_autocomplete(self) -> None:
        """Once concluded, the tournament is offered by /history and by no other command."""
        org = self.organizer.user
        if self.name in await self.sim.autocomplete(org, "tournament bracket", "name", ""):
            self.sim._problem(f"/tournament bracket still offers {self.name} after it concluded")
        if self.name not in await self.sim.autocomplete(org, "history bracket", "tournament", ""):
            self.sim._problem(f"/history bracket doesn't offer {self.name} after it concluded")

    async def reuse_a_concluded_name(self, old_name: str) -> None:
        """An organizer tries to name the next tournament after the last one, which the bot
        must refuse without creating anything."""
        reply = await self.sim.run(self.organizer.user, "registration open", name=old_name)
        conn = db.get_connection()
        try:
            created = db.get_tournament_by_name(conn, GUILD_ID, old_name)
        finally:
            conn.close()
        if created is not None or reply.sent is None or "aren't reused" not in (reply.sent.content or ""):
            self.sim._problem(f"/registration open reused the concluded name {old_name}")

    async def look_up(self, player: Player, kind: str) -> None:
        """Ask for the bracket or leaderboard. If the bot points at its live post instead of
        posting one, check the post it points at exists and really is in view."""
        command = f"tournament {kind}"
        name = await self.tournament_name(player, command, "name")
        reply = await self.sim.run(player.user, command, name=name)
        pointer = re.search(r"kept up to date: \S+/(\d+)$", (reply.sent.content or "") if reply.sent else "")
        if pointer is None:
            return
        message_id = int(pointer.group(1))
        # Messages that arrive while the bot is answering can push the post up a little, and
        # someone else's request can replace it with a newer one. Either is fine: the post
        # has to be in view when they asked or when the reply reached them. It mustn't have
        # been deleted before the bot started answering, though being replaced while the
        # answer is on its way is something no bot can prevent.
        messages = self.sim.channel.messages
        reply_index = messages.index(reply.sent) if reply.sent in messages else len(messages)

        def showing(window: list) -> list[int]:
            visible = [m.id for m in window[::-1] if m.public and m.id not in reply.deleted_before_answer]
            return visible[:POST_IN_VIEW]

        in_view = set(showing(messages[:reply.messages_before])) | set(showing(messages[:reply_index]))
        if message_id not in in_view:
            self.sim._problem(f"the bot pointed {player.user.display_name} at a {kind} post that isn't in view")

    async def refresh_live_posts(self) -> None:
        """Run the live-post refresh as the bot would."""
        cog = self.sim.cogs["TournamentCog"]
        await self.sim.run_background("live posts refresh", lambda: cog.refresh_live_posts.coro(cog))

    def check_live_posts(self) -> None:
        """Every live post should show its tournament as it is now. Run right after a refresh,
        while nothing else is changing."""
        conn = db.get_connection()
        try:
            for live in db.get_live_posts(conn):
                tournament = db.get_tournament(conn, live["tournament_id"])
                message = self.sim.channel.get_partial_message(live["message_id"])
                if message.embed is None or message.embed.to_dict() != render_live_post(conn, tournament, live["kind"]).to_dict():
                    self.sim._problem(f"the live {live['kind']} post is out of date after a refresh")
        finally:
            conn.close()

    async def spam_burst(self, player: Player) -> None:
        """Fire public-posting commands as fast as possible, then check how much of the
        channel it took over."""
        before = self.sim.public_posts[player.user.id]
        for _ in range(SPAM_BURST):
            if self.status() == "registration":
                if self.is_registered(player):
                    await self.sim.run(player.user, "unregister", tournament=self.name)
                else:
                    await self.register(player)
            else:
                await self.look_up(player, self.rng.choice(["bracket", "leaderboard"]))
        caused = self.sim.public_posts[player.user.id] - before
        if caused > NOISE_LIMIT:
            self.sim._problem(f"{player.user.display_name} put {caused} public posts in the channel "
                              f"with a burst of {SPAM_BURST} commands")

    async def send_feedback(self, player: Player) -> None:
        opened = await self.sim.run(player.user, "feedback")
        if opened.response.modal is None:
            return
        roll = self.rng.random()
        if roll < 0.15:
            await self.sim.narrate(f"{player.user.display_name} closes the form without sending")
        elif roll < 0.3:
            await self.sim.submit_form(player.user, opened.response.modal, "   ")
        elif roll < 0.45:
            # Opens a second form before sending the first, then sends both.
            second = await self.sim.run(player.user, "feedback")
            await self.sim.submit_form(player.user, opened.response.modal, "More rounds please")
            if second.response.modal is not None:
                await self.sim.submit_form(player.user, second.response.modal, "Also, a shorter bracket post")
        else:
            await self.sim.submit_form(player.user, opened.response.modal, f"Feedback from a {player.competence.name} player")

    # -- what the organizer does -------------------------------------------------------

    async def play(self) -> None:
        org, style = self.organizer.user, self.organizer.style
        await self.sim.run(org, "help organizers")  # reading up before starting
        if self.rng.random() < style.wrong_order:
            await self.sim.run(org, "tournament open", name=self.name)  # before the tournament exists
        if self.scenario.entry == "csv":
            await self._create_from_csv()
        else:
            await self._run_signups()
        await self._housekeeping()

        if self.rng.random() < style.wrong_order:
            await self.sim.run(org, "tournament lock", name=self.name)  # before predictions opened
        await self.sim.run(org, "tournament open", name=self.name)
        await self._player_turns()
        await self._housekeeping()
        await self.sim.run(org, "tournament lock", name=self.name)
        if self.scenario.dropouts:
            await self._lose_entrants()
        if self.scenario.coordinated:
            # Asking for more matches at once than there are rooms is refused. The organizer
            # starts with one match at a time, then opens the second room.
            if self.rng.random() < style.wrong_order:
                await self.sim.run(org, "admin matchslots", tournament=self.name, match_slots=MATCH_ROOMS + 1)
            await self.sim.run(org, "admin matchslots", tournament=self.name, match_slots=1)
            await self.let_time_pass()
            await self.sim.run(org, "admin matchslots", tournament=self.name, match_slots=MATCH_ROOMS)
        # A last look over every result before concluding. Fixing an early one can drop the
        # final's result, and then there are games left to record.
        while self.status() == "in_progress":
            if not await self._play_matches():
                return  # stuck: the problem says why, and nothing more can happen
            await self._review_results(self.organizer)
        await self._housekeeping()
        await self.sim.run(org, "tournament conclude", name=self.name)
        await self.refresh_live_posts()
        self.check_live_posts()
        self.status()
        await self.check_history_autocomplete()
        for player in self.players:
            if self.rng.random() < player.competence.curiosity:
                # Some still try the usual command, which should point them to /history.
                if self.rng.random() < 0.5:
                    await self.look_up(player, "leaderboard")
                else:
                    await self.look_back(player)

    async def _run_signups(self) -> None:
        org, style = self.organizer.user, self.organizer.style
        # Leaving seeding out tries the default.
        seeding = self.rng.choice([{}, {"seeding": "slide"}, {"seeding": "random"}])
        coordination = {}
        if self.scenario.coordinated:
            category = FakeCategory("Match Rooms", MATCH_ROOMS)
            self.sim.bot.channels[category.id] = category
            await self.sim.run(org, "admin matchrooms", category=category)
            coordination = {"match_slots": MATCH_ROOMS}
        await self.sim.run(org, "registration open", name=self.name, format=self.scenario.format,
                           closes_in_hours=1.0 if style.uses_deadline else None, **seeding, **coordination)
        self._remember_tournament_id()
        if self.rng.random() < style.wrong_order:
            await self.sim.run(org, "registration close", name=self.name)  # far too early
        await self._player_turns()
        for number in range(1, self.scenario.guests + 1):
            guest = f"Guest {number}"
            self.guest_skill[guest] = self.rng.gauss(1500, 200)
            await self.sim.run(org, "registration add", tournament=self.name, user=None, name=guest)
        if self.scenario.guests:
            # Second thoughts about a guest: withdraw them, add them back, then fix their name.
            await self.sim.run(org, "registration remove", tournament=self.name, entrant="Guest 1")
            await self.sim.run(org, "registration add", tournament=self.name, user=None, name="Guest 1")
            await self.sim.run(org, "admin editteam", tournament=self.name, team="Guest 1", new_name="Guest One")
            self.guest_skill["Guest One"] = self.guest_skill["Guest 1"]
        await self._player_turns()
        await self.separate_shared_names()
        await self.link_newcomer()
        await self._close_signups()
        self.check_seeds()

    async def _create_from_csv(self) -> None:
        names = [f"Team {chr(ord('A') + n)}" for n in range(self.scenario.guests)]
        for name in names:
            self.guest_skill[name] = self.rng.gauss(1500, 200)
        rows = ["team_a,team_b"] + [f"{a},{b}" for a, b in zip(names[::2], names[1::2])]
        await self.sim.run(self.organizer.user, "tournament create", name=self.name,
                           csv_file=FakeAttachment("\n".join(rows).encode()))
        self._remember_tournament_id()

    def _remember_tournament_id(self) -> None:
        conn = db.get_connection()
        self.tournament_id = db.get_tournament_by_name(conn, GUILD_ID, self.name)["id"]
        conn.close()
        self.status()

    async def _housekeeping(self) -> None:
        """What an organizer does between stages: read and clear feedback, and deal with
        whoever keeps poking at admin commands."""
        # Stages are hours apart on a real server, so every per-member wait has long run out.
        self.sim.cogs["FeedbackCog"].cooldown.clear()
        org = self.organizer.user
        reply = await self.sim.run(org, "admin feedback")
        newest = reply.sent.embed.fields if reply.sent is not None and reply.sent.embed is not None else []
        if newest:
            await self.sim.run(org, "admin deletefeedback", number=int(newest[0].name.split()[0].lstrip("#")))
        if self.banned is not None:
            await self.sim.run(org, "admin unban", user=self.banned.user)
            self.banned = None
        else:
            troublemakers = [p for p in self.players if p.competence.pokes_admin >= CHAOTIC.pokes_admin]
            if troublemakers and self.rng.random() < 0.5:
                await self._ban_midway(self.rng.choice(troublemakers))
                await self.sim.run(org, "admin ban", user=org, reason=None)  # can't ban an organizer
        await self.sim.run(org, "admin bans")

    async def _ban_midway(self, player: Player) -> None:
        """Ban a player who has a feedback form and a stats menu open, then have them try
        both. A ban should stop what's already open, not only new commands."""
        form = (await self.sim.run(player.user, "feedback")).response.modal
        stats = (await self.sim.run(player.user, "match stats", tournament=self.name)).sent
        self.banned = player
        await self.sim.run(self.organizer.user, "admin ban", user=player.user, reason="kept poking admin commands")
        if form is not None:
            self._expect_refusal("feedback form", await self.sim.submit_form(player.user, form, "Sent after being banned"))
        menu = _menu(stats)
        if menu is not None:
            self._expect_refusal("stats menu", await self.sim.choose(player.user, stats, menu.options[0].value))

    def _expect_refusal(self, what: str, reply) -> None:
        refused = reply is not None and reply.sent is not None and "blocked you" in (reply.sent.content or "")
        if not refused:
            self.sim._problem(f"a banned member could still use a {what} opened before the ban")

    async def _player_turns(self) -> None:
        for _ in range(self.scenario.turns_per_stage):
            # The bot's refresh loop runs alongside everyone, then a quiet refresh is checked.
            await self._all_at_once([player.take_turn(self) for player in self.rng.sample(self.players, len(self.players))]
                                    + [self.refresh_live_posts()])
            await self.refresh_live_posts()
            self.check_live_posts()

    async def _all_at_once(self, flows: list) -> None:
        """Run flows together if the scenario is crowded, otherwise one after another."""
        if self.scenario.crowded:
            await self.sim.together(flows, self.rng)
        else:
            for flow in flows:
                await flow

    async def _close_signups(self) -> None:
        org = self.organizer.user
        if self.entrant_count() < 2:
            await self.sim.run(org, "registration add", tournament=self.name, user=None, name="Stand-in")
            self.guest_skill["Stand-in"] = 1500
        if self.organizer.style.uses_deadline:
            conn = db.get_connection()
            conn.execute("UPDATE tournaments SET registration_closes_at = ? WHERE id = ?",
                         ("2000-01-01T00:00:00.000Z", self.tournament_id))
            conn.commit()
            conn.close()
            cog = self.sim.cogs["RegistrationCog"]
            # Latecomers try to sign up just as the deadline passes.
            latecomers = [p for p in self.players if not self.is_registered(p)][:3]
            await self._all_at_once(
                [self.sim.run_background("sign-up deadline passes", lambda: cog.close_due_registrations.coro(cog))]
                + [self.register(p) for p in latecomers]
            )
        if self.status() == "registration":
            await self.sim.run(org, "registration close", name=self.name)

    async def _play_matches(self) -> bool:
        """Play until the tournament is no longer in progress. False if it got stuck, which
        is reported as a problem."""
        organizers = [self.organizer] + ([self.co_organizer] if self.co_organizer else [])
        idle_rounds = 0
        while self.status() == "in_progress":
            decided_before = self._decided_count()
            found_a_match = []
            # Where players report their own results, an organizer only steps in for what
            # players can't settle, or once nothing has moved for a while.
            leave_to_players = self.scenario.self_reported and idle_rounds < ORGANIZER_PATIENCE
            onlookers = [p.take_turn(self) for p in self.rng.sample(self.players, min(2, len(self.players)))]
            reporters = [self.report_result(p) for p in self.players
                         if self.scenario.self_reported and self.rng.random() < p.competence.reports]
            if self.scenario.coordinated:
                reporters += [self.ready_up(p) for p in self.players]
            await self._all_at_once([self._organizer_round(o, found_a_match, leave_to_players) for o in organizers]
                                    + onlookers + reporters + [self.refresh_live_posts()])
            await self.refresh_live_posts()
            self.check_live_posts()
            await self.let_time_pass()
            idle_rounds = 0 if self._decided_count() > decided_before else idle_rounds + 1
            if idle_rounds > 2 * ORGANIZER_PATIENCE and self.status() == "in_progress":
                self.sim._problem("nothing has been decided for many rounds, so the tournament can't finish"
                                  + self._stuck_details())
                return False
            if not self.scenario.self_reported and not found_a_match and self.status() == "in_progress":
                self.sim._problem("no organizer could record any result, so the tournament can't finish"
                                  + self._stuck_details())
                return False
        return True

    def _stuck_details(self) -> str:
        """Where the bracket and what was really played part ways, for a stuck tournament's
        problem report: decided matches whose winner isn't the real one, and undecided
        matches whose matchup isn't the one really played."""
        matches_by_id, feeders, teams_by_id, results = self._bracket()
        conn = db.get_connection()
        try:
            outcomes = db.get_outcomes(conn, self.tournament_id)
        finally:
            conn.close()
        name = lambda team: team_label(teams_by_id, team) if team is not None else "nobody"
        lines = []
        for match in sorted(matches_by_id.values(), key=bracket_order):
            if is_bye(match):
                continue
            shown = resolve_slot(match, matches_by_id, results.get, feeders)
            real = self._real_matchup(match.id, matches_by_id, feeders)
            where = f"match {match.id} (round {match.played_round}, {name(shown[0])} vs {name(shown[1])})"
            if match.id in outcomes.decided:
                how = ("walkover" if match.id in outcomes.walkovers else "skipped" if match.id in outcomes.skipped
                       else "empty" if match.id in outcomes.empty else "played")
                if outcomes.winners.get(match.id) != self._real_winner(match.id, matches_by_id, feeders):
                    lines.append(f"{where}: {how}, won by {name(outcomes.winners.get(match.id))}, but really "
                                 f"won by {name(self._real_winner(match.id, matches_by_id, feeders))}")
            elif set(shown) != set(real) and None not in shown:
                lines.append(f"{where}: waiting, but really {name(real[0])} vs {name(real[1])}")
        return "".join(f"\n    {line}" for line in lines)

    def _decided_count(self) -> int:
        conn = db.get_connection()
        try:
            return len(db.get_outcomes(conn, self.tournament_id).decided)
        finally:
            conn.close()

    async def _organizer_round(self, organizer: Organizer, found_a_match: list, leave_to_players: bool = False) -> None:
        """Correct any result this organizer got wrong earlier, then record one more."""
        await self._review_results(organizer)
        if await self._record_one_result(organizer, leave_to_players):
            found_a_match.append(organizer)

    def _needs_an_organizer(self, match_id: int) -> bool:
        """Whether players can't settle this match themselves: they disagree, or one side
        has no Discord account to report with."""
        matches_by_id, feeders, _, results = self._bracket()
        conn = db.get_connection()
        try:
            teams = resolve_slot(matches_by_id[match_id], matches_by_id, results.get, feeders)
            return len(db.get_reports(conn, match_id)) == 2 or any(not db.team_member_ids(conn, t) for t in teams)
        finally:
            conn.close()

    async def _record_one_result(self, organizer: Organizer, leave_to_players: bool = False) -> bool:
        """Record the real result of a ready match. False if the menu had none to offer.
        With two organizers, the other may record the same match first; the bot should
        then refuse this one. With `leave_to_players`, only a match players can't settle."""
        org, style = organizer.user, organizer.style
        reply = await self.sim.run(org, "match result", tournament=self.name)
        message = reply.sent
        menu = _menu(message)
        if menu is None:
            return False
        choices = [int(option.value) for option in menu.options]
        if leave_to_players:
            choices = [match_id for match_id in choices if self._needs_an_organizer(match_id)]
            if not choices:
                return False
        match_id = self.rng.choice(choices)
        await self.sim.choose(org, message, str(match_id))
        buttons = [item.label for item in message.view.children] if message.view is not None else []
        if len(buttons) != 2:
            return True  # the matchup was refused or gone by the time they picked it
        matches_by_id, feeders, teams_by_id, results = self._bracket()
        label_to_team = {team_label(teams_by_id, team)[:80]: team for team in teams_by_id}
        team_a, team_b = (label_to_team[label] for label in buttons)
        winner = self._real_winner(match_id, matches_by_id, feeders)
        if winner not in (team_a, team_b):
            # An earlier result is wrong, so the bracket shows a game that wasn't played. A
            # careful organizer leaves it until that's fixed; a sloppy one records it anyway,
            # and the bot should drop or keep that result correctly once the earlier one is fixed.
            if self.rng.random() < style.wrong_result:
                await self.sim.click(org, message, self.rng.choice(buttons))
            return True
        loser = team_b if winner == team_a else team_a
        if self.rng.random() < style.wrong_result:
            await self.sim.click(org, message, team_label(teams_by_id, loser)[:80])
            # Half the time they notice at once; otherwise the mistake sits in the bracket
            # until their next review, while others may record games from it.
            if self.rng.random() < 0.5:
                await self._fix_result(organizer, match_id, winner, teams_by_id)
        else:
            await self.sim.click(org, message, team_label(teams_by_id, winner)[:80])
        if self.rng.random() < style.wrong_result / 2:
            await self._clear_result(organizer, match_id)
        return True

    async def _review_results(self, organizer: Organizer) -> None:
        """Look over the recorded results and correct any that don't match what was played,
        as an organizer would after noticing a mistake. Earliest first, since fixing one can
        bring the real winner of a later match back into it."""
        matches_by_id, feeders, teams_by_id, results = self._bracket()
        for match in sorted(matches_by_id.values(), key=bracket_order):
            if match.id not in results:
                continue
            real = self._real_winner(match.id, matches_by_id, feeders)
            if real is not None and results[match.id] != real and real in resolve_slot(match, matches_by_id, results.get, feeders):
                await self._fix_result(organizer, match.id, real, teams_by_id)
                results = self._bracket()[3]  # the fix may have dropped later results

    async def _clear_result(self, organizer: Organizer, match_id: int) -> None:
        """Clears a result they just recorded, as if unsure; it gets recorded again later."""
        org = organizer.user
        reply = await self.sim.run(org, "admin clearresult", tournament=self.name)
        if await self.sim.choose(org, reply.sent, str(match_id)) is not None:
            await self.sim.click(org, reply.sent, "Confirm")

    async def _fix_result(self, organizer: Organizer, match_id: int, winner: int, teams_by_id,
                          retry: bool = True) -> None:
        """Set the right winner. When the bot says later results depend on this one, they
        clear those, latest first as it asks, and try again."""
        org = organizer.user
        reply = await self.sim.run(org, "admin setresult", tournament=self.name)
        message = reply.sent
        if await self.sim.choose(org, message, str(match_id)) is None:
            return  # the match isn't on offer any more, after someone else's change
        await self.sim.click(org, message, team_label(teams_by_id, winner)[:80])
        if (message.content or "").startswith("Later results depend") and retry:
            for later in reversed(self._stored_later_results(match_id)):
                await self._clear_result(organizer, later)
            await self._fix_result(organizer, match_id, winner, teams_by_id, retry=False)
            return
        await self.sim.click(org, message, "Confirm")

    def _stored_later_results(self, match_id: int) -> list[int]:
        conn = db.get_connection()
        try:
            return db.stored_later_results(conn, self.tournament_id, match_id)
        finally:
            conn.close()

    def _real_winner(self, match_id: int, matches_by_id, feeders) -> Optional[int]:
        """Who really wins this match, decided by skill the first time anyone asks. An
        entrant who has left loses without playing, and a called-off game has no winner."""
        if match_id not in self.real_winners:
            team_a, team_b = self._real_matchup(match_id, matches_by_id, feeders)
            gone = self.out | self.no_shows.get(match_id, set())
            present = [team for team in (team_a, team_b) if team is not None and team not in gone]
            if match_id in self.called_off or not present:
                self.real_winners[match_id] = None
            elif len(present) == 1:
                self.real_winners[match_id] = present[0]
            else:
                a_wins = 1 / (1 + 10 ** ((self.skill_of(team_b) - self.skill_of(team_a)) / 400))
                self.real_winners[match_id] = team_a if self.rng.random() < a_wins else team_b
        return self.real_winners[match_id]

    def _real_matchup(self, match_id: int, matches_by_id, feeders) -> tuple[Optional[int], Optional[int]]:
        """The two entrants who really reached this match."""
        return resolve_slot(matches_by_id[match_id], matches_by_id,
                            lambda feeder_id: self._real_winner(feeder_id, matches_by_id, feeders), feeders)

    async def _lose_entrants(self) -> None:
        """Before any game is recorded: a player drops out, the organizer disqualifies an
        entrant with no account (a sloppy one withdraws the wrong entrant first and
        reinstates them), and an opening game is called off. Real results are only decided
        once games are recorded, so every simulated game takes these into account."""
        self.status()  # so the coverage table files these under the stage they happen in
        org = self.organizer.user
        quitter = self.rng.choice([p for p in self.players if self._entrant_name(p) is not None and p is not self.banned])
        name = await self.tournament_name(quitter, "match dropout")
        if self.rng.random() < quitter.competence.typo:
            await self.sim.run(quitter.user, "match dropout", tournament=name, confirm_name=name.upper())
        await self.sim.run(quitter.user, "match dropout", tournament=name, confirm_name=name)
        if name == self.name:
            self._expect_withdrawn(self._entrant_name(quitter), "dropped")

        guests = [guest for guest in self.guest_skill if self._entrant(guest) is not None]
        others = [self._entrant_name(p) for p in self.players if p is not quitter and self._entrant_name(p) is not None]
        if others and self.rng.random() < self.organizer.style.wrong_order:
            wrong = self.rng.choice(others)
            await self.sim.run(org, "admin withdraw", tournament=self.name, entrant=wrong, reason="withdrawn")
            await self.sim.run(org, "admin reinstate", tournament=self.name, entrant=wrong)
        if guests:
            guest = self.rng.choice(guests)
            await self.sim.run(org, "admin withdraw", tournament=self.name, entrant=guest, reason="disqualified")
            self._expect_withdrawn(guest, "disqualified")

        reply = await self.sim.run(org, "admin skipmatch", tournament=self.name)
        menu = _menu(reply.sent)
        matches_by_id, _, _, results = self._bracket()
        opening = [option.value for option in (menu.options if menu else [])
                   if matches_by_id[int(option.value)].round == 1 and int(option.value) not in results]
        if opening:
            match_id = self.rng.choice(opening)
            await self.sim.choose(org, reply.sent, match_id)
            await self.sim.click(org, reply.sent, "Confirm")
            self.called_off.add(int(match_id))

    def _expect_withdrawn(self, entrant: str, reason: str) -> None:
        conn = db.get_connection()
        try:
            team = db.get_team_by_name(conn, self.tournament_id, entrant)
        finally:
            conn.close()
        self.out.add(team["id"])
        if team["withdrawn"] != reason:
            self.sim._problem(f"{entrant} should be {reason}, but the bot has them as {team['withdrawn']}")

    # -- the final comparison ------------------------------------------------------------

    def check_seeds(self) -> None:
        """A tournament seeded by rating must list its entrants best first, counting
        unrated ones as the starting rating, and pair them in round 1 as its seeding says."""
        conn = db.get_connection()
        try:
            tournament = db.get_tournament(conn, self.tournament_id)
            if tournament["status"] == "registration" or tournament["seeding_mode"] == "random":
                return
            ratings = compute_ratings(db.load_match_history(conn, GUILD_ID))
            members_by_team = db.get_members_by_team(conn, self.tournament_id)
            seeds = {team_id: team["seed"] for team_id, team in db.get_teams(conn, self.tournament_id).items()}
            matches_by_id = db.get_matches(conn, self.tournament_id)
        finally:
            conn.close()
        if sorted(seeds.values(), key=str) != sorted(range(1, len(seeds) + 1), key=str):
            self.sim._problem(f"a tournament seeded by rating has seeds {sorted(seeds.values(), key=str)}")
            return
        by_seed = [entrant_rating(members_by_team[team_id], ratings) for team_id in sorted(seeds, key=seeds.get)]
        by_seed = [BASE_RATING if rating is None else rating for rating in by_seed]
        if by_seed != sorted(by_seed, reverse=True):
            self.sim._problem(f"seeds don't follow the entrants' ratings: {[round(rating) for rating in by_seed]}")
        first_round = [(m.team_a_id, m.team_b_id) for m in sorted(matches_by_id.values(), key=lambda m: m.slot_index)
                       if m.bracket == "W" and m.round == 1]
        expected = seeded_pairs(sorted(seeds, key=seeds.get), slide=tournament["seeding_mode"] == "slide")
        if first_round != expected:
            self.sim._problem(f"round 1 isn't paired for {tournament['seeding_mode']} seeding")

    async def separate_shared_names(self) -> None:
        """A player who opted out shares a display name with one who agreed, and the
        second was refused at sign-up instead of being handed the first one's entry. They
        ask to be linked to it, the organizer does so before realizing it isn't theirs,
        then unlinks them and enters them under another name."""
        org = self.organizer.user
        for player in self.players:
            if player.user.id not in self.name_only:
                continue
            name = player.user.display_name
            if self._entrant(name) != (name, None):
                self.sim._problem(f"{name}'s entry was handed to a member who only shares the name")
                continue
            namesake = next((p for p in self.players if p is not player and p.user.display_name == name
                             and p.agrees and self._entrant_name(p) is None), None)
            if namesake is None:
                continue
            [picked, *_] = await self.sim.autocomplete(org, "admin linkplayer", "tournament", self.name[:2])
            await self.sim.autocomplete(org, "admin linkplayer", "entrant", name[:2], tournament=picked)
            await self.sim.run(org, "admin linkplayer", tournament=picked, entrant=name, user=namesake.user)
            await self.sim.run(org, "admin unlinkplayer", tournament=picked, entrant=name)
            await self.sim.run(org, "registration add", tournament=self.name, user=namesake.user, name=f"{name} too")
            if self._entrant(name) != (name, None):
                self.sim._problem(f"/admin unlinkplayer didn't leave {name} under its name alone")
            if self._entrant_name(namesake) != f"{name} too":
                self.sim._problem(f"{name}'s namesake couldn't be entered under another name after /admin unlinkplayer")

    def _entrant(self, name: str) -> Optional[tuple[str, Optional[int]]]:
        """(name, linked user id or None) for this tournament's entrant called `name`, or None."""
        conn = db.get_connection()
        try:
            rows = [(e["name"], e["user_id"]) for e in db.get_entrants(conn, self.tournament_id) if e["name"] == name]
        finally:
            conn.close()
        return rows[0] if rows else None

    def _entrant_name(self, player: Player) -> Optional[str]:
        """The name of the entrant linked to `player` in this tournament, or None."""
        conn = db.get_connection()
        try:
            return next((e["name"] for e in db.get_entrants(conn, self.tournament_id)
                         if e["user_id"] == player.user.id), None)
        finally:
            conn.close()

    async def welcome_a_guest(self) -> Optional[tuple[Player, str, str]]:
        """After a tournament: a guest who played without a Discord account joins. The
        organizer can't link their old entry to them until they agree to it, which they do
        by signing up for the next tournament. Returns them, their old entrant name and the
        tournament it's in."""
        org, style = self.organizer.user, self.organizer.style
        [picked, *_] = await self.sim.autocomplete(org, "admin linkplayer", "tournament", self.name[:2])
        entrants = await self.sim.autocomplete(org, "admin linkplayer", "entrant", "Gu", tournament=picked)
        guest = next((entrant for entrant in entrants if entrant in self.guest_skill), None)
        if guest is None:
            return None
        newcomer = Player(self.sim.add_user(900 + len(self.players), f"Newcomer {len(self.players)}"),
                          CASUAL, self.guest_skill[guest], agrees=True)
        if self.rng.random() < style.wrong_order:
            # Tries to delete the old tournament by mistake, which a concluded one is safe from.
            reply = await self.sim.run(org, "admin deletetournament", tournament=picked, confirm_name=picked)
            if reply.sent is None or "has concluded" not in (reply.sent.content or ""):
                self.sim._problem("/admin deletetournament didn't refuse a concluded tournament")
        reply = await self.sim.run(org, "admin linkplayer", tournament=picked, entrant=guest, user=newcomer.user)
        if reply.sent is None or "hasn't agreed" not in (reply.sent.content or ""):
            self.sim._problem("/admin linkplayer linked a member who hadn't agreed to it")
        return newcomer, guest, picked

    async def link_newcomer(self) -> None:
        """Once last tournament's guest has signed up and agreed, link their old entry so
        it counts for their rating before this bracket is seeded."""
        if self.newcomer is None:
            return
        newcomer, guest, old_tournament = self.newcomer
        if not self.is_registered(newcomer):
            await self.register(newcomer)
        reply = await self.sim.run(self.organizer.user, "admin linkplayer", tournament=old_tournament, entrant=guest,
                                   user=newcomer.user)
        if reply.sent is None or "Linked" not in (reply.sent.content or ""):
            self.sim._problem(f"/admin linkplayer couldn't link {guest} after they agreed")
        await self.sim.run(newcomer.user, "rating")

    async def change_of_heart(self) -> None:
        """Between tournaments, a player who agreed opts out, which must unlink all of their
        entries. Some first get the confirmation wrong, which must change nothing."""
        conn = db.get_connection()
        try:
            agreed = [p for p in self.players if db.has_agreed(conn, GUILD_ID, p.user.id)]
        finally:
            conn.close()
        if not agreed:
            return
        player = self.rng.choice(agreed)
        if self.rng.random() < player.competence.typo:
            await self.sim.run(player.user, "optout", confirm="optout")
        await self.sim.run(player.user, "optout", confirm="opt out")
        conn = db.get_connection()
        try:
            still_linked = conn.execute("SELECT COUNT(*) FROM team_members WHERE user_id = ?", (player.user.id,)).fetchone()[0]
            still_agreed = db.has_agreed(conn, GUILD_ID, player.user.id)
        finally:
            conn.close()
        if still_linked or still_agreed:
            self.sim._problem(f"/optout left {player.user.display_name} linked to {still_linked} entries")
        player.agrees = False

    def check_final_state(self) -> None:
        self.sim._begin(None, "final checks")
        try:
            self._compare_final_state()
        finally:
            self.sim._after_step()

    def _compare_final_state(self) -> None:
        conn = db.get_connection()
        try:
            tournament = db.get_tournament(conn, self.tournament_id)
            if tournament["status"] != "concluded":
                self.sim._problem(f"the tournament ended at status {tournament['status']}, not concluded")
                return
            matches_by_id, feeders, _ = db.load_bracket(conn, self.tournament_id)
            results = db.get_results(conn, self.tournament_id)
            slots = resolve_all_slots(matches_by_id, results.get, feeders)
            for match_id, winner in results.items():
                if set(slots[match_id]) != set(self._real_matchup(match_id, matches_by_id, feeders)):
                    self.sim._problem(f"match {match_id} shows a matchup that wasn't played")
                elif winner != self._real_winner(match_id, matches_by_id, feeders):
                    self.sim._problem(f"match {match_id}'s stored winner isn't the one who really won")
            played = db.get_outcomes(conn, self.tournament_id).played
            podium, _, scores = db.load_final_results(conn, self.tournament_id)
            points = db.tournament_format(conn, self.tournament_id).points
            real_winner = lambda match_id: self._real_winner(match_id, matches_by_id, feeders)
            deciding = deciding_match(matches_by_id, resolve_all_slots(matches_by_id, real_winner, feeders))
            if podium.champion != real_winner(deciding.id):
                self.sim._problem("the stored champion isn't the one who won the deciding game")
            predictions = db.get_all_predictions(conn, self.tournament_id)
        finally:
            conn.close()
        for user_id, picks in predictions.items():
            for match in sorted(matches_by_id.values(), key=bracket_order):
                if is_bye(match) or None in resolve_slot(match, matches_by_id, picks.get, feeders):
                    continue  # nothing to pick, like a grand final reset their picks don't call for
                if match.id not in picks:
                    self.sim._problem(f"user {user_id}'s saved bracket has no pick for match {match.id}")
                elif picks[match.id] not in resolve_slot(match, matches_by_id, picks.get, feeders):
                    self.sim._problem(f"user {user_id} picked a team that isn't in match {match.id} of their own bracket")
        expected = {
            user_id: sum(points(matches_by_id[m]) for m, team in picks.items() if played.get(m) == team)
            for user_id, picks in predictions.items()
        }
        actual = {score.user_id: score.points for score in scores}
        if actual != expected:
            self.sim._problem(f"leaderboard points {actual} don't match the picks and results {expected}")


def _post_button(message, kind: str) -> Optional[int]:
    """The match a match post's `kind` button ("ready" or "report") is for, or None if it
    has no such button."""
    if message.view is None:
        return None
    return next((int(item.item.custom_id.split(":")[1]) for item in message.view.children
                 if isinstance(item, discord.ui.DynamicItem) and item.item.custom_id.startswith(f"{kind}:")), None)


def _menu(message) -> Optional[discord.ui.Select]:
    if message is None or message.view is None:
        return None
    return next((item for item in message.view.children if isinstance(item, discord.ui.Select)), None)


async def run_scenario(scenario: Scenario, seed: int, live: Optional[TextIO] = None) -> Simulation:
    """Play one tournament from start to finish and return the simulation, with its issues
    and transcript. `live` is where to print the transcript as it happens, if anywhere."""
    rng = random.Random(seed)
    # Closing sign-ups draws the bracket with the random module, so it's seeded too, and put
    # back afterwards so nothing else sees the change.
    saved_random_state = random.getstate()
    random.seed(seed)
    try:
        return await _play_scenario(scenario, rng, live)
    finally:
        random.setstate(saved_random_state)


async def _play_scenario(scenario: Scenario, rng: random.Random, live: Optional[TextIO]) -> Simulation:
    with tempfile.TemporaryDirectory() as directory:
        sim = await Simulation.create(Path(directory) / "sim.db", live)
        try:
            await _play(sim, scenario, rng)
        finally:
            await sim.close()
    return sim


async def _play(sim: Simulation, scenario: Scenario, rng: random.Random) -> None:
    sim.simultaneous = scenario.simultaneous
    organizer = Organizer(sim.add_user(1, "Organizer", organizer=True), scenario.organizer)
    players = []
    names = iter(NAMES * 3)
    for competence, count in scenario.players:
        for _ in range(count):
            user_id = 100 + len(players)
            name = next(names) if user_id < 100 + len(NAMES) else f"Player {user_id}"
            players.append(Player(sim.add_user(user_id, name), competence, rng.gauss(1500, 200),
                                  agrees=rng.random() < AGREES_TO_LINK))
    if scenario.duplicate_names and len(players) > 1:
        players[1].user.display_name = players[0].user.display_name
        # If the one who opts out signs up first, the other is refused their own name by agreeing.
        players[0].agrees, players[1].agrees = False, True
    co_organizer = Organizer(sim.add_user(2, "Co-organizer", organizer=True), scenario.organizer) if scenario.co_organizer else None
    newcomer = None
    if scenario.format == "lobbies":
        event = LobbyEventRun(sim, scenario, rng, organizer, players)
        await event.play()
        event.check_final_state()
        return
    for number in range(scenario.tournaments):
        run = TournamentRun(sim, scenario, rng, organizer, players, name=TOURNAMENT_NAMES[number],
                            co_organizer=co_organizer, newcomer=newcomer)
        if number and rng.random() < scenario.organizer.wrong_order:
            await run.reuse_a_concluded_name(TOURNAMENT_NAMES[number - 1])
        await run.play()
        run.check_final_state()
        if number + 1 < scenario.tournaments:
            newcomer = await run.welcome_a_guest()
            if newcomer is not None:
                players.append(newcomer[0])
            await run.change_of_heart()
            for player in players:
                player.unfinished_bracket = None  # that tournament's /predict steps are gone
