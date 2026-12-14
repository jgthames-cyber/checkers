"""
Sends each watchdog run's report to Claude's private feed, and pages the owner's phone
for urgent lineup problems (Out/IR/Doubtful/Bye/Empty/Inactive starters) and failures.

Two modes (RELAY_MODE):
  phone - fast Sleeper-only pass: page urgent problems, nothing to the feed.
  feed  - full pass (with the Fantasy Footballers check): full report to the feed.
          Pages the phone only if the whole run failed (both passes).
  both  - legacy single pass: feed + phone.

Phone pages are rate-limited per problem: first detection pages immediately, then at
most once every PAGE_COOLDOWN_MIN while it's still unresolved (state in
.phone_state.json, kept between runs by actions/cache). Manual runs never page.

Reads report.txt (stdout of monitor.py). Standard library only.
"""

import json
import os
import re
import sys
import time
import urllib.request
from pathlib import Path

FEED_TOPIC = os.getenv("FEED_TOPIC", "").strip()
PHONE_TOPIC = os.getenv("PHONE_TOPIC", "").strip()
OUTCOME = os.getenv("OUTCOME", "success").strip()  # success | failure | cancelled | skipped
OTHER_OUTCOME = os.getenv("OTHER_OUTCOME", "success").strip()  # outcome of the other pass
IS_MANUAL = os.getenv("IS_MANUAL", "false").lower() == "true"
MODE = os.getenv("RELAY_MODE", "both").strip().lower()
REPORT = Path(os.getenv("REPORT_FILE", "report.txt"))
STATE = Path(os.getenv("PHONE_STATE_FILE", ".phone_state.json"))
PAGE_COOLDOWN_MIN = int(os.getenv("PAGE_COOLDOWN_MIN", "60"))

URGENT = re.compile(
    r":\s*(OUT|IR|DOUBTFUL|BYE|SUS|SUSPENDED|PUP|COV|NFI|NA|INACTIVE|INJURED RESERVE|RESERVE"
    r"|NON FOOTBALL INJURY|FREE AGENT|CRITICAL|EMPTY starter)\b",
    re.I,
)


def action_items(report: str) -> list[str]:
    """Lines under 'Action Needed:' up to the next blank line or section."""
    items, on = [], False
    for line in report.splitlines():
        s = line.strip()
        if s.startswith("**Action Needed"):
            on = True
            continue
        if on:
            if not s or s.startswith("**"):
                on = False
                continue
            if s.startswith("- "):
                items.append(s[2:])
    return items


def urgent_items(items: list[str]) -> list[str]:
    return [i for i in items if URGENT.search(i)]


def post(topic: str, title: str, body: str, priority: str = "default") -> bool:
    if not topic:
        print(f"[no topic] {title}\n{body}")
        return True
    body = body if len(body) <= 3800 else body[:3790] + "\n...(truncated)"
    req = urllib.request.Request(
        f"https://ntfy.sh/{topic}",
        data=body.encode("utf-8"),
        headers={"Title": title.encode("ascii", "ignore").decode(), "Priority": priority},
        method="POST",
    )
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                r.read()
            return True
        except Exception as exc:  # noqa: BLE001
            print(f"post failed ({attempt + 1}): {exc}")
            time.sleep(2 * (attempt + 1))
    return False


def load_state() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def save_state(state: dict) -> None:
    STATE.write_text(json.dumps(state), encoding="utf-8")


def due_for_page(items: list[str], state: dict, now: float) -> list[str]:
    """Items not paged within the cooldown. Forget items paged > 24h ago."""
    for k in [k for k, t in state.items() if now - t > 86400]:
        del state[k]
    return [i for i in items if now - state.get(i, 0) >= PAGE_COOLDOWN_MIN * 60]


def build(report: str, outcome: str, manual: bool, mode: str = "both", other_outcome: str = "success"):
    """Return (feed_title or None, feed_body, phone_title or None, phone_items)."""
    tag = " (manual run)" if manual else ""
    start = report.find("### Fantasy Football Watchdog")
    core = report[start:] if start >= 0 else report[-3500:]
    items = action_items(report)
    urgent = urgent_items(items)
    want_feed = mode in ("feed", "both")
    want_phone = mode in ("phone", "both")
    if outcome != "success":
        tail = "\n".join(report.strip().splitlines()[-15:]) or "(no output)"
        ft = f"fantasy ERROR{tag}" if want_feed else None
        # Page a failure only when urgent checks went uncovered this run. The feed pass
        # runs last and knows whether the fast Sleeper pass also failed; the phone pass
        # never pages failures itself.
        page_fail = (not manual) and (mode == "both" or (mode == "feed" and other_outcome != "success"))
        pt = "FF Watchdog FAILED" if page_fail else None
        return ft, f"Run outcome: {outcome}\n{tail}", pt, ["The fantasy watchdog run failed. Claude has the details."]
    ft = f"fantasy {'ALERT' if items else 'report'}{tag}" if want_feed else None
    if urgent and want_phone and not manual:
        return ft, core, f"Lineup problem ({len(urgent)})", urgent
    return ft, core, None, []


FEED_LIMIT = 3800
BENCH_MARK = "\n**Benches:**"


def split_feed(title: str, body: str) -> list[tuple[str, str]]:
    """Keep a report in one post. If it is too long for ntfy, move the Benches section to a
    second post titled 'fantasy report (benches)' so the report and its action items stay whole."""
    if len(body) <= FEED_LIMIT or BENCH_MARK not in body:
        return [(title, body)]
    head, _, rest = body.partition(BENCH_MARK)
    tag = " (manual run)" if title.endswith("(manual run)") else ""
    return [(title, head.rstrip()), (f"fantasy report (benches){tag}",
             "### Fantasy Football Watchdog (benches)\n**Benches:**" + rest)]


def self_test() -> int:
    rep = """FF Lineup Alert (Wk 13)
------------------------------------------------------------
### Fantasy Football Watchdog — 2026 Week 13
*Checked 2026-11-29 17:50 UTC for `example_user`*

**Action Needed:**
- HALP: OUT - Chris Olave (WR-NO) at WR (hamstring)
- A League for Ants (+1.4 pts): Start Tommy DeVito (13.6); Bench Tetairoa McMillan (12.2)
- Dy-NASTY: QUESTIONABLE - Jaylen Warren (RB-PIT) at RB

**Suppressed (already alerted today):**
- DyNastyMN: BYE - Tyler Shough (QB-NO) at QB

**Leagues:**
- HALP: 1 flag(s)
"""
    t, body, pt, pi = build(rep, "success", False)
    assert t == "fantasy ALERT" and body.startswith("### Fantasy"), (t, body[:40])
    assert pt == "Lineup problem (1)" and "Olave" in pi[0] and len(pi) == 1, pi
    assert not any("Shough" in i for i in pi)  # suppressed section never pages the phone
    t, _, pt, _ = build(rep, "success", True)
    assert t == "fantasy ALERT (manual run)" and pt is None
    # phone mode: no feed post; feed mode: no phone page on success
    t, _, pt, _ = build(rep, "success", False, "phone")
    assert t is None and pt == "Lineup problem (1)"
    t, _, pt, _ = build(rep, "success", False, "feed")
    assert t == "fantasy ALERT" and pt is None
    clean = "All FF Lineups Optimal\n---\n### Fantasy Football Watchdog — 2026 Week 13\n**All FF Lineups Optimal**\n"
    t, _, pt, _ = build(clean, "success", False)
    assert t == "fantasy report" and pt is None
    # failures
    t, b, pt, _ = build("Traceback...\nRuntimeError: Sleeper 503", "failure", False)
    assert t == "fantasy ERROR" and pt == "FF Watchdog FAILED" and "503" in b
    t, _, pt, _ = build("Playwright timeout", "failure", False, "feed", other_outcome="success")
    assert t == "fantasy ERROR" and pt is None  # Sleeper pass worked, so no page
    t, _, pt, _ = build("both down", "failure", False, "feed", other_outcome="failure")
    assert pt == "FF Watchdog FAILED"
    t, _, pt, _ = build("x", "failure", True)
    assert pt is None  # manual failures never page
    bye = "### Fantasy Football Watchdog\n**Action Needed:**\n- HALP: BYE - Joe Burrow (QB-CIN) at QB\n- Dy-NASTY: EMPTY starter slot at K\n- Ants: CRITICAL - Joe Doe (WR-FA) at WR (Free Agent)\n"
    _, _, pt, pi = build(bye, "success", False)
    assert pt == "Lineup problem (3)" and any("Burrow" in i for i in pi) and any("EMPTY" in i for i in pi), pi
    # long reports move benches to a second post; short ones stay whole
    short = "### Fantasy Football Watchdog\n**Action Needed:**\n- HALP: x\n\n**Benches:**\n- HALP bench: A (QB-CIN)\n"
    assert split_feed("fantasy ALERT", short) == [("fantasy ALERT", short)]
    long = "### Fantasy Football Watchdog\n**Action Needed:**\n- HALP: x\n\n**Benches:**\n" + "- L bench: " + "P (WR-NO), " * 400
    parts = split_feed("fantasy ALERT", long)
    assert [t for t, _ in parts] == ["fantasy ALERT", "fantasy report (benches)"], parts
    assert "**Benches:**" not in parts[0][1] and "Action Needed" in parts[0][1]
    assert parts[1][1].startswith("### Fantasy Football Watchdog (benches)\n**Benches:**\n- L bench:")
    assert split_feed("fantasy report (manual run)", long)[1][0] == "fantasy report (benches) (manual run)"
    # cooldown
    st, now = {}, 1_000_000.0
    assert due_for_page(["a", "b"], st, now) == ["a", "b"]
    st.update({"a": now})
    assert due_for_page(["a", "b"], st, now + 15 * 60) == ["b"]
    assert due_for_page(["a"], st, now + 61 * 60) == ["a"]
    st2 = {"old": now - 90000}
    due_for_page([], st2, now)
    assert "old" not in st2
    print("RELAY SELF-TEST PASSED")
    return 0


def main() -> int:
    if "--self-test" in sys.argv:
        return self_test()
    report = REPORT.read_text(encoding="utf-8", errors="replace") if REPORT.exists() else ""
    ft, fb, pt, items = build(report, OUTCOME, IS_MANUAL, MODE, OTHER_OUTCOME)
    if ft:
        for title, body in split_feed(ft, fb):
            post(FEED_TOPIC, title, body)
    rc = 0
    if pt:
        state = load_state()
        now = time.time()
        due = items if pt == "FF Watchdog FAILED" else due_for_page(items, state, now)
        if due:
            ok = post(PHONE_TOPIC, pt, "\n".join(f"- {u}" for u in due), "high")
            if ok:
                for u in due:
                    state[u] = now
            else:
                rc = 1
            print(f"Phone: '{pt}' ({len(due)} item(s)) {'sent' if ok else 'FAILED'}")
        else:
            print(f"Phone: {len(items)} urgent item(s) already paged within {PAGE_COOLDOWN_MIN} min")
        save_state(state)
    print(f"Mode {MODE}: feed {'posted ' + repr(ft) if ft else 'skipped'}")
    return rc


if __name__ == "__main__":
    sys.exit(main())
