"""Offline tests for LabGuard: Discord objects and Red's Config are mocked, no bot or server needed."""

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from labguard import labguard as lg

GUILD_ID = 1
OWNER_ID = 2
TRIGGER_CHANNEL = 100
OTHER_CHANNEL = 101
TRIGGER_ROLE = 200
EXEMPT_ROLE = 201
PURGE_SECONDS = 86400


class FakeValue:
    def __init__(self, store: dict, key: str):
        self.store, self.key = store, key

    async def __call__(self):
        return self.store[self.key]

    async def set(self, value):
        self.store[self.key] = value


class FakeGuildConf:
    def __init__(self, store: dict):
        self._store = store

    def __getattr__(self, key):
        return FakeValue(self._store, key)

    async def all(self):
        return dict(self._store)


def make_cog(**overrides):
    store = {
        "trigger_channel": TRIGGER_CHANNEL,
        "log_channel": None,
        "trigger_role": TRIGGER_ROLE,
        "exempt_roles": [EXEMPT_ROLE],
        "exempt_staff": True,
        "ban_purge_seconds": PURGE_SECONDS,
        **overrides,
    }
    config = MagicMock()
    config.guild.return_value = FakeGuildConf(store)
    bot = MagicMock()
    bot.cog_disabled_in_guild = AsyncMock(return_value=False)
    with patch.object(lg.Config, "get_conf", return_value=config):
        cog = lg.LabGuard(bot)
    return cog


def make_member(member_id=10, role_ids=(), bot=False):
    member = MagicMock(spec=discord.Member)
    member.id = member_id
    member.bot = bot
    member.guild = SimpleNamespace(id=GUILD_ID, owner_id=OWNER_ID, get_channel=lambda _id: None)
    member.roles = [SimpleNamespace(id=r) for r in role_ids]
    member.get_role = lambda rid: SimpleNamespace(id=rid) if rid in role_ids else None
    member.ban = AsyncMock()
    member.kick = AsyncMock()
    return member


def make_message(member, channel_id=TRIGGER_CHANNEL, thread_parent=None) -> Any:
    if thread_parent is not None:
        channel = MagicMock(spec=discord.Thread)
        channel.id, channel.parent_id = channel_id, thread_parent
    else:
        channel = SimpleNamespace(id=channel_id)
    return SimpleNamespace(guild=member.guild, author=member, channel=channel)


@pytest.fixture
def not_staff():
    with patch.object(lg, "is_mod_or_superior", AsyncMock(return_value=False)) as m:
        yield m


async def test_post_in_trigger_channel_bans_once(not_staff):
    cog, member = make_cog(), make_member()
    for _ in range(3):
        await cog.on_message(make_message(member))
    member.ban.assert_awaited_once()
    assert member.ban.await_args.kwargs["delete_message_seconds"] == PURGE_SECONDS


async def test_post_in_thread_under_trigger_channel_bans(not_staff):
    cog, member = make_cog(), make_member()
    await cog.on_message(make_message(member, channel_id=555, thread_parent=TRIGGER_CHANNEL))
    member.ban.assert_awaited_once()


async def test_post_elsewhere_ignored(not_staff):
    cog, member = make_cog(), make_member()
    await cog.on_message(make_message(member, channel_id=OTHER_CHANNEL))
    member.ban.assert_not_awaited()


async def test_exempt_role_ignored(not_staff):
    cog, member = make_cog(), make_member(role_ids=(EXEMPT_ROLE,))
    await cog.on_message(make_message(member))
    member.ban.assert_not_awaited()


async def test_bots_and_owner_ignored(not_staff):
    cog = make_cog()
    for member in (make_member(bot=True), make_member(member_id=OWNER_ID)):
        await cog.on_message(make_message(member))
        member.ban.assert_not_awaited()


async def test_staff_exempt_toggle():
    member = make_member()
    with patch.object(lg, "is_mod_or_superior", AsyncMock(return_value=True)):
        await make_cog(exempt_staff=True).on_message(make_message(member))
        member.ban.assert_not_awaited()
        await make_cog(exempt_staff=False).on_message(make_message(member))
        member.ban.assert_awaited_once()


async def test_gaining_trigger_role_kicks(not_staff):
    cog = make_cog()
    before, after = make_member(), make_member(role_ids=(TRIGGER_ROLE,))
    await cog.on_member_update(before, after)
    after.kick.assert_awaited_once()
    after.ban.assert_not_awaited()


async def test_joining_with_trigger_role_kicks(not_staff):
    cog, member = make_cog(), make_member(role_ids=(TRIGGER_ROLE,))
    await cog.on_member_join(member)
    member.kick.assert_awaited_once()


async def test_unrelated_role_change_ignored(not_staff):
    cog = make_cog()
    before, after = make_member(), make_member(role_ids=(EXEMPT_ROLE,))
    await cog.on_member_update(before, after)
    after.kick.assert_not_awaited()


async def test_interaction_check(not_staff):
    cog = make_cog()

    def interaction(user_id) -> Any:
        user = MagicMock(spec=discord.Member)
        user.id = user_id
        return SimpleNamespace(
            user=user,
            guild=SimpleNamespace(owner_id=OWNER_ID),
            response=SimpleNamespace(send_message=AsyncMock()),
        )

    assert await cog.interaction_check(interaction(lg.OWNER_OVERRIDE_ID)) is True
    assert await cog.interaction_check(interaction(OWNER_ID)) is True
    denied = interaction(999)
    assert await cog.interaction_check(denied) is False
    denied.response.send_message.assert_awaited_once()


def test_slash_command_tree():
    cog = make_cog()
    groups: dict[str, Any] = {c.name: c for c in cog.__cog_app_commands__}
    assert set(groups) == {"labguard"}
    sub = {c.name for c in groups["labguard"].commands}
    assert sub == {"settings", "channel", "role", "logchannel", "purgewindow", "exemptstaff", "disable", "exempt"}
