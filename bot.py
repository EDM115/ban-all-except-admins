# (c) EDM115 - 2026
import asyncio
import io
import logging
import os
import re
import secrets
from dataclasses import dataclass, field
from time import monotonic

from telethon import Button, TelegramClient, errors, events, functions, types, utils
from telethon.sessions import MemorySession

from moderation import Action, Cleanup, CleanupError, Report

log = logging.getLogger(__name__)
PREVIEW_SECONDS = 300
ACTION_ICONS = {"kick": "🚪", "ban": "🚫"}
HELP = """Remove non-admin members from a group or channel

Give the bot permission to ban members, then send /cleanup in the chat
In private, use /cleanup @username or /cleanup -1001234567890

Only admins with permission to ban members can confirm. You’ll see the chat name and member count first
Owners and admins stay, including bots with admin rights"""
COMMAND = re.compile(r"/(start|help|cleanup)(?:@(\w+))?(?:\s+(.+))?", re.IGNORECASE)


@dataclass
class Preview:
    cleanup: Cleanup
    message: types.Message
    token: str = field(default_factory=lambda: secrets.token_urlsafe(12))
    action: Action | None = None
    running: bool = False
    expires: float = field(default_factory=lambda: monotonic() + PREVIEW_SECONDS)

    def button(self, label: str, choice: str):
        return Button.inline(label, f"{self.token}:{choice}")

    def options(self):
        actions = [self.button(f"{ACTION_ICONS['kick']} Kick", "kick")]
        if not self.cleanup.basic:
            actions.append(self.button(f"{ACTION_ICONS['ban']} Ban", "ban"))
        return [actions, [self.button("Cancel", "cancel")]]

    def description(self):
        job = self.cleanup
        scope = f"{job.label}\n{job.coverage}\nEligible for removal : {len(job.targets)}\nOwners and admins stay, including admin bots"
        if job.basic:
            effect = "Kicked members can be invited back"
        else:
            effect = "Kick — members can rejoin after 2 minutes\nBan — members can only rejoin if unbanned"
        return f"{scope}\n\n{effect}\n\nChoose an action and confirm within 5 minutes"

    async def execute(self):
        job = self.cleanup
        total = len(job.targets)
        heading = f"{self.action.title()} · {job.label}"
        stop = self.button("⏹️ Stop", "stop")

        async def progress(report: Report):
            await self.message.edit(
                f"{heading}\n🔄 In progress…\n\n{report.summary(total)}", buttons=stop
            )

        await progress(Report())
        report = await job.run(self.action, progress)
        result = report.reason or (
            "⚠️ Finished with errors" if report.failures else "✅ Finished"
        )
        await self.message.edit(
            f"{heading}\n{result}\n\n{report.summary(total)}", buttons=None
        )
        if report.failures:
            rows = [f"{uid}\t{error}\n" for uid, error in report.failures.items()]
            file = io.BytesIO(("user_id\terror\n" + "".join(rows)).encode())
            file.name = "failures.tsv"
            await self.message.respond(
                file=file, message="Members Telegram could not remove"
            )


class Bot:
    def __init__(self, client: TelegramClient, me: types.User):
        self.client = client
        self.me = me
        self.pending: dict[str, Preview] = {}
        self.busy: set[int] = set()

    def discard(self, preview: Preview):
        if self.pending.pop(preview.token, None):
            self.busy.discard(utils.get_peer_id(preview.cleanup.chat))

    def expire(self, token: str):
        preview = self.pending.get(token)
        if preview and not preview.running:
            self.discard(preview)

    async def command(self, event):
        match = COMMAND.fullmatch(event.raw_text.strip())
        if not match:
            return
        command, username, arg = match.groups()
        if username and username.casefold() != self.me.username.casefold():
            return
        if not event.is_private:
            link = f"https://t.me/{self.me.username}?start=cleanup_{event.chat_id}"
            if command.lower() == "cleanup":
                await event.respond(
                    "Admins can review this chat in private",
                    buttons=Button.url("🔒 Review members", link),
                )
            elif event.is_group:
                await event.respond("Send /cleanup to review this group in private")
            return

        if command.lower() == "start" and arg and arg.startswith("cleanup_"):
            arg = arg.removeprefix("cleanup_")
        elif command.lower() != "cleanup":
            return await event.respond(HELP)
        if not arg or not re.fullmatch(r"@[a-zA-Z0-9_]{1,32}|-[1-9][0-9]{0,15}", arg):
            return await event.respond(HELP)

        message = await event.respond("⏳ Checking permissions and loading members…")
        try:
            target = int(arg) if arg.startswith("-") else arg
            chat = await self.client.get_entity(target)
            if not isinstance(chat, (types.Chat, types.Channel)) or getattr(
                chat, "migrated_to", None
            ):
                raise CleanupError("Choose an active group or channel")
            if isinstance(target, int) and utils.get_peer_id(chat) != target:
                raise CleanupError("Could not verify the chat ID")
            actor = await event.get_input_sender()
            if (
                not isinstance(actor, types.InputPeerUser)
                or actor.user_id != event.sender_id
            ):
                raise CleanupError("Open the bot from your own Telegram account")
            await self.review(Cleanup(self.client, chat, actor, self.me.id), message)
        except CleanupError as exc:
            await message.edit(str(exc))
        except errors.FloodWaitError as exc:
            await message.edit(
                f"⏳ Telegram rate limit reached — retry in {exc.seconds} seconds"
            )
        except (errors.RPCError, ValueError, TypeError, KeyError) as exc:
            log.warning("Could not open preview: %s", type(exc).__name__)
            await message.edit(
                "⚠️ Could not access this chat. Check its ID or username and the bot’s admin rights"
            )

    async def review(self, job: Cleanup, message):
        chat_id = utils.get_peer_id(job.chat)
        if chat_id in self.busy:
            raise CleanupError("This chat already has a pending review or cleanup")
        self.busy.add(chat_id)
        try:
            await job.scan()
            if not job.targets:
                raise CleanupError(
                    f"{job.label}\n{job.coverage}\nNo eligible members found"
                )
            preview = Preview(job, message)
            await message.edit(preview.description(), buttons=preview.options())
            self.pending[preview.token] = preview
            asyncio.get_running_loop().call_later(
                PREVIEW_SECONDS, self.expire, preview.token
            )
        except BaseException:
            self.busy.discard(chat_id)
            raise

    async def callback(self, event):
        token, _, choice = event.data.decode("ascii", "ignore").partition(":")
        preview = self.pending.get(token)
        if (
            not preview
            or not event.is_private
            or event.sender_id != preview.cleanup.actor.user_id
            or event.chat_id != event.sender_id
            or event.message_id != preview.message.id
        ):
            return await event.answer(
                "Review unavailable — send /cleanup again", alert=True
            )
        if preview.running:
            if choice == "stop":
                preview.cleanup.stop.set()
                return await event.answer("Stopping after the current request…")
            return await event.answer("Cleanup already started")
        if monotonic() >= preview.expires:
            self.discard(preview)
            return await event.answer(
                "Review expired — send /cleanup again", alert=True
            )

        # Claim each transition before the first await so duplicate callbacks cannot start a second run
        job = preview.cleanup
        if choice == "cancel":
            self.discard(preview)
            await event.answer()
            await preview.message.edit(
                "Cancelled — no members were removed", buttons=None
            )
        elif not preview.action and (
            choice == "kick" or (choice == "ban" and not job.basic)
        ):
            preview.action = choice
            await event.answer()
            label = "Permanently ban" if choice == "ban" else "Kick"
            targets = "the only eligible member" if len(job.targets) == 1 else f"all {len(job.targets)} eligible members"
            await preview.message.edit(
                f"{job.label}\n{label} {targets}?\nOwners and admins stay",
                buttons=[
                    preview.button(
                        f"{ACTION_ICONS[choice]} Confirm {choice}", f"confirm-{choice}"
                    ),
                    preview.button("Cancel", "cancel"),
                ],
            )
        elif preview.action and choice == f"confirm-{preview.action}":
            preview.running = True
            try:
                await event.answer()
                await preview.execute()
            except Exception:
                log.exception(
                    "Cleanup interrupted for chat %s", utils.get_peer_id(job.chat)
                )
                await event.respond(
                    "⚠️ Cleanup interrupted. Some members may have been removed. Run /cleanup for a fresh review"
                )
            finally:
                self.discard(preview)
        else:
            await event.answer("Use the current buttons")


async def main():
    api_id = os.getenv("API_ID", "").strip()
    api_hash = os.getenv("API_HASH", "").strip()
    token = os.getenv("BOT_TOKEN", "").strip()
    if not re.fullmatch(r"[1-9][0-9]{0,9}", api_id) or int(api_id) > 2**31 - 1:
        raise SystemExit("Set API_ID to the numeric app ID from my.telegram.org.")
    if not re.fullmatch(r"[0-9a-fA-F]{32}", api_hash):
        raise SystemExit("Set API_HASH to the app hash from my.telegram.org.")
    if not re.fullmatch(r"[0-9]+:[\w-]+", token):
        raise SystemExit("Set BOT_TOKEN to the token from @BotFather.")

    client = TelegramClient(
        MemorySession(), int(api_id), api_hash, flood_sleep_threshold=0
    )
    client.parse_mode = None
    try:
        await client.start(bot_token=token)
        me = await client.get_me()
        bot = Bot(client, me)
        client.add_event_handler(
            bot.command, events.NewMessage(incoming=True, forwards=False, pattern=r"^/")
        )
        client.add_event_handler(
            bot.callback, events.CallbackQuery(pattern=rb"^[\w-]+:")
        )
        commands = [
            types.BotCommand("cleanup", "Review non-admin members"),
            types.BotCommand("help", "Show permissions and usage"),
            types.BotCommand("start", "Get started"),
        ]
        try:
            await client(
                functions.bots.SetBotCommandsRequest(
                    types.BotCommandScopeDefault(), "", commands
                )
            )
        except errors.RPCError as exc:
            log.warning("Could not update the command menu: %s", type(exc).__name__)
        log.info("Listening as @%s", me.username)
        await client.run_until_disconnected()
    finally:
        await client.disconnect()


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    logging.getLogger("telethon").setLevel(logging.WARNING)
    asyncio.run(main())
