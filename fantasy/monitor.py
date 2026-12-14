"""
Cloud Fantasy Football Watchdog
-------------------------------
Monitors example_user's Sleeper leagues for:
  1. Inactive / Out / IR / Doubtful / Questionable / Bye / Empty starters (via Sleeper public API)
  2. Optional Fantasy Footballers Ultimate Dashboard lineup conflicts (via Playwright + GitHub Secrets)

Alerts via Gmail SMTP, Discord/Slack webhook, and/or ntfy.sh push notification.
"""

import base64
import hashlib
import json
import os
import re
import smtplib
import sys
import traceback
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import requests

SLEEPER_BASE = "https://api.sleeper.app/v1"
SLEEPER_USERNAME = os.getenv("SLEEPER_USERNAME", "")
ALWAYS_NOTIFY = os.getenv("ALWAYS_NOTIFY", "false").lower() == "true"
IS_MANUAL = os.getenv("IS_MANUAL", "false").lower() == "true"
SELF_TEST_FAILED = os.getenv("SELF_TEST_FAILED", "false").lower() == "true"
JUDGMENT_CALL_MAX_DELTA = float(os.getenv("JUDGMENT_CALL_MAX_DELTA", "5.0"))
STATE_FILE = Path(os.getenv("ALERT_STATE_FILE", ".alert_state.json"))
PLAYERS_CACHE_FILE = Path(os.getenv("PLAYERS_CACHE_FILE", ".players_cache.json"))

# Statuses that trigger an alert if a player is in a starting slot
CRITICAL_INJURY_STATUSES = {"Out", "IR", "PUP", "SUS", "Doubtful", "COV"}
WARNING_INJURY_STATUSES = {"Questionable"}

ALL_NFL_TEAMS = {
    "ARI", "ATL", "BAL", "BUF", "CAR", "CHI", "CIN", "CLE",
    "DAL", "DEN", "DET", "GB", "HOU", "IND", "JAX", "KC",
    "LAC", "LAR", "LV", "MIA", "MIN", "NE", "NO", "NYG",
    "NYJ", "PHI", "PIT", "SEA", "SF", "TB", "TEN", "WAS",
}
ESPN_TO_SLEEPER_TEAM = {"WSH": "WAS", "LA": "LAR"}


def _ct_today() -> str:
    """Return current America/Chicago date (YYYY-MM-DD)."""
    try:
        tz = ZoneInfo("America/Chicago")
    except ZoneInfoNotFoundError:
        tz = timezone(timedelta(hours=-6))
    return datetime.now(tz).strftime("%Y-%m-%d")


def get_bye_teams(week: int, season: str) -> set[str]:
    """Return Sleeper team abbreviations on BYE for the given NFL regular-season week."""
    try:
        url = f"https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard?seasontype=2&week={week}"
        resp = requests.get(url, headers={"User-Agent": "FantasyWatchdog/1.0"}, timeout=15)
        resp.raise_for_status()
        data = resp.json()
        playing = set()
        for ev in data.get("events") or []:
            for comp in ev.get("competitions") or []:
                for competitor in comp.get("competitors") or []:
                    abbr = ((competitor.get("team") or {}).get("abbreviation") or "").upper()
                    if abbr:
                        playing.add(ESPN_TO_SLEEPER_TEAM.get(abbr, abbr))
        if len(playing) >= 20:
            return ALL_NFL_TEAMS - playing
    except Exception as exc:
        print(f"Warning: could not fetch bye teams for week {week}: {exc}")
    return set()


def sleeper_get(endpoint: str, timeout: int = 30) -> Any:
    url = f"{SLEEPER_BASE}/{endpoint.lstrip('/')}"
    resp = requests.get(url, headers={"User-Agent": "FantasyWatchdog/1.0"}, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


def get_sleeper_players(today_str: str) -> dict[str, Any]:
    """Load Sleeper players/nfl from daily cache file, falling back to a live fetch."""
    if PLAYERS_CACHE_FILE.exists():
        try:
            cached = json.loads(PLAYERS_CACHE_FILE.read_text(encoding="utf-8"))
            if isinstance(cached, dict) and cached.get("date") == today_str and isinstance(cached.get("players"), dict):
                return cached["players"]
        except Exception as exc:
            print(f"Warning: players cache unreadable ({exc}); fetching live.")

    players = sleeper_get("players/nfl", timeout=60)
    try:
        PLAYERS_CACHE_FILE.write_text(
            json.dumps({"date": today_str, "players": players}),
            encoding="utf-8",
        )
    except Exception as exc:
        print(f"Warning: could not write players cache: {exc}")
    return players


POS_ORDER = {"QB": 0, "RB": 1, "WR": 2, "TE": 3, "K": 4, "DEF": 5}
STATUS_TAG = {"Questionable": "Q", "Doubtful": "D", "Out": "OUT", "IR": "IR", "PUP": "PUP", "SUS": "SUS", "COV": "COV"}


def player_label(pid: str, players: dict[str, Any], bye_teams: set[str]) -> tuple[int, str]:
    """(sort key, 'Name (POS-TEAM, TAG)') for a roster line. Tags: injury status and BYE."""
    p = players.get(pid) or {}
    name = p.get("full_name") or f"{p.get('first_name', '')} {p.get('last_name', '')}".strip() or pid
    team = p.get("team") or "FA"
    pos = p.get("position") or "?"
    tags = []
    if p.get("injury_status"):
        tags.append(STATUS_TAG.get(p["injury_status"], p["injury_status"]))
    if team in bye_teams:
        tags.append("BYE")
    inner = f"{pos}-{team}" + (f", {', '.join(tags)}" if tags else "")
    return POS_ORDER.get(pos, 9), f"{name} ({inner})"


def roster_groups(roster: dict[str, Any], players: dict[str, Any], bye_teams: set[str]) -> dict[str, list[str]]:
    """Bench (roster minus starters, IR and taxi), IR and taxi lists, sorted by position."""
    starters = {str(x) for x in (roster.get("starters") or [])}
    reserve = [str(x) for x in (roster.get("reserve") or [])]
    taxi = [str(x) for x in (roster.get("taxi") or [])]
    held = set(reserve) | set(taxi)
    bench = [str(x) for x in (roster.get("players") or []) if str(x) not in starters and str(x) not in held]

    def labels(ids: list[str]) -> list[str]:
        return [lbl for _, lbl in sorted((player_label(i, players, bye_teams) for i in ids if i and i != "0"),
                                         key=lambda t: (t[0], t[1]))]

    return {"bench": labels(bench), "ir": labels(reserve), "taxi": labels(taxi)}


def check_sleeper(today_str: str | None = None) -> dict[str, Any]:
    """Audit all active-lineup Sleeper leagues for inactive/injured/bye/empty starters."""
    today_str = today_str or _ct_today()
    state = sleeper_get("state/nfl")
    season = str(state.get("season", "2026"))
    week = state.get("display_week") or state.get("week") or 1

    user = sleeper_get(f"user/{SLEEPER_USERNAME}")
    if not user:
        raise RuntimeError(f"Sleeper user '{SLEEPER_USERNAME}' not found")
    user_id = user["user_id"]

    leagues = sleeper_get(f"user/{user_id}/leagues/nfl/{season}") or []
    players = get_sleeper_players(today_str)
    bye_teams = get_bye_teams(int(week), season) if state.get("season_type") == "regular" else set()

    league_reports = []
    critical_alerts = []
    warning_alerts = []
    starter_names_by_league: dict[str, list[tuple[str, str]]] = {}

    for lg in leagues:
        settings = lg.get("settings") or {}
        is_best_ball = bool(settings.get("best_ball"))
        lid = lg["league_id"]
        lname = lg.get("name", lid)

        if is_best_ball:
            league_reports.append({
                "name": lname,
                "league_id": lid,
                "best_ball": True,
                "issues": [],
                "note": "Best Ball — skipped lineup check",
            })
            continue

        rosters = sleeper_get(f"league/{lid}/rosters") or []
        my_roster = next((r for r in rosters if r.get("owner_id") == user_id), None)
        if not my_roster:
            continue

        matchups = sleeper_get(f"league/{lid}/matchups/{week}") or []
        my_matchup = next((m for m in matchups if m.get("roster_id") == my_roster["roster_id"]), None)
        pts_list = (my_matchup or {}).get("starters_points") or []

        positions = lg.get("roster_positions") or []
        starter_slots = [p for p in positions if p not in ("BN", "IR", "TAXI")]
        starter_ids = [str(x) for x in (my_roster.get("starters") or [])]

        issues = []
        league_starter_names = []
        for idx, pid in enumerate(starter_ids):
            slot = starter_slots[idx] if idx < len(starter_slots) else f"SLOT{idx+1}"
            pts = pts_list[idx] if idx < len(pts_list) else 0

            if not pid or pid == "0":
                msg = f"{lname}: EMPTY starter slot at {slot}"
                issues.append(("CRITICAL", msg))
                critical_alerts.append(msg)
                continue

            p = players.get(pid) or {}
            name = p.get("full_name") or f"{p.get('first_name', '')} {p.get('last_name', '')}".strip() or pid
            last_name = p.get("last_name") or name.split()[-1]
            team = p.get("team") or "FA"
            pos = p.get("position") or "?"
            if pos != "DEF" and last_name:
                league_starter_names.append((name, last_name))
            inj = p.get("injury_status") or ""
            body = p.get("injury_body_part") or ""
            status = p.get("status") or ""

            # If player already scored points this week, they already played (e.g., Thu/Fri)
            already_played_note = f" (already scored {pts} pts)" if pts and pts != 0 else ""

            if team in bye_teams:
                msg = f"{lname}: BYE - {name} ({pos}-{team}) at {slot}"
                issues.append(("CRITICAL", msg))
                critical_alerts.append(msg)
            elif inj in CRITICAL_INJURY_STATUSES:
                if not already_played_note:
                    msg = f"{lname}: {inj.upper()} - {name} ({pos}-{team}) at {slot}" + (f" ({body})" if body else "")
                    issues.append(("CRITICAL", msg))
                    critical_alerts.append(msg)
            elif status and status not in ("Active", "") and pos != "DEF":
                if not already_played_note:
                    msg = f"{lname}: {status.upper()} - {name} ({pos}-{team}) at {slot}"
                    issues.append(("CRITICAL", msg))
                    critical_alerts.append(msg)
            elif inj in WARNING_INJURY_STATUSES:
                if not already_played_note:
                    msg = f"{lname}: QUESTIONABLE - {name} ({pos}-{team}) at {slot}" + (f" ({body})" if body else "")
                    issues.append(("WARNING", msg))
                    warning_alerts.append({
                        "msg": msg,
                        "dedup_key": f"{lname}|{pid}|{inj.lower()}",
                    })

        starter_names_by_league[lname] = league_starter_names
        league_reports.append({
            "name": lname,
            "league_id": lid,
            "best_ball": False,
            "issues": issues,
            "roster": roster_groups(my_roster, players, bye_teams),
        })

    return {
        "season": season,
        "week": week,
        "leagues": league_reports,
        "critical": critical_alerts,
        "warnings": warning_alerts,
        "starter_names_by_league": starter_names_by_league,
    }


def evaluate_ff_league_conflict(
    league_name: str,
    cur_pts: float | None,
    sug_pts: float | None,
    out_of_sync_players: list[str],
    to_start: list[str],
    to_bench: list[str],
    max_judgment_delta: float = JUDGMENT_CALL_MAX_DELTA,
) -> tuple[dict[str, Any] | None, str]:
    """
    Pure helper that turns a league's Ultimate Dashboard check into a conflict dict (or None)
    and a formatted swap_detail string.

    Enforces:
    1. Out-of-sync check runs FIRST: if the dashboard's Current lineup does not match Sleeper,
       never emit a swap suggestion — only emit an out-of-sync alert.
    2. If a swap has a "Start" side but no "Bench" side, treat it as unreliable / out of sync.
    """
    if out_of_sync_players:
        msg = f"{league_name}: FF Dashboard out of sync with Sleeper (missing: {', '.join(out_of_sync_players)})"
        sorted_missing = ",".join(sorted(p.strip().lower() for p in out_of_sync_players))
        return {"msg": msg, "severity": "dedup", "dedup_key": f"{league_name}|out_of_sync|{sorted_missing}"}, ""

    delta = round(sug_pts - cur_pts, 1) if (cur_pts is not None and sug_pts is not None) else None
    if delta is None or delta <= 0.2:
        return None, ""

    # Incomplete swap (Start without Bench) indicates stale/mismatched DOM state
    if to_start and not to_bench:
        msg = f"{league_name}: FF Dashboard out of sync with Sleeper (incomplete swap: Start {', '.join(to_start)})"
        sorted_start = ",".join(sorted(p.strip().lower() for p in to_start))
        return {"msg": msg, "severity": "dedup", "dedup_key": f"{league_name}|out_of_sync|incomplete:{sorted_start}"}, ""

    parts = []
    if to_start:
        parts.append("Start " + ", ".join(to_start))
    if to_bench:
        parts.append("Bench " + ", ".join(to_bench))
    swap_detail = "; ".join(parts)

    severity = "judgment" if delta <= max_judgment_delta else "serious"
    if swap_detail:
        msg = f"{league_name} (+{delta} pts): {swap_detail}"
    else:
        msg = f"{league_name}: FF recommends lineup change (+{delta} pts: {sug_pts} vs {cur_pts})"
    dedup_key = f"{league_name}|{swap_detail or 'ff_conflict'}"
    return {"msg": msg, "severity": severity, "dedup_key": dedup_key}, swap_detail


def check_fantasy_footballers(sleeper_starters: dict[str, list[tuple[str, str]]] | None = None) -> dict[str, Any]:
    """
    Optional Playwright check against The Fantasy Footballers Ultimate Dashboard.
    Requires either FF_STORAGE_STATE_B64 (Playwright storage_state JSON, base64-encoded)
    or FF_USERNAME + FF_PASSWORD in environment / GitHub Secrets.

    If a CAPTCHA or bot-protection page is encountered, stops cleanly without bypassing.
    """
    storage_b64 = os.getenv("FF_STORAGE_STATE_B64", "").strip()
    ff_user = os.getenv("FF_USERNAME", "").strip()
    ff_pass = os.getenv("FF_PASSWORD", "").strip()

    if not storage_b64 and not (ff_user and ff_pass):
        return {
            "enabled": False,
            "status": "skipped",
            "note": "No FootClan credentials configured (set FF_STORAGE_STATE_B64 or FF_USERNAME/FF_PASSWORD secrets).",
            "conflicts": [],
            "league_results": [],
        }

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return {
            "enabled": True,
            "status": "error",
            "note": "Playwright not installed.",
            "conflicts": [],
            "league_results": [],
        }

    conflicts = []
    league_results = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context_kwargs: dict[str, Any] = {
            "viewport": {"width": 1440, "height": 900},
            "user_agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
        }
        if storage_b64:
            try:
                state_json = json.loads(base64.b64decode(storage_b64).decode("utf-8"))
                context_kwargs["storage_state"] = state_json
            except Exception as exc:
                browser.close()
                return {
                    "enabled": True,
                    "status": "error",
                    "note": f"Failed to decode FF_STORAGE_STATE_B64: {exc}",
                    "conflicts": [],
                    "league_results": [],
                }

        context = browser.new_context(**context_kwargs)
        page = context.new_page()
        page.set_default_timeout(25000)

        try:
            dashboard_url = "https://www.thefantasyfootballers.com/footclan/ultimate-dashboard/?tool=optimizer"
            page.goto(dashboard_url, wait_until="domcontentloaded")
            page.wait_for_timeout(3000)

            body_text = page.inner_text("body")
            # Detect Cloudflare / CAPTCHA challenge — never attempt to bypass
            lower_text = body_text.lower()
            if any(k in lower_text for k in ("verify you are human", "just a moment", "cf-turnstile", "captcha")):
                return {
                    "enabled": True,
                    "status": "blocked_bot_check",
                    "note": "FootClan check skipped: site served a human verification / CAPTCHA challenge on the cloud runner.",
                    "conflicts": [],
                    "league_results": [],
                }

            # If redirected to login or not signed in, try username/password login if provided
            if "login" in page.url.lower() or "log in" in lower_text[:500] or "join the footclan" in lower_text[:1000]:
                if not (ff_user and ff_pass):
                    return {
                        "enabled": True,
                        "status": "auth_expired",
                        "note": "FootClan session cookie expired; refresh FF_STORAGE_STATE_B64 secret.",
                        "conflicts": [],
                        "league_results": [],
                    }
                page.goto("https://www.thefantasyfootballers.com/login/", wait_until="domcontentloaded")
                page.wait_for_timeout(2000)
                login_text = page.inner_text("body").lower()
                if any(k in login_text for k in ("verify you are human", "just a moment", "captcha")):
                    return {
                        "enabled": True,
                        "status": "blocked_bot_check",
                        "note": "FootClan login skipped: CAPTCHA / human verification detected.",
                        "conflicts": [],
                        "league_results": [],
                    }

                # Fill WordPress login form specifically (avoid navbar search inputs)
                user_loc = page.locator("input#user_login, input[name='log'], form input[type='email'], form input[name='username']").first
                pass_loc = page.locator("input#user_pass, input[name='pwd'], form input[type='password']").first
                user_loc.fill(ff_user)
                pass_loc.fill(ff_pass)

                submit_loc = page.locator("input#wp-submit, input[name='wp-submit'], button:has-text('Log In'), button:has-text('Login'), input[value*='Log In']")
                if submit_loc.count() > 0:
                    submit_loc.first.click()
                else:
                    pass_loc.press("Enter")
                page.wait_for_timeout(5000)

                page.goto(dashboard_url, wait_until="domcontentloaded")
                page.wait_for_timeout(5000)
                if "login" in page.url.lower():
                    return {
                        "enabled": True,
                        "status": "auth_failed",
                        "note": "FootClan login did not succeed (check FF_USERNAME / FF_PASSWORD or use FF_STORAGE_STATE_B64 if using Patreon login).",
                        "conflicts": [],
                        "league_results": [],
                    }

            # Map FootClan team option values/labels to friendly Sleeper league names
            friendly_names = {
                "1837915": "HALP",
                "1989248": "A League for Ants",
                "1989282": "Dy-NASTY",
                "1989274": "DyNastyMN",
                "1989295": "Thames Family League",
            }
            best_ball_ids = {"1989295"}

            select_loc = page.locator("select.ffb-league-scoring")
            select_loc.wait_for(state="attached", timeout=15000)

            options = []
            opt_locs = select_loc.locator("option")
            for i in range(opt_locs.count()):
                opt = opt_locs.nth(i)
                val = (opt.get_attribute("value") or "").strip()
                label = (opt.inner_text() or "").strip()
                if val and label and val.isdigit():
                    options.append((val, friendly_names.get(val, label)))

            def read_scores() -> tuple[float | None, float | None]:
                cur_loc = page.locator(".ffb-lineup-optimizer--toggle--score#current span.score")
                sug_loc = page.locator(".ffb-lineup-optimizer--toggle--score#optimized span.score")
                cur_pts = None
                sug_pts = None
                if cur_loc.count() > 0:
                    m = re.search(r"[0-9]+(?:\.[0-9]+)?", cur_loc.first.inner_text())
                    if m:
                        cur_pts = float(m.group(0))
                if sug_loc.count() > 0:
                    m = re.search(r"[0-9]+(?:\.[0-9]+)?", sug_loc.first.inner_text())
                    if m:
                        sug_pts = float(m.group(0))
                return cur_pts, sug_pts

            def read_rows_by_selector(sel: str) -> list[tuple[str, str]]:
                """Return list of (player_name, proj_pts) for rows matching CSS selector."""
                rows = []
                row_locs = page.locator(sel)
                for i in range(row_locs.count()):
                    r = row_locs.nth(i)
                    name_loc = r.locator(".player-name a, .player-name")
                    score_loc = r.locator(".score")
                    if name_loc.count() > 0:
                        pname = re.sub(r"\s+", " ", name_loc.first.inner_text()).strip()
                        pts_txt = score_loc.first.inner_text().strip() if score_loc.count() > 0 else ""
                        if pname:
                            rows.append((pname, pts_txt))
                return rows

            def read_starter_rows(only_move_up: bool = False) -> list[tuple[str, str]]:
                """Return list of (player_name, proj_pts) from the active roster's starters."""
                sel = (
                    ".ffb-lineup-optimizer--roster.active .ffb-lineup-optimizer--starters .ffb-lineup-optimizer--row.move-up:not(.locked)"
                    if only_move_up
                    else ".ffb-lineup-optimizer--roster.active .ffb-lineup-optimizer--starters .ffb-lineup-optimizer--row:not(.header):not(.empty)"
                )
                return read_rows_by_selector(sel)

            def ensure_view(target: str) -> None:
                """Ensure 'current' or 'optimized' view is active in Lineup Optimizer."""
                is_opt_active = page.locator(".ffb-lineup-optimizer--toggle--score#optimized.active").count() > 0
                want_opt = (target == "optimized")
                if is_opt_active != want_opt:
                    toggle = page.locator(".ffb-lineup-optimizer--toggle label.toggle-label[for='lineup-toggle']")
                    if toggle.count() > 0:
                        toggle.first.click(force=True)
                        page.wait_for_timeout(1000)

            for val, league_name in options:
                if val in best_ball_ids or "thames" in league_name.lower():
                    continue
                try:
                    select_loc.select_option(val)
                    page.wait_for_timeout(2000)

                    # Click "Sync Team" if enabled (not on cooldown) so Sleeper roster is fresh
                    sync_btn = page.locator(".ffb-league-scoring--sync button")
                    if sync_btn.count() > 0 and sync_btn.first.is_enabled():
                        sync_btn.first.click()
                        page.wait_for_timeout(5000)
                    else:
                        page.wait_for_timeout(2000)

                    cur_pts, sug_pts = read_scores()
                    delta = round(sug_pts - cur_pts, 1) if (cur_pts is not None and sug_pts is not None) else None

                    expected_starters = (sleeper_starters or {}).get(league_name) or []
                    expected_last_lower = {ln.lower() for _, ln in expected_starters}

                    # 1. Run out-of-sync check FIRST on Current Lineup before reading any Suggested swaps
                    ensure_view("current")
                    cur_starters = read_starter_rows(only_move_up=False)
                    cur_text_lower = " ".join(n.lower() for n, _ in cur_starters)
                    out_of_sync_players = []
                    if expected_starters and cur_starters:
                        for full_n, ln in expected_starters:
                            if ln.lower() not in cur_text_lower:
                                out_of_sync_players.append(full_n)

                    # 2. Only read Suggested swaps if the dashboard matches Sleeper
                    to_start: list[str] = []
                    to_bench: list[str] = []
                    if not out_of_sync_players and delta is not None and delta > 0.2:
                        ensure_view("optimized")
                        sug_starters = read_starter_rows(only_move_up=False)
                        move_up_rows = read_starter_rows(only_move_up=True)
                        move_down_rows = read_rows_by_selector(
                            ".ffb-lineup-optimizer--roster.active .ffb-lineup-optimizer--bench .ffb-lineup-optimizer--row.move-down:not(.locked)"
                        )
                        sug_text_lower = " ".join(n.lower() for n, _ in sug_starters)

                        if move_up_rows:
                            to_start = [f"{n} ({p})" if p else n for n, p in move_up_rows]
                        else:
                            to_start = [
                                f"{n} ({p})" if p else n
                                for n, p in sug_starters
                                if not any(ln in n.lower() for ln in expected_last_lower)
                            ]

                        if move_down_rows:
                            to_bench = [f"{n} ({p})" if p else n for n, p in move_down_rows]
                        else:
                            to_bench = [
                                full_n for full_n, ln in expected_starters
                                if sug_text_lower and ln.lower() not in sug_text_lower
                            ]

                    conflict, swap_detail = evaluate_ff_league_conflict(
                        league_name=league_name,
                        cur_pts=cur_pts,
                        sug_pts=sug_pts,
                        out_of_sync_players=out_of_sync_players,
                        to_start=to_start,
                        to_bench=to_bench,
                    )

                    league_results.append({
                        "league": league_name,
                        "current_pts": cur_pts,
                        "suggested_pts": sug_pts,
                        "delta": delta,
                        "swap_detail": swap_detail,
                        "out_of_sync": out_of_sync_players,
                    })

                    if conflict:
                        conflicts.append(conflict)
                except Exception as exc:
                    short_err = (str(exc).splitlines()[0] if str(exc) else type(exc).__name__)[:120]
                    league_results.append({
                        "league": league_name,
                        "current_pts": None,
                        "suggested_pts": None,
                        "delta": None,
                        "error": short_err,
                    })
                    conflicts.append({
                        "msg": f"{league_name}: FF check error: {short_err}",
                        "severity": "dedup",
                        "dedup_key": f"{league_name}|ff_error",
                    })

            all_errored = bool(league_results) and all(lr.get("error") for lr in league_results)
            return {
                "enabled": True,
                "status": "error" if all_errored else "ok",
                "note": (
                    "All active leagues failed on Ultimate Dashboard."
                    if all_errored
                    else f"Checked {len(league_results)} active league(s) on Ultimate Dashboard."
                ),
                "conflicts": conflicts,
                "league_results": league_results,
            }
        except Exception as exc:
            return {
                "enabled": True,
                "status": "error",
                "note": f"FootClan check error: {exc}",
                "conflicts": [],
                "league_results": [],
            }
        finally:
            browser.close()


def load_sent_dedup_keys(today_str: str, state_file: Path = STATE_FILE) -> set[str]:
    if not state_file.exists():
        return set()
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        if data.get("date") == today_str:
            return set(data.get("sent_keys") or [])
    except Exception:
        pass
    return set()


def save_sent_dedup_keys(today_str: str, keys: set[str], state_file: Path = STATE_FILE) -> None:
    try:
        state_file.write_text(
            json.dumps({"date": today_str, "sent_keys": sorted(keys)}, indent=2),
            encoding="utf-8",
        )
    except Exception as exc:
        print(f"Warning: could not save alert state: {exc}")


def format_report(
    sleeper_res: dict[str, Any],
    ff_res: dict[str, Any],
    sent_dedup_keys: set[str],
    always_notify: bool | None = None,
    self_test_failed: bool | None = None,
) -> tuple[str, str, str, bool, set[str]]:
    """
    Return (subject, concise_alert_body, summary_md, should_notify, new_dedup_keys).

    Deduplication rule:
    - Serious alerts (Sleeper Out/IR/Doubtful/SUS/PUP/Bye/Empty/Inactive, FF conflicts > 5.0 pts,
      or overall FF dashboard errors) ALWAYS notify on every run until resolved.
    - Once-per-day deduped alerts (Questionable starters, judgment-call FF swaps <= 5.0 pts,
      out-of-sync dashboard warnings, per-league FF errors, and self-test failures) notify ONCE
      per Central Time day, then stay silent on subsequent runs that day unless something changes.
    """
    if always_notify is None:
        always_notify = ALWAYS_NOTIFY
    if self_test_failed is None:
        self_test_failed = SELF_TEST_FAILED

    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    week = sleeper_res["week"]
    season = sleeper_res["season"]

    critical = sleeper_res["critical"]
    warnings = sleeper_res["warnings"]
    ff_conflicts = ff_res.get("conflicts") or []
    ff_issue = ff_res.get("enabled") and ff_res.get("status") != "ok"

    serious_items: list[str] = list(critical)
    dedup_items_to_notify: list[str] = []
    suppressed_items: list[str] = []
    new_dedup_keys: set[str] = set()

    def handle_dedup_item(msg: str, raw_key: str) -> None:
        # Strip projected point numbers so +/-0.1 projection drift doesn't re-alert
        norm_key = re.sub(r"\([0-9.]+\)", "", raw_key).strip().lower()
        key_hash = hashlib.sha256(norm_key.encode("utf-8")).hexdigest()[:16]
        if not always_notify and key_hash in sent_dedup_keys:
            suppressed_items.append(msg)
        else:
            dedup_items_to_notify.append(msg)
            new_dedup_keys.add(key_hash)

    # Questionable warnings: once per Central day (escalations to Out/Doubtful/etc. live in critical)
    for w in warnings:
        if isinstance(w, dict):
            handle_dedup_item(w["msg"], w.get("dedup_key", w["msg"]))
        else:
            handle_dedup_item(str(w), str(w))

    # Fantasy Footballers conflicts
    for c in ff_conflicts:
        if isinstance(c, dict):
            msg = c["msg"]
            severity = c.get("severity", "serious")
            if severity in ("judgment", "dedup"):
                handle_dedup_item(msg, c.get("dedup_key", msg))
            else:
                serious_items.append(msg)
        else:
            serious_items.append(str(c))

    if ff_issue:
        serious_items.append(f"FF Dashboard check ({ff_res['status']}): {ff_res['note']}")

    if self_test_failed:
        handle_dedup_item(
            "Watchdog self-test FAILED — check the Actions log",
            "watchdog|self_test_failed",
        )

    notify_items = serious_items + dedup_items_to_notify
    should_notify = bool(notify_items)

    if not notify_items:
        subject = "All FF Lineups Optimal"
        alert_body = "All FF Lineups Optimal"
    else:
        subject = f"FF Lineup Alert (Wk {week})"
        alert_body = "\n".join(f"- {item}" for item in notify_items)

    # Full plain-text summary for GitHub Actions Step Summary
    lines = [
        f"### Fantasy Football Watchdog — {season} Week {week}",
        f"*Checked {now_str} for `{SLEEPER_USERNAME}`*",
        "",
    ]
    if not notify_items and not suppressed_items:
        lines.append("**All FF Lineups Optimal**")
    else:
        if notify_items:
            lines.append("**Action Needed:**")
            for item in notify_items:
                lines.append(f"- {item}")
        if suppressed_items:
            lines.append("")
            lines.append("**Suppressed (already alerted today):**")
            for item in suppressed_items:
                lines.append(f"- {item}")

    lines.append("")
    lines.append("**Leagues:**")
    for lg in sleeper_res["leagues"]:
        if lg["best_ball"]:
            lines.append(f"- {lg['name']}: Skipped (Best Ball)")
        elif not lg["issues"]:
            lines.append(f"- {lg['name']}: Healthy")
        else:
            lines.append(f"- {lg['name']}: {len(lg['issues'])} flag(s)")

    lines.append("")
    lines.append(f"**Fantasy Footballers Ultimate Dashboard:** `{ff_res['status']}` — {ff_res['note']}")
    for lr in ff_res.get("league_results") or []:
        if lr.get("error"):
            lines.append(f"- {lr['league']}: ERROR — {lr['error']}")
        elif lr["current_pts"] is not None:
            lines.append(
                f"- {lr['league']}: Current {lr['current_pts']} vs Suggested {lr['suggested_pts']} (diff {lr['delta']})"
            )

    # Live benches from Sleeper (roster minus starters; IR and taxi listed separately).
    bench_lines = []
    for lg in sleeper_res["leagues"]:
        groups = lg.get("roster")
        if lg["best_ball"] or not groups:
            continue
        bench_lines.append(f"- {lg['name']} bench: {', '.join(groups['bench']) or 'none'}")
        if groups.get("ir"):
            bench_lines.append(f"- {lg['name']} IR: {', '.join(groups['ir'])}")
        if groups.get("taxi"):
            bench_lines.append(f"- {lg['name']} taxi: {', '.join(groups['taxi'])}")
    if bench_lines:
        lines.append("")
        lines.append("**Benches:**")
        lines.extend(bench_lines)

    return subject, alert_body, "\n".join(lines), should_notify, new_dedup_keys


def send_notifications(subject: str, body: str) -> None:
    """Send alerts via each configured channel independently so one failure never blocks others."""
    # 1. ntfy.sh (free instant iOS/Android push notifications — just set NTFY_TOPIC secret)
    ntfy_topic = os.getenv("NTFY_TOPIC", "").strip()
    if ntfy_topic:
        try:
            url = f"https://ntfy.sh/{ntfy_topic}"
            clean_title = re.sub(r"\s+", " ", subject.encode("ascii", "ignore").decode("ascii")).strip() or "Fantasy Watchdog Alert"
            resp = requests.post(
                url,
                data=body.encode("utf-8"),
                headers={"Title": clean_title, "Priority": "high"},
                timeout=15,
            )
            resp.raise_for_status()
            print(f"Sent ntfy.sh push notification to topic '{ntfy_topic}'.")
        except Exception as exc:
            print(f"ERROR sending ntfy.sh notification: {exc}")

    # 2. Discord / Slack webhook
    webhook_url = os.getenv("WEBHOOK_URL", "").strip()
    if webhook_url:
        try:
            payload = {"content": f"**{subject}**\n\n{body[:1800]}"} if "discord.com" in webhook_url else {"text": f"*{subject}*\n\n{body[:2800]}"}
            resp = requests.post(webhook_url, json=payload, timeout=15)
            resp.raise_for_status()
            print("Sent webhook notification.")
        except Exception as exc:
            print(f"ERROR sending webhook notification: {exc}")

    # 3. Email via SMTP (e.g., Gmail App Password)
    smtp_user = os.getenv("SMTP_USER", "").strip()
    smtp_pass = os.getenv("SMTP_PASS", "").strip()
    alert_email = os.getenv("ALERT_EMAIL", "").strip() or smtp_user
    smtp_host = os.getenv("SMTP_HOST", "smtp.gmail.com").strip()
    smtp_port = int(os.getenv("SMTP_PORT", "587"))

    if smtp_user and smtp_pass and alert_email:
        try:
            msg = MIMEMultipart("alternative")
            msg["Subject"] = subject
            msg["From"] = smtp_user
            msg["To"] = alert_email
            msg.attach(MIMEText(body, "plain", "utf-8"))
            with smtplib.SMTP(smtp_host, smtp_port, timeout=20) as server:
                server.starttls()
                server.login(smtp_user, smtp_pass)
                server.sendmail(smtp_user, [alert_email], msg.as_string())
            print(f"Sent email alert to {alert_email}.")
        except Exception as exc:
            print(f"ERROR sending email notification: {exc}")


def run_watchdog(
    today_str: str | None = None,
    state_file: Path = STATE_FILE,
    always_notify: bool | None = None,
    is_manual: bool | None = None,
    self_test_failed: bool | None = None,
    write_summary: bool = True,
    log_prefix: str = "",
    sleeper_res: dict[str, Any] | None = None,
    ff_res: dict[str, Any] | None = None,
    notify_fn=None,
) -> tuple[str, str, bool]:
    """Core watchdog execution (accepts overrides for clean offline testing)."""
    today_str = today_str or _ct_today()
    if always_notify is None:
        always_notify = ALWAYS_NOTIFY
    if is_manual is None:
        is_manual = IS_MANUAL
    if notify_fn is None:
        notify_fn = send_notifications

    sent_dedup_keys = load_sent_dedup_keys(today_str, state_file=state_file)

    if sleeper_res is None:
        sleeper_res = check_sleeper(today_str=today_str)
    if ff_res is None:
        ff_res = check_fantasy_footballers(sleeper_res.get("starter_names_by_league"))

    subject, alert_body, summary_md, should_notify, new_dedup_keys = format_report(
        sleeper_res,
        ff_res,
        sent_dedup_keys,
        always_notify=always_notify,
        self_test_failed=self_test_failed,
    )

    if log_prefix:
        print(f"{log_prefix} {subject}")
        for line in summary_md.splitlines():
            print(f"{log_prefix} {line}")
    else:
        print(subject)
        print("-" * 60)
        print(summary_md)

    # Write to GitHub Actions Step Summary only on real runs (never during self-tests)
    if write_summary:
        summary_path = os.getenv("GITHUB_STEP_SUMMARY")
        if summary_path:
            with open(summary_path, "a", encoding="utf-8") as f:
                f.write(summary_md + "\n")

    if should_notify or always_notify:
        notify_fn(subject, alert_body)
        # Never write dedup state on manual runs so test runs cannot silence real scheduled alerts
        if new_dedup_keys and not is_manual:
            save_sent_dedup_keys(today_str, sent_dedup_keys | new_dedup_keys, state_file=state_file)
    else:
        msg = "No new alerts to send (once-per-day alerts already sent today are suppressed)."
        print(f"{log_prefix} {msg}" if log_prefix else msg)

    return subject, alert_body, should_notify


def run_self_test() -> int:
    """Offline self-test verifying dedup, escalation, out-of-sync, per-league errors, manual safety, and summary isolation."""
    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        state_file = tmp / ".alert_state.json"
        fake_summary = tmp / "step_summary.md"
        orig_summary_env = os.environ.get("GITHUB_STEP_SUMMARY")
        os.environ["GITHUB_STEP_SUMMARY"] = str(fake_summary)

        try:
            today = "2026-11-29"
            clean_sleeper = {
                "season": "2026",
                "week": 12,
                "leagues": [{"name": "HALP", "best_ball": False, "issues": []}],
                "critical": [],
                "warnings": [],
            }
            clean_ff = {"enabled": True, "status": "ok", "note": "ok", "conflicts": [], "league_results": []}

            # (a) Questionable starter alerts once, then is suppressed on a second run the same day
            q_sleeper = {
                "season": "2026",
                "week": 12,
                "leagues": [{"name": "HALP", "best_ball": False, "issues": [("WARNING", "q")]}],
                "critical": [],
                "warnings": [{"msg": "HALP: QUESTIONABLE - Chris Olave (WR-NO) at WR", "dedup_key": "HALP|8144|questionable"}],
            }
            sent_calls: list[tuple[str, str]] = []
            _, body1, notify1 = run_watchdog(
                today_str=today, state_file=state_file, always_notify=False, is_manual=False,
                self_test_failed=False, write_summary=False, log_prefix="[SELF-TEST]",
                sleeper_res=q_sleeper, ff_res=clean_ff, notify_fn=lambda s, b: sent_calls.append((s, b)),
            )
            assert notify1 and "QUESTIONABLE - Chris Olave" in body1, f"Expected first Questionable alert, got: {body1}"

            _, body2, notify2 = run_watchdog(
                today_str=today, state_file=state_file, always_notify=False, is_manual=False,
                self_test_failed=False, write_summary=False, log_prefix="[SELF-TEST]",
                sleeper_res=q_sleeper, ff_res=clean_ff, notify_fn=lambda s, b: sent_calls.append((s, b)),
            )
            assert not notify2 and len(sent_calls) == 1, f"Expected second Questionable run suppressed, got notify={notify2}"

            # (b) Escalation from Questionable to Out alerts again on the same day
            out_sleeper = {
                "season": "2026",
                "week": 12,
                "leagues": [{"name": "HALP", "best_ball": False, "issues": [("CRITICAL", "out")]}],
                "critical": ["HALP: OUT - Chris Olave (WR-NO) at WR"],
                "warnings": [],
            }
            _, body3, notify3 = run_watchdog(
                today_str=today, state_file=state_file, always_notify=False, is_manual=False,
                self_test_failed=False, write_summary=False, log_prefix="[SELF-TEST]",
                sleeper_res=out_sleeper, ff_res=clean_ff, notify_fn=lambda s, b: sent_calls.append((s, b)),
            )
            assert notify3 and "OUT - Chris Olave" in body3 and len(sent_calls) == 2, f"Expected Out escalation alert, got: {body3}"

            # (c) Out-of-sync league produces NO swap alert, alerts once per day, and re-alerts if missing players change
            conflict_oos, swap_oos = evaluate_ff_league_conflict(
                league_name="A League for Ants",
                cur_pts=139.0,
                sug_pts=141.1,
                out_of_sync_players=["Rhamondre Stevenson"],
                to_start=["Tommy DeVito (13.6)"],
                to_bench=["Rhamondre Stevenson (11.5)"],
            )
            assert conflict_oos is not None and "out of sync" in conflict_oos["msg"] and "Start" not in conflict_oos["msg"]
            assert swap_oos == ""

            oos_ff = {"enabled": True, "status": "ok", "note": "ok", "conflicts": [conflict_oos], "league_results": []}
            oos_calls: list[tuple[str, str]] = []
            _, oos_body1, oos_notify1 = run_watchdog(
                today_str=today, state_file=state_file, always_notify=False, is_manual=False,
                self_test_failed=False, write_summary=False, log_prefix="[SELF-TEST]",
                sleeper_res=clean_sleeper, ff_res=oos_ff, notify_fn=lambda s, b: oos_calls.append((s, b)),
            )
            assert oos_notify1 and "out of sync" in oos_body1 and len(oos_calls) == 1

            _, _, oos_notify2 = run_watchdog(
                today_str=today, state_file=state_file, always_notify=False, is_manual=False,
                self_test_failed=False, write_summary=False, log_prefix="[SELF-TEST]",
                sleeper_res=clean_sleeper, ff_res=oos_ff, notify_fn=lambda s, b: oos_calls.append((s, b)),
            )
            assert not oos_notify2 and len(oos_calls) == 1, "Same out-of-sync conflict should be suppressed on 2nd run"

            # Different missing player set should alert again the same day
            conflict_oos_diff, _ = evaluate_ff_league_conflict(
                league_name="A League for Ants",
                cur_pts=139.0,
                sug_pts=141.1,
                out_of_sync_players=["Tetairoa McMillan"],
                to_start=[],
                to_bench=[],
            )
            oos_ff_diff = {"enabled": True, "status": "ok", "note": "ok", "conflicts": [conflict_oos_diff], "league_results": []}
            _, _, oos_notify3 = run_watchdog(
                today_str=today, state_file=state_file, always_notify=False, is_manual=False,
                self_test_failed=False, write_summary=False, log_prefix="[SELF-TEST]",
                sleeper_res=clean_sleeper, ff_res=oos_ff_diff, notify_fn=lambda s, b: oos_calls.append((s, b)),
            )
            assert oos_notify3 and len(oos_calls) == 2, "Different missing players should re-alert same day"

            # Incomplete swap (Start without Bench) is treated as out of sync
            conflict_inc, swap_inc = evaluate_ff_league_conflict(
                league_name="A League for Ants",
                cur_pts=139.0,
                sug_pts=141.1,
                out_of_sync_players=[],
                to_start=["Tommy DeVito (13.6)"],
                to_bench=[],
            )
            assert conflict_inc is not None and "out of sync" in conflict_inc["msg"] and swap_inc == ""

            # (d) Manual run (IS_MANUAL=True) does NOT write the state file
            manual_state = tmp / ".manual_state.json"
            run_watchdog(
                today_str=today, state_file=manual_state, always_notify=True, is_manual=True,
                self_test_failed=False, write_summary=False, log_prefix="[SELF-TEST]",
                sleeper_res=q_sleeper, ff_res=clean_ff, notify_fn=lambda s, b: None,
            )
            assert not manual_state.exists(), "Manual run must NOT write .alert_state.json"

            # (e) Per-league dashboard error appears in alert body and dedups once per day
            err_ff = {
                "enabled": True,
                "status": "ok",
                "note": "Checked 2 active league(s) on Ultimate Dashboard.",
                "conflicts": [{"msg": "HALP: FF check error: Timeout 25000ms", "severity": "dedup", "dedup_key": "HALP|ff_error"}],
                "league_results": [
                    {"league": "HALP", "current_pts": None, "suggested_pts": None, "delta": None, "error": "Timeout 25000ms"},
                    {"league": "Dy-NASTY", "current_pts": 98.4, "suggested_pts": 98.4, "delta": 0.0},
                ],
            }
            err_calls: list[tuple[str, str]] = []
            _, err_body, err_notify1 = run_watchdog(
                today_str=today, state_file=state_file, always_notify=False, is_manual=False,
                self_test_failed=False, write_summary=False, log_prefix="[SELF-TEST]",
                sleeper_res=clean_sleeper, ff_res=err_ff, notify_fn=lambda s, b: err_calls.append((s, b)),
            )
            assert err_notify1 and "HALP: FF check error: Timeout 25000ms" in err_body
            _, _, err_notify2 = run_watchdog(
                today_str=today, state_file=state_file, always_notify=False, is_manual=False,
                self_test_failed=False, write_summary=False, log_prefix="[SELF-TEST]",
                sleeper_res=clean_sleeper, ff_res=err_ff, notify_fn=lambda s, b: err_calls.append((s, b)),
            )
            assert not err_notify2 and len(err_calls) == 1

            # (g) Benches: roster minus starters, IR and taxi separate, after the Action Needed section
            fake_players = {
                "1": {"full_name": "Joe Burrow", "position": "QB", "team": "CIN"},
                "2": {"full_name": "Chris Olave", "position": "WR", "team": "NO", "injury_status": "Questionable"},
                "3": {"full_name": "Joe Flacco", "position": "QB", "team": "CLE"},
                "4": {"full_name": "Ladd McConkey", "position": "WR", "team": "LAC"},
                "5": {"full_name": "Bucky Irving", "position": "RB", "team": "TB", "injury_status": "IR"},
                "6": {"full_name": "Rookie Guy", "position": "WR", "team": "KC"},
            }
            groups = roster_groups(
                {"starters": ["1", "2"], "players": ["1", "2", "3", "4", "5", "6"], "reserve": ["5"], "taxi": ["6"]},
                fake_players, {"LAC"},
            )
            assert groups["bench"] == ["Joe Flacco (QB-CLE)", "Ladd McConkey (WR-LAC, BYE)"], groups
            assert groups["ir"] == ["Bucky Irving (RB-TB, IR)"] and groups["taxi"] == ["Rookie Guy (WR-KC)"], groups
            assert player_label("2", fake_players, set())[1] == "Chris Olave (WR-NO, Q)"
            bench_sleeper = dict(q_sleeper)
            bench_sleeper["leagues"] = [
                {"name": "HALP", "best_ball": False, "issues": [("WARNING", "q")], "roster": groups},
                {"name": "Best Ball X", "best_ball": True, "issues": []},
            ]
            _, _, md, _, _ = format_report(bench_sleeper, clean_ff, set(), always_notify=False, self_test_failed=False)
            assert "**Benches:**\n- HALP bench: Joe Flacco (QB-CLE), Ladd McConkey (WR-LAC, BYE)" in md, md
            assert "- HALP IR: Bucky Irving (RB-TB, IR)" in md and "- HALP taxi: Rookie Guy (WR-KC)" in md
            assert "Best Ball X bench" not in md
            assert md.index("**Action Needed:**") < md.index("**Leagues:**") < md.index("**Benches:**")

            # (f) Self-test must never write anything to GITHUB_STEP_SUMMARY
            assert not fake_summary.exists(), "Self-test must not write to GITHUB_STEP_SUMMARY"
        finally:
            if orig_summary_env is None:
                os.environ.pop("GITHUB_STEP_SUMMARY", None)
            else:
                os.environ["GITHUB_STEP_SUMMARY"] = orig_summary_env

    print("[SELF-TEST] ALL SELF-TESTS PASSED.")
    return 0


def main() -> int:
    if "--self-test" in sys.argv:
        return run_self_test()
    try:
        run_watchdog()
        return 0
    except Exception as exc:
        traceback.print_exc()
        err_msg = f"FF Watchdog FAILED: {exc}"
        try:
            send_notifications("FF Watchdog FAILED", err_msg)
        except Exception as notify_exc:
            print(f"ERROR sending failure notification: {notify_exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
