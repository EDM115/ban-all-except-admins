"""Offline checks with Telethon's real participant iterator and request serialization"""

import asyncio
import os
import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telethon import TelegramClient, errors, events, functions, types, utils
from telethon.sessions import MemorySession

from bot import Bot, main
from moderation import Cleanup, CleanupError

ACTOR = types.InputPeerUser(1, 100)
BOT = types.User(2, username="cleanup_bot", bot=True)
RIGHTS = types.ChatAdminRights(ban_users=True)


class Telegram(TelegramClient):
    def __init__(self, *, basic=False, broadcast=False):
        super().__init__(MemorySession(), 1234, "a" * 32)
        if basic:
            self.chat = types.Chat(45, "Basic", types.ChatPhotoEmpty(), 4, None, 1)
            self.roles = {
                1: types.ChatParticipantCreator(1),
                2: types.ChatParticipantAdmin(2, 1, None),
                3: types.ChatParticipantAdmin(3, 1, None),
                4: types.ChatParticipant(4, 1, None),
            }
        else:
            self.chat = types.Channel(
                45,
                "Test",
                types.ChatPhotoEmpty(),
                None,
                access_hash=789,
                broadcast=broadcast,
                megagroup=not broadcast,
            )
            self.roles = {
                1: types.ChannelParticipantCreator(1, RIGHTS),
                2: types.ChannelParticipantAdmin(2, 1, None, RIGHTS),
                3: types.ChannelParticipantAdmin(3, 1, None, types.ChatAdminRights()),
                4: types.ChannelParticipant(4, None),
            }
        self.writes = []
        self.write_started = asyncio.Event()
        self.failures = []
        self.offsets = []

    async def get_entity(self, target):
        return self.chat

    async def __call__(self, request, **kwargs):
        await request.resolve(self, utils)
        bytes(request)
        if isinstance(request, functions.messages.GetFullChatRequest):
            participants = types.ChatParticipants(45, list(self.roles.values()), 1)
            full = types.ChatFull(45, "", participants, types.PeerNotifySettings())
            return types.messages.ChatFull(
                full, [self.chat], [types.User(i, access_hash=i) for i in self.roles]
            )
        if isinstance(request, functions.channels.GetParticipantRequest):
            peer = request.participant
            uid = 2 if isinstance(peer, types.InputPeerSelf) else peer.user_id
            if uid not in self.roles:
                raise errors.UserNotParticipantError(request)
            return types.channels.ChannelParticipant(self.roles[uid], [], [])
        if isinstance(request, functions.channels.GetParticipantsRequest):
            self.offsets.append(request.offset)
            ids = list(self.roles)[request.offset : request.offset + request.limit]
            return types.channels.ChannelParticipants(
                len(self.roles),
                [self.roles[i] for i in ids],
                [],
                [types.User(i, access_hash=i) for i in ids],
            )
        if isinstance(
            request,
            (
                functions.channels.EditBannedRequest,
                functions.messages.DeleteChatUserRequest,
            ),
        ):
            self.writes.append(request)
            self.write_started.set()
            if self.failures:
                raise self.failures.pop(0)
            return
        raise AssertionError(type(request).__name__)


class ModerationTests(unittest.IsolatedAsyncioTestCase):
    async def test_basic_group(self):
        client = Telegram(basic=True)
        job = Cleanup(client, client.chat, ACTOR, BOT.id)
        await job.scan()
        with self.assertRaises(CleanupError):
            await job.run("ban", AsyncMock())
        report = await job.run("kick", AsyncMock())
        self.assertEqual(report.removed, 1)
        self.assertEqual([r.user_id.user_id for r in client.writes], [4])

    async def test_paginated_channel_ban(self):
        client = Telegram(broadcast=True)
        for i in range(5, 212):
            client.roles[i] = types.ChannelParticipant(i, None)
        job = Cleanup(client, client.chat, ACTOR, BOT.id)
        await job.scan()
        self.assertIn(200, client.offsets)
        self.assertFalse(client.writes)
        report = await job.run("ban", AsyncMock())
        self.assertEqual(report.removed, 208)
        self.assertEqual(
            [r.participant.user_id for r in client.writes], list(range(4, 212))
        )
        for request in client.writes:
            self.assertTrue(request.banned_rights.view_messages)
            self.assertIsNone(request.banned_rights.until_date)

    async def test_supergroup_kick_retries_same_target(self):
        client = Telegram()
        client.failures.append(errors.FloodWaitError(None, capture=1))
        job = Cleanup(client, client.chat, ACTOR, BOT.id)
        await job.scan()
        report = await job.run("kick", AsyncMock())
        self.assertEqual(report.removed, 1)
        self.assertEqual([r.participant.user_id for r in client.writes], [4, 4])
        first, second = [r.banned_rights.until_date for r in client.writes]
        self.assertGreater(second, first)
        self.assertGreater(second, datetime.now(UTC) + timedelta(seconds=90))

    async def test_rechecks_members_and_ignores_new_joiners(self):
        client = Telegram()
        client.roles[5] = types.ChannelParticipant(5, None)
        client.roles[6] = types.ChannelParticipantBanned(
            types.PeerUser(6),
            1,
            None,
            types.ChatBannedRights(None, view_messages=True),
            left=True,
        )
        job = Cleanup(client, client.chat, ACTOR, BOT.id)
        await job.scan()
        self.assertEqual([p.user_id for p in job.targets], [4, 5])
        client.roles[4] = types.ChannelParticipantAdmin(4, 1, None, RIGHTS)
        del client.roles[5]
        client.roles[7] = types.ChannelParticipant(7, None)
        report = await job.run("ban", AsyncMock())
        self.assertEqual(report.skipped, 2)
        self.assertFalse(client.writes)

    async def test_admin_checks_before_scan_and_each_removal(self):
        for uid in (1, 2):
            client = Telegram()
            job = Cleanup(client, client.chat, ACTOR, BOT.id)
            await job.scan()
            client.roles[uid] = types.ChannelParticipantAdmin(
                uid, 1, None, types.ChatAdminRights()
            )
            report = await job.run("ban", AsyncMock())
            self.assertIn("admin", report.reason)
            self.assertFalse(client.writes)
            client.roles[uid] = types.ChannelParticipant(uid, None)
            with self.assertRaises(CleanupError):
                await job.scan()

    async def test_rate_limit_and_denied_access_stop_the_run(self):
        for error in [
            errors.FloodWaitError(None, capture=301),
            errors.ChatAdminRequiredError(None),
        ]:
            client = Telegram()
            client.roles[5] = types.ChannelParticipant(5, None)
            client.failures.append(error)
            job = Cleanup(client, client.chat, ACTOR, BOT.id)
            await job.scan()
            report = await job.run("kick", AsyncMock())
            self.assertTrue(report.reason)
            self.assertEqual(len(client.writes), 1)
            self.assertIn("Remaining 2", report.summary(2))


class CommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = Telegram(broadcast=True)
        self.bot = Bot(self.client, BOT)
        self.message = SimpleNamespace(id=27, edit=AsyncMock(), respond=AsyncMock())
        self.event = SimpleNamespace(
            raw_text="/cleanup @example",
            is_private=True,
            sender_id=1,
            get_input_sender=AsyncMock(return_value=ACTOR),
            respond=AsyncMock(return_value=self.message),
        )

    def click(self, choice, uid=1, message_id=27):
        data = f"{self.token}:{choice}".encode()
        query = types.UpdateBotCallbackQuery(
            100, uid, types.PeerUser(uid), message_id, 200, data=data
        )
        event = events.CallbackQuery.build(query)
        event.answer = AsyncMock()
        return self.bot.callback(event)

    async def start_review(self):
        await self.bot.command(self.event)
        (self.token,) = self.bot.pending
        return self.bot.pending[self.token]

    async def test_public_post_only_offers_private_link(self):
        self.event.is_private = False
        self.event.chat_id = utils.get_peer_id(self.client.chat)
        self.event.sender_id = None
        self.event.raw_text = "/cleanup@OtherBot"
        await self.bot.command(self.event)
        self.event.respond.assert_not_awaited()
        self.event.raw_text = "/cleanup@cleanup_bot"
        await self.bot.command(self.event)
        link = self.event.respond.await_args.kwargs["buttons"].type.url
        self.assertEqual(link, "https://t.me/cleanup_bot?start=cleanup_-1000000000045")
        self.assertFalse(self.bot.pending)
        self.event.is_private = True
        self.event.sender_id = 1
        self.event.raw_text = "/start " + link.split("=")[1]
        await self.start_review()
        self.assertFalse(self.client.writes)

    async def test_partial_list_and_expiry(self):
        self.client.chat.participants_count = 5000
        preview = await self.start_review()
        self.assertIn("only 4 of 5000", self.message.edit.await_args.args[0])
        buttons = self.message.edit.await_args.kwargs["buttons"]
        self.assertEqual([button.text for button in buttons[0]], ["🚪 Kick", "🚫 Ban"])
        self.assertEqual(buttons[0][0].type.data, f"{preview.token}:kick".encode())
        self.bot.expire(preview.token)
        await self.click("ban")
        self.assertFalse(self.bot.busy)
        self.assertFalse(self.client.writes)

    async def test_unauthorized_attempt_does_not_lock_the_chat(self):
        self.client.roles[1] = types.ChannelParticipant(1, None)
        await self.bot.command(self.event)
        self.assertFalse(self.bot.busy)
        self.assertFalse(self.bot.pending)
        self.assertFalse(self.client.offsets)
        self.assertIn("admin", self.message.edit.await_args.args[0])

    async def test_basic_group_rejects_forged_ban(self):
        self.bot.client = Telegram(basic=True)
        preview = await self.start_review()
        self.assertEqual(len(preview.options()[0]), 1)
        await self.click("ban")
        await self.click("confirm-ban")
        self.assertIsNone(preview.action)
        self.assertFalse(self.bot.client.writes)

    async def test_only_issuer_can_confirm_one_action_once(self):
        await self.start_review()
        await self.click("confirm-ban")
        await self.click("ban")
        await self.click("confirm-kick")
        await self.click("confirm-ban", uid=5)
        await self.click("confirm-ban", message_id=28)
        self.assertFalse(self.client.writes)
        await asyncio.gather(self.click("confirm-ban"), self.click("confirm-ban"))
        self.assertEqual(len(self.client.writes), 1)
        progress, result = self.message.edit.await_args_list[-2:]
        self.assertTrue(progress.args[0].endswith("🔄 In progress…\n\n👤 Removed 0\n⏭️ Skipped 0\n❌ Failed 0\n⏳ Remaining 1"))
        self.assertEqual(progress.kwargs["buttons"].text, "⏹️ Stop")
        self.assertTrue(result.args[0].endswith("✅ Finished\n\n👤 Removed 1\n⏭️ Skipped 0\n❌ Failed 0\n⏳ Remaining 0"))
        self.assertIsNone(result.kwargs["buttons"])
        self.assertFalse(self.bot.busy)

    async def test_cancel_expiry_and_concurrent_reviews(self):
        await self.start_review()
        await self.bot.command(self.event)
        self.assertIn("pending", self.message.edit.await_args.args[0])
        await self.click("kick")
        await self.click("cancel")
        await self.click("confirm-kick")
        preview = await self.start_review()
        await self.click("ban")
        preview.expires = 0
        await self.click("confirm-ban")
        self.assertFalse(self.bot.pending)
        self.assertFalse(self.bot.busy)
        self.assertFalse(self.client.writes)

    async def test_stop_during_flood_wait(self):
        self.client.failures.append(errors.FloodWaitError(None, capture=60))
        await self.start_review()
        await self.click("kick")
        task = asyncio.create_task(self.click("confirm-kick"))
        async with asyncio.timeout(2):
            await self.client.write_started.wait()
            await self.click("stop")
            await task
        self.assertFalse(self.bot.busy)
        self.assertIn("⏹️ Stopped", self.message.edit.await_args.args[0])

    async def test_failed_members_reported_privately(self):
        self.client.roles[5] = types.ChannelParticipant(5, None)
        self.client.failures.append(errors.UserIdInvalidError(None))
        await self.start_review()
        await self.click("ban")
        await self.click("confirm-ban")
        self.assertTrue(self.message.edit.await_args.args[0].endswith("⚠️ Finished with errors\n\n👤 Removed 1\n⏭️ Skipped 0\n❌ Failed 1\n⏳ Remaining 0"))
        self.assertIn(
            b"4\tUserIdInvalidError",
            self.message.respond.await_args.kwargs["file"].getvalue(),
        )

    async def test_missing_credentials_never_prompt_for_login(self):
        with (
            patch.dict(os.environ, {}, clear=True),
            self.assertRaisesRegex(SystemExit, "API_ID"),
        ):
            await main()
