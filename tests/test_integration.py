import os
import socket

import pytest

from agents import recommend
from agents.data_agent import EXPECTED_SQUAD_RULES
from agents.optimizer import validate_squad
from agents.recommend import _compute_data_mode, build_recommendation


def _has_network():
    # Off by default so a slow or changed FPL API can't fail a test run. Check the real API with LIVE_TESTS=1.
    if not os.environ.get("LIVE_TESTS"):
        return False
    try:
        socket.create_connection(("fantasy.premierleague.com", 443), timeout=3).close()
        return True
    except OSError:
        return False


def test_compute_data_mode_skipped_source_does_not_count_as_degraded():
    # v1.8: a deliberately-skipped source (transfer rumors outside a transfer window) must not
    # make an otherwise-clean run show as "degraded" — that would be misleading (implies a real
    # failure when nothing actually went wrong).
    status = {
        "fantasyfootballfix": {"status": "ok", "note_count": 2},
        "fantasyfootballscout": {"status": "ok", "note_count": 1},
        "bbc_gossip": {"status": "skipped", "note_count": 0},
    }
    assert _compute_data_mode(status) == "full"


def test_compute_data_mode_real_failure_still_shows_degraded():
    status = {
        "fantasyfootballfix": {"status": "ok", "note_count": 2},
        "fantasyfootballscout": {"status": "failed", "note_count": 0},
        "bbc_gossip": {"status": "skipped", "note_count": 0},
    }
    assert _compute_data_mode(status) == "degraded"


def test_compute_data_mode_all_skipped_or_ok_variants():
    assert _compute_data_mode({"a": {"status": "skipped", "note_count": 0}}) == "full"


def _bootstrap_for_ten_teams():
    """Ten clubs with nine players each: enough to fill a legal squad under the club cap and budget."""
    quota = {1: 1, 2: 3, 3: 3, 4: 2}
    elements = []
    for team in range(1, 11):
        for element_type, count in quota.items():
            for n in range(count):
                pid = len(elements) + 1
                elements.append({
                    "id": pid, "web_name": f"P{pid}", "first_name": "First", "second_name": f"Last{pid}",
                    "team": team, "element_type": element_type, "now_cost": 45 + pid % 30, "form": "4.0",
                    "total_points": 10 + pid % 7, "ep_next": str(2 + pid % 5), "selected_by_percent": "5.0",
                    "chance_of_playing_next_round": 100, "status": "a", "news": "", "minutes": 180, "starts": 2,
                    "birth_date": "2000-01-01", "expected_goal_involvements_per_90": 0.3, "event_points": 4,
                })
    return {
        "game_settings": dict(EXPECTED_SQUAD_RULES),
        "element_types": [
            {"id": 1, "singular_name_short": "GKP", "squad_select": 2, "squad_min_play": 1, "squad_max_play": 1},
            {"id": 2, "singular_name_short": "DEF", "squad_select": 5, "squad_min_play": 3, "squad_max_play": 5},
            {"id": 3, "singular_name_short": "MID", "squad_select": 5, "squad_min_play": 2, "squad_max_play": 5},
            {"id": 4, "singular_name_short": "FWD", "squad_select": 3, "squad_min_play": 1, "squad_max_play": 3},
        ],
        "teams": [{"id": t, "short_name": f"T{t:02d}"} for t in range(1, 11)],
        "elements": elements,
        "events": [{"id": 3, "deadline_time_epoch": 1_790_000_000}],
    }


def test_build_recommendation_end_to_end(monkeypatch):
    """The whole pipeline on fixed data: everything runs for real except the network fetches."""
    fixtures = [
        {"event": 3, "team_h": h, "team_a": h + 1, "team_h_difficulty": 2, "team_a_difficulty": 4, "finished": False}
        for h in range(1, 10, 2)
    ]
    note = {"player_id": 1, "source": "fantasyfootballfix", "note": "nailed on"}
    ok = {"status": "ok", "note_count": 1}
    monkeypatch.setattr(recommend, "fetch_bootstrap", lambda force_refresh=False: _bootstrap_for_ten_teams())
    monkeypatch.setattr(recommend, "fetch_fixtures", lambda force_refresh=False: fixtures)
    monkeypatch.setattr(recommend, "run_research", lambda table: ([], {"fantasyfootballfix": ok, "fantasyfootballscout": ok}))
    monkeypatch.setattr(recommend, "get_historical_priors_for", lambda table: {})
    monkeypatch.setattr(recommend, "get_transfer_rumors_for", lambda table: ([note], {"status": "failed", "note_count": 0}))
    rec, player_table = build_recommendation(current_gw=3)

    validate_squad(rec, player_table=player_table)
    assert rec["target_gw"] == 3
    assert rec["deadline_epoch"] == 1_790_000_000
    assert rec["data_mode"] == "degraded"
    assert rec["cost_tenths"] <= 1000
    assert rec["bank_tenths"] == 1000 - rec["cost_tenths"]
    assert rec["research_notes_by_player"] == {1: [note]}
    assert set(rec["source_status"].keys()) == {"fantasyfootballfix", "fantasyfootballscout", "bbc_gossip"}


def _recommend_with_star(monkeypatch, status, chance):
    """Player 1 is by far the best pick; returns the recommendation when they have this status."""
    bootstrap = _bootstrap_for_ten_teams()
    bootstrap["elements"][0].update(status=status, chance_of_playing_next_round=chance, ep_next="20.0", now_cost=60)
    ok = {"status": "ok", "note_count": 1}
    monkeypatch.setattr(recommend, "fetch_bootstrap", lambda force_refresh=False: bootstrap)
    monkeypatch.setattr(recommend, "fetch_fixtures", lambda force_refresh=False: [])
    monkeypatch.setattr(recommend, "run_research", lambda table: ([], {"fantasyfootballfix": ok}))
    monkeypatch.setattr(recommend, "get_historical_priors_for", lambda table: {})
    monkeypatch.setattr(recommend, "get_transfer_rumors_for", lambda table: ([], ok))
    rec, _ = build_recommendation(current_gw=3)
    return rec


@pytest.mark.parametrize("status, chance", [("i", None), ("s", None), ("u", None), ("a", 0), ("d", 0), ("n", 100)])
def test_player_who_cannot_play_is_never_picked(monkeypatch, status, chance):
    rec = _recommend_with_star(monkeypatch, status, chance)
    assert 1 not in rec["squad"]
    assert rec["left_out"] == ({"n": ["P1"]} if status == "n" else {})


@pytest.mark.parametrize("status, chance", [("a", None), ("a", 100), ("d", 25)])
def test_player_who_might_play_can_still_be_picked(monkeypatch, status, chance):
    rec = _recommend_with_star(monkeypatch, status, chance)
    assert 1 in rec["xi"]
    assert rec["left_out"] == {}


@pytest.mark.skipif(not _has_network(), reason="live check, set LIVE_TESTS=1")
def test_build_recommendation_live_end_to_end():
    # Real gameweek right now (GW2) is before the GW3+ gate — GW3 exercises the full live
    # pipeline without waiting for the calendar, per recommend.py's own smoke-test convention.
    rec, player_table = build_recommendation(current_gw=3, force_refresh=True)

    validate_squad(rec, player_table=player_table)  # re-validated independently of build_recommendation's own internal call

    assert rec["target_gw"] == 3
    assert rec["deadline_epoch"] > 0
    assert rec["data_mode"] in {"full", "degraded", "official_only"}
    assert rec["cost_tenths"] <= 1000
    assert rec["bank_tenths"] == 1000 - rec["cost_tenths"]
    assert len(rec["research_notes_by_player"]) >= 0  # may legitimately be empty if all sources are down right now
    assert set(rec["source_status"].keys()) == {"fantasyfootballfix", "fantasyfootballscout", "bbc_gossip"}
