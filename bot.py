import asyncio
import hashlib
import json
import os
import re
import time
import aiohttp
import discord
from discord import app_commands
from discord.ext import tasks
from dotenv import load_dotenv

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
SALT = os.getenv("KINGSHOT_SALT", "mN4!pQs6JrYwV9")
DEFAULT_KINGDOM_ID = os.getenv("DEFAULT_KINGDOM_ID", "2657")
API_URL = "https://kingshot-giftcode.centurygame.com/api/gift_code"
DATA_FILE = "data.json"

# Public sources to auto-search for new Kingshot codes
CODE_SOURCES = [
    "https://www.reddit.com/r/KingShot/new.json?limit=15",
    "https://kingshot.net/api/gift-codes",
]


# --- Storage Helpers ---
def load_data() -> dict:
    if os.path.exists(DATA_FILE):
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            # Ensure new keys exist if upgrading from an older data.json
            data.setdefault("players", {})
            data.setdefault("redeemed_codes", [])
            data.setdefault("report_channel_id", None)
            data.setdefault("register_channel_id", None)
            return data
    return {
        "players": {},
        "redeemed_codes": [],
        "report_channel_id": None,
        "register_channel_id": None,
    }


def save_data(data: dict) -> None:
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


# --- Kingshot API Helper ---
def sign_payload(cdk: str, fid: str, kid: str, timestamp: int) -> str:
    raw = f"cdk={cdk}&fid={fid}&kid={kid}&time={timestamp}{SALT}"
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


async def redeem_for_player(session: aiohttp.ClientSession, fid: str, kid: str, code: str) -> tuple[str, str]:
    timestamp = int(time.time())  # Unix seconds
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
            result = await resp.json()
            msg = result.get("msg", "UNKNOWN")
            err_code = result.get("err_code")

            if err_code == 20000 or msg == "SUCCESS":
                return "success", "Redeemed"
            if msg == "RECEIVED":
                return "already", "Already claimed"
            if msg in ("CDK NOT FOUND", "TIME ERROR", "USED"):
                return "fatal", msg
            if err_code == 40020 or msg == "USER INFO ERROR":
                return "error", f"Wrong Kingdom ID ({kid})"
            if err_code == 40019 or msg == "TOO FREQUENT":
                return "retry", "Rate limited"
            return "error", f"{msg} ({err_code})"
    except Exception as e:
        return "error", f"Network error: {e}"


# --- Auto-Search Helper ---
async def fetch_potential_codes(session: aiohttp.ClientSession) -> set[str]:
    found = set()
    headers = {"User-Agent": "KingshotAutoBot/1.0"}

    # 1. Check Reddit r/KingShot recent posts for gift code patterns
    try:
        async with session.get(CODE_SOURCES[0], headers=headers, timeout=15) as resp:
            if resp.status == 200:
                posts = (await resp.json()).get("data", {}).get("children", [])
                for post in posts:
                    pdata = post.get("data", {})
                    text = f"{pdata.get('title', '')} {pdata.get('selftext', '')}"
                    if any(k in text.lower() for k in ("gift code", "giftcode", "redeem", "new code")):
                        for match in re.findall(r"\b[A-Z0-9]{6,16}\b", text):
                            if not match.isdigit() and match not in {"KINGSHOT", "GIFTCODE", "REDEEM"}:
                                found.add(match)
    except Exception:
        pass

    # 2. Check Kingshot community JSON endpoint if reachable
    try:
        async with session.get(CODE_SOURCES[1], headers=headers, timeout=15) as resp:
            if resp.status == 200:
                body = await resp.json()
                items = body if isinstance(body, list) else body.get("codes", [])
                for item in items:
                    code_val = item if isinstance(item, str) else item.get("code", "")
                    if code_val and isinstance(code_val, str):
                        found.add(code_val.strip().upper())
    except Exception:
        pass

    return found


async def run_redemption_for_all(code: str) -> tuple[dict, str | None]:
    data = load_data()
    players = data.get("players", {})
    results = {"success": [], "already": [], "error": []}
    fatal_reason = None

    async with aiohttp.ClientSession() as session:
        for p in players.values():
            status, detail = await redeem_for_player(session, p["fid"], p["kid"], code)
            label = f"{p['name']} (`{p['fid']}`)"
            if status == "fatal":
                fatal_reason = detail
                break
            elif status == "success":
                results["success"].append(label)
            elif status == "already":
                results["already"].append(label)
            else:
                results["error"].append(f"{label} ({detail})")
            await asyncio.sleep(2.0)

    return results, fatal_reason


def build_summary_embed(code: str, results: dict) -> discord.Embed:
    embed = discord.Embed(
        title=f"Redemption Summary: `{code}`",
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
    return embed


# --- Discord Bot ---
class KingshotBot(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True  # Required to read posted IDs in chat
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        await self.tree.sync()
        auto_check_codes.start()


bot = KingshotBot()


@bot.event
async def on_ready():
    print(f"Logged in as {bot.user} — Auto-redeem & Chat ID listener active (Default Kingdom: {DEFAULT_KINGDOM_ID})")


@bot.event
async def on_message(message: discord.Message):
    # Ignore bot messages (including our own)
    if message.author.bot:
        return

    data = load_data()
    reg_channel_id = data.get("register_channel_id")

    # Only auto-register in the designated registration channel
    if not reg_channel_id or message.channel.id != reg_channel_id:
        return

    content = message.content.strip()
    if not content:
        return

    # Split by comma and ignore empty trailing segments
    raw_items = [item.strip() for item in content.split(",") if item.strip()]
    if not raw_items:
        return

    reply_lines = []
    updated = False

    for raw_id in raw_items:
        if not raw_id.isdigit():
            reply_lines.append(f"❌ `{raw_id}` — must be numbers only")
            continue

        if raw_id in data["players"]:
            reply_lines.append(f"✅ `{raw_id}` — already registered (Kingdom {data['players'][raw_id]['kid']})")
            continue

        # Save player keyed by FID so one user can register multiple IDs
        data["players"][raw_id] = {
            "name": message.author.display_name,
            "fid": raw_id,
            "kid": DEFAULT_KINGDOM_ID,
            "discord_id": str(message.author.id),
        }
        updated = True
        reply_lines.append(f"✅ `{raw_id}` — registered (Kingdom {DEFAULT_KINGDOM_ID})")

    if updated:
        save_data(data)

    if reply_lines:
        await message.reply("\n".join(reply_lines), mention_author=False)


@tasks.loop(hours=6)
async def auto_check_codes():
    await bot.wait_until_ready()
    data = load_data()
    if not data.get("players"):
        return

    async with aiohttp.ClientSession() as session:
        candidates = await fetch_potential_codes(session)

    already_seen = set(data.get("redeemed_codes", []))
    new_codes = [c for c in candidates if c not in already_seen]

    channel_id = data.get("report_channel_id")
    channel = bot.get_channel(channel_id) if channel_id else None

    for code in new_codes:
        results, fatal = await run_redemption_for_all(code)
        data["redeemed_codes"].append(code)
        save_data(data)

        if fatal is None and (results["success"] or results["already"]):
            if channel:
                await channel.send(
                    content=f"Found and auto-redeemed a new code: `{code}`",
                    embed=build_summary_embed(code, results),
                )


# --- Slash Commands ---
@bot.tree.command(name="setregchannel", description="Set this channel for automatic Player ID registration from chat")
@app_commands.checks.has_permissions(manage_channels=True)
async def set_reg_channel(interaction: discord.Interaction):
    data = load_data()
    data["register_channel_id"] = interaction.channel_id
    save_data(data)
    await interaction.response.send_message(
        f"Players can now post their ID (or comma-separated IDs) in {interaction.channel.mention} to auto-register for Kingdom `{DEFAULT_KINGDOM_ID}`!"
    )


@bot.tree.command(name="setchannel", description="Set this channel to receive auto-redeem reports")
@app_commands.checks.has_permissions(manage_channels=True)
async def set_channel(interaction: discord.Interaction):
    data = load_data()
    data["report_channel_id"] = interaction.channel_id
    save_data(data)
    await interaction.response.send_message(f"Auto-redeem reports will now be posted in {interaction.channel.mention}.")


@bot.tree.command(name="register", description=f"Register one or more comma-separated Kingshot IDs (Kingdom {DEFAULT_KINGDOM_ID})")
@app_commands.describe(
    player_ids="One or more numeric Player IDs separated by commas",
    kingdom_id=f"Your Kingdom number (defaults to {DEFAULT_KINGDOM_ID})",
)
async def register(
    interaction: discord.Interaction,
    player_ids: str,
    kingdom_id: str = DEFAULT_KINGDOM_ID,
):
    kid = kingdom_id.strip()
    if not kid.isdigit():
        await interaction.response.send_message("❌ Kingdom ID must be numbers only.", ephemeral=True)
        return

    raw_items = [item.strip() for item in player_ids.split(",") if item.strip()]
    if not raw_items:
        await interaction.response.send_message("❌ Please provide at least one Player ID.", ephemeral=True)
        return

    data = load_data()
    reply_lines = []
    updated = False

    for fid in raw_items:
        if not fid.isdigit():
            reply_lines.append(f"❌ `{fid}` — must be numbers only")
            continue

        if fid in data["players"]:
            reply_lines.append(f"✅ `{fid}` — already registered (Kingdom {data['players'][fid]['kid']})")
            continue

        data["players"][fid] = {
            "name": interaction.user.display_name,
            "fid": fid,
            "kid": kid,
            "discord_id": str(interaction.user.id),
        }
        updated = True
        reply_lines.append(f"✅ `{fid}` — registered (Kingdom {kid})")

    if updated:
        save_data(data)

    await interaction.response.send_message("\n".join(reply_lines), ephemeral=True)


@bot.tree.command(name="unregister", description="Remove a Kingshot Player ID from auto-redeem")
@app_commands.describe(player_id="The Player ID (FID) to remove")
async def unregister(interaction: discord.Interaction, player_id: str):
    fid = player_id.strip()
    data = load_data()
    if fid not in data["players"]:
        await interaction.response.send_message(f"❌ `{fid}` is not registered.", ephemeral=True)
        return

    del data["players"][fid]
    save_data(data)
    await interaction.response.send_message(f"✅ Removed `{fid}` from auto-redeem.", ephemeral=True)


@bot.tree.command(name="players", description="List all registered Kingshot players")
async def list_players(interaction: discord.Interaction):
    players = load_data().get("players", {})
    if not players:
        await interaction.response.send_message("No players registered yet. Post your ID in the registration channel or use `/register`!")
        return
    lines = [f"• **{p['name']}** — ID: `{p['fid']}` | K: `{p['kid']}`" for p in players.values()]
    embed = discord.Embed(
        title=f"Registered Players ({len(players)})",
        description="\n".join(lines[:40]),
        color=discord.Color.blue(),
    )
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="redeem", description="Manually redeem a Kingshot gift code for everyone")
@app_commands.describe(code="The gift code to redeem")
async def redeem(interaction: discord.Interaction, code: str):
    data = load_data()
    if not data.get("players"):
        await interaction.response.send_message("No players registered yet!", ephemeral=True)
        return

    await interaction.response.defer(thinking=True)
    clean_code = code.strip().upper()
    results, fatal = await run_redemption_for_all(clean_code)

    if fatal:
        await interaction.followup.send(f"Stopped redeeming `{clean_code}`: **{fatal}**")
        return

    if clean_code not in data["redeemed_codes"]:
        data["redeemed_codes"].append(clean_code)
        save_data(data)

    await interaction.followup.send(embed=build_summary_embed(clean_code, results))


if __name__ == "__main__":
    if not TOKEN:
        raise ValueError("Missing DISCORD_TOKEN environment variable!")
    bot.run(TOKEN)
