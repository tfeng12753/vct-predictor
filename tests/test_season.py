"""Season rollover: the crawl, ratings and health checks around New Year and the 2027 format."""
import sqlite3
from datetime import date
from types import SimpleNamespace

import pandas as pd
import pytest

import pipeline.scrape as S
from pipeline.data import load
from pipeline.engine import State, prepare_for_upcoming
from pipeline.export import pick_focus_event
from pipeline.models import MapElo, PlayerElo, PlayerForm, RoundModel, SeriesElo
from pipeline.validate import health


@pytest.mark.parametrize("day, years", [
    (date(2026, 8, 31), [2026]), (date(2026, 10, 27), [2026, 2027]),
    (date(2027, 1, 1), [2026, 2027]), (date(2027, 2, 1), [2027]), (date(2028, 1, 5), [2027, 2028]),
])
def test_active_years(day, years):
    assert S.active_years(day) == years


def test_all_years_has_no_end_date():
    assert S.all_years(date(2029, 3, 1)) == [2023, 2024, 2025, 2026, 2027, 2028, 2029]


@pytest.mark.parametrize("title, kind", [
    ("VCT 2027: Pacific Kickoff", None), ("Valorant Masters Seoul 2027", None), ("VCT 2027: Pacific Cups 1", None),
    ("Valorant Champions 2027", None), ("VCT 2026: China Threshold", None),
    ("VCT 2027: EMEA Kickoff - Europe Open Qualifier", "open"),
    ("VCT 2027: EMEA Kickoff - Europe Qualifier Playoffs", "closed"),
    ("VCT 2027: Pacific Kickoff - Last Chance", "closed"), ("VCT 2027: America Kickoff - LATAM Final", "closed"),
    ("China National Tournament Season 7: Finals", "closed"),
])
def test_qualifiers_are_not_tier_one(title, kind):
    assert S.qualifier_kind(title, 2027) == kind


def test_old_last_chance_qualifiers_stay_tier_one():
    assert S.qualifier_kind("VCT 2023: Americas Last Chance Qualifier", 2023) is None


def test_event_year_comes_from_the_title():
    assert S.event_year("VCT 2026: China Threshold", 2027) == 2026
    assert S.event_year("China National Tournament Season 7: Finals", 2027) == 2027


def listing(events):
    return "".join(f'<a class="event-item" href="/event/{i}/x"><div class="event-item-title">{t}</div>'
                   f'<span class="event-item-desc-item-status">{s}</span></a>' for i, t, s in events)


def test_refresh_crawl_skips_open_brackets(tmp_path, monkeypatch, fixture_html):
    """The failure of 2027-01-01: thousands of open-qualifier matches crawled as tier one."""
    page = fixture_html("match-2026-gf")
    fetched = []

    def fake_fetch(path, cache_name=None, force=False):
        fetched.append(path)
        if path == "/vct-2026":
            raise FileNotFoundError(path)
        if path == "/vct-2027":
            return listing([(1, "VCT 2027: EMEA Kickoff", "ongoing"),
                            (2, "VCT 2027: EMEA Kickoff - Europe Open Qualifier", "completed"),
                            (3, "VCT 2027: EMEA Kickoff - Europe Qualifier Playoffs", "completed")])
        if path.startswith("/event/matches/"):
            eid = int(path.split("/")[3])
            n = {1: 1, 2: 600, 3: 100}[eid]
            return "".join(f'<a class="match-item" href="/{eid * 1000 + i}/x"><div class="ml-status">Completed</div>'
                           '<div class="match-item-vs-team-name">A</div><div class="match-item-vs-team-name">B</div></a>' for i in range(n))
        return page

    monkeypatch.setattr(S, "fetch", fake_fetch)
    monkeypatch.setattr(S, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(S, "active_years", lambda today=None: [2026, 2027])
    monkeypatch.setattr("sys.argv", ["scrape", "--refresh", "--no-economy"])
    S.main()
    con = sqlite3.connect(tmp_path / "t.db")
    assert dict(con.execute("SELECT event_id, tier FROM events")) == {1: "kickoff", 2: "t2", 3: "t2"}
    assert not any(p.startswith("/event/matches/2/") for p in fetched)
    assert sum(p.startswith("/3") for p in fetched) == S.QUALIFIER_TAIL and "/3099/" in fetched and "/3000/" not in fetched
    con.close()
    d = load(tmp_path / "t.db")
    assert set(d.matches["event_id"]) <= {1}


def state():
    st = State(SeriesElo(), MapElo(), PlayerElo(), PlayerForm(), RoundModel(), {10: [1, 2, 3, 4, 5]}, [], {})
    for mod, key in ((st.selo, 10), (st.melo, 10), (st.pelo, 1)):
        mod.r[key] = 1700.0
        mod.year = 2026
    return st


def frames(year):
    up = pd.DataFrame([{"team1_id": 10, "team2_id": 20, "year": year}])
    t2m = pd.DataFrame([{"game_id": g, "match_id": g, "map_order": 1, "date": pd.Timestamp(f"2026-12-{g}"),
                         "team1_id": 20, "team2_id": 10} for g in (10, 20)])
    t2p = pd.DataFrame([{"game_id": g, "team": t, "player_id": p + g} for g in (10, 20) for t in (1, 2) for p in range(100 * t, 100 * t + 5)])
    return SimpleNamespace(upcoming=up, matches=pd.DataFrame([{"year": 2026}]), t2_maps=t2m, t2_players=t2p)


def test_upcoming_season_regresses_ratings_once():
    st = state()
    prepare_for_upcoming(st, frames(2027))
    assert st.melo.r[10] == pytest.approx(1500 + 200 * st.melo.carry)
    before = dict(st.melo.r)
    st.melo.new_year(2027)
    assert st.melo.r == before
    st = state()
    prepare_for_upcoming(st, frames(2026))
    assert st.melo.r[10] == 1700


def test_newcomers_take_their_latest_qualifier_lineup():
    st = state()
    prepare_for_upcoming(st, frames(2027))
    assert st.lineups[20] == [120, 121, 122, 123, 124]
    assert st.lineups[10] == [1, 2, 3, 4, 5]      # a known tier-one line-up is never replaced


def test_focus_moves_to_the_next_champions_only_once_drawn():
    def champs(eid, name, day, drawn):
        return [{"event_id": eid, "event": name, "tier": "champions", "date": pd.Timestamp(day),
                 "series": f"Group Stage: Opening ({g})", "team1_id": 1 if drawn else None, "team2_id": 2 if drawn else None}
                for g in "AABBCCDD"]
    old = champs(1, "Valorant Champions 2026", "2026-09-24", True)
    assert pick_focus_event(pd.DataFrame(old + champs(2, "Valorant Champions 2027", "2027-09-16", False))) == (1, "Valorant Champions 2026")
    assert pick_focus_event(pd.DataFrame(old + champs(2, "Valorant Champions 2027", "2027-09-16", True))) == (2, "Valorant Champions 2027")
    assert pick_focus_event(pd.DataFrame(champs(2, "Valorant Champions 2027", "2027-09-16", False))) is None


def test_health_notices_results_that_never_arrived(tmp_path):
    db = tmp_path / "t.db"
    con = sqlite3.connect(db)
    con.executescript(S.SCHEMA)
    con.execute("INSERT INTO events VALUES (1, 2026, 'VCT 2026: China Threshold', 'league', 'China')")
    for mid, status, day in ((1, "completed", "2026-10-25"), (2, "upcoming", "2026-10-27"), (3, "upcoming", "2026-11-09")):
        con.execute("INSERT INTO matches (match_id, event_id, status, date, team1_id, team2_id, score1, score2, veto) VALUES (?,1,?,?,1,2,2,0,'')",
                    (mid, status, day + " 04:00:00"))
    con.commit()
    con.close()
    get = lambda today: next(c for c in health(db, today)["checks"] if c["check"] == "Recent series with a result recorded")
    assert get("2026-10-27")["ok"]
    assert not get("2026-11-05")["ok"]
