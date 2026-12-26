"""Weekly orchestrator (framework.md). Selects the target gameweek by deadline epoch — NOT by
finished/is_current/is_next, which can point at an already-locked gameweek in the window between
a deadline and Monday/Tuesday processing. Runs daily; a 'within N days of deadline' guard makes
most days a cheap no-op rather than needing a fragile fixed weekday schedule."""
import csv
import glob
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone

from agents.data_agent import fetch_bootstrap
from agents.recommend import build_recommendation
from agents.report import REPORTS_DIR, write_projections, write_report

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOGS_DIR = os.path.join(PROJECT_ROOT, "logs")
RUN_LOG_PATH = os.path.join(LOGS_DIR, "run-log.csv")
DEADLINE_GUARD_DAYS = 3
FIRST_MODELED_GW = 3  # GW1-2 have no reliable projection — framework.md
RUN_LOG_COLUMNS = ["timestamp", "target_gw", "status", "data_mode", "sources_ok", "sources_failed"]


def select_target_gw(bootstrap, now_epoch=None):
    """Returns (target_gw, deadline_epoch) for the event with the smallest deadline_time_epoch
    strictly greater than now. (None, None) if none exists (post-season)."""
    now_epoch = now_epoch if now_epoch is not None else time.time()
    upcoming = [e for e in bootstrap["events"] if e["deadline_time_epoch"] > now_epoch]
    if not upcoming:
        return None, None
    nearest = min(upcoming, key=lambda e: e["deadline_time_epoch"])
    return nearest["id"], nearest["deadline_time_epoch"]


def _existing_report_gameweeks(reports_dir):
    gws = set()
    for path in glob.glob(os.path.join(reports_dir, "GW*.md")):
        m = re.match(r"GW(\d+)\.md$", os.path.basename(path))
        if m:
            gws.add(int(m.group(1)))
    return gws


def detect_missed_gameweeks(bootstrap, now_epoch=None, reports_dir=REPORTS_DIR):
    """Every event (GW >= FIRST_MODELED_GW) whose deadline has passed with no report ever
    produced for it. GW1-2 are excluded — never modeled by design, not a miss."""
    now_epoch = now_epoch if now_epoch is not None else time.time()
    existing = _existing_report_gameweeks(reports_dir)
    passed = [
        e["id"] for e in bootstrap["events"]
        if e["deadline_time_epoch"] <= now_epoch and e["id"] >= FIRST_MODELED_GW
    ]
    return sorted(gw for gw in passed if gw not in existing)


def _log_heartbeat(row, run_log_path=RUN_LOG_PATH):
    os.makedirs(os.path.dirname(run_log_path), exist_ok=True)
    file_exists = os.path.exists(run_log_path)
    with open(run_log_path, "a", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=RUN_LOG_COLUMNS)
        if not file_exists:
            writer.writeheader()
        writer.writerow(row)


def _heartbeat_row(target_gw, status, data_mode="", sources_ok="", sources_failed=""):
    return {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "target_gw": target_gw if target_gw is not None else "",
        "status": status,
        "data_mode": data_mode,
        "sources_ok": sources_ok,
        "sources_failed": sources_failed,
    }


def _already_logged_missed(run_log_path):
    if not os.path.exists(run_log_path):
        return set()
    with open(run_log_path, newline="") as f:
        return {r["target_gw"] for r in csv.DictReader(f) if r.get("status") == "MISSED_GW"}


def notify(title, message):
    """Shows a Mac notification. Never raises: an alert must not break or hide the run itself."""
    script = "on run argv\ndisplay notification (item 2 of argv) with title (item 1 of argv)\nend run"
    try:
        subprocess.run(["/usr/bin/osascript", "-e", script, title, message], timeout=10, check=True, capture_output=True)
    except Exception as exc:  # noqa: BLE001 - deliberately broad, see above
        print(f"notification not shown: {exc}", file=sys.stderr)


def _failed_earlier_today(target_gw, run_log_path):
    today = datetime.now().astimezone().date()  # local day, the log itself is in UTC
    gw = "" if target_gw is None else str(target_gw)
    try:
        with open(run_log_path, newline="") as f:
            return any(
                r["status"] == "error" and r["target_gw"] == gw
                and datetime.fromisoformat(r["timestamp"]).astimezone().date() == today
                for r in csv.DictReader(f)
            )
    except Exception:  # noqa: BLE001 - no log yet or an unreadable one: alert anyway
        return False


def _record_failure(target_gw, exc, run_log_path):
    """Logs a failed run and alerts once per day and gameweek."""
    if not _failed_earlier_today(target_gw, run_log_path):
        prefix = f"GW{target_gw}: " if target_gw is not None else ""
        notify("FPL Advisor run failed", f"{prefix}{str(exc)[:200]}")
    _log_heartbeat(_heartbeat_row(target_gw, "error", sources_failed=str(exc)[:200]), run_log_path=run_log_path)


def run_weekly(now_epoch=None, run_log_path=RUN_LOG_PATH, reports_dir=REPORTS_DIR):
    """Main entry point, called daily by launchd. Always writes at least one heartbeat row —
    including on a failure at the very first network call, which a real launchd run hit
    (transient DNS failure, 2026-08-29) with no heartbeat logged before this fix."""
    now_epoch = now_epoch if now_epoch is not None else time.time()

    try:
        bootstrap = fetch_bootstrap()
        already_logged = _already_logged_missed(run_log_path)
        missed = detect_missed_gameweeks(bootstrap, now_epoch=now_epoch, reports_dir=reports_dir)
        new_misses = [gw for gw in missed if str(gw) not in already_logged]
        if new_misses:
            notify("FPL Advisor missed a gameweek", f"No pick was made for {', '.join(f'GW{gw}' for gw in new_misses)}.")
        for gw in missed:
            _log_heartbeat(_heartbeat_row(gw, "MISSED_GW"), run_log_path=run_log_path)

        target_gw, deadline_epoch = select_target_gw(bootstrap, now_epoch=now_epoch)
    except Exception as exc:
        _record_failure(None, exc, run_log_path)
        raise

    if target_gw is None:
        _log_heartbeat(_heartbeat_row(None, "no_op", sources_failed="post_season"), run_log_path=run_log_path)
        return None

    days_until_deadline = (deadline_epoch - now_epoch) / 86400
    if days_until_deadline > DEADLINE_GUARD_DAYS:
        _log_heartbeat(_heartbeat_row(target_gw, "no_op"), run_log_path=run_log_path)
        return None

    if target_gw < FIRST_MODELED_GW:
        _log_heartbeat(_heartbeat_row(target_gw, "no_op", sources_failed="too_early"), run_log_path=run_log_path)
        return None

    try:
        recommendation, player_table = build_recommendation(target_gw)
        write_report(recommendation, player_table, reports_dir=reports_dir)
    except Exception as exc:
        _record_failure(target_gw, exc, run_log_path)
        raise

    # Additive: save every player's projection for backtesting and the website. A failure here
    # must never cost the report or the run, so it's isolated and only noted on stderr.
    try:
        write_projections(target_gw, player_table, reports_dir=reports_dir)
    except Exception as exc:  # noqa: BLE001 - deliberately broad, see above
        print(f"projections file not written: {exc}", file=sys.stderr)

    sources_ok = [s for s, st in recommendation["source_status"].items() if st["status"] == "ok"]
    sources_failed = [s for s, st in recommendation["source_status"].items() if st["status"] != "ok"]
    sources_failed += [f"unknown_status:{code}({len(names)})" for code, names in recommendation["left_out"].items()]
    _log_heartbeat(
        _heartbeat_row(
            target_gw, "ok", data_mode=recommendation["data_mode"],
            sources_ok=",".join(sources_ok), sources_failed=",".join(sources_failed),
        ),
        run_log_path=run_log_path,
    )
    return recommendation


if __name__ == "__main__":
    run_weekly()
