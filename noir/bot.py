from __future__ import annotations

import asyncio
import logging
import re

import discord
from discord import app_commands
from discord.ext import commands, tasks

from .config import Settings
from .errors import UserError
from .manager import Manager
from .models import DURATION_RE, Actor, Instance, Specs, future_iso, parse_duration_seconds
from .ui import (
    ACCENT,
    COLOR,
    DANGER,
    SUCCESS,
    WARNING,
    ConfirmView,
    DeployOSView,
    FleetView,
    HostStatusView,
    HTTPSTunnelView,
    ManageView,
    PanelHubView,
    PinggySSHView,
    PortsView,
    RedeemOSView,
    TemplateView,
    UserDeleteView,
    action_card_embed,
    audit_embed,
    codes_embed,
    confirm_embed,
    empty_embed,
    error_text,
    fleet_embed,
    help_embed,
    host_status_embed,
    https_tunnel_embed,
    instance_embed,
    logs_embed,
    os_choice_embed,
    panel_hub_embed,
    pinggy_ssh_embed,
    ports_embed,
    templates_embed,
    user_delete_embed,
)

log = logging.getLogger(__name__)
MENTION_RE = re.compile(r"<@!?(\d{15,25})>\Z")


def mention_id(raw: str) -> int | None:
    match = MENTION_RE.fullmatch(raw.strip())
    return int(match.group(1)) if match else None


class NoirBot(commands.Bot):
    def __init__(self, settings: Settings, manager: Manager, backend):
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(
            command_prefix="!",
            intents=intents,
            help_command=None,
            allowed_mentions=discord.AllowedMentions.none(),
            case_insensitive=True,
        )
        self.settings = settings
        self.manager = manager
        self.backend = backend
        self._ready_logged = False
        self._last_overload_alert = 0.0

    def locked_guild(self) -> discord.Guild | None:
        allowed = self.settings.allowed_guild_id
        return self.get_guild(allowed) if allowed is not None else None

    def actor_for(self, user: discord.Member | discord.User, guild_id: int | None) -> Actor:
        allowed = self.settings.allowed_guild_id
        if allowed is None:
            raise UserError("NOIR_ALLOWED_GUILD_ID is not configured. Run setup again.")
        if guild_id is not None and guild_id != allowed:
            raise UserError("This bot is locked to one Discord server.")
        is_admin = user.id in self.settings.admin_ids
        if isinstance(user, discord.Member) and user.guild.id == allowed:
            is_admin = is_admin or user.guild_permissions.administrator
        elif guild_id is None:
            guild = self.locked_guild()
            cached = guild.get_member(user.id) if guild is not None else None
            if isinstance(cached, discord.Member):
                is_admin = is_admin or cached.guild_permissions.administrator
        return Actor(user.id, allowed, is_admin)

    async def resolve_actor(
        self, user: discord.Member | discord.User, guild_id: int | None
    ) -> Actor:
        allowed = self.settings.allowed_guild_id
        if allowed is None:
            raise UserError("NOIR_ALLOWED_GUILD_ID is not configured. Run setup again.")
        if guild_id is not None and guild_id != allowed:
            raise UserError("This bot is locked to one Discord server.")
        if isinstance(user, discord.Member) and user.guild.id == allowed:
            return self.actor_for(user, allowed)
        # Direct Message or uncached interaction: verify membership in the locked server
        # unless the user is an explicit host admin or already owns a VPS in the store.
        guild = self.locked_guild()
        member: discord.Member | None = None
        if guild is not None:
            member = guild.get_member(user.id)
            if not isinstance(member, discord.Member):
                try:
                    member = await guild.fetch_member(user.id)
                except discord.NotFound:
                    member = None
                except discord.HTTPException as exc:
                    raise UserError(
                        "Could not verify your membership in the server. Try again in a moment."
                    ) from exc
        if isinstance(member, discord.Member):
            return self.actor_for(member, allowed)
        if user.id in self.settings.admin_ids:
            return Actor(user.id, allowed, True)
        owned = await self.manager.list(Actor(user.id, allowed, False))
        if owned:
            return Actor(user.id, allowed, False)
        raise UserError(
            "Direct-message control is only available to members of NOIR's locked server."
        )

    async def audit_log(
        self,
        action: str,
        *,
        actor_id: int | None = None,
        instance: Instance | None = None,
        detail: str | None = None,
        color: int = COLOR,
    ) -> None:
        channel_id = self.settings.log_channel_id
        if not channel_id:
            return
        try:
            channel = self.get_channel(channel_id)
            if channel is None:
                channel = await self.fetch_channel(channel_id)
            if hasattr(channel, "send"):
                await channel.send(
                    embed=audit_embed(
                        action,
                        actor_id=actor_id,
                        instance=instance,
                        detail=detail,
                        color=color,
                    )
                )
        except Exception:
            log.warning("Could not deliver audit log to channel %s", channel_id, exc_info=True)

    @tasks.loop(seconds=60)
    async def _expiry_loop(self) -> None:
        import time

        try:
            warnings = await self.manager.sweep_expiry_warnings()
        except Exception:
            log.exception("Expiry warning sweep failed")
            warnings = []
        for inst, window in warnings:
            try:
                user = self.get_user(inst.owner_id) or await self.fetch_user(inst.owner_id)
                if user is not None:
                    dm = await user.create_dm()
                    await dm.send(
                        embed=action_card_embed(
                            f"VPS Expiry Reminder ({window})",
                            inst,
                            status_line=f"Expiring within {window}",
                            detail_line=(
                                "**Action needed** — ask a server administrator to renew "
                                "your VPS before it auto-suspends"
                            ),
                            color=WARNING,
                        )
                    )
            except Exception:
                log.debug("Could not DM expiry reminder to %s for %s", inst.owner_id, inst.id)

        try:
            expired = await self.manager.sweep_expired()
        except Exception:
            log.exception("Expiry sweep failed")
            expired = []
        for inst in expired:
            await self.audit_log(
                "VPS Auto-Suspended (Expired)",
                actor_id=None,
                instance=inst,
                detail="Plan timer reached expiry; container stopped with `/home/noir` preserved",
                color=DANGER,
            )
            try:
                user = self.get_user(inst.owner_id) or await self.fetch_user(inst.owner_id)
                if user is not None:
                    dm = await user.create_dm()
                    await dm.send(
                        embed=action_card_embed(
                            "VPS Suspended (Expired)",
                            inst,
                            status_line="Suspended · Plan Expired",
                            detail_line=(
                                "**Files preserved** — your `/home/noir` files are safe. "
                                "Contact a server administrator to renew and unsuspend this VPS"
                            ),
                            color=DANGER,
                        )
                    )
            except Exception:
                log.debug("Could not DM owner %s about expired VPS %s", inst.owner_id, inst.id)

        try:
            auto_snaps = await self.manager.sweep_autobackups()
        except Exception:
            log.debug("Auto-backup sweep skipped", exc_info=True)
            auto_snaps = []
        for inst in auto_snaps:
            await self.audit_log(
                "Scheduled Auto-Backup Saved",
                actor_id=None,
                instance=inst,
                detail="24h `/home/noir` snapshot archived automatically",
                color=SUCCESS,
            )

        if (
            self.settings.log_channel_id
            and self.settings.allowed_guild_id
            and time.monotonic() - self._last_overload_alert > 3600
        ):
            try:
                sys_actor = Actor(0, self.settings.allowed_guild_id, True)
                host = await self.manager.host_status(sys_actor)
                ram_pct = (
                    host.ram_used_bytes / host.ram_total_bytes * 100.0
                    if host.ram_total_bytes
                    else 0.0
                )
                disk_pct = (
                    host.disk_used_bytes / host.disk_total_bytes * 100.0
                    if host.disk_total_bytes
                    else 0.0
                )
                if ram_pct >= 90.0 or disk_pct >= 90.0:
                    self._last_overload_alert = time.monotonic()
                    await self.audit_log(
                        "Host Resource Alert",
                        actor_id=None,
                        detail=(
                            f"Host `{host.hostname}` pressure high — "
                            f"RAM `{ram_pct:.1f}%` • Disk `{disk_pct:.1f}%`"
                        ),
                        color=DANGER,
                    )
            except Exception:
                log.debug("Host overload check skipped", exc_info=True)

    async def setup_hook(self) -> None:
        await asyncio.to_thread(self.backend.preflight)
        await self.manager.reconcile()
        if not self._expiry_loop.is_running():
            self._expiry_loop.start()
        if self.settings.allowed_guild_id is not None:
            guild_obj = discord.Object(id=self.settings.allowed_guild_id)
            self.tree.copy_global_to(guild=guild_obj)
            try:
                await self.tree.sync(guild=guild_obj)
            except Exception:
                log.warning(
                    "Could not sync slash commands to guild %s", guild_obj.id, exc_info=True
                )

    async def close(self) -> None:
        if self._expiry_loop.is_running():
            self._expiry_loop.cancel()
        await super().close()

    async def _leave_guild(self, guild: discord.Guild) -> None:
        try:
            await guild.leave()
            log.warning("Left unauthorized guild id=%s name=%s", guild.id, guild.name)
        except discord.HTTPException:
            log.exception("Could not leave unauthorized guild id=%s", guild.id)

    async def on_guild_join(self, guild: discord.Guild) -> None:
        allowed = self.settings.allowed_guild_id
        if allowed is not None and guild.id != allowed:
            await self._leave_guild(guild)

    async def on_ready(self) -> None:
        allowed = self.settings.allowed_guild_id
        if allowed is not None:
            for guild in list(self.guilds):
                if guild.id != allowed:
                    await self._leave_guild(guild)
        if not self._ready_logged:
            log.info("NOIR_READY bot=%s id=%s", self.user, self.user.id if self.user else "unknown")
            self._ready_logged = True
        await self.change_presence(
            activity=discord.Activity(
                type=discord.ActivityType.watching, name="!manage • Server & DM"
            )
        )

    async def on_command_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.CommandNotFound):
            return
        original = getattr(error, "original", error)
        if isinstance(error, commands.MissingRequiredArgument):
            text = (
                "Usage: `!deploy RAM CPU DISK [@user]` — for example `!deploy 1 1 1 @user`. "
                "Admins only; omit the mention to deploy for yourself."
            )
        elif isinstance(error, commands.MemberNotFound):
            text = "Mention a member of this server, for example `!deploy 1 1 1 @user`."
        elif isinstance(error, (commands.BadArgument, commands.TooManyArguments)):
            text = (
                "Use whole numbers: `!deploy 1 1 1 [@user]`. "
                "Delete with `!delete @user`, `!delete <id>`, or your exact `!delete 1 1 1`."
            )
        elif isinstance(error, commands.CommandOnCooldown):
            text = f"Please wait {error.retry_after:.0f}s before trying again."
        elif isinstance(error, (commands.NoPrivateMessage, commands.CheckFailure)):
            text = str(error) or "You do not have permission to use that command here."
        else:
            log.exception("Command failed", exc_info=original)
            text = error_text(original)
        await ctx.send(text, reference=ctx.message, mention_author=False)


async def resolve_member(ctx: commands.Context, user_id: int) -> discord.Member:
    guild = ctx.guild or ctx.bot.locked_guild()
    if guild is None:
        raise UserError(
            "NOIR cannot reach its locked server right now. Run this command inside the server."
        )
    member = guild.get_member(user_id)
    if member is None:
        member = discord.utils.get(ctx.message.mentions, id=user_id)
    if isinstance(member, discord.Member) and member.guild.id == guild.id:
        return member
    try:
        return await guild.fetch_member(user_id)
    except discord.NotFound as exc:
        raise UserError("That user is not a member of this server.") from exc
    except discord.HTTPException as exc:
        raise UserError("Could not look up that member. Try again in a moment.") from exc


def build_bot(settings: Settings, manager: Manager, backend) -> NoirBot:
    if settings.allowed_guild_id is None:
        raise UserError(
            "NOIR_ALLOWED_GUILD_ID is required. Run the installer or `python -m noir setup` "
            "and enter the one server ID this bot may stay in."
        )
    bot = NoirBot(settings, manager, backend)

    async def guild_check(ctx: commands.Context) -> bool:
        if ctx.guild is not None and ctx.guild.id != settings.allowed_guild_id:
            raise commands.CheckFailure("This bot is restricted to another Discord server.")
        return True

    bot.add_check(guild_check)

    @bot.command(name="deploy", ignore_extra=False)
    @commands.cooldown(1, 20, commands.BucketType.user)
    async def deploy(
        ctx: commands.Context,
        ram: int,
        cpu: int,
        disk: int,
        arg1: str | None = None,
        arg2: str | None = None,
    ):
        """Admin-only: deploy for yourself or a member, with optional duration (e.g. 30d)."""
        actor = await bot.resolve_actor(ctx.author, ctx.guild.id if ctx.guild else None)
        if not actor.is_admin:
            raise UserError("Only server administrators can create VPSes.")
        specs = Specs(ram, cpu, disk)
        specs.validate(settings.max_ram_gb, settings.max_cpu, settings.max_disk_gb)
        expires_at: str | None = None
        if arg1 is None and arg2 is None:
            owner_id = actor.user_id
        elif arg2 is None:
            assert arg1 is not None
            if DURATION_RE.fullmatch(arg1.strip()):
                owner_id = actor.user_id
                expires_at = future_iso(parse_duration_seconds(arg1))
            else:
                target_id = mention_id(arg1)
                if target_id is None:
                    raise UserError(
                        "Mention a member of this server, for example `!deploy 1 1 1 @user [30d]`."
                    )
                owner = await resolve_member(ctx, target_id)
                if owner.bot:
                    raise UserError(
                        "Cannot deploy a VPS for a bot account. Mention a human member."
                    )
                owner_id = owner.id
        else:
            assert arg1 is not None
            target_id = mention_id(arg1)
            if target_id is None:
                raise UserError(
                    "Mention a member of this server, for example `!deploy 1 1 1 @user 30d`."
                )
            if not DURATION_RE.fullmatch(arg2.strip()):
                raise commands.TooManyArguments(
                    "Usage: `!deploy RAM CPU DISK [@user] [duration]` (e.g. `30d`, `12h`)."
                )
            expires_at = future_iso(parse_duration_seconds(arg2))
            owner = await resolve_member(ctx, target_id)
            if owner.bot:
                raise UserError("Cannot deploy a VPS for a bot account. Mention a human member.")
            owner_id = owner.id
        view = DeployOSView(bot, actor, specs, owner_id, expires_at=expires_at)
        message = await ctx.send(
            embed=os_choice_embed(specs, owner_id, expires_at=expires_at),
            view=view,
            reference=ctx.message,
            mention_author=False,
        )
        view.message = message

    @bot.command(name="manage")
    @commands.cooldown(2, 10, commands.BucketType.user)
    async def manage(ctx: commands.Context, instance_id: str | None = None):
        """Open your VPS panel in the server or in bot DMs."""
        in_dm = ctx.guild is None
        actor = await bot.resolve_actor(ctx.author, ctx.guild.id if ctx.guild else None)
        instances = await manager.list(actor)
        selected = None
        if instance_id:
            instance = await manager.get(actor, instance_id)
            selected = instance.id
            if instance not in instances:
                instances.append(instance)
        elif instances:
            selected = instances[0].id
        instance = next((i for i in instances if i.id == selected), None)
        stats = await manager.stats(actor, instance.id) if instance is not None else None
        view = ManageView(bot, actor, instances, selected, in_dm=in_dm)
        message = await ctx.send(
            embed=(
                instance_embed(instance, stats, index=view.current_index())
                if instance
                else empty_embed()
            ),
            view=view,
            reference=ctx.message,
            mention_author=False,
        )
        view.message = message
        if len(instances) > 25:
            await ctx.send(
                "The selector shows the first 25 VPSes. Use `!manage <id>` for any other VPS.",
                reference=ctx.message,
                mention_author=False,
            )

    @bot.command(name="panel")
    @commands.cooldown(1, 15, commands.BucketType.user)
    async def panel(ctx: commands.Context):
        """Post an interactive NOIR Cloud Panel card (or open your DM console in DMs)."""
        actor = await bot.resolve_actor(ctx.author, ctx.guild.id if ctx.guild else None)
        if ctx.guild is None:
            instances = await manager.list(actor)
            selected = instances[0].id if instances else None
            stats = await manager.stats(actor, instances[0].id) if instances else None
            view = ManageView(bot, actor, instances, selected, in_dm=True)
            message = await ctx.send(
                embed=(
                    instance_embed(instances[0], stats, index=1) if instances else empty_embed()
                ),
                view=view,
                reference=ctx.message,
                mention_author=False,
            )
            view.message = message
            return
        if not actor.is_admin:
            raise UserError("Only server administrators can post the server cloud panel.")
        fleet = [i for i in bot.manager.store.list() if i.guild_id == actor.guild_id]
        guild_name = getattr(ctx.guild, "name", None) or "Private Cloud"
        await ctx.send(
            embed=panel_hub_embed(guild_name, len(fleet)),
            view=PanelHubView(bot),
            reference=ctx.message,
            mention_author=False,
        )

    @bot.command(name="status")
    @commands.cooldown(2, 10, commands.BucketType.user)
    async def status_command(ctx: commands.Context):
        """Admin-only: open the live Host Node resource dashboard."""
        actor = await bot.resolve_actor(ctx.author, ctx.guild.id if ctx.guild else None)
        if not actor.is_admin:
            raise UserError("Only server administrators can view the host status dashboard.")
        host = await manager.host_status(actor)
        view = HostStatusView(bot, actor)
        message = await ctx.send(
            embed=host_status_embed(host),
            view=view,
            reference=ctx.message,
            mention_author=False,
        )
        view.message = message

    @bot.command(name="delete", ignore_extra=False)
    @commands.cooldown(2, 10, commands.BucketType.user)
    async def delete(
        ctx: commands.Context,
        first: str | None = None,
        cpu: int | None = None,
        disk: int | None = None,
    ):
        """Delete by mention (admin picks one), by ID, or by your exact RAM CPU DISK."""
        in_dm = ctx.guild is None
        actor = await bot.resolve_actor(ctx.author, ctx.guild.id if ctx.guild else None)
        if first is None:
            instances = await manager.list(actor)
            stats = await manager.stats(actor, instances[0].id) if instances else None
            view = ManageView(bot, actor, instances, in_dm=in_dm)
            message = await ctx.send(
                embed=(
                    instance_embed(instances[0], stats, index=1) if instances else empty_embed()
                ),
                view=view,
                reference=ctx.message,
                mention_author=False,
            )
            view.message = message
            return
        target_id = mention_id(first)
        if target_id is not None:
            if cpu is not None or disk is not None:
                raise commands.BadArgument("Use `!delete @user` without resource numbers.")
            if not actor.is_admin:
                raise UserError("Only admins can delete another member's VPS by mention.")
            member = await resolve_member(ctx, target_id)
            instances = await manager.list_for(actor, member.id)
            if not instances:
                raise UserError(f"<@{member.id}> has no VPSes in this server.")
            view = UserDeleteView(bot, actor, member.id, instances)
            message = await ctx.send(
                embed=user_delete_embed(member.id, instances, view.page),
                view=view,
                reference=ctx.message,
                mention_author=False,
            )
            view.message = message
            return
        if cpu is None and disk is None:
            instance = await manager.get(actor, first, owner_only=True)
        elif cpu is not None and disk is not None:
            try:
                specs = Specs(int(first), cpu, disk)
            except ValueError as exc:
                raise commands.BadArgument(
                    "Use `!delete @user`, `!delete <id>`, or `!delete 1 1 1`."
                ) from exc
            matches = await manager.matching_own(actor, specs)
            if not matches:
                raise UserError(
                    "You have no VPS with those exact resources. Use `!manage` to see your IDs."
                )
            if len(matches) > 1:
                ids = "\n".join(f"• `{i.id}`" for i in matches)
                raise UserError(
                    "Several of your VPSes match. Nothing was deleted. Choose one:\n"
                    f"{ids}\nUse `!delete <id>`."
                )
            instance = matches[0]
        else:
            raise commands.BadArgument(
                "Use `!delete @user`, `!delete <id>`, or all three numbers: `!delete 1 1 1`."
            )
        view = ConfirmView(manager, actor, instance, "delete", bot=bot)
        message = await ctx.send(
            embed=confirm_embed(instance, "delete"),
            view=view,
            reference=ctx.message,
            mention_author=False,
        )
        view.message = message

    @bot.command(name="help")
    async def help_command(ctx: commands.Context):
        await bot.resolve_actor(ctx.author, ctx.guild.id if ctx.guild else None)
        await ctx.send(
            embed=help_embed(settings),
            reference=ctx.message,
            mention_author=False,
        )

    @bot.command(name="list", aliases=["vpslist"], ignore_extra=False)
    @commands.cooldown(2, 10, commands.BucketType.user)
    async def list_command(ctx: commands.Context, target: str | None = None):
        """Admin-only: paginated fleet browser across all server VPSes or a specific member."""
        actor = await bot.resolve_actor(ctx.author, ctx.guild.id if ctx.guild else None)
        if not actor.is_admin:
            raise UserError("Only server administrators can browse the server VPS fleet.")
        owner_id: int | None = None
        if target is not None:
            tid = mention_id(target)
            if tid is None:
                raise UserError("Mention a member to filter, for example `!list @user`.")
            member = await resolve_member(ctx, tid)
            owner_id = member.id
        instances = await manager.list(actor, owner_id=owner_id)
        view = FleetView(bot, actor, instances, owner_id=owner_id)
        message = await ctx.send(
            embed=fleet_embed(instances, view.page, owner_id=owner_id),
            view=view,
            reference=ctx.message,
            mention_author=False,
        )
        view.message = message

    @bot.command(name="suspend")
    @commands.cooldown(2, 10, commands.BucketType.user)
    async def suspend_command(
        ctx: commands.Context, instance_id: str, *, reason: str | None = None
    ):
        """Admin-only: suspend a VPS while preserving /home/noir."""
        actor = await bot.resolve_actor(ctx.author, ctx.guild.id if ctx.guild else None)
        if not actor.is_admin:
            raise UserError("Only server administrators can suspend a VPS.")
        instance = await manager.suspend(actor, instance_id, reason)
        reason_text = f" (`{instance.suspended_reason}`)" if instance.suspended_reason else ""
        await bot.audit_log(
            "VPS Suspended",
            actor_id=actor.user_id,
            instance=instance,
            detail=instance.suspended_reason or "Manual admin suspension",
            color=DANGER,
        )
        await ctx.send(
            embed=action_card_embed(
                "VPS Suspended",
                instance,
                status_line=f"Suspended · Locked{reason_text}",
                detail_line=(
                    "**Container stopped** — `/home/noir` files remain intact; "
                    "run `!unsuspend` to restore access"
                ),
                color=DANGER,
            ),
            reference=ctx.message,
            mention_author=False,
        )

    @bot.command(name="unsuspend")
    @commands.cooldown(2, 10, commands.BucketType.user)
    async def unsuspend_command(ctx: commands.Context, instance_id: str):
        """Admin-only: unsuspend and start a suspended VPS."""
        actor = await bot.resolve_actor(ctx.author, ctx.guild.id if ctx.guild else None)
        if not actor.is_admin:
            raise UserError("Only server administrators can unsuspend a VPS.")
        instance = await manager.unsuspend(actor, instance_id)
        await bot.audit_log(
            "VPS Unsuspended",
            actor_id=actor.user_id,
            instance=instance,
            color=SUCCESS,
        )
        await ctx.send(
            embed=action_card_embed(
                "VPS Unsuspended",
                instance,
                status_line="Running · Unlocked",
                detail_line="**Access restored** — the VPS container is back online",
                color=SUCCESS,
            ),
            reference=ctx.message,
            mention_author=False,
        )

    @bot.command(name="resize", ignore_extra=False)
    @commands.cooldown(1, 15, commands.BucketType.user)
    async def resize_command(
        ctx: commands.Context, instance_id: str, ram: int, cpu: int, disk: int
    ):
        """Admin-only: live plan change without wiping /home/noir."""
        actor = await bot.resolve_actor(ctx.author, ctx.guild.id if ctx.guild else None)
        if not actor.is_admin:
            raise UserError("Only server administrators can resize a VPS.")
        specs = Specs(ram, cpu, disk)
        instance = await manager.resize(actor, instance_id, specs)
        await bot.audit_log(
            "VPS Resized",
            actor_id=actor.user_id,
            instance=instance,
            detail=f"Updated plan to {specs.label()}",
            color=ACCENT,
        )
        await ctx.send(
            embed=action_card_embed(
                "VPS Plan Updated",
                instance,
                status_line=f"{instance.status.capitalize()} · Plan Applied",
                detail_line=(
                    f"**Live resize complete** — `{specs.label()}` applied "
                    "with `/home/noir` preserved"
                ),
                color=ACCENT,
            ),
            reference=ctx.message,
            mention_author=False,
        )

    @bot.command(name="renew", ignore_extra=False)
    @commands.cooldown(2, 10, commands.BucketType.user)
    async def renew_command(ctx: commands.Context, instance_id: str, duration: str):
        """Admin-only: extend VPS expiry (e.g. 30d, 12h) or clear it with 'never'."""
        actor = await bot.resolve_actor(ctx.author, ctx.guild.id if ctx.guild else None)
        if not actor.is_admin:
            raise UserError("Only server administrators can renew a VPS.")
        cleaned = duration.strip().lower()
        seconds = (
            None
            if cleaned in {"never", "none", "off", "permanent"}
            else parse_duration_seconds(cleaned)
        )
        instance = await manager.renew(actor, instance_id, seconds)
        detail = "Expiry removed (permanent)" if seconds is None else f"Extended by `{cleaned}`"
        await bot.audit_log(
            "VPS Renewed",
            actor_id=actor.user_id,
            instance=instance,
            detail=detail,
            color=SUCCESS,
        )
        await ctx.send(
            embed=action_card_embed(
                "VPS Expiry Updated",
                instance,
                status_line=f"{instance.status.capitalize()} · {detail}",
                detail_line="**Timer updated** — automatic expiry schedule saved",
                color=SUCCESS,
            ),
            reference=ctx.message,
            mention_author=False,
        )

    @bot.command(name="transfer", ignore_extra=False)
    @commands.cooldown(2, 10, commands.BucketType.user)
    async def transfer_command(ctx: commands.Context, instance_id: str, target: str):
        """Transfer VPS ownership to another server member (owner or admin)."""
        actor = await bot.resolve_actor(ctx.author, ctx.guild.id if ctx.guild else None)
        instance = await manager.get(actor, instance_id)
        if not actor.is_admin and instance.owner_id != actor.user_id:
            raise UserError("You can only transfer a VPS that you own.")
        tid = mention_id(target)
        if tid is None:
            raise UserError("Mention a member of this server, for example `!transfer <id> @user`.")
        member = await resolve_member(ctx, tid)
        if member.bot:
            raise UserError("Cannot transfer a VPS to a bot account. Mention a human member.")
        # Allow owner-initiated transfer via elevated call after ownership & membership checks
        transfer_actor = Actor(actor.user_id, actor.guild_id, True)
        updated = await manager.transfer(transfer_actor, instance.id, member.id)
        await bot.audit_log(
            "VPS Transferred",
            actor_id=actor.user_id,
            instance=updated,
            detail=f"Transferred from <@{instance.owner_id}> to <@{member.id}>",
            color=ACCENT,
        )
        await ctx.send(
            embed=action_card_embed(
                "VPS Transferred",
                updated,
                status_line="Ownership Updated",
                detail_line=f"**New owner** — <@{member.id}> can now manage this VPS via `!manage`",
                color=ACCENT,
            ),
            reference=ctx.message,
            mention_author=False,
        )

    @bot.command(name="backup", ignore_extra=False)
    @commands.cooldown(1, 20, commands.BucketType.user)
    async def backup_command(ctx: commands.Context, instance_id: str):
        """Create a compressed /home/noir snapshot for your VPS."""
        actor = await bot.resolve_actor(ctx.author, ctx.guild.id if ctx.guild else None)
        instance = await manager.backup(actor, instance_id)
        await bot.audit_log(
            "Backup Created",
            actor_id=actor.user_id,
            instance=instance,
            color=SUCCESS,
        )
        await ctx.send(
            embed=action_card_embed(
                "Backup Snapshot Saved",
                instance,
                status_line="Snapshot Ready · `/home/noir` Archived",
                detail_line=(
                    "**Saved** — run `!restore <id>` or click **Restore** in `!manage` anytime"
                ),
                color=SUCCESS,
            ),
            reference=ctx.message,
            mention_author=False,
        )

    @bot.command(name="restore", ignore_extra=False)
    @commands.cooldown(1, 20, commands.BucketType.user)
    async def restore_command(ctx: commands.Context, instance_id: str):
        """Restore the latest /home/noir snapshot (opens confirmation)."""
        actor = await bot.resolve_actor(ctx.author, ctx.guild.id if ctx.guild else None)
        instance = await manager.get(actor, instance_id, owner_only=True)
        if not instance.backup_at:
            raise UserError("No backup snapshot exists yet. Run `!backup <id>` first.")
        view = ConfirmView(manager, actor, instance, "restore", bot=bot)
        message = await ctx.send(
            embed=confirm_embed(instance, "restore"),
            view=view,
            reference=ctx.message,
            mention_author=False,
        )
        view.message = message

    @bot.command(name="delbackup", aliases=["rmbackup", "deletebackup"], ignore_extra=False)
    @commands.cooldown(2, 10, commands.BucketType.user)
    async def delbackup_command(ctx: commands.Context, instance_id: str):
        """Delete the saved /home/noir backup archive for a VPS (opens confirmation)."""
        actor = await bot.resolve_actor(ctx.author, ctx.guild.id if ctx.guild else None)
        instance = await manager.get(actor, instance_id, owner_only=True)
        if not instance.backup_at:
            raise UserError("No saved backup snapshot exists for this VPS.")
        view = ConfirmView(manager, actor, instance, "delete_backup", bot=bot)
        message = await ctx.send(
            embed=confirm_embed(instance, "delete_backup"),
            view=view,
            reference=ctx.message,
            mention_author=False,
        )
        view.message = message

    @bot.command(name="rename")
    @commands.cooldown(2, 10, commands.BucketType.user)
    async def rename_command(
        ctx: commands.Context, instance_id: str, *, nickname: str | None = None
    ):
        """Set or clear a custom nickname for your VPS."""
        actor = await bot.resolve_actor(ctx.author, ctx.guild.id if ctx.guild else None)
        raw = None if (nickname and nickname.strip().lower() in {"clear", "none"}) else nickname
        updated = await manager.rename(actor, instance_id, raw)
        detail = f"Renamed to `{updated.name}`" if updated.name else "Nickname cleared"
        await ctx.send(
            embed=action_card_embed(
                "VPS Nickname Updated",
                updated,
                status_line=detail,
                detail_line="**Saved** — your custom label now appears on `!manage` and `!list`",
                color=ACCENT,
            ),
            reference=ctx.message,
            mention_author=False,
        )

    @bot.command(name="port", aliases=["ports"], ignore_extra=False)
    @commands.cooldown(2, 10, commands.BucketType.user)
    async def port_command(
        ctx: commands.Context,
        first: str,
        second: str | None = None,
        third: int | None = None,
    ):
        """Manage public TCP port forwards: !port <id> | !port add/remove <id> <port>."""
        actor = await bot.resolve_actor(ctx.author, ctx.guild.id if ctx.guild else None)
        sub = first.strip().lower()
        if sub in {"add", "forward", "open"}:
            if second is None or third is None:
                raise UserError("Usage: `!port add <vps_id> <container_port>` (e.g. `3000`).")
            mapping = await manager.add_port(actor, second, third)
            instance = await manager.get(actor, second)
            mappings = await manager.list_ports(actor, second)
            await bot.audit_log(
                "Port Forwarded",
                actor_id=actor.user_id,
                instance=instance,
                detail=f"`{mapping.host_port}` → `{mapping.container_port}/tcp`",
                color=ACCENT,
            )
        elif sub in {"remove", "rm", "del", "delete"}:
            if second is None or third is None:
                raise UserError("Usage: `!port remove <vps_id> <port>`.")
            instance = await manager.remove_port(actor, second, third)
            mappings = await manager.list_ports(actor, second)
        else:
            if second is not None or third is not None:
                raise UserError(
                    "Usage: `!port <vps_id>`, `!port add <vps_id> <port>`, "
                    "or `!port remove <vps_id> <port>`."
                )
            instance = await manager.get(actor, first)
            mappings = await manager.list_ports(actor, first)
        view = PortsView(bot, actor, instance, mappings)
        message = await ctx.send(
            embed=ports_embed(
                instance,
                mappings,
                public_ip=settings.public_ip,
                max_ports=settings.max_ports_per_vps,
            ),
            view=view,
            reference=ctx.message,
            mention_author=False,
        )
        view.message = message

    @bot.command(name="gencode", ignore_extra=False)
    @commands.cooldown(2, 10, commands.BucketType.user)
    async def gencode_command(
        ctx: commands.Context,
        ram: int,
        cpu: int,
        disk: int,
        arg1: str | None = None,
        arg2: int | None = None,
    ):
        """Admin-only: generate a promo/trial code (!gencode RAM CPU DISK [30d] [uses])."""
        actor = await bot.resolve_actor(ctx.author, ctx.guild.id if ctx.guild else None)
        if not actor.is_admin:
            raise UserError("Only server administrators can generate redeem codes.")
        specs = Specs(ram, cpu, disk)
        duration_seconds: int | None = None
        uses = 1
        if arg1 is not None:
            cleaned = arg1.strip().lower()
            if cleaned in {"never", "permanent"}:
                duration_seconds = None
            elif cleaned.isdigit() and arg2 is None:
                uses = int(cleaned)
            else:
                duration_seconds = parse_duration_seconds(cleaned)
        if arg2 is not None:
            uses = arg2
        promo = await manager.create_code(
            actor, specs, duration_seconds=duration_seconds, max_uses=uses
        )
        await bot.audit_log(
            "Promo Code Created",
            actor_id=actor.user_id,
            detail=f"`{promo.code}` • {specs.label()} • Uses `{promo.max_uses}`",
            color=ACCENT,
        )
        dur_label = (
            f"{promo.duration_seconds // 86400}d"
            if promo.duration_seconds and promo.duration_seconds % 86400 == 0
            else (f"{promo.duration_seconds // 3600}h" if promo.duration_seconds else "Permanent")
        )
        embed = discord.Embed(
            title=f"Promo Code Generated — `{promo.code}`",
            description=(
                f"`{promo.code}`\n"
                f"> **Status** Ready to Redeem\n\n"
                f"> **Plan** {promo.ram_gb}GB RAM / {promo.cpu} CPU / {promo.disk_gb}GB Disk\n"
                f"> **Duration** `{dur_label}` • **Max Claims** `{promo.max_uses}`\n\n"
                f"> Any server member can claim with `!redeem {promo.code}` or `/redeem`."
            ),
            color=SUCCESS,
        )
        embed.set_footer(text="NOIR Cloud • Promo & Trial Codes")
        await ctx.send(embed=embed, reference=ctx.message, mention_author=False)

    @bot.command(name="codes", ignore_extra=False)
    @commands.cooldown(2, 10, commands.BucketType.user)
    async def codes_command(
        ctx: commands.Context, action: str | None = None, code: str | None = None
    ):
        """Admin-only: list promo codes or delete one (!codes delete <CODE>)."""
        actor = await bot.resolve_actor(ctx.author, ctx.guild.id if ctx.guild else None)
        if not actor.is_admin:
            raise UserError("Only server administrators can manage promo codes.")
        if action is not None:
            if action.strip().lower() not in {"delete", "del", "rm", "remove"} or not code:
                raise UserError("Usage: `!codes` or `!codes delete <CODE>`.")
            await manager.delete_code(actor, code)
        codes = await manager.list_codes(actor)
        await ctx.send(embed=codes_embed(codes), reference=ctx.message, mention_author=False)

    @bot.command(name="redeem", ignore_extra=False)
    @commands.cooldown(1, 15, commands.BucketType.user)
    async def redeem_command(ctx: commands.Context, code: str):
        """Redeem a promo/plan code to deploy your own VPS."""
        actor = await bot.resolve_actor(ctx.author, ctx.guild.id if ctx.guild else None)
        promo = await manager.validate_redeem(actor, code)
        exp_preview = (
            future_iso(promo.duration_seconds) if promo.duration_seconds is not None else None
        )
        view = RedeemOSView(bot, actor, promo)
        message = await ctx.send(
            embed=os_choice_embed(promo.specs, actor.user_id, expires_at=exp_preview),
            view=view,
            reference=ctx.message,
            mention_author=False,
        )
        view.message = message

    @bot.command(name="exec")
    @commands.cooldown(2, 10, commands.BucketType.user)
    async def exec_command(ctx: commands.Context, instance_id: str, *, shell_cmd: str):
        """Run a quick command inside your VPS and view output."""
        actor = await bot.resolve_actor(ctx.author, ctx.guild.id if ctx.guild else None)
        instance, code, out = await manager.exec_command(actor, instance_id, shell_cmd)
        header = f"Command Exit `{code}`"
        await ctx.send(
            embed=logs_embed(instance, out or "(no output)", title_prefix=header),
            reference=ctx.message,
            mention_author=False,
        )

    @bot.command(name="logs", ignore_extra=False)
    @commands.cooldown(2, 10, commands.BucketType.user)
    async def logs_command(ctx: commands.Context, instance_id: str):
        """Inspect active processes & listening ports inside your VPS."""
        actor = await bot.resolve_actor(ctx.author, ctx.guild.id if ctx.guild else None)
        instance, out = await manager.inspect_processes(actor, instance_id)
        await ctx.send(
            embed=logs_embed(instance, out),
            reference=ctx.message,
            mention_author=False,
        )

    @bot.command(name="template", aliases=["templates"], ignore_extra=False)
    @commands.cooldown(1, 15, commands.BucketType.user)
    async def template_command(
        ctx: commands.Context, instance_id: str, template_id: str | None = None
    ):
        """Install a 1-click starter template into /home/noir."""
        actor = await bot.resolve_actor(ctx.author, ctx.guild.id if ctx.guild else None)
        instance = await manager.get(actor, instance_id)
        if template_id is None:
            view = TemplateView(bot, actor, instance)
            message = await ctx.send(
                embed=templates_embed(instance),
                view=view,
                reference=ctx.message,
                mention_author=False,
            )
            view.message = message
            return
        inst, directory = await manager.install_template(actor, instance.id, template_id)
        await bot.audit_log(
            "Starter Template Installed",
            actor_id=actor.user_id,
            instance=inst,
            detail=f"Template `{template_id}` in `{directory}`",
            color=ACCENT,
        )
        await ctx.send(
            embed=action_card_embed(
                "Starter Template Installed",
                inst,
                status_line=f"Scaffolded · `{template_id}`",
                detail_line=f"**Ready** — open **Console** and `cd {directory}` to start building",
                color=SUCCESS,
            ),
            reference=ctx.message,
            mention_author=False,
        )

    @bot.command(name="sshkey")
    @commands.cooldown(2, 10, commands.BucketType.user)
    async def sshkey_command(ctx: commands.Context, *, raw_key: str | None = None):
        """Save, view, or clear your SSH public key synced to /home/noir/.ssh/authorized_keys."""
        actor = await bot.resolve_actor(ctx.author, ctx.guild.id if ctx.guild else None)
        if raw_key is None:
            saved = await manager.get_ssh_key(actor)
            desc = (
                f"`ssh-key-configured`\n> **Status** Saved\n\n> `{saved[:90]}…`"
                if saved
                else "`ssh-key-empty`\n> **Status** Not Configured\n\n"
                "> Save one with `!sshkey ssh-ed25519 AAAA...` (best sent in Bot DMs)."
            )
            embed = discord.Embed(title="SSH Public Key", description=desc, color=COLOR)
            embed.set_footer(text="NOIR Cloud • SSH Key Sync")
            await ctx.send(embed=embed, reference=ctx.message, mention_author=False)
            return
        if raw_key.strip().lower() in {"clear", "remove", "delete", "none"}:
            await manager.clear_ssh_key(actor)
            embed = discord.Embed(
                title="SSH Public Key Cleared",
                description="`ssh-key-cleared`\n> **Status** Removed from future deployments",
                color=WARNING,
            )
            embed.set_footer(text="NOIR Cloud • SSH Key Sync")
            await ctx.send(embed=embed, reference=ctx.message, mention_author=False)
            return
        _, synced = await manager.set_ssh_key(actor, raw_key)
        embed = discord.Embed(
            title="SSH Public Key Saved",
            description=(
                f"`ssh-key-synced`\n"
                f"> **Status** Active · Synced to {synced} Running VPS\n\n"
                f"> Written to `/home/noir/.ssh/authorized_keys` and "
                f"auto-applied on future deploys."
            ),
            color=SUCCESS,
        )
        embed.set_footer(text="NOIR Cloud • SSH Key Sync")
        await ctx.send(embed=embed, reference=ctx.message, mention_author=False)

    def _parse_toggle(raw: str) -> bool:
        val = raw.strip().lower()
        if val in {"on", "enable", "enabled", "true", "1", "yes"}:
            return True
        if val in {"off", "disable", "disabled", "false", "0", "no"}:
            return False
        raise UserError("Expected `on` or `off`.")

    @bot.command(name="ssh", ignore_extra=False)
    @commands.cooldown(1, 15, commands.BucketType.user)
    async def ssh_command(ctx: commands.Context, instance_id: str | None = None):
        """Open a direct Pinggy.io TCP SSH root tunnel and receive private credentials."""
        actor = await bot.resolve_actor(ctx.author, ctx.guild.id if ctx.guild else None)
        if instance_id is None:
            instances = await manager.list(actor)
            if not instances:
                raise UserError("You have no VPSes to connect to.")
            target_id = instances[0].id
        else:
            target_id = instance_id
        instance, session = await manager.pinggy_ssh(actor, target_id)
        await bot.audit_log(
            "Root SSH Tunnel Opened (Pinggy)",
            actor_id=actor.user_id,
            instance=instance,
            detail=f"`{session.host}:{session.port}`",
            color=ACCENT,
        )
        view = PinggySSHView(manager, actor, instance, session)
        if ctx.guild is None:
            view.message = await ctx.send(
                embed=pinggy_ssh_embed(instance, session),
                view=view,
                reference=ctx.message,
                mention_author=False,
            )
            return
        try:
            dm = await ctx.author.create_dm()
            view.message = await dm.send(
                embed=pinggy_ssh_embed(instance, session),
                view=view,
            )
            await ctx.send(
                embed=action_card_embed(
                    "Root SSH Sent to DMs",
                    instance,
                    status_line="Active · Pinggy.io TCP Tunnel",
                    detail_line=(
                        "**Check your DMs** for your private `ssh -p ...` command & password"
                    ),
                    color=SUCCESS,
                ),
                reference=ctx.message,
                mention_author=False,
            )
        except discord.Forbidden as exc:
            raise UserError(
                "Enable DMs from server members, or click **Console** → **SSH** on `!manage`."
            ) from exc

    @bot.command(name="tunnel", ignore_extra=False)
    @commands.cooldown(1, 15, commands.BucketType.user)
    async def tunnel_command(ctx: commands.Context, instance_id: str, port_or_action: str):
        """Expose a container HTTP port as a public HTTPS URL via Pinggy.io."""
        actor = await bot.resolve_actor(ctx.author, ctx.guild.id if ctx.guild else None)
        if not port_or_action.isdigit():
            raise UserError(
                "Usage: `!tunnel <vps_id> <http_port>` (for example `!tunnel noir-... 3000`)."
            )
        port = int(port_or_action)
        instance, url = await manager.pinggy_http(actor, instance_id, port)
        await bot.audit_log(
            "HTTPS Tunnel Opened (Pinggy)",
            actor_id=actor.user_id,
            instance=instance,
            detail=f"Port `{port}` → `{url}`",
            color=ACCENT,
        )
        view = HTTPSTunnelView(manager, actor, instance, port, url)
        view.message = await ctx.send(
            embed=https_tunnel_embed(instance, port, url),
            view=view,
            reference=ctx.message,
            mention_author=False,
        )

    @bot.command(name="share", ignore_extra=False)
    @commands.cooldown(2, 10, commands.BucketType.user)
    async def share_command(
        ctx: commands.Context, instance_id: str, member_raw: str | None = None
    ):
        """Grant a teammate sub-user access (!share <vps_id> @user) or view current sub-users."""
        actor = await bot.resolve_actor(ctx.author, ctx.guild.id if ctx.guild else None)
        if member_raw is None:
            inst = await manager.get(actor, instance_id)
            subs = await manager.list_subusers(actor, instance_id)
            sub_list = ", ".join(f"<@{u}>" for u in subs) if subs else "None"
            await ctx.send(
                embed=action_card_embed(
                    "Shared Team Access",
                    inst,
                    status_line=f"{len(subs)} Sub-User(s)",
                    detail_line=f"**Sub-Users** {sub_list}",
                    color=COLOR,
                ),
                reference=ctx.message,
                mention_author=False,
            )
            return
        uid = mention_id(member_raw)
        if uid is None:
            raise UserError("Usage: `!share <vps_id> @user`.")
        if ctx.guild is not None:
            m = ctx.guild.get_member(uid)
            if m is not None and m.bot:
                raise UserError("Cannot share a VPS with a bot account.")
        inst, subs = await manager.share_vps(actor, instance_id, uid)
        await bot.audit_log(
            "VPS Shared (Sub-User Added)",
            actor_id=actor.user_id,
            instance=inst,
            detail=f"Added <@{uid}>",
            color=ACCENT,
        )
        await ctx.send(
            embed=action_card_embed(
                "Sub-User Access Granted",
                inst,
                status_line=f"Shared with <@{uid}> ({len(subs)} total)",
                detail_line=(
                    "**Permissions** Start / Stop / Restart / Console / Logs / Exec "
                    "*(Delete & Reinstall stay owner-only)*"
                ),
                color=SUCCESS,
            ),
            reference=ctx.message,
            mention_author=False,
        )

    @bot.command(name="unshare", ignore_extra=False)
    @commands.cooldown(2, 10, commands.BucketType.user)
    async def unshare_command(ctx: commands.Context, instance_id: str, member_raw: str):
        """Revoke a teammate's sub-user access (!unshare <vps_id> @user)."""
        actor = await bot.resolve_actor(ctx.author, ctx.guild.id if ctx.guild else None)
        uid = mention_id(member_raw)
        if uid is None:
            raise UserError("Usage: `!unshare <vps_id> @user`.")
        inst, subs = await manager.unshare_vps(actor, instance_id, uid)
        await bot.audit_log(
            "VPS Sub-User Removed",
            actor_id=actor.user_id,
            instance=inst,
            detail=f"Removed <@{uid}>",
            color=WARNING,
        )
        await ctx.send(
            embed=action_card_embed(
                "Sub-User Access Revoked",
                inst,
                status_line=f"Removed <@{uid}> ({len(subs)} remaining)",
                detail_line="**Updated** — teammate can no longer access this VPS",
                color=WARNING,
            ),
            reference=ctx.message,
            mention_author=False,
        )

    @bot.command(name="autobackup", ignore_extra=False)
    @commands.cooldown(2, 10, commands.BucketType.user)
    async def autobackup_command(ctx: commands.Context, instance_id: str, state: str):
        """Toggle automatic 24-hour /home/noir snapshots (!autobackup <vps_id> <on|off>)."""
        actor = await bot.resolve_actor(ctx.author, ctx.guild.id if ctx.guild else None)
        enabled = _parse_toggle(state)
        inst = await manager.set_autobackup(actor, instance_id, enabled)
        await ctx.send(
            embed=action_card_embed(
                "Scheduled Auto-Backup Updated",
                inst,
                status_line="Enabled · Every 24 Hours" if enabled else "Disabled",
                detail_line=(
                    "**Active** — `/home/noir` will be snapshotted automatically every 24h"
                    if enabled
                    else "**Paused** — manual **Backup** button remains available anytime"
                ),
                color=SUCCESS if enabled else WARNING,
            ),
            reference=ctx.message,
            mention_author=False,
        )

    @bot.command(name="gitdeploy", ignore_extra=False)
    @commands.cooldown(1, 20, commands.BucketType.user)
    async def gitdeploy_command(ctx: commands.Context, instance_id: str, repo_url: str):
        """Clone or pull a public GitHub repo into /home/noir and install dependencies."""
        actor = await bot.resolve_actor(ctx.author, ctx.guild.id if ctx.guild else None)
        inst, target_dir = await manager.git_deploy(actor, instance_id, repo_url)
        await bot.audit_log(
            "Git Repository Deployed",
            actor_id=actor.user_id,
            instance=inst,
            detail=f"`{repo_url}` → `{target_dir}`",
            color=ACCENT,
        )
        await ctx.send(
            embed=action_card_embed(
                "Git Repository Deployed",
                inst,
                status_line=f"Synced · `{target_dir}`",
                detail_line=(
                    f"**Ready** — repo cloned/updated in `{target_dir}` "
                    "and dependencies checked (`requirements.txt` / `package.json`)"
                ),
                color=SUCCESS,
            ),
            reference=ctx.message,
            mention_author=False,
        )

    @bot.command(name="netlock", ignore_extra=False)
    @commands.cooldown(2, 10, commands.BucketType.user)
    async def netlock_command(ctx: commands.Context, instance_id: str, state: str):
        """Admin-only: isolate or restore outbound container networking (!netlock <id> <on|off>)."""
        actor = await bot.resolve_actor(ctx.author, ctx.guild.id if ctx.guild else None)
        locked = _parse_toggle(state)
        inst = await manager.set_network_lock(actor, instance_id, locked)
        await bot.audit_log(
            "Network Lock Enabled" if locked else "Network Lock Lifted",
            actor_id=actor.user_id,
            instance=inst,
            color=DANGER if locked else SUCCESS,
        )
        await ctx.send(
            embed=action_card_embed(
                "Container Network Lock",
                inst,
                status_line="Isolated · Outbound Blocked" if locked else "Online · Bridge Restored",
                detail_line=(
                    "**Quarantined** — container disconnected from Docker bridge "
                    "without deleting files"
                    if locked
                    else "**Restored** — container reattached to managed bridge network"
                ),
                color=DANGER if locked else SUCCESS,
            ),
            reference=ctx.message,
            mention_author=False,
        )

    @bot.command(name="maintenance")
    @commands.cooldown(2, 10, commands.BucketType.user)
    async def maintenance_command(ctx: commands.Context, *, arg: str | None = None):
        """Admin-only: toggle host maintenance mode (!maintenance on [reason] | off)."""
        actor = await bot.resolve_actor(ctx.author, ctx.guild.id if ctx.guild else None)
        if not actor.is_admin:
            raise UserError("Only server administrators can manage maintenance mode.")
        if arg is None:
            current = await manager.get_maintenance()
            status = f"Active — {current}" if current else "Inactive · Normal Operations"
            embed = discord.Embed(
                title="Host Maintenance Mode",
                description=f"`noir-maintenance`\n> **Status** {status}",
                color=WARNING if current else SUCCESS,
            )
            embed.set_footer(text="NOIR Cloud • Host Operations")
            await ctx.send(embed=embed, reference=ctx.message, mention_author=False)
            return
        parts = arg.strip().split(maxsplit=1)
        head = parts[0].lower()
        if head in {"off", "disable", "disabled", "false", "0"}:
            await manager.set_maintenance(actor, None)
            await bot.audit_log(
                "Maintenance Mode Disabled", actor_id=actor.user_id, color=SUCCESS
            )
            embed = discord.Embed(
                title="Maintenance Mode Disabled",
                description=(
                    "`noir-maintenance-off`\n"
                    "> **Status** Online · Member Actions Re-Enabled"
                ),
                color=SUCCESS,
            )
            embed.set_footer(text="NOIR Cloud • Host Operations")
            await ctx.send(embed=embed, reference=ctx.message, mention_author=False)
            return
        reason = parts[1] if head in {"on", "enable", "enabled"} and len(parts) > 1 else (
            "" if head in {"on", "enable", "enabled"} else arg.strip()
        )
        saved = await manager.set_maintenance(actor, reason)
        await bot.audit_log(
            "Maintenance Mode Enabled",
            actor_id=actor.user_id,
            detail=saved,
            color=WARNING,
        )
        embed = discord.Embed(
            title="Maintenance Mode Enabled",
            description=(
                "`noir-maintenance-on`\n"
                "> **Status** Paused for Non-Admins\n\n"
                f"> **Notice** {saved}"
            ),
            color=WARNING,
        )
        embed.set_footer(text="NOIR Cloud • Host Operations")
        await ctx.send(embed=embed, reference=ctx.message, mention_author=False)

    @bot.command(name="announce")
    @commands.cooldown(1, 30, commands.BucketType.user)
    async def announce_command(ctx: commands.Context, *, message_text: str):
        """Admin-only: broadcast an announcement DM to all active VPS owners."""
        actor = await bot.resolve_actor(ctx.author, ctx.guild.id if ctx.guild else None)
        if not actor.is_admin:
            raise UserError("Only server administrators can broadcast fleet announcements.")
        cleaned = message_text.strip()
        if not cleaned or len(cleaned) > 1200:
            raise UserError("Announcement message must be between 1 and 1200 characters.")
        fleet = await manager.list(actor)
        owner_ids = sorted({i.owner_id for i in fleet if i.status != "deleting"})
        notice_embed = discord.Embed(
            title="NOIR Cloud — Host Announcement",
            description=(
                "`noir-fleet-broadcast`\n"
                "> **Status** Official Fleet Notice\n\n"
                f"> {cleaned}"
            ),
            color=ACCENT,
        )
        notice_embed.set_footer(text="NOIR Cloud • Fleet Broadcast")
        delivered = 0
        for uid in owner_ids:
            try:
                user = bot.get_user(uid) or await bot.fetch_user(uid)
                if user is not None:
                    dm = await user.create_dm()
                    await dm.send(embed=notice_embed)
                    delivered += 1
            except Exception:
                log.debug("Could not deliver broadcast DM to %s", uid)
        await bot.audit_log(
            "Fleet Announcement Sent",
            actor_id=actor.user_id,
            detail=f"Delivered to `{delivered}/{len(owner_ids)}` owners",
            color=ACCENT,
        )
        summary = discord.Embed(
            title="Fleet Broadcast Complete",
            description=(
                "`noir-fleet-broadcast`\n"
                f"> **Status** Delivered to `{delivered}` / `{len(owner_ids)}` VPS Owners"
            ),
            color=SUCCESS,
        )
        summary.set_footer(text="NOIR Cloud • Fleet Broadcast")
        await ctx.send(embed=summary, reference=ctx.message, mention_author=False)

    @bot.command(name="limits", aliases=["setlimits"], ignore_extra=False)
    @commands.cooldown(2, 10, commands.BucketType.user)
    async def limits_command(
        ctx: commands.Context,
        max_ram_gb: int | None = None,
        max_cpu: int | None = None,
        max_disk_gb: int | None = None,
        max_per_user: int | None = None,
        max_total: int | None = None,
    ):
        """Admin-only: view or update max per-VPS plan limits (!limits [ram cpu disk])."""
        actor = await bot.resolve_actor(ctx.author, ctx.guild.id if ctx.guild else None)
        if not actor.is_admin:
            raise UserError("Only server administrators can view or update host plan limits.")
        if max_ram_gb is None:
            lims = await manager.get_limits()
            embed = discord.Embed(
                title="NOIR Host Plan Limits",
                description=(
                    "`noir-plan-limits`\n"
                    "> **Status** Active Validation Caps\n\n"
                    f"> **Max RAM** `{lims['max_ram_gb']} GB` • "
                    f"**Max CPU** `{lims['max_cpu']} Cores` • "
                    f"**Max Disk** `{lims['max_disk_gb']} GB`\n"
                    f"> **Per-User Cap** `{lims['max_per_user']}` VPS • "
                    f"**Host Fleet Cap** `{lims['max_total']}` VPS\n\n"
                    "> Update live without restarting: "
                    "`!limits <ram_gb> <cpu> <disk_gb> [per_user] [total]`"
                ),
                color=ACCENT,
            )
            embed.set_footer(text="NOIR Cloud • Host Configuration")
            await ctx.send(embed=embed, reference=ctx.message, mention_author=False)
            return
        if max_cpu is None or max_disk_gb is None:
            raise UserError(
                "Usage: `!limits <max_ram_gb> <max_cpu> <max_disk_gb> [per_user] [total]`."
            )
        lims = await manager.set_limits(
            actor, max_ram_gb, max_cpu, max_disk_gb, max_per_user, max_total
        )
        await bot.audit_log(
            "Host Plan Limits Updated",
            actor_id=actor.user_id,
            detail=(
                f"`{lims['max_ram_gb']}G RAM / {lims['max_cpu']} CPU / "
                f"{lims['max_disk_gb']}G Disk`"
            ),
            color=SUCCESS,
        )
        embed = discord.Embed(
            title="Host Plan Limits Updated",
            description=(
                "`noir-plan-limits`\n"
                "> **Status** Saved & Active Immediately\n\n"
                f"> **Max RAM** `{lims['max_ram_gb']} GB` • "
                f"**Max CPU** `{lims['max_cpu']} Cores` • "
                f"**Max Disk** `{lims['max_disk_gb']} GB`\n"
                f"> **Per-User Cap** `{lims['max_per_user']}` VPS • "
                f"**Host Fleet Cap** `{lims['max_total']}` VPS"
            ),
            color=SUCCESS,
        )
        embed.set_footer(text="NOIR Cloud • Host Configuration")
        await ctx.send(embed=embed, reference=ctx.message, mention_author=False)

    @bot.command(name="ping")
    async def ping(ctx: commands.Context):
        await bot.resolve_actor(ctx.author, ctx.guild.id if ctx.guild else None)
        await ctx.send(
            f"Pong! Gateway latency: {bot.latency * 1000:.0f} ms",
            reference=ctx.message,
            mention_author=False,
        )

    _register_slash_commands(bot, settings, manager)
    return bot


def _register_slash_commands(bot: NoirBot, settings: Settings, manager: Manager) -> None:
    @bot.tree.command(name="manage", description="Open your NOIR VPS control panel")
    @app_commands.describe(instance_id="Optional VPS ID (e.g. noir-a1b2c3d4e5f6)")
    async def slash_manage(interaction: discord.Interaction, instance_id: str | None = None):
        try:
            actor = await bot.resolve_actor(interaction.user, interaction.guild_id)
            instances = await manager.list(actor)
            selected = None
            if instance_id:
                inst = await manager.get(actor, instance_id)
                selected = inst.id
                if inst not in instances:
                    instances.append(inst)
            elif instances:
                selected = instances[0].id
            inst = next((i for i in instances if i.id == selected), None)
            stats = await manager.stats(actor, inst.id) if inst is not None else None
            in_dm = interaction.guild_id is None
            view = ManageView(bot, actor, instances, selected, in_dm=in_dm)
            await interaction.response.send_message(
                embed=(
                    instance_embed(inst, stats, index=view.current_index())
                    if inst
                    else empty_embed()
                ),
                view=view,
                ephemeral=not in_dm,
            )
            view.message = await interaction.original_response()
        except Exception as exc:
            await interaction.response.send_message(error_text(exc), ephemeral=True)

    @bot.tree.command(
        name="status", description="Admin: live Host Node CPU/RAM/Disk/Fleet dashboard"
    )
    async def slash_status(interaction: discord.Interaction):
        try:
            actor = await bot.resolve_actor(interaction.user, interaction.guild_id)
            if not actor.is_admin:
                raise UserError("Only server administrators can view the host status dashboard.")
            host = await manager.host_status(actor)
            view = HostStatusView(bot, actor)
            await interaction.response.send_message(
                embed=host_status_embed(host), view=view, ephemeral=True
            )
            view.message = await interaction.original_response()
        except Exception as exc:
            await interaction.response.send_message(error_text(exc), ephemeral=True)

    @bot.tree.command(name="list", description="Admin: browse all provisioned VPSes")
    @app_commands.describe(member="Optional member filter")
    async def slash_list(interaction: discord.Interaction, member: discord.Member | None = None):
        try:
            actor = await bot.resolve_actor(interaction.user, interaction.guild_id)
            if not actor.is_admin:
                raise UserError("Only server administrators can browse the server VPS fleet.")
            owner_id = member.id if member is not None else None
            instances = await manager.list(actor, owner_id=owner_id)
            view = FleetView(bot, actor, instances, owner_id=owner_id)
            await interaction.response.send_message(
                embed=fleet_embed(instances, view.page, owner_id=owner_id),
                view=view,
                ephemeral=True,
            )
            view.message = await interaction.original_response()
        except Exception as exc:
            await interaction.response.send_message(error_text(exc), ephemeral=True)

    @bot.tree.command(name="panel", description="Admin: post the NOIR Cloud Panel hub card")
    async def slash_panel(interaction: discord.Interaction):
        try:
            actor = await bot.resolve_actor(interaction.user, interaction.guild_id)
            if interaction.guild is None:
                instances = await manager.list(actor)
                selected = instances[0].id if instances else None
                stats = await manager.stats(actor, instances[0].id) if instances else None
                view = ManageView(bot, actor, instances, selected, in_dm=True)
                await interaction.response.send_message(
                    embed=(
                        instance_embed(instances[0], stats, index=1) if instances else empty_embed()
                    ),
                    view=view,
                )
                view.message = await interaction.original_response()
                return
            if not actor.is_admin:
                raise UserError("Only server administrators can post the server cloud panel.")
            fleet = [i for i in bot.manager.store.list() if i.guild_id == actor.guild_id]
            guild_name = getattr(interaction.guild, "name", None) or "Private Cloud"
            await interaction.response.send_message(
                embed=panel_hub_embed(guild_name, len(fleet)),
                view=PanelHubView(bot),
            )
        except Exception as exc:
            await interaction.response.send_message(error_text(exc), ephemeral=True)

    @bot.tree.command(name="deploy", description="Admin: deploy a new root VPS")
    @app_commands.describe(
        ram="RAM in GiB",
        cpu="vCPU cores",
        disk="Disk in GiB",
        member="Optional owner (defaults to you)",
        duration="Optional expiry timer (e.g. 30d, 12h)",
    )
    async def slash_deploy(
        interaction: discord.Interaction,
        ram: int,
        cpu: int,
        disk: int,
        member: discord.Member | None = None,
        duration: str | None = None,
    ):
        try:
            actor = await bot.resolve_actor(interaction.user, interaction.guild_id)
            if not actor.is_admin:
                raise UserError("Only server administrators can create VPSes.")
            specs = Specs(ram, cpu, disk)
            specs.validate(settings.max_ram_gb, settings.max_cpu, settings.max_disk_gb)
            if member is not None and member.bot:
                raise UserError("Cannot deploy a VPS for a bot account. Mention a human member.")
            owner_id = member.id if member is not None else actor.user_id
            expires_at = future_iso(parse_duration_seconds(duration)) if duration else None
            view = DeployOSView(bot, actor, specs, owner_id, expires_at=expires_at)
            await interaction.response.send_message(
                embed=os_choice_embed(specs, owner_id, expires_at=expires_at),
                view=view,
            )
            view.message = await interaction.original_response()
        except Exception as exc:
            await interaction.response.send_message(error_text(exc), ephemeral=True)

    @bot.tree.command(name="suspend", description="Admin: suspend a VPS")
    async def slash_suspend(
        interaction: discord.Interaction, instance_id: str, reason: str | None = None
    ):
        try:
            actor = await bot.resolve_actor(interaction.user, interaction.guild_id)
            instance = await manager.suspend(actor, instance_id, reason)
            await bot.audit_log(
                "VPS Suspended",
                actor_id=actor.user_id,
                instance=instance,
                detail=instance.suspended_reason or "Manual admin suspension",
                color=DANGER,
            )
            await interaction.response.send_message(
                embed=action_card_embed(
                    "VPS Suspended",
                    instance,
                    status_line="Suspended · Locked",
                    detail_line="**Container stopped** — `/home/noir` files remain intact",
                    color=DANGER,
                )
            )
        except Exception as exc:
            await interaction.response.send_message(error_text(exc), ephemeral=True)

    @bot.tree.command(name="unsuspend", description="Admin: unsuspend a VPS")
    async def slash_unsuspend(interaction: discord.Interaction, instance_id: str):
        try:
            actor = await bot.resolve_actor(interaction.user, interaction.guild_id)
            instance = await manager.unsuspend(actor, instance_id)
            await bot.audit_log(
                "VPS Unsuspended",
                actor_id=actor.user_id,
                instance=instance,
                color=SUCCESS,
            )
            await interaction.response.send_message(
                embed=action_card_embed(
                    "VPS Unsuspended",
                    instance,
                    status_line="Running · Unlocked",
                    detail_line="**Access restored** — the VPS container is back online",
                    color=SUCCESS,
                )
            )
        except Exception as exc:
            await interaction.response.send_message(error_text(exc), ephemeral=True)

    @bot.tree.command(name="redeem", description="Redeem a promo/plan code to deploy a VPS")
    @app_commands.describe(code="Promo code such as NOIR-XXXX-YYYY")
    async def slash_redeem(interaction: discord.Interaction, code: str):
        try:
            actor = await bot.resolve_actor(interaction.user, interaction.guild_id)
            promo = await manager.validate_redeem(actor, code)
            exp_preview = (
                future_iso(promo.duration_seconds) if promo.duration_seconds is not None else None
            )
            view = RedeemOSView(bot, actor, promo)
            await interaction.response.send_message(
                embed=os_choice_embed(promo.specs, actor.user_id, expires_at=exp_preview),
                view=view,
                ephemeral=interaction.guild is not None,
            )
            view.message = await interaction.original_response()
        except Exception as exc:
            await interaction.response.send_message(error_text(exc), ephemeral=True)

    @bot.tree.command(name="gencode", description="Admin: generate a redeemable VPS promo code")
    @app_commands.describe(
        ram="RAM in GiB",
        cpu="vCPU cores",
        disk="Disk in GiB",
        duration="Optional duration (e.g. 30d, 7d, 12h)",
        uses="Maximum claims (default 1)",
    )
    async def slash_gencode(
        interaction: discord.Interaction,
        ram: int,
        cpu: int,
        disk: int,
        duration: str | None = None,
        uses: int = 1,
    ):
        try:
            actor = await bot.resolve_actor(interaction.user, interaction.guild_id)
            if not actor.is_admin:
                raise UserError("Only server administrators can generate redeem codes.")
            specs = Specs(ram, cpu, disk)
            dur_secs = parse_duration_seconds(duration) if duration else None
            promo = await manager.create_code(
                actor, specs, duration_seconds=dur_secs, max_uses=uses
            )
            await bot.audit_log(
                "Promo Code Created",
                actor_id=actor.user_id,
                detail=f"`{promo.code}` • {specs.label()} • Uses `{promo.max_uses}`",
                color=ACCENT,
            )
            embed = discord.Embed(
                title=f"Promo Code Generated — `{promo.code}`",
                description=(
                    f"`{promo.code}`\n"
                    f"> **Status** Ready to Redeem\n\n"
                    f"> **Plan** {promo.ram_gb}GB RAM / {promo.cpu} CPU / {promo.disk_gb}GB Disk\n"
                    f"> **Max Claims** `{promo.max_uses}` • "
                    f"**Redeem** `!redeem {promo.code}` or `/redeem`"
                ),
                color=SUCCESS,
            )
            embed.set_footer(text="NOIR Cloud • Promo & Trial Codes")
            await interaction.response.send_message(embed=embed, ephemeral=True)
        except Exception as exc:
            await interaction.response.send_message(error_text(exc), ephemeral=True)

    @bot.tree.command(name="rename", description="Set or clear a custom nickname for your VPS")
    async def slash_rename(
        interaction: discord.Interaction, instance_id: str, nickname: str | None = None
    ):
        try:
            actor = await bot.resolve_actor(interaction.user, interaction.guild_id)
            updated = await manager.rename(actor, instance_id, nickname)
            detail = f"Renamed to `{updated.name}`" if updated.name else "Nickname cleared"
            await interaction.response.send_message(
                embed=action_card_embed(
                    "VPS Nickname Updated",
                    updated,
                    status_line=detail,
                    detail_line="**Saved** — custom label updated across `!manage` and `!list`",
                    color=ACCENT,
                ),
                ephemeral=True,
            )
        except Exception as exc:
            await interaction.response.send_message(error_text(exc), ephemeral=True)

    @bot.tree.command(
        name="delbackup", description="Delete the saved /home/noir backup snapshot for your VPS"
    )
    @app_commands.describe(instance_id="VPS ID (e.g. noir-a1b2c3d4e5f6)")
    async def slash_delbackup(interaction: discord.Interaction, instance_id: str):
        try:
            actor = await bot.resolve_actor(interaction.user, interaction.guild_id)
            instance = await manager.get(actor, instance_id, owner_only=True)
            if not instance.backup_at:
                raise UserError("No saved backup snapshot exists for this VPS.")
            view = ConfirmView(manager, actor, instance, "delete_backup", bot=bot)
            await interaction.response.send_message(
                embed=confirm_embed(instance, "delete_backup"),
                view=view,
                ephemeral=True,
            )
            view.message = await interaction.original_response()
        except Exception as exc:
            await interaction.response.send_message(error_text(exc), ephemeral=True)
