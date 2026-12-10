"""Import this season's player box scores from ESPN. Works from GitHub Actions.

stats.nba.com blocks cloud servers, so the daily player logs come from ESPN's
public game summaries instead. Each player is matched to their NBA.com player ID
(by name, then by team and last name), so player pages, photos and career stats
keep working. A player with no NBA.com match yet gets a negative ID (-ESPN ID)
until they show up in the NBA.com data.

By default it fills in every finished game from the last date already imported
through yesterday (US Eastern), skipping games that are already stored.
"""
import argparse
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import re
import sqlite3
import sys
import unicodedata

from import_careers import CURRENT_DB
from import_games import DEFAULT_DB
from import_players import store
from live_forecast import (EASTERN, ESPN_TO_NBA, FINAL, LIVE_DIR, LIVE_SEASON, START_FILE,
                           fetch_espn, parse_espn, with_retries)

ESPN_SUMMARY = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary?event={event}"
# ESPN columns we need, by key, with the label as a fallback.
COLUMNS = dict(minutes=("minutes", "MIN"), points=("points", "PTS"),
               rebounds=("rebounds", "REB"), assists=("assists", "AST"))
SUFFIXES = {"jr", "sr", "ii", "iii", "iv", "v"}
MAX_DAYS = 21


def name_key(name):
    """'Nikola Jokić' and 'Nikola Jokic', or 'Gary Trent Jr.' and 'Gary Trent', give the same key."""
    plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    words = re.sub(r"[^a-z0-9 ]+", "", plain.replace("-", " ")).split()
    while len(words) > 1 and words[-1] in SUFFIXES:
        words.pop()
    return " ".join(words)


# ---------- ESPN ----------
def fetch_summary(event_id, timeout=30):
    import httpx

    def request():
        response = httpx.get(ESPN_SUMMARY.format(event=event_id), timeout=timeout, follow_redirects=True)
        response.raise_for_status()
        return response.json()
    return with_retries(f"ESPN summary request for {event_id}", request)


def _column(statistics, field):
    key, label = COLUMNS[field]
    for names in (statistics.get("keys"), statistics.get("names"), statistics.get("labels")):
        if names and key in names:
            return names.index(key)
        if names and label in names:
            return names.index(label)
    raise ValueError(f"ESPN box score has no {field} column")


def _number(value):
    text = str(value).strip()
    if text in ("", "--", "-"):
        return None
    number = float(text)
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"Invalid stat {value!r}")
    return number


def parse_box(summary, game):
    """Appearances from one ESPN summary, as dicts with ESPN athlete IDs.

    Players who did not play are skipped, as in the NBA.com logs. `game` is the
    scoreboard game from live_forecast.parse_espn (NBA team codes, final score).
    """
    teams = summary.get("boxscore", {}).get("players") or []
    if len(teams) != 2:
        raise ValueError(f"{game['game_id']}: expected two teams in the box score")
    home, away = game["home_team"], game["away_team"]
    home_won = game["home_score"] > game["away_score"]
    rows = []
    for team in teams:
        code = ESPN_TO_NBA.get(team["team"]["abbreviation"], team["team"]["abbreviation"])
        if code not in (home, away):
            raise ValueError(f"{game['game_id']}: box score team {code} is not in the game")
        is_home = code == home
        opponent = away if is_home else home
        statistics = team["statistics"][0]
        index = {field: _column(statistics, field) for field in COLUMNS}
        for entry in statistics.get("athletes", []):
            stats = entry.get("stats") or []
            if entry.get("didNotPlay") or not stats:
                continue
            values = {field: _number(stats[i]) if i < len(stats) else None for field, i in index.items()}
            if values["minutes"] is None or values["minutes"] == 0:
                continue
            if any(values[f] is None or values[f] != int(values[f]) for f in ("points", "rebounds", "assists")):
                raise ValueError(f"{game['game_id']}: invalid counting stats for {entry['athlete'].get('displayName')}")
            rows.append(dict(espn_id=int(entry["athlete"]["id"]), name=entry["athlete"]["displayName"],
                             team=code, game_id=game["game_id"], game_date=game["game_date"],
                             matchup=f"{code} vs. {opponent}" if is_home else f"{code} @ {opponent}",
                             result="W" if home_won == is_home else "L",
                             minutes=values["minutes"], points=int(values["points"]),
                             rebounds=int(values["rebounds"]), assists=int(values["assists"])))
    if not rows:
        raise ValueError(f"{game['game_id']}: box score has no players")
    return rows


# ---------- NBA.com player IDs ----------
def known_players(databases, season):
    """[(player_id, name, team this season or None, last game date)] from the NBA.com data."""
    found = {}
    for database in databases:
        if not Path(database).exists():
            continue
        with sqlite3.connect(f"{Path(database).resolve().as_uri()}?mode=ro", uri=True) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='player_games'").fetchone():
                continue
            for player_id, name, team, last, season_team in db.execute('''
                    SELECT player_id, player_name, team, MAX(game_date),
                           MAX(CASE WHEN season=? THEN team END)
                    FROM player_games WHERE player_id > 0 GROUP BY player_id''', (season,)):
                old = found.get(player_id)
                if not old or last > old[3]:
                    found[player_id] = (player_id, name, season_team or (old and old[2]), last)
    return list(found.values())


def resolve_ids(rows, known, saved):
    """{espn_id: player_id}. Saved matches first, then a unique name match, then a
    unique last name + first initial on the same team this season, else -espn_id."""
    by_name, by_team = {}, {}
    for player_id, name, team, last in known:
        by_name.setdefault(name_key(name), []).append((last, player_id))
        words = name_key(name).split()
        if team and words:
            by_team.setdefault((team, words[-1], words[0][0]), []).append(player_id)
    result = {}
    for row in rows:
        espn_id = row["espn_id"]
        if espn_id in result:
            continue
        if espn_id in saved and saved[espn_id] > 0:
            result[espn_id] = saved[espn_id]
            continue
        key = name_key(row["name"])
        words = key.split()
        named = sorted(by_name.get(key, []), reverse=True)
        on_team = by_team.get((row["team"], words[-1], words[0][0]), []) if words else []
        if len(named) == 1:
            result[espn_id] = named[0][1]
        elif len(named) > 1 and len(on_team) == 1 and on_team[0] in {p for _, p in named}:
            result[espn_id] = on_team[0]
        elif not named and len(on_team) == 1:
            result[espn_id] = on_team[0]
        else:
            result[espn_id] = -espn_id
    return result


def saved_ids(database):
    if not Path(database).exists():
        return {}
    with sqlite3.connect(database) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='espn_player_ids'").fetchone():
            return {}
        return dict(db.execute("SELECT espn_id, player_id FROM espn_player_ids"))


def save_ids(database, ids, names):
    with sqlite3.connect(database) as db:
        db.execute('''CREATE TABLE IF NOT EXISTS espn_player_ids (
            espn_id INTEGER PRIMARY KEY, player_id INTEGER, name TEXT)''')
        db.executemany('''INSERT INTO espn_player_ids VALUES (?,?,?) ON CONFLICT(espn_id)
            DO UPDATE SET player_id=excluded.player_id, name=excluded.name''',
                       [(e, p, names[e]) for e, p in ids.items()])


def to_records(rows, ids, season):
    """Rows in import_players.store's column order."""
    return [(r["game_id"], ids[r["espn_id"]], season, r["game_date"], r["name"], r["team"],
             r["matchup"], r["result"], r["minutes"], r["points"], r["rebounds"], r["assists"])
            for r in rows]


# ---------- which games ----------
def stored_teams(database, season):
    """{(game_date, team)} already imported this season, from either source."""
    if not Path(database).exists():
        return set()
    with sqlite3.connect(database) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='player_games'").fetchone():
            return set()
        return set(db.execute("SELECT DISTINCT game_date, team FROM player_games WHERE season=?", (season,)))


def dates_to_check(stored, today, days=None):
    """From the last imported date (again, in case it was partial) through yesterday."""
    yesterday = today - timedelta(days=1)
    if days:
        first = today - timedelta(days=days)
    elif stored:
        first = datetime.fromisoformat(max(d for d, _ in stored)).date()
    else:
        first = yesterday
    first = max(first, today - timedelta(days=MAX_DAYS))
    return [(first + timedelta(days=n)).isoformat() for n in range((yesterday - first).days + 1)]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--database", type=Path, default=CURRENT_DB)
    parser.add_argument("--days", type=int, help=f"Check this many days back (at most {MAX_DAYS})")
    parser.add_argument("--now", help="Override the current time (ISO 8601, for testing)")
    parser.add_argument("--live-dir", type=Path, default=LIVE_DIR)
    args = parser.parse_args(argv)
    now = datetime.fromisoformat(args.now) if args.now else datetime.now(timezone.utc)
    today = now.astimezone(EASTERN).date()
    season = LIVE_SEASON
    start = json.loads((args.live_dir / START_FILE).read_text())
    team_ids = {value["team"]: int(team) for team, value in start["ratings"].items()}

    stored = stored_teams(args.database, season)
    games = []
    try:
        for day in dates_to_check(stored, today, args.days):
            games += [g for g in parse_espn(fetch_espn(day), team_ids) if g["status"] == FINAL
                      and not {(g["game_date"], g["home_team"]), (g["game_date"], g["away_team"])} <= stored]
        rows, failures = [], []
        for game in games:
            try:
                rows += parse_box(fetch_summary(game["game_id"].removeprefix("espn-")), game)
            except (RuntimeError, ValueError, KeyError, TypeError, IndexError) as error:
                failures.append(game["game_id"])
                print(f"Skipped {game['game_id']}: {error}", file=sys.stderr)
    except (RuntimeError, ValueError, KeyError, TypeError) as error:
        print(f"ESPN player import failed: {error}", file=sys.stderr)
        return 1
    if not rows:
        print("No new player box scores." if not failures else "Every box score failed.")
        return 1 if failures else 0

    ids = resolve_ids(rows, known_players([DEFAULT_DB, args.database], season), saved_ids(args.database))
    args.database.parent.mkdir(parents=True, exist_ok=True)
    save_ids(args.database, ids, {r["espn_id"]: r["name"] for r in rows})
    store(to_records(rows, ids, season), args.database)
    unmatched = sorted({r["name"] for r in rows if ids[r["espn_id"]] < 0})
    print(f"Stored {len(rows)} appearances from {len(games) - len(failures)} game(s).")
    if unmatched:
        print(f"No NBA.com ID yet for {len(unmatched)} player(s): {', '.join(unmatched[:10])}")
    # One bad box score shouldn't hide the rest; many means ESPN's format changed.
    return 1 if len(failures) > max(1, len(games) // 4) else 0


if __name__ == "__main__":
    raise SystemExit(main())
