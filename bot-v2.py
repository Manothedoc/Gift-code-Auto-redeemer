import asyncio
import hashlib
import json
import os
import re
import time
import aiohttp
import discord
from bs4 import BeautifulSoup
from discord import app_commands
from discord.ext import tasks
from dotenv import load_dotenv

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
SALT = os.getenv("KINGSHOT_SALT", "mN4!pQs6JrYwV9")
ANNOUNCE_CHANNEL_ID = int(os.getenv("ANNOUNCE_CHANNEL_ID", "0"))
CHECK_INTERVAL_MINUTES = int(os.getenv("CHECK_INTERVAL_MINUTES", "60"))
DEFAULT_KINGDOM_ID = os.getenv("DEFAULT_KINGDOM_ID", "2657")

# Batch rate-limit settings
BATCH_SIZE = int(os.getenv("BATCH_SIZE", "5"))
BATCH_PAUSE_SECONDS = int(os.getenv("BATCH_PAUSE_SECONDS", "30"))

API_URL = "https://kingshot-giftcode.centurygame.com/api/gift_code"
CODE_SOURCE_URL = "https://kingshotwiki.com/giftcodes-2/"

PLAYERS_FILE = "players.json"
SEEN_CODES_FILE = "seen_codes.json"
ACTIVE_CODES_FILE = "active_codes.json"


# --- Storage Helpers ---
def load_json(path: str, default):
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    return default


def save_json(path: str, data) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def load_players() -> dict:
    raw = load_json(PLAYERS_FILE, {})
    # Handles the combined format: {"players": {...}, "redeemed_codes": [...], ...}
    if isinstance(raw, dict) and isinstance(raw.get("players"), dict):
        return raw["players"]
    return raw if isinstance(raw, dict) else {}


def save_players(players: dict) -> None:
    raw = load_json(PLAYERS_FILE, {})
    if isinstance(raw, dict) and isinstance(raw.get("players"), dict):
        raw["players"] = players
        save_json(PLAYERS_FILE, raw)
    else:
        save_json(PLAYERS_FILE, players)


def normalize_player(key: str, entry) -> tuple[str, str, str]:
    """Reads a player entry regardless of old vs new JSON structure."""
    if isinstance(entry, dict):
        fid = str(entry.get("fid") or entry.get("player_id") or entry.get("id") or "").strip()
        kid = str(entry.get("kid") or entry.get("kingdom_id") or DEFAULT_KINGDOM_ID).strip()
        name = entry.get("name") or entry.get("nickname") or entry.get("display_name") or f"Player {fid or key}"
        return name, fid, kid
    fid = str(entry).strip()
    return f"Player {fid}", fid, DEFAULT_KINGDOM_ID


def add_to_active_codes(code: str) -> bool:
    code = code.strip()
    active_codes: list[str] = load_json(ACTIVE_CODES_FILE, [])
    if code not in active_codes:
        active_codes.append(code)
        save_json(ACTIVE_CODES_FILE, active_codes)
        return True
    return False


def remove_from_active_codes(code: str) -> bool:
    code = code.strip()
    active_codes: list[str] = load_json(ACTIVE_CODES_FILE, [])
    if code in active_codes:
        active_codes.remove(code)
        save_json(ACTIVE_CODES_FILE, active_codes)
        return True
    return False


# --- Code Scraper Helper ---
async def fetch_active_codes(session: aiohttp.ClientSession) -> list[str]:
    """Fetches active Kingshot gift codes from kingshotwiki.com."""
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        )
    }
    try:
        async with session.get(CODE_SOURCE_URL, headers=headers, timeout=15) as resp:
            if resp.status != 200:
                print(f"[Scraper] HTTP {resp.status} from {CODE_SOURCE_URL}")
                return []
            html = await resp.text()
    except Exception as e:
        print(f"[Scraper] Failed to fetch codes: {e}")
        return []

    soup = BeautifulSoup(html, "html.parser")
    text = soup.get_text("\n")

    active_section = text
    start_match = re.search(r"Active Codes\s*:?", text, re.IGNORECASE)
    if start_match:
        active_section = text[start_match.end():]
    end_match = re.search(r"(How to Redeem|Expired Codes)", active_section, re.IGNORECASE)
    if end_match:
        active_section = active_section[:end_match.start()]

    raw_matches = re.findall(r"\b[A-Z0-9]{5,20}\b", active_section)
    ignore = {"COPY", "ACTIVE", "CODES", "REDEEM", "REWARDS", "KINGSHOT", "GIFTCODE"}
    codes = []
    for c in raw_matches:
        if c not in ignore and c not in codes:
            codes.append(c)
    return codes


# --- Kingshot API Helper ---
def sign_payload(cdk: str, fid: str, kid: str, timestamp: int) -> str:
    raw = f"cdk={cdk}&fid={fid}&kid={kid}&time={timestamp}{SALT}"
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


async def redeem_for_player(session: aiohttp.ClientSession, fid: str, kid: str, code: str) -> tuple[str, str]:
    timestamp = int(time.time())
    cdk = code.strip()
    payload = {
        "fid": str(fid),
        "kid": str(kid),
        "cdk": cdk,
        "time": timestamp,
        "sign": sign_payload(cdk, str(fid), str(kid), timestamp),
    }
    headers = {
        "Content-Type": "application/json",
        "Origin": "https://ks-giftcode.centurygame.com",
        "Referer": "https://ks-giftcode.centurygame.com/",
    }

    try:
        async with session.post(API_URL, json=payload, headers=headers, timeout=15) as resp:
            data = await resp.json()
            msg = data.get("msg", "UNKNOWN RESPONSE")
            err_code = data.get("err_code")

            if err_code == 20000 or msg == "SUCCESS":
                return "success", "Redeemed"
            elif msg == "RECEIVED":
                return "already", "Already claimed"
            elif msg == "CDK NOT FOUND":
                return "fatal", "Invalid code (CDK NOT FOUND)"
            elif msg == "TIME ERROR":
                return "fatal", "Code expired (TIME ERROR)"
            elif msg == "USED":
                return "fatal", "Code limit reached (USED)"
            elif err_code == 40020 or msg == "USER INFO ERROR":
                return "error", "Wrong Kingdom ID for this Player ID"
            elif err_code == 40019 or msg == "TOO FREQUENT":
                return "retry", "Rate limited"
            else:
                return "error", f"{msg} (code {err_code})"
    except Exception as e:
        return "error", f"Request failed: {e}"


async def process_code_for_all(session: aiohttp.ClientSession, code: str) -> tuple[discord.Embed | None, str | None]:
    players = load_players()
    if not players:
        return None, "No players registered."

    results = {"success": [], "already": [], "error": []}
    fatal_reason = None

    player_items = list(players.items())
    total_players = len(player_items)
    processed_in_batch = 0

    for idx, (key, raw) in enumerate(player_items, start=1):
        name, fid, kid = normalize_player(key, raw)
        if not fid.isdigit():
            results["error"].append(f"{name} (Missing Player ID)")
            continue

        status, detail = await redeem_for_player(session, fid, kid, code)
        if status == "fatal":
            fatal_reason = detail
            remove_from_active_codes(code)
            break
        elif status == "success":
            results["success"].append(name)
        elif status == "already":
            results["already"].append(name)
        else:
            results["error"].append(f"{name} ({detail})")

        processed_in_batch += 1

        # Only wait if there are more players left to redeem
        if idx < total_players:
            if processed_in_batch >= BATCH_SIZE:
                print(
                    f"[Redeem] Completed batch of {BATCH_SIZE} for `{code}` "
                    f"({idx}/{total_players}). Pausing {BATCH_PAUSE_SECONDS}s..."
                )
                processed_in_batch = 0
                await asyncio.sleep(BATCH_PAUSE_SECONDS)
            else:
                await asyncio.sleep(1.5)

    if fatal_reason:
        return None, fatal_reason

    add_to_active_codes(code)

    embed = discord.Embed(
        title=f"Auto-Redeem Summary: `{code}`",
        color=discord.Color.green() if not results["error"] else discord.Color.orange(),
    )
    embed.add_field(
        name=f"Redeemed ({len(results['success'])})",
        value=", ".join(results["success"]) if results["success"] else "None",
        inline=False,
    )
    embed.add_field(
        name=f"Already Claimed ({len(results['already'])})",
        value=", ".join(results["already"]) if results["already"] else "None",
        inline=False,
    )
    if results["error"]:
        embed.add_field(
            name=f"Issues ({len(results['error'])})",
            value="\n".join(results["error"])[:1024],
            inline=False,
        )
    return embed, None


async def redeem_active_codes_for_new_player(fid: str, kid: str) -> dict:
    """Redeems all codes in active_codes.json for a single newly registered player."""
    active_codes: list[str] = load_json(ACTIVE_CODES_FILE, [])
    summary = {"success": [], "already": [], "pruned": [], "error": []}

    if not active_codes:
        return summary

    async with aiohttp.ClientSession() as session:
        for code in list(active_codes):
            status, detail = await redeem_for_player(session, fid, kid, code)
            if status == "success":
                summary["success"].append(code)
            elif status == "already":
                summary["already"].append(code)
            elif status == "fatal":
                remove_from_active_codes(code)
                summary["pruned"].append(f"{code} ({detail})")
            else:
                summary["error"].append(f"{code} ({detail})")

            await asyncio.sleep(1.5)

    return summary


# --- Discord Bot Setup ---
class KingshotBot(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        await self.tree.sync()
        auto_check_codes.start()


bot = KingshotBot()


@bot.event
async def on_ready():
    print(
        f"Logged in as {bot.user} — Checking for new codes every {CHECK_INTERVAL_MINUTES} min "
        f"(batches of {BATCH_SIZE}, {BATCH_PAUSE_SECONDS}s pause)."
    )


# --- Scheduled Background Task ---
@tasks.loop(minutes=CHECK_INTERVAL_MINUTES)
async def auto_check_codes():
    await bot.wait_until_ready()
    channel = bot.get_channel(ANNOUNCE_CHANNEL_ID) if ANNOUNCE_CHANNEL_ID else None

    seen_codes: list[str] = load_json(SEEN_CODES_FILE, [])
    async with aiohttp.ClientSession() as session:
        active_codes = await fetch_active_codes(session)
        new_codes = [c for c in active_codes if c not in seen_codes]

        if not new_codes:
            print("[Scheduler] No new gift codes found.")
            return

        print(f"[Scheduler] Found new code(s): {new_codes}")
        for code in new_codes:
            embed, fatal_reason = await process_code_for_all(session, code)
            seen_codes.append(code)
            save_json(SEEN_CODES_FILE, seen_codes)

            if channel:
                if fatal_reason:
                    await channel.send(f"Checked new code `{code}` — skipped: **{fatal_reason}**")
                elif embed:
                    await channel.send(content=f"New Kingshot gift code detected: `{code}`!", embed=embed)


# --- Player Registration Commands ---
@bot.tree.command(name="register", description="Register your Kingshot Player ID and auto-claim active gift codes")
@app_commands.describe(
    player_id="Your numeric Kingshot Player ID (FID)",
    kingdom_id=f"Your Kingdom number (defaults to {DEFAULT_KINGDOM_ID})",
)
async def register(interaction: discord.Interaction, player_id: str, kingdom_id: str | None = None):
    fid = player_id.strip()
    kid = (kingdom_id or DEFAULT_KINGDOM_ID).strip()

    if not fid.isdigit() or not kid.isdigit():
        await interaction.response.send_message(
            "Both Player ID and Kingdom ID must be numbers only.", ephemeral=True
        )
        return

    players = load_players()
    user_id = str(interaction.user.id)

    is_new_or_changed = True
    if user_id in players:
        _, existing_fid, existing_kid = normalize_player(user_id, players[user_id])
        is_new_or_changed = (existing_fid != fid or existing_kid != kid)

    players[user_id] = {
        "name": interaction.user.display_name,
        "fid": fid,
        "kid": kid,
    }
    save_players(players)

    await interaction.response.defer(ephemeral=True, thinking=True)

    active_codes = load_json(ACTIVE_CODES_FILE, [])
    if not is_new_or_changed or not active_codes:
        await interaction.followup.send(
            f"Registered **{interaction.user.display_name}** (ID: `{fid}`, Kingdom: `{kid}`).",
            ephemeral=True,
        )
        return

    summary = await redeem_active_codes_for_new_player(fid, kid)
    embed = discord.Embed(
        title=f"Registered {interaction.user.display_name}!",
        description=f"ID: `{fid}` | Kingdom: `{kid}`\nAuto-redeemed existing active codes:",
        color=discord.Color.green(),
    )
    embed.add_field(
        name=f"Redeemed ({len(summary['success'])})",
        value=", ".join(summary["success"]) if summary["success"] else "None",
        inline=False,
    )
    if summary["already"]:
        embed.add_field(
            name=f"Already Claimed ({len(summary['already'])})",
            value=", ".join(summary["already"]),
            inline=False,
        )
    if summary["pruned"]:
        embed.add_field(
            name=f"Expired/Removed ({len(summary['pruned'])})",
            value="\n".join(summary["pruned"])[:1024],
            inline=False,
        )
    if summary["error"]:
        embed.add_field(
            name=f"Issues ({len(summary['error'])})",
            value="\n".join(summary["error"])[:1024],
            inline=False,
        )

    await interaction.followup.send(embed=embed, ephemeral=True)


@bot.tree.command(name="unregister", description="Remove your Kingshot account from auto-redeem")
async def unregister(interaction: discord.Interaction):
    players = load_players()
    user_id = str(interaction.user.id)
    if user_id not in players:
        await interaction.response.send_message("You aren't currently registered.", ephemeral=True)
        return

    del players[user_id]
    save_players(players)
    await interaction.response.send_message("Your account has been removed.", ephemeral=True)


@bot.tree.command(name="players", description="Show registered players")
async def list_players(interaction: discord.Interaction):
    players = load_players()
    if not players:
        await interaction.response.send_message("No players registered yet. Use `/register` to add your ID!")
        return

    lines = []
    for key, raw in players.items():
        name, fid, kid = normalize_player(key, raw)
        lines.append(f"• **{name}** — ID: `{fid}` | K: `{kid}`")

    embed = discord.Embed(
        title=f"Registered Kingshot Players ({len(players)})",
        description="\n".join(lines[:40]),
        color=discord.Color.blue(),
    )
    await interaction.response.send_message(embed=embed)


# --- Manual Active Code Registry Commands ---
@bot.tree.command(name="addcode", description="Manually add a gift code to the active code registry")
@app_commands.describe(
    code="The active gift code to store (case-sensitive, e.g. SANTAHEARD)",
    redeem_now="Also redeem it immediately for all currently registered players? (default: True)",
)
async def addcode(interaction: discord.Interaction, code: str, redeem_now: bool = True):
    clean_code = code.strip()
    added = add_to_active_codes(clean_code)

    if not redeem_now:
        status = "Added to" if added else "Already in"
        await interaction.response.send_message(
            f"`{clean_code}` — **{status} the active code registry**. New registrants will auto-redeem it."
        )
        return

    await interaction.response.defer(thinking=True)
    async with aiohttp.ClientSession() as session:
        embed, fatal_reason = await process_code_for_all(session, clean_code)

    if fatal_reason:
        remove_from_active_codes(clean_code)
        await interaction.followup.send(
            f"`{clean_code}` failed validation (**{fatal_reason}**) and was not kept in the active registry."
        )
    elif embed:
        msg = (
            f"Added `{clean_code}` to the active registry and redeemed for registered players:"
            if added
            else f"`{clean_code}` was already in the registry — re-ran redemption:"
        )
        await interaction.followup.send(content=msg, embed=embed)


@bot.tree.command(name="removecode", description="Remove an expired or unwanted code from the active registry")
@app_commands.describe(code="The gift code to remove")
async def removecode(interaction: discord.Interaction, code: str):
    clean_code = code.strip()
    if remove_from_active_codes(clean_code):
        await interaction.response.send_message(f"Removed `{clean_code}` from the active code registry.")
    else:
        await interaction.response.send_message(f"`{clean_code}` was not found in the active registry.", ephemeral=True)


@bot.tree.command(name="codes", description="View all codes currently in the active registry")
async def list_codes(interaction: discord.Interaction):
    active_codes: list[str] = load_json(ACTIVE_CODES_FILE, [])
    if not active_codes:
        await interaction.response.send_message("The active code registry is currently empty. Use `/addcode` to add one.")
        return

    embed = discord.Embed(
        title=f"Active Gift Code Registry ({len(active_codes)})",
        description="\n".join(f"• `{c}`" for c in active_codes),
        color=discord.Color.gold(),
    )
    embed.set_footer(text="Newly registered players automatically redeem all codes listed here.")
    await interaction.response.send_message(embed=embed)


# --- Redemption & Sync Commands ---
@bot.tree.command(name="redeem", description="Manually redeem a Kingshot gift code for all registered players")
@app_commands.describe(code="The gift code to redeem (e.g. KS27TGS)")
async def redeem(interaction: discord.Interaction, code: str):
    await interaction.response.defer(thinking=True)
    async with aiohttp.ClientSession() as session:
        embed, fatal_reason = await process_code_for_all(session, code.strip())

    if fatal_reason:
        await interaction.followup.send(f"Stopped redeeming `{code}`: **{fatal_reason}**")
    else:
        await interaction.followup.send(embed=embed)


@bot.tree.command(name="checkcodes", description="Force an immediate check for new gift codes")
async def checkcodes(interaction: discord.Interaction):
    await interaction.response.defer(thinking=True)
    seen_codes: list[str] = load_json(SEEN_CODES_FILE, [])

    async with aiohttp.ClientSession() as session:
        active_codes = await fetch_active_codes(session)
        new_codes = [c for c in active_codes if c not in seen_codes]

        if not new_codes:
            await interaction.followup.send(
                f"No new codes found. Currently tracked: {', '.join(active_codes) or 'None'}"
            )
            return

        sent_any = False
        for code in new_codes:
            embed, fatal_reason = await process_code_for_all(session, code)
            seen_codes.append(code)
            save_json(SEEN_CODES_FILE, seen_codes)
            if fatal_reason:
                await interaction.followup.send(f"Skipped `{code}`: **{fatal_reason}**")
            elif embed:
                await interaction.followup.send(content=f"New code redeemed: `{code}`", embed=embed)
            sent_any = True

        if not sent_any:
            await interaction.followup.send("Done checking.")


if __name__ == "__main__":
    if not TOKEN:
        raise ValueError("Missing DISCORD_TOKEN in .env file!")
    bot.run(TOKEN)
