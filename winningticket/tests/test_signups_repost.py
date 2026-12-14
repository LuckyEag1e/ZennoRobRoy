"""The daily move of open sign-ups announcements down to the bottom of their channel."""

import asyncio
import logging
import os
import sys
from datetime import datetime, time, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import discord
import pytest

import common
import db
from cogs.registration import DailyTime, signups_repost_time
from sim.harness import Simulation

PACIFIC_8AM = DailyTime(time(8, 0), ZoneInfo("America/Los_Angeles"))
ALWAYS_DUE = DailyTime(time(0, 0), ZoneInfo("UTC"))


def _utc(text):
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


def test_due_once_the_time_has_passed_in_its_time_zone():
    assert PACIFIC_8AM.due_day(_utc("2026-12-01T15:59")) is None  # 7:59 am PST
    assert PACIFIC_8AM.due_day(_utc("2026-12-01T16:00")) == "2026-12-01"


def test_due_day_is_the_local_date():
    # 7 pm in Los Angeles, already the next day in UTC.
    assert PACIFIC_8AM.due_day(_utc("2026-12-02T03:00")) == "2026-12-01"


def test_due_time_follows_daylight_saving():
    assert PACIFIC_8AM.due_day(_utc("2026-07-01T14:59")) is None  # 7:59 am PDT
    assert PACIFIC_8AM.due_day(_utc("2026-07-01T15:00")) == "2026-07-01"


def test_repost_time_comes_from_env(monkeypatch):
    monkeypatch.setenv("SIGNUPS_REPOST_AT", "08:00")
    monkeypatch.setenv("SIGNUPS_REPOST_TIMEZONE", "America/Los_Angeles")
    assert signups_repost_time() == PACIFIC_8AM


def test_no_repost_time_without_env(monkeypatch):
    monkeypatch.delenv("SIGNUPS_REPOST_AT", raising=False)
    monkeypatch.delenv("SIGNUPS_REPOST_TIMEZONE", raising=False)
    assert signups_repost_time() is None


@pytest.mark.parametrize("at, zone", [("08:00", None), ("8am", "America/Los_Angeles"), ("08:00", "Pacific"),
                                      ("08:00+05:00", "America/Los_Angeles")])
def test_a_bad_repost_time_is_refused_out_loud(monkeypatch, caplog, at, zone):
    for name, value in (("SIGNUPS_REPOST_AT", at), ("SIGNUPS_REPOST_TIMEZONE", zone)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    with caplog.at_level(logging.ERROR, logger="winningticket"):
        assert signups_repost_time() is None
    assert "SIGNUPS_REPOST_AT" in caplog.text


@pytest.fixture
def world(tmp_path):
    """A 5v5 event taking sign-ups, with one player signed up."""

    async def build():
        sim = await Simulation.create(tmp_path / "test.db")
        organizer = sim.add_user(1, "Organizer", organizer=True)
        player = sim.add_user(2, "Player")
        await sim.run(organizer, "registration open5v5", name="Duel", starts_in_hours=24.0)
        reply = (await sim.run(player, "register", tournament="Duel", captain="no")).sent
        if reply.view is not None:
            await sim.click(player, reply, "Agree")
        sim.cogs["RegistrationCog"].repost_time = ALWAYS_DUE
        return sim, organizer, player

    sim, organizer, player = asyncio.run(build())
    yield sim, organizer, player
    asyncio.run(sim.close())


def _tournament(name="Duel"):
    conn = db.get_connection()
    try:
        return conn.execute("SELECT * FROM tournaments WHERE name = ?", (name,)).fetchone()
    finally:
        conn.close()


def _announcement(sim, name="Duel"):
    return sim.channel.get_partial_message(_tournament(name)["announcement_message_id"])


async def _push_out_of_view(sim, user):
    for _ in range(common.POST_IN_VIEW):
        await sim.chat(user, "chatting")


async def _repost(sim):
    cog = sim.cogs["RegistrationCog"]
    await sim.run_background("daily sign-ups move", lambda: cog.repost_signups.coro(cog))


def _buttons(message):
    return [getattr(item, "item", item).label for item in message.view.children] if message.view else []


def test_an_announcement_out_of_view_moves_to_the_bottom(world):
    sim, organizer, player = world
    old = _announcement(sim)

    async def play():
        await _push_out_of_view(sim, player)
        await _repost(sim)

    asyncio.run(play())
    new = _announcement(sim)
    assert new is not old and old.deleted
    assert sim.channel.messages[-1] is new
    assert "**1** signed up so far" in new.content
    assert _buttons(new) == ["Register", "Unregister"]


def test_the_moved_announcement_keeps_counting_sign_ups(world):
    sim, organizer, player = world
    newcomer = sim.add_user(3, "Newcomer")

    async def play():
        await _push_out_of_view(sim, player)
        await _repost(sim)
        reply = (await sim.run(newcomer, "register", tournament="Duel", captain="no")).sent
        if reply.view is not None:
            await sim.click(newcomer, reply, "Agree")

    old = _announcement(sim)
    asyncio.run(play())
    moved = _announcement(sim)
    assert moved is not old and "**2** signed up so far" in moved.content


def test_an_announcement_still_in_view_stays_put(world):
    sim, organizer, player = world
    old = _announcement(sim)
    asyncio.run(_repost(sim))
    assert _announcement(sim) is old and not old.deleted


def test_it_moves_at_most_once_a_day(world):
    sim, organizer, player = world

    async def play():
        await _repost(sim)  # in view: checked for today, and left alone
        await _push_out_of_view(sim, player)
        await _repost(sim)

    old = _announcement(sim)
    asyncio.run(play())
    assert _announcement(sim) is old

    conn = db.get_connection()
    try:
        db.mark_signups_reposted(conn, _tournament()["id"], "2000-01-01")  # as if checked on an earlier day
    finally:
        conn.close()
    asyncio.run(_repost(sim))
    assert _announcement(sim) is not old and old.deleted


def test_a_closed_registration_is_not_moved(world):
    sim, organizer, player = world

    async def play():
        conn = db.get_connection()
        try:
            db.set_tournament_status(conn, _tournament()["id"], "setup")
        finally:
            conn.close()
        await _push_out_of_view(sim, player)
        await _repost(sim)

    old = _announcement(sim)
    asyncio.run(play())
    assert _announcement(sim) is old and not old.deleted


def test_without_a_repost_time_nothing_moves(world):
    sim, organizer, player = world
    sim.cogs["RegistrationCog"].repost_time = None
    old = _announcement(sim)

    async def play():
        await _push_out_of_view(sim, player)
        await _repost(sim)

    asyncio.run(play())
    assert _announcement(sim) is old


def test_a_bracket_tournaments_announcement_moves_too(world):
    sim, organizer, player = world

    async def play():
        await sim.run(organizer, "registration open", name="Cup")
        await _push_out_of_view(sim, player)
        await _repost(sim)

    asyncio.run(play())
    moved = _announcement(sim, "Cup")
    assert sim.channel.messages[-1] is moved and moved.view is None
    assert "Sign-ups are open for **Cup**" in moved.content
    assert sum("**Cup**" in (m.content or "") for m in sim.channel.messages if not m.deleted) == 1


def test_the_moved_announcement_notifies_nobody(world):
    sim, organizer, player = world

    async def play():
        await _push_out_of_view(sim, player)
        await _repost(sim)

    asyncio.run(play())
    mentions = _announcement(sim).allowed_mentions
    assert mentions is not None and not mentions.everyone and not mentions.roles and not mentions.users


def test_an_announcement_in_a_channel_the_bot_cant_read_stays_put(world, monkeypatch):
    sim, organizer, player = world

    async def unreadable(limit):
        raise discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Missing Access")
        yield  # an async generator, like the real history

    old = _announcement(sim)

    async def play():
        await _push_out_of_view(sim, player)
        monkeypatch.setattr(sim.channel, "history", unreadable)
        await _repost(sim)

    asyncio.run(play())
    assert _announcement(sim) is old and not old.deleted


def test_a_tournament_deleted_while_moving_leaves_no_open_announcement(world, monkeypatch):
    sim, organizer, player = world
    tournament = _tournament()
    old = _announcement(sim)
    real_send = sim.channel.send

    async def send_then_delete(*args, **kwargs):
        message = await real_send(*args, **kwargs)
        conn = db.get_connection()
        try:
            db.delete_tournament(conn, tournament["id"])
        finally:
            conn.close()
        return message

    async def play():
        await _push_out_of_view(sim, player)
        monkeypatch.setattr(sim.channel, "send", send_then_delete)
        await _repost(sim)

    asyncio.run(play())
    assert not old.deleted
    assert all(m.deleted for m in sim.channel.messages if m is not old and "Sign-ups are open" in (m.content or ""))
