from datetime import date
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

import espn_players as ep
from import_players import normalize, store
import import_careers
from player_api import player_router

KEYS = ["minutes", "points", "fieldGoalsMade-fieldGoalsAttempted", "rebounds", "assists"]


def athlete(espn_id, name, stats, dnp=False):
    return dict(athlete=dict(id=str(espn_id), displayName=name), stats=stats, didNotPlay=dnp)


def summary(home_players, away_players, home="GS", away="NY"):
    team = lambda code, players: dict(team=dict(abbreviation=code), statistics=[dict(
        keys=KEYS, labels=["MIN", "PTS", "FG", "REB", "AST"], athletes=players)])
    return dict(boxscore=dict(players=[team(away, away_players), team(home, home_players)]))


GAME = dict(game_id="espn-401", game_date="2026-12-09", home_team="GSW", away_team="NYK",
            home_score=110, away_score=100, status=ep.FINAL)


class NameTests(unittest.TestCase):
    def test_accents_suffixes_and_punctuation(self):
        self.assertEqual(ep.name_key("Nikola Jokić"), ep.name_key("Nikola Jokic"))
        self.assertEqual(ep.name_key("Gary Trent Jr."), ep.name_key("Gary Trent"))
        self.assertEqual(ep.name_key("Shai Gilgeous-Alexander"), "shai gilgeous alexander")
        self.assertEqual(ep.name_key("P.J. Washington"), ep.name_key("PJ Washington"))

    def test_real_names_round_trip(self):
        """Every current NBA.com name, written the way ESPN tends to (no accents, no Jr.),
        maps back to exactly its own ID."""
        db = Path(__file__).parent / "data" / "current.sqlite3"
        if not db.exists():
            self.skipTest("no current.sqlite3")
        known = ep.known_players([db], "2026-27")
        rows = []
        for player_id, name, team, _ in known:
            if not team:
                continue
            espn_name = ep.name_key(name).title()
            rows.append(dict(espn_id=player_id, name=espn_name, team=team))
        ids = ep.resolve_ids(rows, known, {})
        wrong = [r["name"] for r in rows if ids[r["espn_id"]] != r["espn_id"]]
        self.assertEqual(wrong, [])


class ParseTests(unittest.TestCase):
    def test_parses_players_and_skips_dnp(self):
        rows = ep.parse_box(summary(
            [athlete(1, "Stephen Curry", ["34", "31", "10-20", "5", "7"]),
             athlete(2, "Bench Guy", [], dnp=True),
             athlete(3, "Zero Minutes", ["0", "0", "0-0", "0", "0"])],
            [athlete(4, "Jalen Brunson", ["36", "28", "11-24", "3", "8"])]), GAME)
        by_name = {r["name"]: r for r in rows}
        self.assertEqual(set(by_name), {"Stephen Curry", "Jalen Brunson"})
        curry = by_name["Stephen Curry"]
        self.assertEqual((curry["team"], curry["matchup"], curry["result"]), ("GSW", "GSW vs. NYK", "W"))
        self.assertEqual((curry["minutes"], curry["points"], curry["rebounds"], curry["assists"]), (34, 31, 5, 7))
        brunson = by_name["Jalen Brunson"]
        self.assertEqual((brunson["matchup"], brunson["result"]), ("NYK @ GSW", "L"))

    def test_falls_back_to_labels(self):
        data = summary([athlete(1, "A", ["10", "2", "1-2", "3", "4"])], [athlete(2, "B", ["5", "0", "0-1", "1", "0"])])
        for team in data["boxscore"]["players"]:
            del team["statistics"][0]["keys"]
        self.assertEqual(len(ep.parse_box(data, GAME)), 2)

    def test_missing_column_fails_loudly(self):
        data = summary([athlete(1, "A", ["10"])], [athlete(2, "B", ["5"])])
        for team in data["boxscore"]["players"]:
            team["statistics"][0]["keys"] = team["statistics"][0]["labels"] = ["minutes"]
        with self.assertRaises(ValueError):
            ep.parse_box(data, GAME)

    def test_wrong_team_fails(self):
        with self.assertRaises(ValueError):
            ep.parse_box(summary([athlete(1, "A", ["1", "1", "", "1", "1"])],
                                 [athlete(2, "B", ["1", "1", "", "1", "1"])], away="LAL"), GAME)


class IdTests(unittest.TestCase):
    known = [(201939, "Stephen Curry", "GSW", "2026-12-07"),
             (1628973, "Jalen Brunson", "NYK", "2026-12-07"),
             (1629651, "Nic Claxton", "BKN", "2026-12-07"),
             (11, "Same Name", "BOS", "2026-12-07"), (12, "Same Name", "LAL", "2026-12-07")]

    def ids(self, name, team, saved=None):
        return ep.resolve_ids([dict(espn_id=99, name=name, team=team)], self.known, saved or {})[99]

    def test_matching(self):
        self.assertEqual(self.ids("Stephen Curry", "GSW"), 201939)
        self.assertEqual(self.ids("Nicolas Claxton", "BKN"), 1629651)   # team + last name + initial
        self.assertEqual(self.ids("Same Name", "LAL"), 12)              # name clash settled by team
        self.assertEqual(self.ids("Brand New Rookie", "GSW"), -99)
        self.assertEqual(self.ids("Brand New Rookie", "GSW", {99: 555}), 555)


class StoreTests(unittest.TestCase):
    def test_espn_copy_replaces_nba_copy_of_same_game(self):
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "current.sqlite3"
            store(normalize([dict(SEASON_ID="22026", GAME_ID="0022600001", PLAYER_ID=7, GAME_DATE="2026-12-09",
                                  PLAYER_NAME="P", TEAM_ABBREVIATION="GSW", MATCHUP="GSW vs. NYK", WL="W",
                                  MIN=30, PTS=10, REB=1, AST=1)], "2026-27"), db)
            store([("espn-401", 7, "2026-27", "2026-12-09", "P", "GSW", "GSW vs. NYK", "W", 30, 10, 1, 1)], db)
            with sqlite3.connect(db) as conn:
                self.assertEqual(conn.execute("SELECT game_id FROM player_games").fetchall(), [("espn-401",)])


class DatesTests(unittest.TestCase):
    def test_from_last_imported_date_through_yesterday(self):
        stored = {("2026-12-07", "GSW"), ("2026-12-08", "NYK")}
        self.assertEqual(ep.dates_to_check(stored, date(2026, 12, 10)), ["2026-12-08", "2026-12-09"])
        self.assertEqual(ep.dates_to_check(set(), date(2026, 12, 10)), ["2026-12-09"])
        self.assertEqual(len(ep.dates_to_check({("2026-01-01", "GSW")}, date(2026, 12, 10))), ep.MAX_DAYS)


class MainTests(unittest.TestCase):
    def test_end_to_end_with_fake_espn(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            live = folder / "live"
            live.mkdir()
            (live / "start_ratings.json").write_text(json.dumps(dict(ratings={
                "1610612744": dict(team="GSW"), "1610612752": dict(team="NYK")})))
            db = folder / "current.sqlite3"
            store(normalize([dict(SEASON_ID="22026", GAME_ID="0022600001", PLAYER_ID=201939, GAME_DATE="2026-12-08",
                                  PLAYER_NAME="Stephen Curry", TEAM_ABBREVIATION="GSW", MATCHUP="GSW @ NYK", WL="W",
                                  MIN=30, PTS=20, REB=1, AST=1)], "2026-27"), db)
            boards = {"2026-12-09": [dict(GAME)]}
            with mock.patch.object(ep, "fetch_espn", side_effect=lambda day: day), \
                 mock.patch.object(ep, "parse_espn", side_effect=lambda day, ids: boards.get(day, [])), \
                 mock.patch.object(ep, "fetch_summary", return_value=summary(
                     [athlete(3975, "Stephen Curry", ["34", "31", "10-20", "5", "7"])],
                     [athlete(3934672, "Jalen Brunson", ["36", "28", "11-24", "3", "8"])])), \
                 mock.patch.object(ep, "DEFAULT_DB", folder / "missing.sqlite3"):
                code = ep.main(["--database", str(db), "--live-dir", str(live), "--now", "2026-12-10T14:00:00+00:00"])
                self.assertEqual(code, 0)
                again = ep.main(["--database", str(db), "--live-dir", str(live), "--now", "2026-12-10T14:00:00+00:00"])
                self.assertEqual(again, 0)
            with sqlite3.connect(db) as conn:
                rows = conn.execute("SELECT player_id, game_date, points FROM player_games ORDER BY game_date, player_id").fetchall()
            self.assertEqual(rows, [(201939, "2026-12-08", 20), (-3934672, "2026-12-09", 28), (201939, "2026-12-09", 31)])


class CareersFileTests(unittest.TestCase):
    def test_careers_file_is_read_and_negative_ids_skipped(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            archive, current, careers = folder / "nba.sqlite3", folder / "current.sqlite3", folder / "careers.sqlite3"
            store([("espn-1", 5, "2026-27", "2026-12-09", "P", "GSW", "GSW vs. NYK", "W", 30, 10, 1, 1),
                   ("espn-1", -9, "2026-27", "2026-12-09", "Q", "GSW", "GSW vs. NYK", "W", 20, 4, 1, 1)], current)
            store([], archive)
            self.assertEqual(import_careers.season_players("2026-27", [archive, current]), [5])
            import_careers.store(careers, 5, [("2025-26", "GSW", 10, 300.0, 100, 20, 30)],
                                 (10, 300.0, 100, 20, 30), "2026-12-07T00:00:00+00:00")
            app = FastAPI()
            app.include_router(player_router(archive, current))
            with TestClient(app) as client:
                self.assertEqual(client.get("/api/players/5?season=2026-27").json()["career"]["games"], 10)
                self.assertIsNone(client.get("/api/players/-9?season=2026-27").json()["career"])


if __name__ == "__main__":
    unittest.main()
