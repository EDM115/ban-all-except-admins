"""Telegram membership checks and cleanup operations"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Literal

from telethon import TelegramClient, errors, functions, types, utils

Action = Literal["kick", "ban"]
Chat = types.Chat | types.Channel
KICK_DURATION = timedelta(minutes=2)


class CleanupError(Exception):
    """A message that can be shown to the requesting admin."""


def can_remove(role) -> bool:
    if isinstance(
        role,
        (
            types.ChatParticipantCreator,
            types.ChatParticipantAdmin,
            types.ChannelParticipantCreator,
        ),
    ):
        return True
    return isinstance(role, types.ChannelParticipantAdmin) and bool(
        role.admin_rights.ban_users
    )


def is_member(role) -> bool:
    if isinstance(role, types.ChannelParticipantBanned):
        # Restricted members can still belong to a supergroup
        return not role.left and not role.banned_rights.view_messages
    return isinstance(role, (types.ChatParticipant, types.ChannelParticipant))


@dataclass
class Report:
    removed: int = 0
    skipped: int = 0
    failures: dict[int, str] = field(default_factory=dict)
    reason: str = ""

    def summary(self, total: int) -> str:
        failed = len(self.failures)
        remaining = total - self.removed - self.skipped - failed
        return f"👤 Removed {self.removed}\n⏭️ Skipped {self.skipped}\n❌ Failed {failed}\n⏳ Remaining {remaining}"


@dataclass
class Cleanup:
    client: TelegramClient
    chat: Chat
    actor: types.InputPeerUser
    bot_id: int
    targets: list[types.InputPeerUser] = field(default_factory=list)
    visible: int = 0
    reported: int = 0
    stop: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def basic(self) -> bool:
        return isinstance(self.chat, types.Chat)

    @property
    def label(self) -> str:
        return f"{' '.join(self.chat.title.split())} ({utils.get_peer_id(self.chat)})"

    @property
    def coverage(self) -> str:
        if self.reported > self.visible:
            return f"⚠️ Telegram returned only {self.visible} of {self.reported} members. Only these accounts were checked"
        return f"Visible members : {self.visible} (Telegram may limit the list)"

    async def channel_role(self, peer):
        try:
            result = await self.client(
                functions.channels.GetParticipantRequest(self.chat, peer)
            )
        except errors.UserNotParticipantError:
            return None
        return result.participant

    async def authorize(self) -> dict:
        if self.basic:
            result = await self.client(
                functions.messages.GetFullChatRequest(self.chat.id)
            )
            members = result.full_chat.participants
            if not isinstance(members, types.ChatParticipants):
                raise CleanupError("Telegram did not provide the group member list")
            roles = {p.user_id: p for p in members.participants}
            actor_role = roles.get(self.actor.user_id)
            bot_role = roles.get(self.bot_id)
        else:
            roles = {}
            actor_role = await self.channel_role(self.actor)
            bot_role = await self.channel_role(types.InputPeerSelf())
        if not can_remove(actor_role):
            raise CleanupError(
                "Only the owner or an admin with permission to ban members can run a cleanup"
            )
        if not can_remove(bot_role):
            raise CleanupError(
                "Make the bot an admin with permission to ban members first"
            )
        return roles

    async def scan(self):
        await self.authorize()
        # Finish pagination before changing membership, otherwise offsets shift
        members = await self.client.get_participants(self.chat)
        self.visible = len(members)
        self.reported = max(members.total or 0, self.chat.participants_count or 0)
        if not members:
            raise CleanupError(
                "Telegram did not return any members. Check the bot’s access"
            )
        protected = {self.actor.user_id, self.bot_id}
        self.targets = [
            types.InputPeerUser(user.id, getattr(user, "access_hash", None) or 0)
            for user in members
            if user.id not in protected and is_member(user.participant)
        ]

    async def _remove(self, target: types.InputPeerUser, action: Action) -> bool:
        roles = await self.authorize()
        role = (
            roles.get(target.user_id) if self.basic else await self.channel_role(target)
        )
        if not is_member(role) or self.stop.is_set():
            return False
        if self.basic:
            await self.client(
                functions.messages.DeleteChatUserRequest(self.chat.id, target)
            )
        else:
            # Recompute after each flood wait so a short kick cannot turn into a permanent ban
            until = datetime.now(UTC) + KICK_DURATION if action == "kick" else None
            rights = types.ChatBannedRights(until_date=until, view_messages=True)
            await self.client(
                functions.channels.EditBannedRequest(self.chat, target, rights)
            )
        return True

    async def run(
        self, action: Action, progress: Callable[[Report], Awaitable[None]]
    ) -> Report:
        if action not in ("kick", "ban") or (self.basic and action == "ban"):
            raise CleanupError("This action is unavailable in this chat")
        report = Report()
        last_update = monotonic()
        for target in self.targets:
            for attempt in range(3):
                if self.stop.is_set():
                    report.reason = "⏹️ Stopped by request"
                    return report
                try:
                    removed = await self._remove(target, action)
                except errors.FloodWaitError as exc:
                    if attempt == 2 or exc.seconds > 300:
                        report.reason = f"⏳ Telegram rate limit reached — retry in {exc.seconds} seconds"
                        return report
                    try:
                        await asyncio.wait_for(self.stop.wait(), timeout=exc.seconds)
                    except TimeoutError:
                        pass
                    continue
                except CleanupError as exc:
                    report.reason = f"⚠️ {exc}"
                    return report
                except (
                    errors.ChatAdminRequiredError,
                    errors.ChannelPrivateError,
                    errors.ChatWriteForbiddenError,
                ):
                    report.reason = (
                        "⚠️ Telegram denied access. Check the bot’s permissions"
                    )
                    return report
                except errors.UserNotParticipantError:
                    report.skipped += 1
                except errors.RPCError as exc:
                    report.failures[target.user_id] = type(exc).__name__
                else:
                    if self.stop.is_set() and not removed:
                        report.reason = "⏹️ Stopped by request"
                        return report
                    if removed:
                        report.removed += 1
                    else:
                        report.skipped += 1
                break
            if monotonic() - last_update >= 10:
                await progress(report)
                last_update = monotonic()
        return report
