# Troubleshooting

**The bot doesn't respond to commands**
- Make sure `BRG_BOT_TOKEN` is correct. You can verify by opening `https://api.telegram.org/botYOUR_TOKEN/getMe` in a browser — it should return your bot's info.
- Make sure `BRG_ADMIN_CHAT_ID` matches your account. The bot only responds to the configured admin.

**The waiting page says "Can't reach your grown-up right now"**
- The request is saved, but for a minute or more BrainRotGuard has not managed to send it to Telegram, or Telegram has not confirmed it. It keeps trying until Telegram confirms the request, so nothing needs to be requested again.
- Check that the server can reach Telegram: `docker compose logs` shows the failed sends. If you use a relay, check `BRG_TELEGRAM_API_URL`.
- Check that the bot has not been blocked or removed from the chat, and that `BRG_ADMIN_CHAT_ID` is right.
- If Telegram could not be reached when BrainRotGuard started, the log says `Cannot reach Telegram` and the web app runs without the bot. It tries again every 30 seconds, and the log says `bot connected` when it gets through. A bot token that Telegram rejects still stops BrainRotGuard at start.

**The same request arrives more than once in Telegram**
- Telegram, or the relay in `BRG_TELEGRAM_API_URL`, takes the messages but confirms them too slowly. The log then says `Telegram did not confirm the notification`. BrainRotGuard can't tell whether the parent got the message, so it sends another copy every 5 minutes until one is confirmed or the request is answered.
- The buttons work on any of the copies.

**Videos won't play on the tablet**
- If you set up DNS blocking, make sure `www.youtube.com` and `*.googlevideo.com` are allowlisted. These domains serve the actual video content.
- If you see "Sign in to confirm you're not a bot", sign into a Google account on the tablet's browser at `youtube.com`. The embed shares that session.
- Check the browser console for errors — some ad blockers interfere with embedded video playback.

**"Connection refused" when opening the web UI**
- Confirm the container is running: `docker compose ps`
- Check logs for errors: `docker compose logs`
- Make sure port 8080 isn't blocked by a firewall on the host machine.

**Search returns no results**
- yt-dlp may need updating. Rebuild the container: `docker compose up -d --build`
- YouTube occasionally changes their site, which temporarily breaks yt-dlp until they release an update.

**A channel's new videos turn up late, and the log says `Channel fetch timed out`**
- A firewall may be blocking one of YouTube's addresses. Intrusion prevention with threat lists can do this by mistake: YouTube has several addresses, so most requests still work.
- Look for blocked traffic from the BrainRotGuard server to `www.youtube.com` in the firewall's log, and add an exception for the address.
- If nothing is blocked and the connection is slow, raise `ydl_timeout` (or `BRG_YDL_TIMEOUT`).

**The kid's tablet can still reach youtube.com**
- DNS changes can take a few minutes to propagate. Try clearing the tablet's DNS cache or restarting its WiFi.
- Make sure the DNS blocker is applied to the right device/network.
