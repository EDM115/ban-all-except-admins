# Telegram member cleanup
![GET. OUT.](https://telegra.ph/file/10c3fdbd101ce1bf6db4f.jpg)

Remove non-admin members from a Telegram group, supergroup or broadcast channel. The bot shows the chat name, ID and eligible member count in a private conversation before you confirm.  
It uses [Telethon](https://codeberg.org/Lonami/Telethon) with a bot account. Telegram’s [MTProto API](https://core.telegram.org/method/channels.getParticipants) lets bots list existing participants. The [HTTP Bot API](https://core.telegram.org/bots/api#getchatmember) only looks up individual members by ID.

## Demo
[Watch the 30-second demo](assets/member-cleanup.mp4) · 1080p · Simulated Telegram chat  
<video controls playsinline preload="metadata" width="100%" src="assets/member-cleanup.mp4" aria-label="Telegram member cleanup walkthrough"><a href="assets/member-cleanup.mp4"><img src="assets/member-cleanup.gif" alt="An admin sends /cleanup, reviews 12 accounts in private and confirms a kick. The report shows 9 members removed and 3 admins kept" width="100%"></a></video>

## Run with Docker Compose
1. Create a bot with [@BotFather](https://t.me/BotFather) and save its token.
2. Get an API ID and hash from [my.telegram.org/apps](https://my.telegram.org/apps).
3. In the repository, run `cp .env.example .env` and fill in `API_ID`, `API_HASH` and `BOT_TOKEN`. Keep the file private.
4. Start the bot and check for the `Listening as @…` log entry.

```sh
docker compose up -d --build
docker compose logs -f bot
```

Run `docker compose down` to stop it. The container runs as a non-root user with a read-only filesystem. It needs outbound Telegram access and no published ports.  
Run one instance per token. Reviews, active jobs and the Telegram session live in memory. Restarting clears them. Completed removals remain in effect.

## Use the bot
Make the bot an admin with permission to ban members. You must be the owner or an admin with the same permission. In a broadcast channel the bot also needs permission to post if you want it to reply there.
1. Send `/cleanup` in the group or channel, then tap **Review members** and open the bot in private. Tap **Start** if prompted. In a group with multiple bots you can use `/cleanup@YourBot`.
2. To avoid a public post, message the bot directly with `/cleanup @channelname` or `/cleanup -1001234567890`. Use the full negative Telegram chat ID for a private chat without a username.
3. Check the chat name, ID and count. Choose **Kick** or **Ban**, then confirm within five minutes. **Cancel** discards the preview. Only the admin who opened it can confirm.
4. Follow progress in the private chat. **Stop** ends the run after the current request. It cannot undo completed removals. If Telegram rejects individual requests, the bot sends you a private TSV file with the affected IDs and error names.

| Chat | Kick | Ban |
| --- | --- | --- |
| Basic group | Remove members who can then be invited back | Unavailable |
| Supergroup or broadcast channel | Remove members for two minutes, after which they can rejoin | Block rejoining until an admin unbans them |

**Check the count before confirming.** Telegram may return a partial list, particularly in large chats. The bot processes only the accounts in the preview, including other non-admin bots. It checks your rights, its own rights and each target’s current role before removal. Owners, admins, members who left and anyone who joined after the scan are skipped.  
For a first run, try a small test group and cancel at the confirmation screen. Use `/help` or `/start` to see the instructions again.

## Run locally with uv
Use the same `.env` file. [uv](https://docs.astral.sh/uv/) creates the project virtual environment and installs the locked dependencies with Python 3.14.

```sh
uv run --locked --no-dev --env-file .env bot.py
```

## Heroku
[Deploy to Heroku](https://www.heroku.com/deploy?template=https://github.com/EDM115/ban-all-except-admins/tree/master) using the container stack and the same three config vars. The template runs one paid Basic worker. The link builds the published branch, so change the template URL if you deploy a fork. The worker uses the same Dockerfile as Compose.

## Development
The offline tests use Telethon’s request types and participant iterator with simulated responses. No credentials are needed.

```sh
uv sync --locked
uv run --locked python -m unittest -v
uv run --locked ruff check .
```

## Credits
Created by [EDM115](https://github.com/EDM115) at the request of [AmirulAndalib](https://github.com/AmirulAndalib). Subscribe for more : [**@EDM115bots**](https://t.me/EDM115bots) ! See [LICENSE](LICENSE).
