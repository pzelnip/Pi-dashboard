"""NHL schedule parser.

The NHL handler does *not* call /schedule/now upstream. That endpoint lags the
calendar rollover (still returns yesterday's slate hours into the user's
morning), so `fetch_nhl` always anchors on the Pi's local date and hits
/schedule/<YYYY-MM-DD> instead. If you "fix" this to use /schedule/now, you
will reintroduce a real bug.
"""

import datetime as dt
import json
import os
import sys
import threading
from urllib.parse import quote_plus

from cache import fetch_cached

PERIOD_ORDINAL = {1: "1st", 2: "2nd", 3: "3rd", 4: "OT", 5: "2OT", 6: "3OT"}

# NHL gameType codes: 1 = preseason, 2 = regular, 3 = playoffs, 4 = all-star.
GAME_TYPE_LABEL = {1: "Preseason", 2: "Regular Season", 3: "Playoffs", 4: "All-Star"}

# NHL upstream returns each team's odds as a list of {providerId, value} entries
# from various sportsbooks. They tend to agree closely; the frontend just needs
# something readable, so we surface a single representative value (American
# moneyline format like "+142" / "-170" preferred when available, decimal
# otherwise). Provider IDs are not stable contracts — keep the parser tolerant.
def _pick_odds_value(odds: list[dict] | None) -> str:
    if not odds:
        return ""
    # Prefer American moneyline (starts with + or -); fall back to first entry.
    for o in odds:
        if (v := str(o.get("value", "")).strip()) and (v.startswith("+") or v.startswith("-")):
            return v
    first = str((odds[0] or {}).get("value", "")).strip()
    return first


def _status_text(game: dict) -> str:
    state = game.get("gameState", "")
    pd = game.get("periodDescriptor") or {}
    period_num = pd.get("number")
    period_type = pd.get("periodType", "REG")
    clock = game.get("clock") or {}
    time_remaining = clock.get("timeRemaining")
    in_intermission = clock.get("inIntermission", False)

    if state in ("OFF", "FINAL"):
        if period_type == "OT":
            return "Final/OT"
        if period_type == "SO":
            return "Final/SO"
        return "Final"

    if state in ("LIVE", "CRIT"):
        if period_num is None:
            return ""  # pre-game LIVE transition: let the frontend show start time
        ord_label = PERIOD_ORDINAL.get(period_num, f"P{period_num}")
        if in_intermission:
            return f"End of {ord_label}"
        if time_remaining:
            return f"{ord_label} · {time_remaining}"
        return ord_label

    return ""  # scheduled / pre-game: frontend will show start time instead


def _team(t: dict, favorites: set[str] | None = None) -> dict:
    abbrev = t.get("abbrev", "")
    common_name = (t.get("commonName") or {}).get("default", "")
    place_name = (t.get("placeName") or {}).get("default", "")
    # Full name for the details panel: "Tampa Bay Lightning" rather than just
    # "Lightning". Falls back gracefully when placeName is missing.
    full_name = f"{place_name} {common_name}".strip() if place_name else common_name
    return {
        "abbrev": abbrev,
        "name": common_name,
        "placeName": place_name,
        "fullName": full_name,
        "score": t.get("score"),
        "logo": t.get("logo", ""),
        "isFavorite": bool(favorites) and abbrev in favorites,
        "odds": _pick_odds_value(t.get("odds")),
    }


def _playoff_round(game: dict) -> int | None:
    # NHL API uses gameType=3 for playoff games (regular season is 2). The
    # round number lives on seriesStatus.round (1-4: R1, R2, Conf Final, Cup
    # Final). Return None for anything that isn't a playoff game so the
    # frontend can omit the badge.
    if game.get("gameType") != 3:
        return None
    if isinstance(series := game.get("seriesStatus"), dict) and isinstance(series.get("round"), int):
        return series["round"]
    return None


def _series_text(s: dict | None) -> str:
    if not s:
        return ""
    top = s.get("topSeedTeamAbbrev")
    top_w = s.get("topSeedWins", 0)
    bot = s.get("bottomSeedTeamAbbrev")
    bot_w = s.get("bottomSeedWins", 0)
    needed = s.get("neededToWin", 4)
    game_num = s.get("gameNumberOfSeries", "?")
    if top_w == 0 and bot_w == 0:
        return f"Game {game_num}"
    if top_w >= needed:
        return f"Game {game_num} ({top} won {top_w}-{bot_w}) ✅"
    if bot_w >= needed:
        return f"Game {game_num} ({bot} won {bot_w}-{top_w}) ✅"
    if top_w > bot_w:
        return f"Game {game_num} ({top} leads {top_w}-{bot_w})"
    if bot_w > top_w:
        return f"Game {game_num} ({bot} leads {bot_w}-{top_w})"
    return f"Game {game_num} (tied {top_w}-{bot_w})"


# Map (network, country) -> homepage URL for the network's hockey coverage.
# Keyed on the tuple (not just network name) so unrelated same-named networks
# in different countries don't collide. Networks not in this map render as
# plain text in the modal (the frontend branches on `url` being None).
_BROADCAST_URLS: dict[tuple[str, str], str] = {
    ("ESPN", "US"): "https://www.espn.com/nhl/",
    ("TNT", "US"): "https://www.tntdrama.com/nhl",
    ("truTV", "US"): "https://www.trutv.com/",
    ("MAX", "US"): "https://www.max.com/",
    ("CBC", "CA"): "https://www.cbc.ca/sports/hockey",
    ("SN", "CA"): "https://www.sportsnet.ca/hockey/nhl/",
    ("SN360", "CA"): "https://www.sportsnet.ca/hockey/nhl/",
    ("TVAS", "CA"): "https://www.tvasports.ca/",
    ("CITY", "CA"): "https://www.citytv.com/",
}


def _broadcasts(game: dict) -> list[dict]:
    """Distill tvBroadcasts to {network, country, market, url} entries.

    The upstream list often contains sequence/id internals that aren't useful
    to the kiosk viewer; we keep only the human-meaningful fields and dedupe
    on (network, country) so the panel doesn't show "TNT" three times. Each
    entry gets a `url` looked up from `_BROADCAST_URLS`; networks we don't
    know about get `None` so the frontend can fall back to plain text.
    """
    raw = game.get("tvBroadcasts") or []
    out = []
    seen = set()
    for b in raw:
        network = (b.get("network") or "").strip()
        if not network:
            continue
        country = (b.get("countryCode") or "").strip()
        key = (network, country)
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "network": network,
            "country": country,
            "market": b.get("market", ""),
            "url": _BROADCAST_URLS.get(key),
        })
    return out


# Map venue's `default` name (as the upstream NHL API returns it) to its
# Wikipedia article URL. Where an arena has been recently renamed (e.g. Wells
# Fargo Center -> Xfinity Mobile Arena), both the new and old names are listed
# pointing at the same article so fixtures captured before/after the rename
# both resolve. Venues not in this map fall back to a Google search URL.
_VENUE_URLS: dict[str, str] = {
    # Anaheim Ducks
    "Honda Center": "https://en.wikipedia.org/wiki/Honda_Center",
    # Boston Bruins
    "TD Garden": "https://en.wikipedia.org/wiki/TD_Garden",
    # Buffalo Sabres
    "KeyBank Center": "https://en.wikipedia.org/wiki/KeyBank_Center",
    # Calgary Flames
    "Scotiabank Saddledome": "https://en.wikipedia.org/wiki/Scotiabank_Saddledome",
    # Carolina Hurricanes (PNC Arena renamed to Lenovo Center in 2024)
    "Lenovo Center": "https://en.wikipedia.org/wiki/Lenovo_Center",
    "PNC Arena": "https://en.wikipedia.org/wiki/Lenovo_Center",
    # Chicago Blackhawks
    "United Center": "https://en.wikipedia.org/wiki/United_Center",
    # Colorado Avalanche
    "Ball Arena": "https://en.wikipedia.org/wiki/Ball_Arena",
    # Columbus Blue Jackets
    "Nationwide Arena": "https://en.wikipedia.org/wiki/Nationwide_Arena",
    # Dallas Stars
    "American Airlines Center": "https://en.wikipedia.org/wiki/American_Airlines_Center",
    # Detroit Red Wings
    "Little Caesars Arena": "https://en.wikipedia.org/wiki/Little_Caesars_Arena",
    # Edmonton Oilers
    "Rogers Place": "https://en.wikipedia.org/wiki/Rogers_Place",
    # Florida Panthers (renamed from FLA Live Arena to Amerant Bank Arena)
    "Amerant Bank Arena": "https://en.wikipedia.org/wiki/Amerant_Bank_Arena",
    "FLA Live Arena": "https://en.wikipedia.org/wiki/Amerant_Bank_Arena",
    # Los Angeles Kings (Staples Center renamed to Crypto.com Arena in 2021)
    "Crypto.com Arena": "https://en.wikipedia.org/wiki/Crypto.com_Arena",
    "Staples Center": "https://en.wikipedia.org/wiki/Crypto.com_Arena",
    # Minnesota Wild (Xcel Energy Center renamed to Grand Casino Arena)
    "Grand Casino Arena": "https://en.wikipedia.org/wiki/Grand_Casino_Arena",
    "Xcel Energy Center": "https://en.wikipedia.org/wiki/Grand_Casino_Arena",
    # Montreal Canadiens
    "Bell Centre": "https://en.wikipedia.org/wiki/Bell_Centre",
    # Nashville Predators
    "Bridgestone Arena": "https://en.wikipedia.org/wiki/Bridgestone_Arena",
    # New Jersey Devils
    "Prudential Center": "https://en.wikipedia.org/wiki/Prudential_Center",
    # New York Islanders
    "UBS Arena": "https://en.wikipedia.org/wiki/UBS_Arena",
    # New York Rangers
    "Madison Square Garden": "https://en.wikipedia.org/wiki/Madison_Square_Garden",
    # Ottawa Senators
    "Canadian Tire Centre": "https://en.wikipedia.org/wiki/Canadian_Tire_Centre",
    # Philadelphia Flyers (Wells Fargo Center renamed to Xfinity Mobile Arena)
    "Xfinity Mobile Arena": "https://en.wikipedia.org/wiki/Xfinity_Mobile_Arena",
    "Wells Fargo Center": "https://en.wikipedia.org/wiki/Xfinity_Mobile_Arena",
    # Pittsburgh Penguins
    "PPG Paints Arena": "https://en.wikipedia.org/wiki/PPG_Paints_Arena",
    # San Jose Sharks
    "SAP Center": "https://en.wikipedia.org/wiki/SAP_Center_at_San_Jose",
    "SAP Center at San Jose": "https://en.wikipedia.org/wiki/SAP_Center_at_San_Jose",
    # Seattle Kraken
    "Climate Pledge Arena": "https://en.wikipedia.org/wiki/Climate_Pledge_Arena",
    # St. Louis Blues
    "Enterprise Center": "https://en.wikipedia.org/wiki/Enterprise_Center",
    # Tampa Bay Lightning (Amalie Arena renamed to Benchmark International Arena)
    "Benchmark International Arena": "https://en.wikipedia.org/wiki/Benchmark_International_Arena",
    "Amalie Arena": "https://en.wikipedia.org/wiki/Benchmark_International_Arena",
    # Toronto Maple Leafs
    "Scotiabank Arena": "https://en.wikipedia.org/wiki/Scotiabank_Arena",
    # Utah Mammoth
    "Delta Center": "https://en.wikipedia.org/wiki/Delta_Center",
    # Vancouver Canucks
    "Rogers Arena": "https://en.wikipedia.org/wiki/Rogers_Arena",
    # Vegas Golden Knights
    "T-Mobile Arena": "https://en.wikipedia.org/wiki/T-Mobile_Arena",
    # Washington Capitals
    "Capital One Arena": "https://en.wikipedia.org/wiki/Capital_One_Arena",
    # Winnipeg Jets
    "Canada Life Centre": "https://en.wikipedia.org/wiki/Canada_Life_Centre",
}


def _venue_url(venue: str | None) -> str | None:
    """Resolve a venue name to a clickable URL.

    Known NHL arenas resolve to their Wikipedia article. Unknown but non-empty
    venue names fall back to a Google search URL so the link is still useful
    for neutral-site games or stadium-series venues we haven't catalogued.
    Empty/missing venues yield None so the frontend can render plain text.
    """
    if isinstance(venue, str):
        venue = venue.strip()
    if not venue:
        return None
    if (mapped := _VENUE_URLS.get(venue)):
        return mapped
    return f"https://www.google.com/search?q={quote_plus(venue)}"


def _series_info(s: dict | None) -> dict | None:
    """Shape the seriesStatus block for the details panel.

    Regular-season games have no seriesStatus — return None then. For playoff
    games we surface the round number/title plus the running win counts so
    the frontend can render "1st Round — Game 7, tied 3-3" or similar.
    """
    if not s:
        return None
    return {
        "round": s.get("round"),
        "title": s.get("seriesTitle", ""),
        "abbrev": s.get("seriesAbbrev", ""),
        "letter": s.get("seriesLetter", ""),
        "gameNumber": s.get("gameNumberOfSeries"),
        "neededToWin": s.get("neededToWin", 4),
        "topSeedAbbrev": s.get("topSeedTeamAbbrev", ""),
        "topSeedWins": s.get("topSeedWins", 0),
        "bottomSeedAbbrev": s.get("bottomSeedTeamAbbrev", ""),
        "bottomSeedWins": s.get("bottomSeedWins", 0),
    }


def _outcome(game: dict) -> str:
    """Return the last-period type for finished games (e.g. "REG", "OT", "SO").

    Sourced from gameOutcome.lastPeriodType on the upstream schedule payload.
    Returns an empty string for live/scheduled games or when the field is
    missing — the frontend treats "" as "no badge needed beyond the default
    Final pill".
    """
    state = game.get("gameState", "")
    if state not in ("OFF", "FINAL"):
        return ""
    if isinstance(outcome := game.get("gameOutcome"), dict):
        return str(outcome.get("lastPeriodType") or "").strip()
    return ""



def _absolute_nhl_url(path: str) -> str:
    """NHL upstream returns several link fields as site-relative paths
    (e.g. "/gamecenter/...") rather than absolute URLs. Make them clickable
    by rooting them at nhl.com. Already-absolute URLs are passed through.
    """
    if not path:
        return ""
    if path.startswith("http://") or path.startswith("https://"):
        return path
    if path.startswith("/"):
        return f"https://www.nhl.com{path}"
    return path


SCHEDULE_URL = "https://api-web.nhle.com/v1/schedule/{}"

# TTL for a /schedule page by where it sits relative to today. The page holding
# today is shorter than the client's 30s poll so live-game state changes
# (period clock, score) reach the kiosk on every poll without re-fetching.
# Pages of finished games never change; future pages change rarely.
SCHEDULE_TTL_LIVE = 20
SCHEDULE_TTL_FUTURE = 60 * 60
SCHEDULE_TTL_PAST = 6 * 60 * 60

# url -> (raw body, parsed JSON). A poll reads the same page for several days,
# so each fetched body is parsed once. Bodies are compared by identity:
# fetch_cached hands back the same bytes object until it refetches.
_pages: dict[str, tuple[bytes, dict]] = {}
_pages_lock = threading.Lock()


def _schedule_page(anchor: str, ttl: int) -> dict:
    url = SCHEDULE_URL.format(anchor)
    raw = fetch_cached(url, ttl_seconds=ttl, validate=json.loads)
    with _pages_lock:
        hit = _pages.get(url)
    if hit and hit[0] is raw:
        return hit[1]
    data = json.loads(raw)
    with _pages_lock:
        if len(_pages) >= 16:
            _pages.clear()
        _pages[url] = (raw, data)
    return data


def fetch_nhl(date: str | None, favorites: list[str]) -> list[dict]:
    # Use the Pi's local date when no explicit date is passed. The NHL API's
    # /schedule/now endpoint lags the calendar rollover, so we anchor on the
    # server clock instead.
    target_date = date or dt.date.today().isoformat()
    return _games_for_day(_schedule_page(target_date, SCHEDULE_TTL_LIVE), target_date, favorites)


def games_on(day: dt.date, favorites: list[str], today: dt.date | None = None) -> list[dict]:
    """Games on *day*, read from a week page anchored on yesterday ± whole weeks.

    Each /schedule/<date> page covers that date and the six after it. Putting
    every lookup on yesterday's week grid means one page answers yesterday
    through today+5, the page before it covers the off-season look-back, and
    the page after finishes the look-ahead: a poll costs one upstream page
    (three at most in the off-season) rather than one per day.
    """
    if today is None:
        today = dt.date.today()
    yesterday = today - dt.timedelta(days=1)
    weeks = (day - yesterday).days // 7
    anchor = yesterday + dt.timedelta(weeks=weeks)
    if weeks == 0:
        ttl = SCHEDULE_TTL_LIVE
    elif weeks < 0:
        ttl = SCHEDULE_TTL_PAST
    else:
        ttl = SCHEDULE_TTL_FUTURE
    return _games_for_day(_schedule_page(anchor.isoformat(), ttl), day.isoformat(), favorites)


def _games_for_day(data: dict, target_date: str, favorites: list[str]) -> list[dict]:
    weeks = data.get("gameWeek", [])

    fav_set = set(favorites or [])
    games_out = []
    for week in weeks:
        if week.get("date") != target_date:
            continue
        for game in week.get("games", []):
            home = game.get("homeTeam", {})
            away = game.get("awayTeam", {})
            is_fav = bool(fav_set) and (
                home.get("abbrev") in fav_set or away.get("abbrev") in fav_set
            )
            game_type = game.get("gameType")
            venue = (game.get("venue") or {}).get("default", "")
            games_out.append(
                {
                    "id": game.get("id"),
                    "home": _team(home, fav_set),
                    "away": _team(away, fav_set),
                    "state": game.get("gameState", ""),
                    "scheduleState": game.get("gameScheduleState", ""),
                    "startTime": game.get("startTimeUTC", ""),
                    "statusText": _status_text(game),
                    "seriesText": _series_text(game.get("seriesStatus")),
                    "playoffRound": _playoff_round(game),
                    "isFavorite": is_fav,
                    "venue": venue,
                    "venueUrl": _venue_url(venue),
                    "venueTimezone": game.get("venueTimezone", ""),
                    "neutralSite": bool(game.get("neutralSite", False)),
                    "gameType": game_type,
                    "gameTypeLabel": GAME_TYPE_LABEL.get(game_type, ""),
                    "broadcasts": _broadcasts(game),
                    "outcome": _outcome(game),
                    "series": _series_info(game.get("seriesStatus")),
                    "seriesUrl": _absolute_nhl_url(game.get("seriesUrl", "")),
                    "gameCenterLink": _absolute_nhl_url(game.get("gameCenterLink", "")),
                }
            )
    return games_out


def extract_cup_winner(games: list[dict]) -> dict | None:
    """Find the Stanley Cup winner from a list of parsed game dicts.

    Checks each game for a Cup Final series (round 4) where one team has won
    the required number of games.  Returns {"team": "<full name>",
    "abbrev": "<abbrev>"} or None if no champion is found.
    """
    for g in games:
        s = g.get("series")
        if not s or s.get("round") != 4:
            continue
        needed = s.get("neededToWin", 4)
        top_wins = s.get("topSeedWins", 0)
        bot_wins = s.get("bottomSeedWins", 0)
        if top_wins >= needed:
            winner_abbrev = s.get("topSeedAbbrev", "")
        elif bot_wins >= needed:
            winner_abbrev = s.get("bottomSeedAbbrev", "")
        else:
            continue
        # Resolve full team name from the game's home/away data.
        for side in ("home", "away"):
            team = g.get(side, {})
            if team.get("abbrev") == winner_abbrev:
                return {"team": team.get("fullName", winner_abbrev),
                        "abbrev": winner_abbrev}
        # Fallback: abbreviation only (shouldn't happen with well-formed data).
        return {"team": winner_abbrev, "abbrev": winner_abbrev}
    return None


# Maximum number of days to look back when detecting off-season.
OFF_SEASON_LOOKBACK_DAYS = int(os.getenv("NHL_OFF_SEASON_LOOKBACK_DAYS", "7"))

# How many days ahead to scan for upcoming games before declaring the season
# over. A scheduled game in the near future means we're in a mid-season
# schedule gap (e.g. All-Star break, a day or two off), not the off-season.
OFF_SEASON_LOOKAHEAD_DAYS = int(os.getenv("NHL_OFF_SEASON_LOOKAHEAD_DAYS", "7"))

def has_upcoming_games(
    favorites: list[str],
    today: dt.date | None = None,
) -> bool:
    """True if a game is scheduled within the next ``OFF_SEASON_LOOKAHEAD_DAYS``.

    A scheduled game on the horizon means we are in a mid-season schedule gap
    (an off day, the All-Star break), not the off-season — even if today and
    yesterday happen to be empty. Setting ``NHL_OFF_SEASON_LOOKAHEAD_DAYS`` to 0
    (or less) disables the look-ahead entirely.
    """
    if today is None:
        today = dt.date.today()
    for days_ahead in range(1, OFF_SEASON_LOOKAHEAD_DAYS + 1):
        if games_on(today + dt.timedelta(days=days_ahead), favorites, today):
            return True
    return False


def find_off_season_games(
    today_games: list[dict],
    yesterday_games: list[dict],
    favorites: list[str],
    today: dt.date | None = None,
) -> dict | None:
    """If both today and yesterday have no games, search back up to 7 days.

    Returns {"date": "<ISO date>", "games": [...], "cupWinner": ... | None}
    for the most recent day with games, or None if the season is still active
    or no recent games exist.

    A backward gap alone is not enough to declare the season over: if a game
    is scheduled within the next ``OFF_SEASON_LOOKAHEAD_DAYS`` days we are in a
    mid-season schedule gap, so this returns None.
    """
    if today is None:
        today = dt.date.today()

    # Day after a clinch: today is empty but yesterday holds the Cup-clinching
    # final. Surface the champion immediately rather than waiting for both days
    # to go empty (which would delay the banner ~2 days). Subsequent days are
    # handled by the look-back below as yesterday also empties out.
    if not today_games and yesterday_games:
        if (cup := extract_cup_winner(yesterday_games)) is not None:
            return {
                "date": (today - dt.timedelta(days=1)).isoformat(),
                "games": yesterday_games,
                "cupWinner": cup,
            }

    if today_games or yesterday_games:
        return None
    # The season is only over if there are no upcoming games. Scan forward
    # first so a quiet stretch with a game on the horizon doesn't masquerade
    # as the off-season.
    if has_upcoming_games(favorites, today):
        return None
    max_lookback = max(2, OFF_SEASON_LOOKBACK_DAYS)
    for days_back in range(2, max_lookback + 1):
        past_day = today - dt.timedelta(days=days_back)
        if past_games := games_on(past_day, favorites, today):
            return {
                "date": past_day.isoformat(),
                "games": past_games,
                "cupWinner": extract_cup_winner(past_games),
            }
    return None


def find_opening_night(
    today_games: list[dict],
    favorites: list[str],
    season_start: str | None,
    today: dt.date | None = None,
) -> dict | None:
    """Preview the season opener as it arrives.

    When today already has games (opening day itself), it renders normally, so
    this only fires when ``today_games`` is empty. On the *eve* of the opener
    the panel would otherwise sit on "No games today", so we surface tomorrow's
    opening slate for a preview. Returns
    ``{"date", "games", "isTomorrow"}`` or None when the opener isn't
    today/tomorrow, no start date is configured, or that slate has no games yet.
    """
    if not season_start or today_games:
        return None
    if today is None:
        today = dt.date.today()
    today_iso = today.isoformat()
    tomorrow_iso = (today + dt.timedelta(days=1)).isoformat()
    if season_start not in (today_iso, tomorrow_iso):
        return None
    opener_games = games_on(dt.date.fromisoformat(season_start), favorites, today)
    if not opener_games:
        return None
    return {
        "date": season_start,
        "games": opener_games,
        "isTomorrow": season_start == tomorrow_iso,
    }


# How far ahead find_next_game looks: through the end of the second week page
# (games_on's grid starts at yesterday), so it never costs a third page.
NEXT_GAME_LOOKAHEAD_DAYS = 12


def find_next_game(
    team: str,
    favorites: list[str],
    today: dt.date | None = None,
) -> dict | None:
    """*team*'s game in progress, else its next one, or None.

    Finished, postponed and cancelled games are skipped, so this moves on to
    the following game as soon as the current one ends. The second week page is
    only read when the current one has nothing left for the team, and a failure
    to fetch it just means no next game: it mustn't take the scores down.
    """
    if today is None:
        today = dt.date.today()
    # Start at yesterday for a game still being played past midnight.
    for offset in range(-1, NEXT_GAME_LOOKAHEAD_DAYS + 1):
        states = ("LIVE", "CRIT") if offset < 0 else ("LIVE", "CRIT", "PRE", "FUT")
        try:
            games = games_on(today + dt.timedelta(days=offset), favorites, today)
        except Exception as e:
            print(f"[nhl] next-game lookup failed: {e}", file=sys.stderr)
            return None
        for g in games:
            if (
                team in (g["home"]["abbrev"], g["away"]["abbrev"])
                and g["state"] in states
                and g["scheduleState"] not in ("PPD", "CNCL")
            ):
                return g
    return None


def nhl_overview(
    favorites: list[str],
    season_start: str | None = None,
    today: dt.date | None = None,
    primary_team: str | None = None,
) -> dict:
    """The /api/nhl envelope: today's and yesterday's games plus the
    off-season, deep-off-season and opening-night states.

    *season_start* (``nhl.seasonStart`` in config) is only a fallback for the
    schedule's own ``regularSeasonStartDate``, which already names the next
    season's opener during the off-season. The schedule's date wins only while
    it's today or later.

    *primary_team* (``nhl.primaryTeam``) is the one team whose current or next
    game is returned as ``nextGame`` for the header chip; blank means none.
    """
    if today is None:
        today = dt.date.today()
    yesterday = today - dt.timedelta(days=1)
    today_games = games_on(today, favorites, today)
    yesterday_games = games_on(yesterday, favorites, today)
    has_live = any(g["state"] in ("LIVE", "CRIT") for g in today_games)

    # Off-season detection: if both today and yesterday have no games, look
    # back up to 7 days for the last game played.
    off_season = find_off_season_games(today_games, yesterday_games, favorites, today)

    # Deep off-season: no games today/yesterday, no recent games to show, *and*
    # nothing scheduled in the near future. The frontend repurposes the NHL
    # panel for weather/clock/countdown cycling. A short mid-season gap with a
    # game on the horizon is not deep off-season — leave the panel in its
    # normal "No games today" state instead.
    deep_off = (
        not today_games
        and not yesterday_games
        and off_season is None
        and not has_upcoming_games(favorites, today)
    )

    # Opening-night preview: as the season opener arrives, the panel should
    # drop the off-season countdown and show the real slate. On opening day
    # today's games load normally; on the eve `today` is still empty, so
    # surface tomorrow's opening slate here (the display would otherwise sit
    # on "No games today").
    current_page = _schedule_page(yesterday.isoformat(), SCHEDULE_TTL_LIVE)
    # Only trust the schedule's date while it's still ahead: a past date (the
    # finished season's opener) would hide the countdown instead of falling
    # back to the configured one. ISO dates compare correctly as strings.
    upstream_start = current_page.get("regularSeasonStartDate")
    if upstream_start and upstream_start >= today.isoformat():
        season_start = upstream_start
    opening_night = find_opening_night(today_games, favorites, season_start, today)

    return {
        "today": {"date": today.isoformat(), "games": today_games},
        "yesterday": {"date": yesterday.isoformat(), "games": yesterday_games},
        "hasLiveToday": has_live,
        "offSeason": off_season,
        "deepOffSeason": deep_off,
        "seasonStart": season_start,
        "openingNight": opening_night,
        "primaryTeam": primary_team or None,
        "nextGame": find_next_game(primary_team, favorites, today) if primary_team else None,
    }
