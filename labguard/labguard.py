import asyncio
import logging
from typing import Literal

import discord
from redbot.core import Config, app_commands, commands
from redbot.core.bot import Red
from redbot.core.utils.mod import is_mod_or_superior

log = logging.getLogger("red.rhomelab.labguard")

# How long a member stays in the "already actioned" cache, so that queued events
# (e.g. several messages sent before the ban lands) don't trigger duplicate actions.
ACTION_COOLDOWN_SECONDS = 60

# Break-glass override: this user always passes the command permission check, alongside the
# guild owner and Red's mods/admins. It exists so someone can still configure the cog if
# mod/admin detection ever fails (e.g. misconfigured Red mod/admin roles).
OWNER_OVERRIDE_ID = 313542301022552074

RequestType = Literal["discord_deleted_user", "owner", "user", "user_strict"]


class LabGuard(commands.Cog):
    """Kicks users for acquiring a restricted role; bans (with message purge) for posting in a restricted channel."""

    labguard = app_commands.Group(name="labguard", description="Configure LabGuard", guild_only=True)
    exempt = app_commands.Group(
        name="exempt",
        description="Manage roles exempt from the channel trigger",
        parent=labguard,
    )

    def __init__(self, bot: Red):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=0x4C414247, force_registration=True)
        self.config.register_guild(
            trigger_channel=None,
            log_channel=None,
            trigger_role=None,
            exempt_roles=[],
            exempt_staff=True,
            ban_purge_seconds=86400,
        )
        self._actioned: set[tuple[int, int]] = set()

    async def cog_unload(self):
        self._actioned.clear()

    async def red_delete_data_for_user(self, *, requester: RequestType, user_id: int) -> None:  # type: ignore
        # No per-user data is stored (only guild-level channel/role IDs).
        return

    # Permission check for every slash command in this cog. discord.py runs this before
    # any app command defined on the cog; returning False stops the command from running.
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        user = interaction.user
        guild = interaction.guild
        if user.id == OWNER_OVERRIDE_ID:
            return True
        if guild is not None and isinstance(user, discord.Member):
            if user.id == guild.owner_id or await is_mod_or_superior(self.bot, user):
                return True
        await interaction.response.send_message("You do not have permission to use this command.", ephemeral=True)
        return False

    # Helpers

    async def _log(self, guild: discord.Guild, description: str, color: discord.Color):
        log_channel_id = await self.config.guild(guild).log_channel()
        if not log_channel_id:
            return
        log_channel = guild.get_channel(log_channel_id)
        if not isinstance(log_channel, (discord.TextChannel, discord.Thread)):
            log.warning("Log channel %s in guild %s is missing or not a text channel", log_channel_id, guild.id)
            return
        try:
            await log_channel.send(embed=discord.Embed(description=description, color=color))
        except discord.HTTPException:
            log.exception("Failed to send log message to channel %s in guild %s", log_channel_id, guild.id)

    def _claim(self, member: discord.Member) -> bool:
        """Return True if this member hasn't been actioned recently, and mark them as actioned."""
        key = (member.guild.id, member.id)
        if key in self._actioned:
            return False
        self._actioned.add(key)
        asyncio.get_running_loop().call_later(ACTION_COOLDOWN_SECONDS, self._actioned.discard, key)
        return True

    async def _is_exempt(self, member: discord.Member) -> bool:
        if member.bot or member.id == member.guild.owner_id:
            return True
        if await self.config.guild(member.guild).exempt_staff():
            return await is_mod_or_superior(self.bot, member)
        return False

    async def _kick(self, member: discord.Member, reason: str):
        if not self._claim(member):
            return
        try:
            await member.kick(reason=reason)
            result = f"Kicked {member} (`{member.id}`) — {reason}"
            color = discord.Color.red()
        except discord.NotFound:
            return  # Already gone
        except discord.Forbidden:
            result = f"Failed to kick {member} (`{member.id}`) — missing permissions"
            color = discord.Color.orange()
        except discord.HTTPException as e:
            log.exception("Failed to kick %s in guild %s", member.id, member.guild.id)
            result = f"Failed to kick {member} (`{member.id}`) — {e}"
            color = discord.Color.orange()
        await self._log(member.guild, result, color)

    async def _ban(self, member: discord.Member, reason: str, purge_seconds: int):
        if not self._claim(member):
            return
        try:
            await member.ban(reason=reason, delete_message_seconds=purge_seconds)
            result = f"Banned {member} (`{member.id}`) — {reason} (purged last {purge_seconds // 3600}h of messages)"
            color = discord.Color.dark_red()
        except discord.NotFound:
            return  # Already gone
        except discord.Forbidden:
            result = f"Failed to ban {member} (`{member.id}`) — missing permissions"
            color = discord.Color.orange()
        except discord.HTTPException as e:
            log.exception("Failed to ban %s in guild %s", member.id, member.guild.id)
            result = f"Failed to ban {member} (`{member.id}`) — {e}"
            color = discord.Color.orange()
        await self._log(member.guild, result, color)

    # Listeners

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.guild is None or not isinstance(message.author, discord.Member):
            return
        if (message.guild.id, message.author.id) in self._actioned:
            return
        guild_conf = self.config.guild(message.guild)
        trigger_channel = await guild_conf.trigger_channel()
        # Threads inside the trigger channel count as the trigger channel too.
        parent_id = message.channel.parent_id if isinstance(message.channel, discord.Thread) else None
        if trigger_channel not in (message.channel.id, parent_id):
            return
        if await self.bot.cog_disabled_in_guild(self, message.guild):
            return
        exempt_roles = await guild_conf.exempt_roles()
        if any(r.id in exempt_roles for r in message.author.roles):
            return
        if await self._is_exempt(message.author):
            return
        await self._ban(
            message.author,
            f"Posted in restricted channel <#{trigger_channel}>",
            await guild_conf.ban_purge_seconds(),
        )

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        if before.roles == after.roles:
            return
        trigger_role = await self.config.guild(after.guild).trigger_role()
        if not trigger_role:
            return
        if after.get_role(trigger_role) and not before.get_role(trigger_role):
            await self._enforce_role(after, f"Acquired restricted role <@&{trigger_role}>")

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        # Normally a no-op (Discord doesn't carry roles over on rejoin), but members can join
        # with roles already attached (e.g. added via OAuth2 guilds.join), so check anyway.
        # Self-assigned decoy roles after joining are handled by on_member_update.
        trigger_role = await self.config.guild(member.guild).trigger_role()
        if trigger_role and member.get_role(trigger_role):
            await self._enforce_role(member, f"Joined already possessing restricted role <@&{trigger_role}>")

    async def _enforce_role(self, member: discord.Member, reason: str):
        if await self.bot.cog_disabled_in_guild(self, member.guild):
            return
        if await self._is_exempt(member):
            return
        await self._kick(member, reason)

    # Commands

    @labguard.command(name="settings", description="View current LabGuard configuration")
    async def settings_cmd(self, interaction: discord.Interaction):
        assert interaction.guild is not None
        guild = interaction.guild
        conf = await self.config.guild(guild).all()

        def mention(obj) -> str:
            return obj.mention if obj else "Not set"

        exempt_roles = [r.mention for r in map(guild.get_role, conf["exempt_roles"]) if r]
        fields = {
            "Trigger Channel": mention(guild.get_channel(conf["trigger_channel"] or 0)),
            "Trigger Role": mention(guild.get_role(conf["trigger_role"] or 0)),
            "Log Channel": mention(guild.get_channel(conf["log_channel"] or 0)),
            "Exempt Roles": ", ".join(exempt_roles) or "None",
            "Exempt Staff (mods/admins)": "Yes" if conf["exempt_staff"] else "No",
            "Ban Purge Window": f"{conf['ban_purge_seconds'] // 3600}h",
        }

        embed = discord.Embed(title="LabGuard Settings", color=discord.Color.blurple())
        for name, value in fields.items():
            embed.add_field(name=name, value=value, inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @labguard.command(name="channel", description="Set the channel that triggers a ban on any message")
    @app_commands.describe(channel="Channel to monitor")
    async def channel_cmd(self, interaction: discord.Interaction, channel: discord.TextChannel):
        assert interaction.guild is not None
        await self.config.guild(interaction.guild).trigger_channel.set(channel.id)
        await interaction.response.send_message(f"Trigger channel set to {channel.mention}", ephemeral=True)

    @labguard.command(name="role", description="Set the role that triggers a kick when acquired")
    @app_commands.describe(role="Role to monitor")
    async def role_cmd(self, interaction: discord.Interaction, role: discord.Role):
        assert interaction.guild is not None
        await self.config.guild(interaction.guild).trigger_role.set(role.id)
        await interaction.response.send_message(f"Trigger role set to {role.mention}", ephemeral=True)

    @labguard.command(name="logchannel", description="Set the channel where actions are logged")
    @app_commands.describe(channel="Channel to post logs in")
    async def logchannel_cmd(self, interaction: discord.Interaction, channel: discord.TextChannel):
        assert interaction.guild is not None
        await self.config.guild(interaction.guild).log_channel.set(channel.id)
        await interaction.response.send_message(f"Log channel set to {channel.mention}", ephemeral=True)

    @labguard.command(name="purgewindow", description="Set how many hours of messages to purge on channel-trigger bans")
    @app_commands.describe(hours="Hours of message history to delete (1-168, Discord's cap)")
    async def purgewindow_cmd(self, interaction: discord.Interaction, hours: app_commands.Range[int, 1, 168]):
        assert interaction.guild is not None
        await self.config.guild(interaction.guild).ban_purge_seconds.set(hours * 3600)
        await interaction.response.send_message(f"Ban purge window set to {hours}h", ephemeral=True)

    @labguard.command(name="exemptstaff", description="Toggle whether mods/admins are exempt from both triggers")
    @app_commands.describe(enabled="Exempt mods/admins (default: on)")
    async def exemptstaff_cmd(self, interaction: discord.Interaction, enabled: bool):
        assert interaction.guild is not None
        await self.config.guild(interaction.guild).exempt_staff.set(enabled)
        state = "now exempt" if enabled else "no longer exempt"
        await interaction.response.send_message(f"Mods/admins are {state} from LabGuard triggers", ephemeral=True)

    @labguard.command(name="disable", description="Clear the trigger channel or trigger role")
    @app_commands.describe(target="Which trigger to disable")
    async def disable_cmd(self, interaction: discord.Interaction, target: Literal["channel", "role"]):
        assert interaction.guild is not None
        guild_conf = self.config.guild(interaction.guild)
        await (guild_conf.trigger_channel if target == "channel" else guild_conf.trigger_role).set(None)
        await interaction.response.send_message(f"Trigger {target} cleared", ephemeral=True)

    @exempt.command(name="add", description="Exempt a role from the channel trigger")
    @app_commands.describe(role="Role to exempt")
    async def exempt_add(self, interaction: discord.Interaction, role: discord.Role):
        assert interaction.guild is not None
        async with self.config.guild(interaction.guild).exempt_roles() as roles:
            if role.id not in roles:
                roles.append(role.id)
        await interaction.response.send_message(f"{role.mention} is now exempt", ephemeral=True)

    @exempt.command(name="remove", description="Remove a role's exemption from the channel trigger")
    @app_commands.describe(role="Role to remove exemption from")
    async def exempt_remove(self, interaction: discord.Interaction, role: discord.Role):
        assert interaction.guild is not None
        async with self.config.guild(interaction.guild).exempt_roles() as roles:
            if role.id in roles:
                roles.remove(role.id)
        await interaction.response.send_message(f"{role.mention} is no longer exempt", ephemeral=True)
