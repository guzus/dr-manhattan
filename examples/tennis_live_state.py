"""
Tennis Live State - market price vs live match state, side by side.

Discovers Polymarket tennis markets, polls the Live Tennis API for the
matching in-play matches, and prints the market's prices next to the live
scoreboard (sets, games, points, server, break point), highlighting
divergences between the market favorite and the scoreboard leader.

OBSERVE-ONLY: this example places no orders. A flagged divergence is a
prompt for a human to look, not a trade signal - a scoreboard lead is not
a win probability.

Vendor note: written by the Live Tennis API team (livetennisapi.com), so
judge accordingly. It uses the API's FREE keyed tier (live scores,
30 req/min, 100 req/day - get a key at https://livetennisapi.com/subscribe/free).
At the default 60s cadence the daily quota lasts about 100 minutes of
watching; pass --interval 900 for all-day, checked-every-15-minutes use.
"""

import argparse
import os
import re
import sys
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

import requests
from dotenv import load_dotenv

from dr_manhattan.base import create_exchange
from dr_manhattan.models import Market
from dr_manhattan.utils import setup_logger
from dr_manhattan.utils.logger import Colors

logger = setup_logger(__name__)

LIVETENNIS_BASE_URL = "https://api.livetennisapi.com/api/public/v1"
TENNIS_TAG_SLUG = "tennis"
MARKET_REFRESH_SECONDS = 600.0
MIN_POLL_SECONDS = 60.0  # free tier: 30 req/min, 100 req/day - do not poll faster


@dataclass
class LiveMatch:
    """One in-play match from the Live Tennis API."""

    id: int
    tournament: str
    tour: Optional[str]
    p1_name: str
    p2_name: str
    sets: List[int]
    games: List[List[int]]
    points: List[Optional[str]]
    server: Optional[int]
    is_tiebreak: bool


@dataclass
class PairedMarket:
    """A Polymarket market matched to a live match, with outcome -> player side."""

    market: Market
    match: LiveMatch
    outcome_sides: Dict[str, int]  # outcome name -> 1 (p1) or 2 (p2)


# ---------------------------------------------------------------------------
# Live Tennis API
# ---------------------------------------------------------------------------


def fetch_live_matches(api_key: str, tour: Optional[str] = None) -> List[LiveMatch]:
    """One request per poll: the live listing already carries every score."""
    params: Dict[str, Any] = {"status": "live"}
    if tour:
        params["tour"] = tour

    response = requests.get(
        f"{LIVETENNIS_BASE_URL}/matches",
        params=params,
        headers={"X-API-Key": api_key},
        timeout=15,
    )
    if response.status_code == 429:
        raise RuntimeError("Live Tennis API rate limit hit (free tier: 30/min, 100/day)")
    response.raise_for_status()

    matches: List[LiveMatch] = []
    for row in response.json().get("data", []):
        players = row.get("players") or {}
        p1 = (players.get("p1") or {}).get("name")
        p2 = (players.get("p2") or {}).get("name")
        if not p1 or not p2:
            continue
        score = row.get("score") or {}
        matches.append(
            LiveMatch(
                id=row["id"],
                tournament=row.get("tournament", ""),
                tour=row.get("tour"),
                p1_name=p1,
                p2_name=p2,
                sets=score.get("sets") or [0, 0],
                games=score.get("games") or [[], []],
                points=score.get("points") or [None, None],
                server=score.get("server"),
                is_tiebreak=bool(score.get("is_tiebreak")),
            )
        )
    return matches


def is_break_point(match: LiveMatch) -> bool:
    """Break point, derived from the score: the receiver wins the game with the
    next point - receiver at AD, or receiver at 40 while the server is at
    0/15/30. Never during a tiebreak; False when server/points are unknown."""
    if match.is_tiebreak or match.server not in (1, 2):
        return False
    server_points = match.points[match.server - 1] if len(match.points) >= 2 else None
    receiver_points = match.points[2 - match.server] if len(match.points) >= 2 else None
    if server_points is None or receiver_points is None:
        return False
    if receiver_points == "AD":
        return True
    return receiver_points == "40" and server_points in ("0", "15", "30")


def scoreboard_leader(match: LiveMatch) -> Optional[int]:
    """Who is ahead on the scoreboard right now: 1, 2, or None when level.

    Sets first, then games in the current set. Deliberately naive - it knows
    nothing about serve order or momentum. That is the point: it is the
    ground-truth side of the comparison, not a model.
    """
    if len(match.sets) >= 2 and match.sets[0] != match.sets[1]:
        return 1 if match.sets[0] > match.sets[1] else 2
    games_p1 = match.games[0] if len(match.games) >= 1 else []
    games_p2 = match.games[1] if len(match.games) >= 2 else []
    if games_p1 and games_p2:
        current_p1, current_p2 = games_p1[-1], games_p2[-1]
        if current_p1 != current_p2:
            return 1 if current_p1 > current_p2 else 2
    return None


def score_summary(match: LiveMatch) -> str:
    sets = f"{match.sets[0]}-{match.sets[1]} sets" if len(match.sets) >= 2 else "score unknown"
    games = ""
    if len(match.games) >= 2 and match.games[0] and match.games[1]:
        games = " | " + " ".join(f"{g1}-{g2}" for g1, g2 in zip(match.games[0], match.games[1]))
    points = ""
    if len(match.points) >= 2 and match.points[0] is not None and match.points[1] is not None:
        label = "TB" if match.is_tiebreak else "pts"
        points = f" | {label} {match.points[0]}-{match.points[1]}"
    server = ""
    if match.server in (1, 2):
        server = f" | serving: {match.p1_name if match.server == 1 else match.p2_name}"
    return sets + games + points + server


# ---------------------------------------------------------------------------
# Polymarket discovery + pairing
# ---------------------------------------------------------------------------


def fetch_tennis_markets(exchange, limit: int) -> List[Market]:
    tag = exchange.get_tag_by_slug(TENNIS_TAG_SLUG)
    markets = exchange.search_markets(tag_id=int(tag.id), closed=False, limit=limit)
    logger.info(f"Polymarket: {len(markets)} open tennis markets (tag '{TENNIS_TAG_SLUG}')")
    return markets


def last_name(full_name: str) -> str:
    parts = [p for p in full_name.replace(".", " ").split() if len(p) > 2]
    return parts[-1].lower() if parts else full_name.lower()


def map_outcomes(market: Market, match: LiveMatch) -> Optional[Dict[str, int]]:
    """Map each market outcome to player 1 or 2, or None when it can't be done.

    Two shapes are handled: outcomes named after the players (moneyline), and
    Yes/No markets whose question names the subject player first
    ("Will X beat Y ...?" - Yes is X). Anything else is skipped, honestly.
    """
    surname_1, surname_2 = last_name(match.p1_name), last_name(match.p2_name)
    if surname_1 == surname_2:
        return None

    named: Dict[str, int] = {}
    for outcome in market.outcomes:
        outcome_lower = outcome.lower()
        hit_1, hit_2 = surname_1 in outcome_lower, surname_2 in outcome_lower
        if hit_1 != hit_2:
            named[outcome] = 1 if hit_1 else 2
    if len(named) == len(market.outcomes) and len(set(named.values())) == 2:
        return named

    if sorted(o.lower() for o in market.outcomes) == ["no", "yes"]:
        question = market.question.lower()
        pos_1, pos_2 = question.find(surname_1), question.find(surname_2)
        if pos_1 < 0 or pos_2 < 0 or pos_1 == pos_2:
            return None
        subject = 1 if pos_1 < pos_2 else 2
        yes = next(o for o in market.outcomes if o.lower() == "yes")
        no = next(o for o in market.outcomes if o.lower() == "no")
        return {yes: subject, no: 3 - subject}

    return None


def pair_markets(markets: List[Market], matches: List[LiveMatch]) -> List[PairedMarket]:
    paired: List[PairedMarket] = []
    for match in matches:
        surname_1, surname_2 = last_name(match.p1_name), last_name(match.p2_name)
        for market in markets:
            haystack = (market.question + " " + " ".join(market.outcomes)).lower()
            if surname_1 not in haystack or surname_2 not in haystack:
                continue
            sides = map_outcomes(market, match)
            if sides:
                paired.append(PairedMarket(market=market, match=match, outcome_sides=sides))
    return paired


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------


def market_favorite(paired: PairedMarket) -> Tuple[Optional[int], Optional[str], float]:
    """(player side, outcome name, price) of the highest-priced mapped outcome."""
    best: Tuple[Optional[int], Optional[str], float] = (None, None, 0.0)
    for outcome, side in paired.outcome_sides.items():
        price = paired.market.prices.get(outcome)
        if price is not None and price > best[2]:
            best = (side, outcome, price)
    return best


SET_WINNER_RE = re.compile(r"set\s+(\d)\s+winner", re.IGNORECASE)
DERIVATIVE_KEYWORDS = ("handicap", "o/u", "over", "under", "total", "games", "tiebreak", "aces")


def market_scope(question: str) -> Tuple[str, Optional[int]]:
    """What the market resolves on: ('set', n) for a Set N Winner market,
    ('other', None) for handicaps/totals (displayed but never compared), and
    ('match', None) for a plain match market."""
    found = SET_WINNER_RE.search(question)
    if found:
        return "set", int(found.group(1))
    lowered = question.lower()
    if any(keyword in lowered for keyword in DERIVATIVE_KEYWORDS):
        return "other", None
    return "match", None


def set_leader(match: LiveMatch, set_number: int) -> Tuple[Optional[int], bool]:
    """(who leads set N on games, is that set already over). The set is over
    when a later set has started; the final set drops out of the live listing
    with the match, so completion is not visible here."""
    index = set_number - 1
    games_p1 = match.games[0] if len(match.games) >= 1 else []
    games_p2 = match.games[1] if len(match.games) >= 2 else []
    if index >= len(games_p1) or index >= len(games_p2):
        return None, False
    decided = index < len(games_p1) - 1
    if games_p1[index] == games_p2[index]:
        return None, decided
    return (1 if games_p1[index] > games_p2[index] else 2), decided


def print_pair(paired: PairedMarket) -> bool:
    """Print one market/match pair. Returns True when a divergence was flagged."""
    match, market = paired.match, paired.market

    header = f"{match.p1_name} vs {match.p2_name}"
    logger.info(f"\n{Colors.bold(header)}  {Colors.gray(f'({match.tournament})')}")
    logger.info(f"  Live:   {Colors.yellow(score_summary(match))}")
    if is_break_point(match):
        logger.info(f"          {Colors.red('BREAK POINT')}")

    prices = " | ".join(
        f"{outcome}: {Colors.cyan(f'{market.prices.get(outcome, 0.0):.2f}')}"
        for outcome in market.outcomes
    )
    logger.info(f"  Market: {prices}  {Colors.gray(market.question[:70])}")

    favorite_side, favorite_outcome, favorite_price = market_favorite(paired)
    if favorite_side is None:
        return False

    scope, set_number = market_scope(market.question)
    if scope == "other":
        return False  # handicap/total markets: shown for context, not compared

    if scope == "set" and set_number is not None:
        leader, decided = set_leader(match, set_number)
        against = f"won set {set_number}" if decided else f"leads set {set_number} on games"
    else:
        leader, decided = scoreboard_leader(match), False
        against = "leads the scoreboard"

    if leader is None:
        return False

    if favorite_side != leader:
        leader_name = match.p1_name if leader == 1 else match.p2_name
        severity = "STALE QUOTE?" if decided else "DIVERGENCE"
        logger.info(
            f"  {Colors.red(severity)}: market favors "
            f"{Colors.magenta(str(favorite_outcome))} @ {favorite_price:.2f} "
            f"but {Colors.magenta(leader_name)} {against} - worth a look"
        )
        return True

    logger.info(f"  {Colors.green('aligned')}: market favorite also {against}")
    return False


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Tennis Live State - observe-only market vs match-state monitor"
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=60.0,
        help="Seconds between polls (default: 60; floor 60 - free-tier quota)",
    )
    parser.add_argument("--duration", type=int, default=None, help="Auto-stop after N minutes")
    parser.add_argument(
        "--limit", type=int, default=200, help="Max Polymarket tennis markets to scan"
    )
    parser.add_argument(
        "--tour",
        default=None,
        choices=["atp", "wta", "challenger", "itf", "juniors"],
        help="Only watch one tour (default: all)",
    )
    return parser.parse_args()


def main() -> int:
    load_dotenv()
    args = parse_args()

    api_key = os.getenv("LIVETENNIS_API_KEY")
    if not api_key:
        logger.error(
            "LIVETENNIS_API_KEY not set - free key (no card) at "
            "https://livetennisapi.com/subscribe/free"
        )
        return 1

    interval = max(args.interval, MIN_POLL_SECONDS)
    if interval > args.interval:
        logger.info(f"Interval raised to {interval:.0f}s (free-tier floor)")
    logger.info(
        f"\n{Colors.bold('Tennis Live State')} - observe-only, no orders\n"
        f"  Poll every {Colors.yellow(f'{interval:.0f}s')} "
        f"{Colors.gray('(free tier: 100 req/day = ~100 min at 60s; use --interval 900 for all-day)')}"
    )

    # Read-only: no wallet or API credentials needed for market discovery.
    exchange = create_exchange("polymarket", verbose=False, validate=False)
    markets = fetch_tennis_markets(exchange, args.limit)
    markets_fetched_at = time.time()

    started = time.time()
    while True:
        if time.time() - markets_fetched_at > MARKET_REFRESH_SECONDS:
            try:
                markets = fetch_tennis_markets(exchange, args.limit)
            except Exception as e:  # keep watching with the stale list
                logger.error(f"Market refresh failed: {e}")
            markets_fetched_at = time.time()

        try:
            matches = fetch_live_matches(api_key, args.tour)
        except Exception as e:
            logger.error(f"Live scores fetch failed: {e}")
            matches = []

        paired = pair_markets(markets, matches)
        logger.info(
            f"\n{Colors.bold(time.strftime('%H:%M:%S'))} - "
            f"{len(matches)} live matches, {len(paired)} with a Polymarket market"
        )
        divergences = sum(1 for p in paired if print_pair(p))
        if paired:
            logger.info(f"\n  {divergences} divergence(s) flagged - observe-only, no orders")

        if args.duration and (time.time() - started) >= args.duration * 60:
            logger.info("Duration reached, stopping.")
            return 0
        time.sleep(interval)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)
