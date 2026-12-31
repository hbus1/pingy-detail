#!/usr/bin/env python3
"""
Pingy Detail — TikTok live + post notifications for Detail's Wash & Talk.

  !addtiktok @Handle            lives only, quiet, #self-promo
  !addtiktok @Handle posts      lives + posts, quiet
  !addtiktok @Handle ping       lives, @everyone
  !addtiktok @Handle posts ping lives + posts, @everyone
  !removetiktok                 remove your own (Mod: !removetiktok @Handle)
  !tiktoklist                   who's being watched, and how

@theofficialdetail is special: live alerts go to #detail's-going-live,
post alerts go to #tik-tok-post, lives + posts, always @everyone.

Post alerts: the bot watches the profile's public video count; when it
goes up, it grabs the newest video's direct link from TikTok's public
embed page and posts that. First check after adding someone just records
the count (no alert for old videos).

Watch list lives in a do-not-delete bot message in #bot-commands
(the fridge note) so it survives restarts. Token from DISCORD_TOKEN.
"""

import asyncio
import json
import os
import re
import time
import urllib.request
from pathlib import Path

import discord
from discord.ext import tasks

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
HANDLES_PATH = BASE_DIR / "data" / "tiktok_handles.json"


def load_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path, data):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(data, indent=2), encoding="utf-8")


CONFIG = load_json(CONFIG_PATH, {})
GUILD_NAME = CONFIG.get("guild_name", "Detail's Wash & Talk")
COMMANDS_CHANNEL_ENDSWITH = CONFIG.get("commands_channel_endswith", "bot-commands")
STAFF_ROLE_NAME = CONFIG.get("staff_role_name", "Mod")
SPECIAL_HANDLE = CONFIG.get("special_handle", "theofficialdetail").lower()
SPECIAL_CHANNEL_CONTAINS = CONFIG.get("special_channel_contains", "going-live")
SPECIAL_POST_CHANNEL_ENDSWITH = CONFIG.get(
    "special_post_channel_endswith", "tik-tok-post")
DEFAULT_CHANNEL_ENDSWITH = CONFIG.get("default_channel_endswith", "self-promo")
LIVE_POLL_SECONDS = int(CONFIG.get("live_poll_seconds", 60))
POST_POLL_SECONDS = int(CONFIG.get("post_poll_seconds", 300))

intents = discord.Intents.default()
intents.members = True
intents.message_content = True
bot = discord.Client(intents=intents)

# handles: {discord_user_id: {"handle": str, "posts": bool, "ping": bool,
#                             "video_count": int|None}}
handles = load_json(HANDLES_PATH, {})
live_now = set()
last_alert_at = {}
offline_streak = {}
ALERT_COOLDOWN_SECONDS = 1800


def entry_mode(entry):
    """(posts, ping, special) for a watch entry; special forces both on."""
    handle = entry["handle"].lower()
    if handle == SPECIAL_HANDLE:
        return True, True, True
    return bool(entry.get("posts")), bool(entry.get("ping")), False


def find_channel(guild, endswith=None, contains=None):
    for ch in guild.text_channels:
        name = ch.name.lower().replace(" ", "-").replace("_", "-")
        if endswith and name.endswith(endswith):
            return ch
        if contains and contains in name:
            return ch
    return None


def alert_channel(guild, entry, kind="live"):
    _, _, special = entry_mode(entry)
    if special:
        if kind == "post":
            channel = find_channel(
                guild, endswith=SPECIAL_POST_CHANNEL_ENDSWITH)
            if channel is not None:
                return channel
            print(f"[tiktok] #{SPECIAL_POST_CHANNEL_ENDSWITH} not found; "
                  "falling back to the going-live channel for post alert")
        return find_channel(guild, contains=SPECIAL_CHANNEL_CONTAINS)
    return find_channel(guild, endswith=DEFAULT_CHANNEL_ENDSWITH)


def _norm(name):
    return name.replace("\u2019", "'").lower()



# --- Discord 429 backoff (2026-12-31) ---
# Render free shares an egress IP; Discord global-rate-limits it, so all
# three bots get 429s untouched. On any 429, go quiet 30 min: no replies,
# no alerts, no poking Discord, instead of feeding the block.
DISCORD_COOLDOWN_UNTIL = 0.0

def _in_cooldown():
    return time.time() < DISCORD_COOLDOWN_UNTIL

def _note_429(where):
    global DISCORD_COOLDOWN_UNTIL
    DISCORD_COOLDOWN_UNTIL = time.time() + 1800
    print(f"[bot] Discord 429 in {where}; quiet for 30 minutes", flush=True)

@bot.event
async def on_error(event, *args, **kwargs):
    import sys
    exc = sys.exc_info()[1]
    if isinstance(exc, discord.HTTPException) and exc.status == 429:
        _note_429(event)
        return
    raise exc

@bot.event
async def on_ready():
    print(f"[bot] logged in as {bot.user} ({bot.user.id})", flush=True)
    for guild in bot.guilds:
        print(f"[bot] in server: {guild.name} ({guild.id})", flush=True)
        if not GUILD_NAME or _norm(guild.name) == _norm(GUILD_NAME):
            await load_handles_from_discord(guild)
            await ensure_commands_post(guild)
    if not live_watch_loop.is_running():
        live_watch_loop.start()
    if not post_watch_loop.is_running():
        post_watch_loop.start()


# ------------------------------------------------- persistent watch list ----
HANDLES_MARKER = "PINGY_DETAIL_HANDLES_DO_NOT_DELETE"
_handles_msg_id = None


def _handles_note_text():
    return ("📌 **Pingy Detail watch list** (the bot reads this on startup — "
            "don't delete this message)\n"
            f"`{HANDLES_MARKER}`\n```json\n{json.dumps(handles)}\n```")


async def _find_handles_message(guild):
    global _handles_msg_id
    channel = find_channel(guild, endswith=COMMANDS_CHANNEL_ENDSWITH)
    if channel is None:
        return None, None
    if _handles_msg_id:
        try:
            return channel, await channel.fetch_message(_handles_msg_id)
        except Exception:
            _handles_msg_id = None
    async for msg in channel.history(limit=50):
        if msg.author == bot.user and HANDLES_MARKER in msg.content:
            _handles_msg_id = msg.id
            return channel, msg
    return channel, None


async def load_handles_from_discord(guild):
    try:
        channel, msg = await _find_handles_message(guild)
        if msg is None:
            if handles:
                await save_handles_to_discord(guild)
            return
        m = re.search(r"```json\s*(\{.*?\})\s*```", msg.content, re.S)
        if m:
            stored = json.loads(m.group(1))
            if isinstance(stored, dict):
                handles.update({str(k): v for k, v in stored.items()
                                if isinstance(v, dict) and v.get("handle")})
                save_json(HANDLES_PATH, handles)
                print(f"[tiktok] loaded {len(handles)} handle(s) from Discord note")
    except Exception as e:
        print(f"[tiktok] could not load handles from Discord: {e}")


async def save_handles_to_discord(guild):
    global _handles_msg_id
    try:
        channel, msg = await _find_handles_message(guild)
        if channel is None:
            print("[tiktok] bot-commands channel not found; list kept in file only")
            return
        if msg is None:
            msg = await channel.send(_handles_note_text())
            _handles_msg_id = msg.id
            try:
                await msg.pin()
            except Exception:
                pass
        else:
            await msg.edit(content=_handles_note_text())
    except Exception as e:
        print(f"[tiktok] could not save handles to Discord: {e}")


def persist(guild=None):
    save_json(HANDLES_PATH, handles)
    if guild is not None:
        asyncio.create_task(save_handles_to_discord(guild))


# ------------------------------------------------------------ live checks ---
try:
    from TikTokLive import TikTokLiveClient
    TIKTOK_AVAILABLE = True
except Exception as e:
    print(f"[tiktok] TikTokLive not available ({e}); live alerts disabled")
    TIKTOK_AVAILABLE = False


def _make_tiktok_client(handle):
    proxy_keys = [k for k in os.environ if k.lower() == "no_proxy"]
    saved = {k: os.environ.pop(k) for k in proxy_keys}
    try:
        return TikTokLiveClient(unique_id=handle)
    finally:
        os.environ.update(saved)


async def check_handle_live(handle):
    if not TIKTOK_AVAILABLE:
        return None
    try:
        client = _make_tiktok_client(handle)
        is_live = client.is_live()
        if asyncio.iscoroutine(is_live):
            is_live = await is_live
        return bool(is_live)
    except Exception as e:
        print(f"[tiktok] live check failed for {handle}: {e}")
        return None


def get_guild():
    if GUILD_NAME:
        for guild in bot.guilds:
            if _norm(guild.name) == _norm(GUILD_NAME):
                return guild
        return None
    return bot.guilds[0] if bot.guilds else None


@tasks.loop(seconds=LIVE_POLL_SECONDS)
async def live_watch_loop():
    if _in_cooldown():
        return
    guild = get_guild()
    if guild is None or not handles:
        return
    for entry in list(handles.values()):
        handle = entry["handle"]
        _, ping, _ = entry_mode(entry)
        result = await check_handle_live(handle)
        if result is None:
            continue
        if result:
            offline_streak[handle] = 0
            if handle in live_now:
                continue
            if time.time() - last_alert_at.get(handle, 0) < ALERT_COOLDOWN_SECONDS:
                live_now.add(handle)
                continue
            channel = alert_channel(guild, entry)
            if channel is None:
                print(f"[tiktok] alert channel not found for {handle}")
                continue
            try:
                await channel.send(
                    f"{'@everyone ' if ping else ''}🚀 @{handle} is **LIVE on TikTok** right now — go tap the screen and share!\n"
                    f"https://www.tiktok.com/@{handle}/live",
                    allowed_mentions=discord.AllowedMentions(
                        everyone=ping, users=False, roles=False),
                )
                live_now.add(handle)
                last_alert_at[handle] = time.time()
                print(f"[tiktok] LIVE alert posted for {handle}")
            except Exception as e:
                print(f"[tiktok] failed to post live alert for {handle}: {e}")
        elif handle in live_now:
            offline_streak[handle] = offline_streak.get(handle, 0) + 1
            if offline_streak[handle] >= 18:  # ~9 min of not-live checks
                live_now.discard(handle)
                offline_streak[handle] = 0
                print(f"[tiktok] {handle} is no longer live")


# ------------------------------------------------------------ post checks ---
def fetch_video_count(handle):
    """Public video count from the profile page, or None if it fails."""
    req = urllib.request.Request(
        f"https://www.tiktok.com/@{handle}",
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                               "AppleWebKit/537.36 Chrome/120 Safari/537.36",
                 "Accept-Language": "en-US"})
    html = urllib.request.urlopen(req, timeout=15).read().decode("utf-8", "ignore")
    m = re.search(r'id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>',
                  html, re.S)
    if not m:
        return None
    data = json.loads(m.group(1))
    stats = (data["__DEFAULT_SCOPE__"]["webapp.user-detail"]
             ["userInfo"]["stats"])
    return int(stats["videoCount"])


def fetch_latest_video_url(handle):
    """Direct link to the newest video, via TikTok's public embed page.

    The profile page hides the video list, but the embed page lists recent
    videos (pinned ones first, so take the biggest ID = newest). Returns
    None if it fails; caller falls back to the profile link.
    """
    # TikTok sometimes 429s the embed page (seen 2026-12-29: today's post
    # alert fell back to the profile link). This only runs when a new post
    # is detected, so retrying a few times with a pause and a different
    # user-agent is cheap and keeps the direct link.
    user_agents = [
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 Chrome/131 Safari/537.36",
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1",
    ]
    for attempt in range(4):
        if attempt:
            time.sleep(2 * attempt)
        req = urllib.request.Request(
            f"https://www.tiktok.com/embed/@{handle}",
            headers={"User-Agent": user_agents[attempt % len(user_agents)],
                     "Accept-Language": "en-US"})
        try:
            html = urllib.request.urlopen(req, timeout=15).read().decode("utf-8", "ignore")
        except Exception as e:
            print(f"[tiktok] embed lookup attempt {attempt + 1} failed for {handle}: {e}")
            continue
        ids = re.findall(r"/video/(\d{15,})", html)
        if ids:
            newest = max(ids, key=int)
            return f"https://www.tiktok.com/@{handle}/video/{newest}"
        print(f"[tiktok] embed lookup attempt {attempt + 1} found no videos for {handle}")
    return None


@tasks.loop(seconds=POST_POLL_SECONDS)
async def post_watch_loop():
    if _in_cooldown():
        return
    guild = get_guild()
    if guild is None or not handles:
        return
    for entry in list(handles.values()):
        posts, ping, _ = entry_mode(entry)
        if not posts:
            continue
        handle = entry["handle"]
        try:
            count = await asyncio.to_thread(fetch_video_count, handle)
        except Exception as e:
            print(f"[tiktok] post check failed for {handle}: {e}")
            continue
        if count is None:
            continue
        old = entry.get("video_count")
        if old is None:
            entry["video_count"] = count  # baseline; no alert for old videos
            persist(guild)
            print(f"[tiktok] post baseline for {handle}: {count} videos")
            continue
        if count > old:
            channel = alert_channel(guild, entry, kind="post")
            if channel is None:
                print(f"[tiktok] alert channel not found for {handle}")
                continue
            try:
                link = None
                try:
                    link = await asyncio.to_thread(fetch_latest_video_url, handle)
                except Exception as e:
                    print(f"[tiktok] latest-video lookup failed for {handle}: {e}")
                await channel.send(
                    f"{'@everyone ' if ping else ''}🎬 @{handle} just posted a **new TikTok** — go show it some love!\n"
                    f"{link or f'https://www.tiktok.com/@{handle}'}",
                    allowed_mentions=discord.AllowedMentions(
                        everyone=ping, users=False, roles=False),
                )
                entry["video_count"] = count
                persist(guild)
                print(f"[tiktok] POST alert posted for {handle} ({old} -> {count})")
            except Exception as e:
                print(f"[tiktok] failed to post alert for {handle}: {e}")
        elif count != old:
            entry["video_count"] = count  # videos deleted; just resync
            persist(guild)


# ---------------------------------------------------------------- commands --
@bot.event
async def on_message(message):
    if message.author.bot:
        return
    if _in_cooldown():
        return
    content = message.content.strip()
    lower = content.lower()

    if lower.startswith("!addtiktok"):
        parts = content.split()
        if len(parts) < 2:
            await message.reply(
                "Usage: `!addtiktok @Handle` — add `posts` for lives + posts, "
                "`ping` for @everyone (example: `!addtiktok @Handle posts ping`)")
            return
        handle = parts[1].lstrip("@").strip()
        flags = {p.lower() for p in parts[2:]}
        entry = {"handle": handle, "posts": bool(flags & {"posts", "post"}),
                 "ping": "ping" in flags, "video_count": None}
        handles[str(message.author.id)] = entry
        persist(message.guild)
        posts, ping, special = entry_mode(entry)
        where = ("detail's-going-live for lives, "
                 f"{SPECIAL_POST_CHANNEL_ENDSWITH} for posts"
                 if special else DEFAULT_CHANNEL_ENDSWITH)
        what = "lives + posts" if posts else "lives"
        await message.reply(
            f"✅ Got it — watching **@{handle}** ({what}"
            f"{', @everyone ping' if ping else ', no ping'}) in #{where}.")
        print(f"[tiktok] registered {message.author} -> @{handle} "
              f"posts={posts} ping={ping}")

    elif lower.startswith("!removetiktok"):
        parts = content.split()
        if len(parts) == 2:
            target = parts[1].lstrip("@").strip().lower()
            member = message.author
            is_staff = bool(message.guild) and (
                member.id == message.guild.owner_id
                or member.guild_permissions.administrator
                or discord.utils.get(member.roles, name=STAFF_ROLE_NAME) is not None)
            removed = [uid for uid, e in handles.items()
                       if e["handle"].lower() == target]
            if removed and (is_staff or str(message.author.id) in removed):
                for uid in removed:
                    handles.pop(uid, None)
                live_now.discard(target)
                persist(message.guild)
                await message.reply(f"✅ Removed **@{target}** — not watching anymore.")
            elif removed:
                await message.reply(
                    "Only Mod can remove someone else's TikTok. "
                    "Use `!removetiktok` alone to remove your own.")
            else:
                await message.reply(f"**@{target}** isn't on the watch list.")
        elif handles.pop(str(message.author.id), None):
            persist(message.guild)
            await message.reply("✅ Removed — not watching your TikTok anymore.")
        else:
            await message.reply("You don't have a TikTok handle registered.")

    elif lower.startswith("!tiktoklist"):
        if not handles:
            await message.reply("Nobody's being watched yet. Use `!addtiktok @Handle`.")
            return
        lines = []
        for uid, entry in handles.items():
            posts, ping, special = entry_mode(entry)
            tags = []
            tags.append("lives + posts" if posts else "lives only")
            tags.append("@everyone" if ping else "quiet")
            if special:
                tags.append("#detail's-going-live")
            lines.append(f"• @{entry['handle']} — {', '.join(tags)}")
        await message.reply("**Watched TikToks:**\n" + "\n".join(lines))


COMMANDS_MARKER = "PINGY_DETAIL_COMMANDS"
COMMANDS_TEXT = (
    "🔔 **PINGY DETAIL COMMANDS**\n\n"
    "`!addtiktok @Handle` — lives only, quiet, #self-promo\n"
    "`!addtiktok @Handle posts` — lives + posts, quiet\n"
    "`!addtiktok @Handle ping` — lives, @everyone\n"
    "`!addtiktok @Handle posts ping` — lives + posts, @everyone\n"
    "`!removetiktok` — stop watching yours (Mod: `!removetiktok @Handle` removes anyone)\n"
    "`!tiktoklist` — see who's being watched\n\n"
    "📌 Don't delete the watch list message — that's his memory.\n"
    f"`{COMMANDS_MARKER}`"
)


async def ensure_commands_post(guild):
    try:
        channel = find_channel(guild, endswith=COMMANDS_CHANNEL_ENDSWITH)
        if channel is None:
            print("[commands] bot-commands channel not found or not visible")
            return
        async for msg in channel.history(limit=50):
            if msg.author == bot.user and COMMANDS_MARKER in msg.content:
                if msg.content != COMMANDS_TEXT:
                    await msg.edit(content=COMMANDS_TEXT)
                return
        await channel.send(COMMANDS_TEXT)
        print(f"[commands] posted commands list in #{channel.name}")
    except Exception as e:
        print(f"[commands] could not post commands list: {e}")



async def _loop_429_handler(exc):
    if isinstance(exc, discord.HTTPException) and exc.status == 429:
        _note_429('watch loop')
        return
    raise exc

@live_watch_loop.error
async def _live_watch_loop_error(exc):
    await _loop_429_handler(exc)

@post_watch_loop.error
async def _post_watch_loop_error(exc):
    await _loop_429_handler(exc)

# ------------------------------------------------------------- keep-alive ---
def _start_keep_alive():
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_HEAD(self):
            self.send_response(200)
            self.end_headers()

        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"Pingy Detail is running.")

        def log_message(self, *args):
            pass

    port = int(os.environ["PORT"])
    server = HTTPServer(("0.0.0.0", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"[keep-alive] listening on port {port}", flush=True)


def main():
    token = os.environ.get("DISCORD_TOKEN")
    if not token:
        raise SystemExit("DISCORD_TOKEN environment variable is not set.")
    if os.environ.get("PORT"):
        _start_keep_alive()
    try:
        bot.run(token)
    except discord.HTTPException as e:
        if e.status != 429:
            raise
        # Discord rate-limited the login (seen 2026-12-29/30 on Pingy:
        # last good login Dec 29 10:39 AM, then 429 at 8:16 PM and again
        # Dec 30 8:03 PM). Crashing here makes Render restart us and poke
        # Discord again, which keeps the block alive. Instead stay up
        # quietly (keep-alive still answers) for 30 minutes, then exit so
        # Render restarts us for one fresh try. Same fix as Strawberry.
        print("[bot] Discord 429 at login; waiting 30 minutes before exit "
              "so we stop poking it", flush=True)
        time.sleep(1800)
        raise SystemExit("Discord 429 cooldown done; restarting for one retry")


if __name__ == "__main__":
    main()
