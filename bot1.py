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

