"""
Works out clan hiscores for a Wise Old Man group. No Discord code lives here, see HiscoresCog.

Each refresh uses one API request for the member list, one for everyone's stats, and one for
each player newly tied at 200M XP (to find out who got there first). Those dates are cached.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple
from urllib.parse import quote

import aiohttp

logger = logging.getLogger(__name__)

BASE_URL = "https://api.wiseoldman.net/v2"
MAX_ATTEMPTS = 3
MAX_RETRY_WAIT = 90  # seconds; give up rather than wait longer than this

# Keeps the longest table (PvM) inside Discord's 4,000 character limit even if several players tie
MAX_PLAYER_WIDTH = 22

MAX_SKILL_XP = 200_000_000

# WOM section -> the field holding the number we rank by
VALUE_FIELDS = {
    "skills": "experience",
    "bosses": "kills",
    "activities": "score",
    "computed": "value",
}

# Group ironmen count as mains, because WOM lists them as regular accounts
IRON_TYPES = {"ironman", "hardcore", "ultimate"}

RAIDS = {
    "chambers_of_xeric", "chambers_of_xeric_challenge_mode",
    "theatre_of_blood", "theatre_of_blood_hard_mode",
    "tombs_of_amascut", "tombs_of_amascut_expert",
    "the_fractured_archive",
}

# WOM files these under "bosses", but they are really skilling content
SKILLING_BOSSES = {"tempoross", "wintertodt", "zalcano"}

# Category -> (first column heading, value column heading), in output order
CATEGORIES = {
    "Summary": ("Metric", "Total"),
    "Skilling": ("Skill", "XP"),
    "Raids": ("Raid", "KC"),
    "PvM": ("Boss", "KC"),
    "Clues": ("Tier", "Completed"),
    "Minigames": ("Activity", "Score / KC"),
}

# Only names that don't come out right from "some_metric" -> "Some Metric"
DISPLAY_NAMES = {
    "overall": "Total XP",
    "ehp": "EHP",
    "ehb": "EHB",
    "collections_logged": "Collection Log Slots",
    "total_boss_kills": "Total Boss Kills",
    "total_raids": "Total Raids",
    "total_clues": "Total Clues",
    "200m_skills": "200M Skills",
    "calvarion": "Calvar'ion",
    "chambers_of_xeric": "Chambers of Xeric",
    "chambers_of_xeric_challenge_mode": "Chambers of Xeric (CM)",
    "theatre_of_blood": "Theatre of Blood",
    "theatre_of_blood_hard_mode": "Theatre of Blood (HM)",
    "tombs_of_amascut": "Tombs of Amascut",
    "tombs_of_amascut_expert": "Tombs of Amascut (Expert)",
    "doom_of_mokhaiotl": "Doom of Mokhaiotl",
    "kreearra": "Kree'arra",
    "kril_tsutsaroth": "K'ril Tsutsaroth",
    "phosanis_nightmare": "Phosani's Nightmare",
    "tzkal_zuk": "TzKal-Zuk",
    "tztok_jad": "TzTok-Jad",
    "vetion": "Vet'ion",
    "clue_scrolls_all": "All Clues",
    "bounty_hunter_hunter": "Bounty Hunter (Hunter)",
    "bounty_hunter_rogue": "Bounty Hunter (Rogue)",
    "pvp_arena": "PvP Arena",
    "guardians_of_the_rift": "Guardians of the Rift",
}


class WOMError(Exception):
    """A WOM request failed in a way worth showing to the user."""


# ----------------------------- FETCHING -----------------------------
def build_headers() -> dict[str, str]:
    headers = {"User-Agent": "FluxBot"}
    api_key = os.getenv("WOM_API_KEY")
    if api_key:
        headers["x-api-key"] = api_key
    return headers


async def fetch_json(session: aiohttp.ClientSession, endpoint: str):
    for attempt in range(1, MAX_ATTEMPTS + 1):
        async with session.get(f"{BASE_URL}{endpoint}") as response:
            if response.status == 200:
                return await response.json()

            body = (await response.text())[:300]
            retryable = response.status == 429 or response.status >= 500
            try:
                wait = int(response.headers.get("Retry-After", ""))
            except ValueError:
                wait = 5 * attempt

        if not retryable or attempt == MAX_ATTEMPTS or wait > MAX_RETRY_WAIT:
            raise WOMError(f"{endpoint} returned HTTP {response.status}: {body}")

        logger.warning(f"[Clan Hiscores] HTTP {response.status} from WOM, retrying in {wait}s...")
        await asyncio.sleep(wait)


async def fetch_group(session: aiohttp.ClientSession, group_id: int) -> tuple[dict, list[dict]]:
    """Returns (group details including memberships, stats for every tracked member)."""
    group = await fetch_json(session, f"/groups/{group_id}")
    stats = await fetch_json(session, f"/groups/{group_id}/bulk-hiscores")
    return group, stats


# ----------------------------- RANKING -----------------------------
def split_pages(stats: list[dict]) -> dict[str, list[dict]]:
    """Returns {"Overall": everyone, "Mains": [...], "Ironmen": [...]}."""
    pages: dict[str, list[dict]] = {"Overall": stats, "Mains": [], "Ironmen": []}
    for entry in stats:
        pages["Ironmen" if entry["player"]["type"] in IRON_TYPES else "Mains"].append(entry)
    return pages


def categorize(section: str, metric: str) -> str:
    if metric in ("overall", "collections_logged") or section == "computed":
        return "Summary"
    if section == "skills":
        return "Skilling"
    if metric in RAIDS:
        return "Raids"
    if metric in SKILLING_BOSSES:
        return "Minigames"
    if section == "bosses":
        return "PvM"
    if metric.startswith("clue_scrolls_"):
        return "Clues"
    return "Minigames"


def display_name(metric: str) -> str:
    if metric in DISPLAY_NAMES:
        return DISPLAY_NAMES[metric]
    return metric.removeprefix("clue_scrolls_").replace("_", " ").title()


def build_totals(sections: dict[str, dict]) -> dict[str, int]:
    """One player's extra Summary rows. Total Boss Kills leaves out raids and skilling bosses."""
    totals = {"total_boss_kills": 0, "total_raids": 0}
    for boss, data in sections["bosses"].items():
        if boss in SKILLING_BOSSES:
            continue
        # Unranked bosses are -1, which must not be subtracted from the total
        totals["total_raids" if boss in RAIDS else "total_boss_kills"] += max(data["kills"], 0)

    totals["total_clues"] = sections["activities"]["clue_scrolls_all"]["score"]
    totals["200m_skills"] = sum(
        data["experience"] >= MAX_SKILL_XP
        for skill, data in sections["skills"].items() if skill != "overall"
    )
    return totals


def build_hiscores(stats: list[dict]) -> dict[str, dict[str, tuple[list[str], float]]]:
    """
    Returns {category: {metric: (leaders, value)}}. There is more than one leader on a tie,
    and none if nobody is ranked.

    Metrics are read from the response, so new bosses/skills show up without code changes.
    """
    leaders: dict[str, dict[str, tuple[list[str], float]]] = {c: {} for c in CATEGORIES}

    def submit(category: str, metric: str, player: str, value: float) -> None:
        names, best = leaders[category].setdefault(metric, ([], 0))
        # WOM uses -1 for "not on the hiscores", which never beats the starting 0
        if value > best:
            leaders[category][metric] = ([player], value)
        elif value == best and value > 0:
            names.append(player)

    for entry in stats:
        player = entry["player"]["displayName"]
        sections = entry["data"]["data"]
        for section, field in VALUE_FIELDS.items():
            for metric, data in sections.get(section, {}).items():
                submit(categorize(section, metric), metric, player, data[field])
        for metric, amount in build_totals(sections).items():
            submit("Summary", metric, player, amount)

    return leaders


# ----------------------------- 200M TIEBREAK -----------------------------
class Finish(NamedTuple):
    """When a player reached 200M, as the range of time it must have happened in."""
    player: str
    earliest: datetime
    latest: datetime
    note: str


BEGINNING = datetime.min.replace(tzinfo=timezone.utc)
END = datetime.max.replace(tzinfo=timezone.utc)


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def load_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError:
        logger.error(f"[Clan Hiscores] {path} is unreadable, starting it again")
        return {}


def save_json(path: Path, data: dict) -> None:
    """Writes to a temporary file first, so a crash can't leave a half-written one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(data, indent=4), encoding="utf-8")
    temporary.replace(path)


async def fetch_200m_dates(session: aiohttp.ClientSession, player: dict) -> dict[str, dict]:
    username = quote(player["username"], safe="")
    achievements = await fetch_json(session, f"/players/{username}/achievements")
    return {
        a["metric"]: {"createdAt": a["createdAt"], "accuracy": a.get("accuracy")}
        for a in achievements
        if a["threshold"] == MAX_SKILL_XP and a["metric"] != "overall"
    }


def get_finish(player: dict, achievement: dict | None) -> Finish:
    name = player["displayName"]
    if achievement is None:
        return Finish(name, BEGINNING, END, "no date on WOM")

    reached = parse_time(achievement["createdAt"])
    if reached.year <= 1970:
        # WOM's "unknown date": they already had 200M when WOM first tracked them
        registered = parse_time(player["registeredAt"])
        return Finish(name, BEGINNING, registered, f"before WOM tracking began on {registered:%d %b %Y}")

    # WOM only sees 200M at the next update; "accuracy" is the gap since the one before, in ms
    margin = timedelta(milliseconds=max(achievement.get("accuracy") or 0, 0))
    note = f"{reached:%d %b %Y}"
    if margin >= timedelta(days=1):
        note += f" (or up to {margin.days}d earlier)"
    return Finish(name, reached - margin, reached, note)


def possible_firsts(finishes: list[Finish]) -> list[str]:
    """Everyone who can't be ruled out as first. One name means a definite winner."""
    return [f.player for f in finishes if not any(other.latest < f.earliest for other in finishes)]


async def break_200m_ties(session: aiohttp.ClientSession, stats: list[dict], hiscores: dict,
                          cache_path: Path) -> None:
    """Narrows 200M ties in place, down to whoever got there first."""
    players = {e["player"]["displayName"]: e["player"] for e in stats}
    ties = {
        metric: names
        for metric, (names, value) in hiscores["Skilling"].items()
        if value == MAX_SKILL_XP and len(names) > 1
    }

    # {player id: {metric: {"createdAt", "accuracy"}}}. Ids survive in-game name changes.
    cache = load_json(cache_path)
    needed: dict[str, set[str]] = {}
    for metric, names in ties.items():
        for name in names:
            needed.setdefault(name, set()).add(metric)

    changed = False
    for name, metrics in needed.items():
        player_id = str(players[name]["id"])
        if metrics <= cache.get(player_id, {}).keys():
            continue
        try:
            cache[player_id] = await fetch_200m_dates(session, players[name])
            changed = True
        except WOMError as error:
            logger.warning(f"[Clan Hiscores] Couldn't get 200M dates for {name}: {error}")
    if changed:
        save_json(cache_path, cache)

    for metric, names in ties.items():
        finishes = [
            get_finish(players[name], cache.get(str(players[name]["id"]), {}).get(metric)) for name in names
        ]
        firsts = possible_firsts(finishes)
        hiscores["Skilling"][metric] = (firsts, MAX_SKILL_XP)

        dates = "; ".join(f"{f.player}: {f.note}" for f in sorted(finishes, key=lambda f: f.latest))
        logger.info(f"[Clan Hiscores] 200M {display_name(metric)}, first: {', '.join(firsts)} ({dates})")


# ----------------------------- OUTPUT -----------------------------
def format_value(value: float) -> str:
    return f"{value:,.1f}" if isinstance(value, float) else f"{value:,}"


def render_table(category: str, metrics: dict[str, tuple[list[str], float]]) -> str:
    """A plain-text table that lines up in a Discord code block."""
    metric_heading, value_heading = CATEGORIES[category]
    rows = [(metric_heading, "Player", value_heading)]
    for metric, (names, value) in metrics.items():
        players = ", ".join(sorted(names, key=str.lower)) or "-"
        if len(players) > MAX_PLAYER_WIDTH:
            players = players[:MAX_PLAYER_WIDTH - 3] + "..."
        rows.append((display_name(metric), players, format_value(value) if names else "-"))

    w1, w2, w3 = (max(len(row[i]) for row in rows) for i in range(3))
    lines = [f"{row[0]:<{w1}}  {row[1]:<{w2}}  {row[2]:>{w3}}" for row in rows]
    lines.insert(1, "-" * (w1 + w2 + w3 + 4))
    return "\n".join(lines)


async def get_clan_hiscores(session: aiohttp.ClientSession, group_id: int, cache_path: Path) -> dict:
    """
    Returns {"group_name", "member_count", "updated_at", "pages": {page: {category: table}}}.
    Everything in it can be saved as JSON.
    """
    group, stats = await fetch_group(session, group_id)

    pages = {}
    for page, entries in split_pages(stats).items():
        hiscores = build_hiscores(entries)
        await break_200m_ties(session, entries, hiscores, cache_path)
        pages[page] = {category: render_table(category, metrics) for category, metrics in hiscores.items()}

    return {
        "group_name": group["name"],
        "member_count": len(group["memberships"]),
        "updated_at": int(datetime.now(timezone.utc).timestamp()),
        "pages": pages,
    }