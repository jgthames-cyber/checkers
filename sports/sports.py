"""
Morning Sports Data (GitHub Actions)
------------------------------------
Collects exact sports data each morning and posts a compact digest to a private
ntfy feed. Claude reads it at 5:45 AM CT and writes the owner's morning sports report.

Leagues: NFL, NCAAF, NCAAB (men's), NBA, pro golf (PGA Tour, DP World, LIV).
Favorites: NFL DAL, CHI | NCAAF Vanderbilt, Baylor, TCU | NCAAB + Kansas.
Analytics: TeamRankings, ESPN FPI/BPI and KenPom ratings, a consensus power board,
poll-vs-model comparisons, and analytical player rankings. Moneylines for upcoming games.

Standard library only. Every source is optional: failures are reported, never fatal
unless everything fails.
"""

import difflib
import html
import json
import os
import re
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

CT = ZoneInfo("America/Chicago")
FEED = os.getenv("FEED_TOPIC", "").strip()
IS_MANUAL = os.getenv("IS_MANUAL", "false").lower() == "true"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
ESPN = "https://site.api.espn.com/apis/site/v2/sports"
ESPN2 = "https://site.api.espn.com/apis/v2/sports"

LEAGUES = {
    "nfl": {"label": "NFL", "path": "football/nfl", "tr": "nfl", "hfa": 1.5},
    "ncaaf": {"label": "NCAAF", "path": "football/college-football", "tr": "college-football", "hfa": 2.5,
              "groups": "80"},
    "ncaab": {"label": "NCAAB", "path": "basketball/mens-college-basketball", "tr": "ncaa-basketball",
              "hfa": 3.0, "groups": "50"},
    "nba": {"label": "NBA", "path": "basketball/nba", "tr": "nba", "hfa": 2.0},
}
FAVORITES = {
    "nfl": {"6": "Cowboys", "3": "Bears"},
    "ncaaf": {"238": "Vanderbilt", "239": "Baylor", "2628": "TCU"},
    "ncaab": {"238": "Vanderbilt", "239": "Baylor", "2628": "TCU", "2305": "Kansas"},
}
GOLF_TOURS = {"pga": "PGA Tour", "eur": "DP World Tour", "liv": "LIV Golf"}

STATUS = {}  # source -> "ok" | error text


# ------------------------------------------------------------------ helpers

def get(url, as_json=True, timeout=25):
    last = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read().decode("utf-8", errors="replace")
            return json.loads(raw) if as_json else raw
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"{type(last).__name__}: {last}")


def source(name, fn, default=None):
    try:
        out = fn()
        STATUS[name] = "ok"
        return out
    except Exception as exc:  # noqa: BLE001
        STATUS[name] = str(exc)[:140]
        print(f"[source failed] {name}: {exc}")
        return default


def norm(s):
    s = html.unescape(s or "").lower()
    s = s.replace("&", " and ").replace("'", "")
    s = re.sub(r"\(([a-z]+)\)", r" \1", s)
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    reps = {"saint ": "st ", "state": "st", "university": "", "los angeles": "la", "new york": "ny",
            "north ": "n ", "south ": "s ", "east ": "e ", "west ": "w ", "northern": "n", "southern": "s",
            "central": "c", "florida": "fla", "miami oh": "miami ohio", "miami fl": "miami"}
    s = f" {s} "
    for a, b in reps.items():
        s = s.replace(a, b)
    return re.sub(r"\s+", " ", s).strip()


def fmt_line(x):
    if x is None:
        return "n/a"
    return "PK" if abs(x) < 0.25 else f"{x:+.1f}"


def ct_now():
    return datetime.now(CT)


def recent_enough(g, now, hours=36):
    """True if the game started within the last `hours` (keeps MNF on Tuesday, drops last week)."""
    try:
        t = datetime.fromisoformat(g["date"].replace("Z", "+00:00"))
    except Exception:  # noqa: BLE001
        return False
    return now - t <= timedelta(hours=hours)


# ---------------------------------------------------------------- ESPN data

def team_label(t, rank=None):
    name = t.get("shortDisplayName") or t.get("displayName") or t.get("abbreviation") or "?"
    return f"#{rank} {name}" if rank and int(rank) <= 25 else name


def parse_event(ev):
    comp = (ev.get("competitions") or [{}])[0]
    teams = {}
    for c in comp.get("competitors") or []:
        side = c.get("homeAway")
        t = c.get("team") or {}
        rank = (c.get("curatedRank") or {}).get("current")
        teams[side] = {
            "id": str(t.get("id")),
            "abbr": t.get("abbreviation", ""),
            "label": team_label(t, rank if rank and rank != 99 else None),
            "names": [t.get("location", ""), t.get("displayName", ""), t.get("shortDisplayName", ""),
                      f"{t.get('location', '')} {t.get('name', '')}".strip()],
            "score": c.get("score"),
            "winner": c.get("winner"),
            "rank": rank if rank and rank != 99 else None,
            "record": ((c.get("records") or [{}])[0]).get("summary", ""),
        }
    st = (comp.get("status") or ev.get("status") or {}).get("type") or {}
    odds = (comp.get("odds") or [{}])[0] if comp.get("odds") else {}
    home_spread = None
    det = (odds.get("details") or "").strip()
    m = re.match(r"([A-Z0-9&]+)\s+(-?\d+(?:\.\d+)?)", det)
    if m and "home" in teams:
        fav, val = m.group(1), abs(float(m.group(2)))
        home_spread = -val if fav == teams["home"]["abbr"] else val
    elif det.upper() in ("EVEN", "PK", "PICK"):
        home_spread = 0.0
    ml_home = ml_away = None
    if odds:
        ml_home = (odds.get("homeTeamOdds") or {}).get("moneyLine")
        ml_away = (odds.get("awayTeamOdds") or {}).get("moneyLine")
        mlo = odds.get("moneyline") or {}
        if ml_home is None and mlo:
            ml_home = (((mlo.get("home") or {}).get("close") or (mlo.get("home") or {}).get("open") or {}).get("odds"))
            ml_away = (((mlo.get("away") or {}).get("close") or (mlo.get("away") or {}).get("open") or {}).get("odds"))
    return {
        "ml_home": ml_home,
        "ml_away": ml_away,
        "id": ev.get("id"),
        "date": ev.get("date", ""),
        "name": ev.get("shortName") or ev.get("name", ""),
        "state": st.get("state", ""),  # pre | in | post
        "detail": st.get("shortDetail", ""),
        "neutral": bool(comp.get("neutralSite")),
        "home": teams.get("home", {}),
        "away": teams.get("away", {}),
        "home_spread": home_spread,
        "total": odds.get("overUnder"),
        "odds_text": det,
        "broadcast": ", ".join(b for x in comp.get("broadcasts") or [] for b in x.get("names") or [])[:30],
        "note": ((comp.get("notes") or [{}])[0]).get("headline", "") if comp.get("notes") else "",
        "leaders": parse_leaders(comp, teams),
    }


def parse_leaders(comp, teams):
    """[(stat, player, team_label, displayValue)] from ESPN game leaders."""
    by_id = {t.get("id"): t.get("label") for t in teams.values()}
    out = []
    groups = list(comp.get("leaders") or [])
    for c in comp.get("competitors") or []:
        groups += c.get("leaders") or []
    for grp in groups:
        stat = grp.get("name") or grp.get("abbreviation") or ""
        for ld in (grp.get("leaders") or [])[:1]:
            a = ld.get("athlete") or {}
            tid = str((ld.get("team") or {}).get("id") or (a.get("team") or {}).get("id") or "")
            out.append((stat, a.get("displayName") or a.get("shortName") or "?", by_id.get(tid, ""),
                        ld.get("displayValue") or str(ld.get("value", ""))))
    return out


THRESHOLDS = {
    # stat name -> (regex for the number, minimum) per league
    "nfl": {"passingYards": (r"(\d+) YDS", 350), "rushingYards": (r"(\d+) YDS", 140),
            "receivingYards": (r"(\d+) YDS", 140)},
    "ncaaf": {"passingYards": (r"(\d+) YDS", 400), "rushingYards": (r"(\d+) YDS", 200),
              "receivingYards": (r"(\d+) YDS", 180)},
    "ncaab": {"points": (r"^(\d+)", 30), "rebounds": (r"^(\d+)", 17), "assists": (r"^(\d+)", 12)},
    "nba": {"points": (r"^(\d+)", 40), "rebounds": (r"^(\d+)", 20), "assists": (r"^(\d+)", 15)},
}
TD_RE = re.compile(r"(\d+) TD")


def standouts(key, games):
    rules = THRESHOLDS.get(key, {})
    out = []
    for g in games:
        if g["state"] != "post":
            continue
        for stat, player, team, val in g.get("leaders") or []:
            rule = rules.get(stat)
            if not rule:
                continue
            m = re.search(rule[0], val)
            n = int(m.group(1)) if m else 0
            tds = TD_RE.search(val)
            big_td = key in ("nfl", "ncaaf") and stat == "passingYards" and tds and int(tds.group(1)) >= (4 if key == "nfl" else 5)
            if n >= rule[1] or big_td:
                star = ""
                if key == "nfl" and player in FANTASY["names"]:
                    star = f" [ON YOUR FANTASY ROSTER: {', '.join(sorted(set(FANTASY['names'][player])))}]"
                out.append((n, f"{player} ({team}): {val} [{stat}] in {g['away'].get('label')} at {g['home'].get('label')}{star}"))
    return [s for _, s in sorted(out, reverse=True)[:8]]


BOX_STATS = {
    "football": [("totalYards", "yds"), ("netPassingYards", "pass"), ("rushingYards", "rush"),
                 ("turnovers", "TO"), ("thirdDownEff", "3rd"), ("possessionTime", "TOP")],
    "basketball": [("fieldGoalPct", "FG%"), ("threePointFieldGoalsMade-threePointFieldGoalsAttempted", "3PT"),
                   ("totalRebounds", "reb"), ("assists", "ast"), ("turnovers", "TO")],
}


def box_notes(key, g):
    """Compact box score for one finished game from ESPN's game summary."""
    sport = "football" if "football" in LEAGUES[key]["path"] else "basketball"
    data = get(f"{ESPN}/{LEAGUES[key]['path']}/summary?event={g['id']}")
    parts = []
    for t in (data.get("boxscore") or {}).get("teams") or []:
        team = (t.get("team") or {}).get("shortDisplayName") or (t.get("team") or {}).get("abbreviation", "?")
        stats = {}
        for st in t.get("statistics") or []:
            stats[st.get("name")] = st.get("displayValue")
            stats[st.get("label")] = st.get("displayValue")
        bits = []
        for name, lab in BOX_STATS[sport]:
            v = stats.get(name)
            if v is None and "-" in name:
                v = stats.get("3PT")
            if v not in (None, ""):
                bits.append(f"{v} {lab}" if lab not in ("FG%",) else f"{v} FG%")
        if bits:
            parts.append(f"{team}: " + ", ".join(bits))
    leaders = []
    for tl in data.get("leaders") or []:
        tname = (tl.get("team") or {}).get("abbreviation", "")
        for cat in (tl.get("leaders") or [])[:3]:
            for ld in (cat.get("leaders") or [])[:1]:
                a = (ld.get("athlete") or {}).get("shortName") or (ld.get("athlete") or {}).get("displayName", "?")
                leaders.append(f"{a} ({tname}) {ld.get('displayValue', '')}")
    line = f"BOX {result_line(g)}"
    flow = game_flow(data)
    if flow:
        line += " | FLOW: " + flow
    art = data.get("article") or {}
    if art.get("headline"):
        story = html.unescape(re.sub(r"<[^>]+>", " ", art.get("story") or ""))
        story = re.sub(r"\s+", " ", story).strip()
        line += f" | RECAP: {art['headline']}. " + story[:450]
    if parts:
        line += " | " + " | ".join(parts)
    if leaders:
        line += " | leaders: " + "; ".join(leaders[:6])
    return line


def game_flow(data):
    """Lead swings from scoring plays: largest leads, lead changes, deciding score."""
    plays = data.get("scoringPlays") or []
    if not plays:
        return ""
    comp = ((data.get("header") or {}).get("competitions") or [{}])[0]
    names = {c.get("homeAway"): ((c.get("team") or {}).get("abbreviation") or c.get("homeAway"))
             for c in comp.get("competitors") or []}
    hmax = amax = 0
    hmax_at = amax_at = ""
    changes, last_sign = 0, 0
    for p in plays:
        try:
            h, a = int(p.get("homeScore", 0)), int(p.get("awayScore", 0))
        except (TypeError, ValueError):
            continue
        q = (p.get("period") or {}).get("number", "")
        clk = (p.get("clock") or {}).get("displayValue", "")
        if h - a > hmax:
            hmax, hmax_at = h - a, f"{a}-{h} Q{q} {clk}"
        if a - h > amax:
            amax, amax_at = a - h, f"{a}-{h} Q{q} {clk}"
        sign = (h > a) - (h < a)
        if sign and last_sign and sign != last_sign:
            changes += 1
        if sign:
            last_sign = sign
    lp = plays[-1]
    last = f"final score: {lp.get('text', '')} (Q{(lp.get('period') or {}).get('number', '')} " \
           f"{(lp.get('clock') or {}).get('displayValue', '')})"
    bits = []
    if hmax:
        bits.append(f"{names.get('home', 'home')} largest lead {hmax} (at {hmax_at}, away-home)")
    if amax:
        bits.append(f"{names.get('away', 'away')} largest lead {amax} (at {amax_at}, away-home)")
    bits.append(f"lead changes {changes}")
    bits.append(last)
    return "; ".join(bits)


BUZZ_TEAMS = [
    ("Cowboys", "Dallas Cowboys", "cowboys"),
    ("Bears", "Chicago Bears", "CHIBears"),
    ("Vanderbilt", "Vanderbilt Commodores", "Vanderbilt"),
    ("Baylor", "Baylor Bears", "baylor"),
    ("TCU", "TCU Horned Frogs", "TCU"),
    ("Kansas", "Kansas Jayhawks basketball", "jayhawks"),
]


def news_headlines(query, n=6):
    """Google News RSS: recent headlines with outlet (beat writers, team blogs, nationals)."""
    q = urllib.parse.quote(f'"{query}" when:2d')
    page = get(f"https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en", as_json=False)
    out = []
    for item in re.findall(r"<item>(.*?)</item>", page, re.S)[:n]:
        t = re.search(r"<title>(.*?)</title>", item, re.S)
        src = re.search(r"<source[^>]*>(.*?)</source>", item, re.S)
        if t:
            title = html.unescape(re.sub(r"<!\[CDATA\[|\]\]>", "", t.group(1))).strip()
            out.append(f"{title}" + (f" [{html.unescape(src.group(1))}]" if src and src.group(1) not in title else ""))
    if not out:
        raise RuntimeError("no items")
    return out


def reddit_top(sub, n=6):
    """Top fan threads of the last day from a team subreddit."""
    data = get(f"https://www.reddit.com/r/{sub}/top.json?t=day&limit={n}")
    out = []
    for ch in (data.get("data") or {}).get("children") or []:
        d = ch.get("data") or {}
        if d.get("stickied"):
            continue
        out.append(f"{d.get('title', '').strip()} ({d.get('score', 0)} up, {d.get('num_comments', 0)} comments)")
    if not out:
        raise RuntimeError("no posts")
    return out


def section_buzz():
    L = []
    for label, query, sub in BUZZ_TEAMS:
        heads = source(f"Buzz news {label}", lambda q=query: news_headlines(q), []) or []
        if heads:
            L.append(f"{label.upper()} HEADLINES (beat writers, blogs, nationals; last 2 days): " + " || ".join(heads))
        posts = []  # Reddit blocks GitHub's servers (403); fan threads come from Claude's own reading
        if posts:
            L.append(f"{label.upper()} FAN THREADS (r/{sub}, top today): " + " || ".join(posts))
    return L


def marquee(key, games, limit):
    """Favorites first, then ranked-vs-ranked, upsets and close games."""
    fav = FAVORITES.get(key, {})
    scored = []
    for g in games:
        if g["state"] != "post":
            continue
        h, a = g["home"], g["away"]
        try:
            margin = abs(int(h["score"]) - int(a["score"]))
        except (TypeError, ValueError):
            margin = 99
        score = 0
        if h.get("id") in fav or a.get("id") in fav:
            score += 100
        if h.get("rank") and a.get("rank"):
            score += 40
        if "UPSET" in result_line(g):
            score += 30
        if key in ("nfl", "nba") and margin <= 7:
            score += 20 - margin
        if key in ("ncaaf", "ncaab") and (h.get("rank") or a.get("rank")) and margin <= 7:
            score += 10
        if score:
            scored.append((score, g))
    scored.sort(key=lambda x: -x[0])
    return [g for _, g in scored[:limit]]


def scoreboard(key, date=None):
    cfg = LEAGUES[key]
    params = []
    if date:
        params.append(f"dates={date:%Y%m%d}")
    if cfg.get("groups"):
        params.append(f"groups={cfg['groups']}")
    params.append("limit=400")
    data = get(f"{ESPN}/{cfg['path']}/scoreboard?{'&'.join(params)}")
    return [parse_event(e) for e in data.get("events") or []]


def result_line(g):
    h, a = g["home"], g["away"]
    try:
        hs, as_ = int(h["score"]), int(a["score"])
    except (TypeError, ValueError):
        return f"{a.get('label')} at {h.get('label')}: {g['detail']}"
    w, l, ws, ls = (h, a, hs, as_) if hs > as_ else (a, h, as_, hs)
    cover = ""
    if g["home_spread"] is not None:
        margin_home = hs - as_
        ats = margin_home + g["home_spread"]
        if abs(ats) < 0.01:
            cover = " (push)"
        else:
            fav_home = g["home_spread"] < 0
            fav = h if fav_home else a
            fav_covered = (ats > 0) == fav_home if g["home_spread"] != 0 else None
            if fav_covered is not None:
                cover = f" (line {g['odds_text']}; {'fav covered' if fav_covered else 'dog covered'})"
    upset = ""
    if l.get("rank") and (not w.get("rank") or int(w["rank"]) > int(l["rank"])):
        upset = " UPSET"
    return f"{w['label']} {ws}, {l['label']} {ls}{upset}"


def upcoming_line(g, tr=None, hfa=0.0):
    h, a = g["home"], g["away"]
    t = ""
    try:
        t = datetime.fromisoformat(g["date"].replace("Z", "+00:00")).astimezone(CT).strftime("%a %-I:%M%p")
    except Exception:  # noqa: BLE001
        pass
    s = f"{a.get('label')} at {h.get('label')} {t}"
    def ml(x):
        try:
            v = int(float(str(x).replace("+", "")))
            return f"+{v}" if v > 0 else str(v)
        except (TypeError, ValueError):
            return None
    mh, ma = ml(g.get("ml_home")), ml(g.get("ml_away"))
    if mh and ma:
        s += f" | moneyline {a.get('abbr') or a.get('label')} {ma} / {h.get('abbr') or h.get('label')} {mh}"
    if g["broadcast"]:
        s += f" | {g['broadcast']}"
    return s


def standings(key):
    cfg = LEAGUES[key]
    data = get(f"{ESPN2}/{cfg['path']}/standings")
    out = []
    for conf in data.get("children") or []:
        rows = []
        for e in (conf.get("standings") or {}).get("entries") or []:
            stats = {s.get("name"): s.get("displayValue", s.get("value")) for s in e.get("stats") or []}
            t = e.get("team") or {}
            rows.append({"team": t.get("shortDisplayName") or t.get("displayName"),
                         "seed": int(float(stats.get("playoffSeed") or 99)),
                         "w": stats.get("wins"), "l": stats.get("losses"), "t": stats.get("ties"),
                         "gb": stats.get("gamesBehind"), "streak": stats.get("streak")})
        rows.sort(key=lambda r: r["seed"])
        out.append((conf.get("abbreviation") or conf.get("name"), rows))
    return out


def rankings(key):
    data = get(f"{ESPN}/{LEAGUES[key]['path']}/rankings")
    polls = data.get("rankings") or []
    ap = next((p for p in polls if "AP" in (p.get("name") or "")), polls[0] if polls else None)
    if not ap:
        return [], ""
    rows = []
    for r in ap.get("ranks") or []:
        t = r.get("team") or {}
        rows.append({"rank": r.get("current"), "prev": r.get("previous"),
                     "team": t.get("location") or t.get("nickname") or t.get("name"),
                     "names": [t.get("location", ""), t.get("name", ""), t.get("nickname", "")],
                     "record": r.get("recordSummary", ""), "id": str(t.get("id"))})
    return rows, ap.get("name", "AP Poll")


def cfp_rankings():
    data = get(f"{ESPN}/football/college-football/rankings")
    for p in data.get("rankings") or []:
        if "playoff" in (p.get("name") or "").lower() or (p.get("type") or "").lower() == "cfp":
            rows = []
            for r in (p.get("ranks") or [])[:25]:
                t = r.get("team") or {}
                rows.append(f"{r.get('current')} {t.get('location') or t.get('name')} {r.get('recordSummary', '')}"
                            + (f" (was {r.get('previous')})" if r.get("previous") and r.get("previous") != r.get("current") else ""))
            return rows
    return []


def favorite_team(key, team_id):
    t = get(f"{ESPN}/{LEAGUES[key]['path']}/teams/{team_id}").get("team") or {}
    rec = ((t.get("record") or {}).get("items") or [{}])[0].get("summary", "")
    nxt = ""
    ne = t.get("nextEvent") or []
    if ne:
        ev = parse_event(ne[0])
        try:
            when = datetime.fromisoformat(ev["date"].replace("Z", "+00:00")).astimezone(CT).strftime("%a %b %-d %-I:%M%p")
        except Exception:  # noqa: BLE001
            when = ev["date"][:10]
        if ev["state"] == "post":
            nxt = f"last: {result_line(ev)}"
        else:
            nxt = f"next: {ev['away'].get('label')} at {ev['home'].get('label')} {when}"
    rank = t.get("rank")
    standing = t.get("standingSummary", "")
    news = []
    try:
        nd = get(f"{ESPN}/{LEAGUES[key]['path']}/news?team={team_id}&limit=3")
        news = [a.get("headline", "") for a in (nd.get("articles") or [])[:3] if a.get("headline")]
    except Exception:  # noqa: BLE001
        pass
    name = t.get("displayName", team_id)
    head = f"{('#' + str(rank) + ' ') if rank and rank <= 25 else ''}{name} {rec}" + (f", {standing}" if standing else "")
    lines = [f"* {head} | {nxt}"]
    lines += [f"  - news: {h}" for h in news]
    return lines


def golf(tour):
    data = get(f"{ESPN}/golf/{tour}/scoreboard")
    evs = data.get("events") or []
    if not evs:
        return [f"{GOLF_TOURS[tour]}: no current event"]
    ev = evs[0]
    comp = (ev.get("competitions") or [{}])[0]
    st = ((comp.get("status") or ev.get("status") or {}).get("type") or {}).get("shortDetail", "")
    players = comp.get("competitors") or []

    def order(c):
        return c.get("sortOrder") or c.get("order") or 999

    players = sorted(players, key=order)
    top = []
    for c in players[:6]:
        a = c.get("athlete") or {}
        score = c.get("score")
        if isinstance(score, dict):
            score = score.get("displayValue")
        top.append(f"{a.get('displayName', '?')} {score}")
    end = ev.get("endDate", "")[:10]
    if end and end < (ct_now() - timedelta(days=7)).date().isoformat():
        return [f"{GOLF_TOURS[tour]}: off-season (last event {ev.get('name')}, {end})"]
    return [f"{GOLF_TOURS[tour]}: {ev.get('name')} ({st}{', ends ' + end if end else ''})",
            "  top: " + "; ".join(top)]


# -------------------------------------------------------------- analytics

def teamrankings(key):
    """TeamRankings predictive ratings: {norm_name: (rank, rating, raw_name)}."""
    url = f"https://www.teamrankings.com/{LEAGUES[key]['tr']}/ranking/predictive-by-other"
    page = get(url, as_json=False)
    out = {}
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S):
        cells = re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)
        if len(cells) < 3:
            continue
        rank_txt = re.sub(r"<[^>]+>", "", cells[0]).strip()
        name_m = re.search(r"<a[^>]*>(.*?)</a>", cells[1], re.S)
        name = html.unescape(re.sub(r"<[^>]+>", "", name_m.group(1) if name_m else cells[1])).strip()
        name = re.sub(r"\s*\(\d+-\d+(?:-\d+)?\)\s*$", "", name)
        rating_txt = re.sub(r"<[^>]+>", "", cells[2]).strip()
        try:
            out[norm(name)] = (int(rank_txt), float(rating_txt), name)
        except ValueError:
            continue
    if len(out) < 20:
        raise RuntimeError(f"parsed only {len(out)} rows")
    return out


def torvik():
    """Bart Torvik T-Rank: {norm_name: (rank, barthag, raw_name, adjoe, adjde, record)}."""
    year = ct_now().year + (1 if ct_now().month >= 8 else 0)
    page = get(f"https://barttorvik.com/trank.php?year={year}", as_json=False)
    out = {}
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S):
        cells = re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)
        if len(cells) < 8:
            continue
        txt = [html.unescape(re.sub(r"<[^>]+>", " ", c)).strip() for c in cells]
        if not txt[0].isdigit():
            continue
        name_m = re.search(r"<a[^>]*>([^<]+)</a>", cells[1])
        name = html.unescape(name_m.group(1)).strip() if name_m else txt[1].split("  ")[0]
        nums = [re.findall(r"-?\d+\.\d+|\.\d+", t) for t in txt]
        try:
            adjoe = float(nums[5][0])
            adjde = float(nums[6][0])
            barthag = float(nums[7][0])
        except (IndexError, ValueError):
            continue
        out[norm(name)] = (int(txt[0]), barthag, name, adjoe, adjde, txt[4].split()[0] if txt[4] else "")
    if len(out) < 50:
        raise RuntimeError(f"parsed only {len(out)} rows")
    return out


def espn_power(key):
    """ESPN FPI (football) / BPI (basketball): {norm_name: (rank, rating, raw_name)}."""
    path = LEAGUES[key]["path"]
    data = get(f"https://site.web.api.espn.com/apis/fitt/v3/sports/{path}/powerindex?region=us&lang=en&limit=400")
    cats = data.get("categories") or []
    names = []
    if cats:
        names = cats[0].get("names") or cats[0].get("labels") or []
    val_i = next((i for i, n in enumerate(names) if re.fullmatch(r"(fpi|bpi)", str(n).lower())), 0)
    out = {}
    rows = data.get("teams") or []
    for t in rows:
        team = t.get("team") or {}
        tc = (t.get("categories") or [{}])[0]
        vals = tc.get("values") or tc.get("totals") or []
        try:
            rating = float(vals[val_i])
        except (IndexError, TypeError, ValueError):
            continue
        disp = team.get("displayName", "")
        mascot = team.get("name") or team.get("nickname") or ""
        loc = team.get("location") or (disp[: -len(mascot)].strip() if mascot and disp.endswith(mascot) else "") \
            or team.get("shortDisplayName", "") or disp
        out[norm(loc)] = [0, rating, disp, loc]
    ranked = sorted(out.items(), key=lambda kv: -kv[1][1])
    res = {}
    for i, (k, v) in enumerate(ranked, 1):
        res[k] = (i, v[1], v[3] or v[2])
    if len(res) < 20:
        raise RuntimeError(f"parsed only {len(res)} teams; keys={list(data.keys())[:6]}")
    return res


def kenpom():
    """KenPom free homepage ratings: {norm_name: (rank, AdjEM, raw_name)}."""
    page = get("https://kenpom.com/", as_json=False)
    out = {}
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S):
        cells = re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)
        if len(cells) < 5:
            continue
        txt = [html.unescape(re.sub(r"<[^>]+>", "", c)).strip() for c in cells]
        if not txt[0].isdigit():
            continue
        name = re.sub(r"\s*\d+$", "", txt[1]).strip()
        try:
            em = float(txt[4].replace("+", ""))
        except ValueError:
            continue
        out[norm(name)] = (int(txt[0]), em, name)
    if len(out) < 50:
        raise RuntimeError(f"parsed only {len(out)} rows")
    return out


def consensus(tables, top=12):
    """Average rank across available model tables (only teams in every table)."""
    tables = {k: v for k, v in tables.items() if v}
    if len(tables) < 2:
        return []
    base_name, base = next(iter(tables.items()))
    rows = []
    for k, v in base.items():
        ranks = {base_name: v[0]}
        for nm, tb in tables.items():
            if nm == base_name:
                continue
            m = match([v[2]], tb)
            if m:
                ranks[nm] = m[0]
        if len(ranks) == len(tables):
            rows.append((sum(ranks.values()) / len(ranks), v[2], ranks))
    rows.sort()
    return [f"{i}. {name} (avg {avg:.1f}: " + ", ".join(f"{k} #{r}" for k, r in rk.items()) + ")"
            for i, (avg, name, rk) in enumerate(rows[:top], 1)]


TOP25_METHOD = {
    "nfl": ("TeamRankings predictive", ("TR",)),
    "ncaaf": ("composite of TeamRankings + ESPN FPI", ("TR", "PW")),
    "ncaab": ("composite of KenPom + TeamRankings", ("KenPom", "TR")),
    "nba": ("composite of TeamRankings + ESPN BPI", ("TR", "PW")),
}


def top25(key, tr, pw, pw_name, kp):
    """Analytics Top 25 for the end-of-report rankings appendix."""
    label, parts = TOP25_METHOD.get(key, ("", ()))
    if not parts:
        return []
    if parts == ("TR",):
        if not tr:
            return []
        rows = [f"{v[0]}. {v[2]} ({v[1]:+.1f})" for v in sorted(tr.values(), key=lambda v: v[0])[:25]]
    else:
        pool = {"TR": tr, "PW": pw, "KenPom": kp}
        tabs = {(pw_name if p == "PW" else p): pool[p] for p in parts}
        if not all(tabs.values()):
            # fall back to whichever single model is available
            only = next((v for v in tabs.values() if v), None)
            if not only:
                return []
            name = next(k for k, v in tabs.items() if v)
            rows = [f"{v[0]}. {v[2]}" for v in sorted(only.values(), key=lambda v: v[0])[:25]]
            label = f"{name} only (other model unavailable)"
        else:
            rows = consensus(tabs, top=25)
    return [f"ANALYTICS TOP 25 ({label}): " + "; ".join(rows)]


def conference_standings():
    data = get(f"{ESPN2}/football/college-football/standings")
    want = ("SEC", "Big Ten", "Big 12", "ACC")
    out = []
    for conf in data.get("children") or []:
        nm = conf.get("abbreviation") or conf.get("name") or ""
        if not any(w.lower() in (conf.get("name") or "").lower() or w.lower() == nm.lower() for w in want):
            continue
        rows = []
        for e in (conf.get("standings") or {}).get("entries") or []:
            stats = e.get("stats") or []
            overall = next((s.get("displayValue") for s in stats if s.get("type") == "total" or s.get("name") == "overall"), None)
            confrec = next((s.get("displayValue") for s in stats if "conf" in (s.get("type") or s.get("name") or "").lower()
                            and re.fullmatch(r"\d+-\d+(-\d+)?", str(s.get("displayValue") or ""))), None)
            if not overall:
                w = next((s.get("displayValue") for s in stats if s.get("name") == "wins"), "?")
                l = next((s.get("displayValue") for s in stats if s.get("name") == "losses"), "?")
                overall = f"{w}-{l}"
            t = e.get("team") or {}
            rows.append((t.get("shortDisplayName") or t.get("displayName"), confrec or "?", overall))
        if rows:
            def key(r):
                try:
                    w, l = r[1].split("-")[:2]
                    return (-(int(w) / max(int(w) + int(l), 1)), -int(w))
                except Exception:  # noqa: BLE001
                    return (0, 0)
            rows.sort(key=key)
            out.append(f"{conf.get('name')}: " + "; ".join(f"{t} {c} conf ({o})" for t, c, o in rows[:8]))
    if not out:
        raise RuntimeError("no target conferences found: " + ", ".join(
            (c.get("name") or "?") for c in (data.get("children") or [])[:12]))
    return out


def qbr(key):
    """ESPN QBR leaders (season, qualified): list of lines."""
    league = "nfl" if key == "nfl" else "college-football"
    season = ct_now().year if ct_now().month >= 6 else ct_now().year - 1
    data = get(f"https://site.web.api.espn.com/apis/fitt/v3/sports/football/{league}/qbr?region=us&lang=en"
               f"&qbrType=seasons&seasontype=2&isqualified=true&sort=schedAdjQBR%3Adesc&season={season}&limit=25")
    cats = data.get("categories") or []
    names = [str(n) for n in ((cats[0].get("names") or cats[0].get("labels") or []) if cats else [])]
    qi = next((i for i, n in enumerate(names) if n.lower() in ("schedadjqbr", "qbr", "totalqbr")), None)
    rows = []
    for a in data.get("athletes") or []:
        ath = a.get("athlete") or {}
        vals = ((a.get("categories") or [{}])[0].get("totals") or (a.get("categories") or [{}])[0].get("values") or [])
        try:
            val = float(vals[qi]) if qi is not None else None
        except (IndexError, TypeError, ValueError):
            val = None
        team = ath.get("teamShortName") or (ath.get("team") or {}).get("abbreviation", "")
        rows.append(f"{ath.get('displayName', '?')} ({team})" + (f" {val:.1f}" if val is not None else ""))
    if len(rows) < 5:
        raise RuntimeError(f"parsed {len(rows)} QBs; keys={list(data.keys())[:6]}")
    return rows[:12]


SLEEPER = "https://api.sleeper.app/v1"
SLEEPER_USER = os.getenv("SLEEPER_USERNAME", "")
FANTASY = {"names": {}}  # player full name -> [league names]
FANTASY_LEAGUES = ("halp", "league for ants")  # the only leagues the owner cares about


def sleeper_fantasy():
    """the owner's Sleeper starters (lineup leagues) and their PPR points this NFL week."""
    state = get(f"{SLEEPER}/state/nfl")
    season, week = str(state.get("season")), state.get("display_week") or state.get("week")
    user = get(f"{SLEEPER}/user/{SLEEPER_USER}")
    uid = user["user_id"]
    leagues = get(f"{SLEEPER}/user/{uid}/leagues/nfl/{season}") or []
    players = get(f"{SLEEPER}/players/nfl", timeout=60)
    starters = {}  # pid -> [league names]
    scoring = {}   # league name -> Sleeper scoring_settings
    for lg in leagues:
        if (lg.get("settings") or {}).get("best_ball"):
            continue
        if not any(k in (lg.get("name") or "").lower() for k in FANTASY_LEAGUES):
            continue
        scoring[lg.get("name", "?")] = lg.get("scoring_settings") or {}
        rosters = get(f"{SLEEPER}/league/{lg['league_id']}/rosters") or []
        mine = next((r for r in rosters if r.get("owner_id") == uid), None)
        for pid in (mine or {}).get("starters") or []:
            if pid and pid != "0":
                starters.setdefault(str(pid), []).append(lg.get("name", "?"))
    for pid, lgs in starters.items():
        p = players.get(pid) or {}
        nm = p.get("full_name") or f"{p.get('first_name', '')} {p.get('last_name', '')}".strip()
        if nm:
            FANTASY["names"][nm] = lgs
    stats = get(f"{SLEEPER}/stats/nfl/regular/{season}/{week}") or {}
    rows = []
    for pid, lgs in starters.items():
        st = stats.get(pid) or {}
        if not st or ("pts_ppr" not in st and "pts_std" not in st):
            continue
        p = players.get(pid) or {}
        nm = p.get("full_name") or (f"{pid} D/ST" if not pid.isdigit() else pid)
        for lg in sorted(set(lgs)):
            pts = league_points(st, scoring.get(lg) or {})
            rows.append((pts, f"{nm} ({p.get('position', '?')}-{p.get('team', '?')}) {pts:.1f} pts [{lg}]"))
    rows.sort(reverse=True)
    out = []
    by_team = {}
    for pid, lgs in starters.items():
        p = players.get(pid) or {}
        team = p.get("team") or (pid if not pid.isdigit() else "")  # team defenses use the team code as id
        nm = p.get("full_name") or (f"{pid} D/ST" if not pid.isdigit() else pid)
        played = pid in stats and "pts_ppr" in (stats.get(pid) or {})
        if team:
            n = len(set(lgs))
            by_team.setdefault(team, []).append(f"{nm}{f' ({n} lgs)' if n > 1 else ''}{' [played]' if played else ''}")
    if by_team:
        out.append(f"FANTASY STARTERS BY NFL TEAM (week {week}; use for the viewing guide): "
                   + "; ".join(f"{t}: {', '.join(v)}" for t, v in sorted(by_team.items())))
    if rows:
        out.append(f"FANTASY PULSE (your starters, NFL week {week}, scored with each league's own settings; HALP = standard, Ants = half-PPR): top: " + "; ".join(r for _, r in rows[:4]))
        if len(rows) > 4:
            out.append("bottom (played): " + "; ".join(r for _, r in rows[4:][-3:]))
    return out


def league_points(stats, scoring):
    """Fantasy points under one league's Sleeper scoring_settings."""
    if not scoring:
        return float(stats.get("pts_ppr", 0) or 0)
    return round(sum(float(stats.get(k, 0) or 0) * float(w) for k, w in scoring.items()
                     if isinstance(w, (int, float))), 2)


def match(names, table):
    if not table:
        return None
    keys = list(table.keys())
    cands = [norm(n) for n in names if n]
    for c in cands:
        if c in table:
            return table[c]
    for c in cands:
        hit = difflib.get_close_matches(c, keys, n=1, cutoff=0.88)
        if hit:
            return table[hit[0]]
    # "buffalo" vs "buffalo bills": unique word-prefix match, never "kansas" -> "kansas st"
    for c in cands:
        if not c:
            continue
        pre = [k for k in keys if k.startswith(c + " ") and not k[len(c) + 1:].startswith("st")]
        if len(pre) == 1:
            return table[pre[0]]
        rev = [k for k in keys if c.startswith(k + " ") and not c[len(k) + 1:].startswith("st")]
        if len(rev) == 1:
            return table[rev[0]]
    return None


def model_spread(g, tr, hfa):
    """Home spread implied by TeamRankings ratings (negative = home favored)."""
    h = match(g["home"].get("names", []), tr)
    a = match(g["away"].get("names", []), tr)
    if not h or not a:
        return None
    edge = h[1] - a[1] + (0 if g["neutral"] else hfa)
    return round(-edge, 1)


def model_vs_market(games, tr, hfa, min_gap):
    out = []
    for g in games:
        if g["state"] != "pre" or g["home_spread"] is None:
            continue
        m = model_spread(g, tr, hfa)
        if m is None:
            continue
        gap = g["home_spread"] - m  # >0: model likes home more than market
        if abs(gap) >= min_gap:
            side = g["home"]["label"] if gap > 0 else g["away"]["label"]
            out.append((abs(gap), f"{g['away']['label']} at {g['home']['label']}: market home {fmt_line(g['home_spread'])}, "
                                  f"TR model home {fmt_line(m)} -> model leans {side} by {abs(gap):.1f}"))
    return [s for _, s in sorted(out, reverse=True)[:6]]


def poll_vs_model(poll, table, label, top=25):
    """Analytics darlings (model >> poll) and public darlings (poll >> model)."""
    if not poll or not table:
        return []
    public, model_only = [], []
    for r in poll[:top]:
        m = match(r["names"], table)
        if m and m[0] - r["rank"] >= 8:
            public.append(f"#{r['rank']} {r['team']} ({label} #{m[0]})")
    poll_names = {norm(n) for r in poll for n in r["names"] if n}
    by_rank = sorted(table.values(), key=lambda v: v[0])[:15]
    for v in by_rank:
        if norm(v[2]) not in poll_names and not any(difflib.get_close_matches(norm(v[2]), list(poll_names), 1, 0.88)):
            model_only.append(f"{v[2]} ({label} #{v[0]}, unranked in poll)")
        else:
            r = next((r for r in poll if match(r["names"], {norm(v[2]): v})), None)
            if r and r["rank"] - v[0] >= 8:
                model_only.append(f"{v[2]} ({label} #{v[0]}, poll #{r['rank']})")
    lines = []
    if model_only:
        lines.append("Analytics darlings (model much higher than poll): " + "; ".join(model_only[:6]))
    if public:
        lines.append("Public darlings (poll much higher than model): " + "; ".join(public[:6]))
    return lines


def record_vs_model(stand, tr, label):
    """Pro leagues: teams whose record outruns or trails their predictive rating."""
    if not stand or not tr:
        return []
    rows = []
    for _, conf_rows in stand:
        for r in conf_rows:
            try:
                w, l = float(r["w"] or 0), float(r["l"] or 0)
            except ValueError:
                continue
            if w + l == 0:
                continue
            m = match([r["team"]], tr)
            if m:
                rows.append((w / (w + l), r["team"], m[0], f"{r['w']}-{r['l']}"))
    rows.sort(key=lambda x: -x[0])
    lucky, unlucky = [], []
    for i, (_, team, tr_rank, rec) in enumerate(rows, 1):
        if tr_rank - i >= 7:
            lucky.append(f"{team} {rec} (record #{i}, {label} #{tr_rank})")
        elif i - tr_rank >= 7:
            unlucky.append(f"{team} {rec} (record #{i}, {label} #{tr_rank})")
    out = []
    if unlucky:
        out.append("Better than their record (analytics darlings): " + "; ".join(unlucky[:5]))
    if lucky:
        out.append("Record better than their rating (public darlings): " + "; ".join(lucky[:5]))
    return out


def public_splits(key):
    """Public betting percentages from Action Network's public scoreboard (best effort)."""
    sport = {"nfl": "nfl", "ncaaf": "ncaaf", "ncaab": "ncaab", "nba": "nba"}[key]
    data = get(f"https://api.actionnetwork.com/web/v1/scoreboard/{sport}?period=game")
    out = []
    for g in data.get("games") or []:
        teams = {t.get("id"): t.get("abbr") or t.get("display_name") for t in g.get("teams") or []}
        for o in g.get("odds") or []:
            hb, ab = o.get("spread_home_public"), o.get("spread_away_public")
            hm, am = o.get("spread_home_money"), o.get("spread_away_money")
            if hb is None or ab is None:
                continue
            home = teams.get(g.get("home_team_id"), "home")
            away = teams.get(g.get("away_team_id"), "away")
            lop = max(hb, ab)
            if lop >= 70:
                side = home if hb > ab else away
                money = (hm if hb > ab else am)
                out.append((lop, f"{away} at {home}: {lop}% of spread bets on {side}"
                                 + (f" ({money}% of money)" if money is not None else "")))
            break
    return [s for _, s in sorted(out, reverse=True)[:5]]


# ------------------------------------------------------------------ build

def section_league(key, now):
    cfg = LEAGUES[key]
    L = []
    yday, today = now - timedelta(days=1), now
    tr = source(f"{cfg['label']} TeamRankings", lambda: teamrankings(key), {})
    tk = {}  # Torvik blocks GitHub runners; Claude reads barttorvik.com directly
    pw_name = "FPI" if key in ("nfl", "ncaaf") else "BPI"
    pw = source(f"{cfg['label']} ESPN {pw_name}", lambda: espn_power(key), {})
    kp = source("NCAAB KenPom", kenpom, {}) if key == "ncaab" else {}

    # results & upcoming
    if key in ("nfl", "ncaaf"):
        games = source(f"{cfg['label']} scoreboard", lambda: scoreboard(key), []) or []
        recent = [g for g in games if g["state"] == "post" and recent_enough(g, now, 30 if key == "nfl" else 44)]
    else:
        games_y = source(f"{cfg['label']} scores {yday:%m/%d}", lambda: scoreboard(key, yday), []) or []
        games_t = source(f"{cfg['label']} schedule {today:%m/%d}", lambda: scoreboard(key, today), []) or []
        recent = [g for g in games_y if g["state"] == "post"]
        games = games_t
    upcoming = [g for g in games if g["state"] == "pre"]
    live = [g for g in games if g["state"] == "in"]

    def relevant(g):
        if key in ("nfl", "nba"):
            return True
        fav = FAVORITES.get(key, {})
        return bool(g["home"].get("rank") or g["away"].get("rank") or g["home"].get("id") in fav
                    or g["away"].get("id") in fav)

    stand_out = standouts(key, recent)
    rec = [g for g in recent if relevant(g)]
    if rec:
        L.append(f"RESULTS ({len(rec)}):")
        L += [f"- {result_line(g)}" for g in rec[:30]]
    if live:
        L.append("IN PROGRESS: " + "; ".join(f"{g['name']} {g['detail']}" for g in live[:6]))
    big = marquee(key, recent, {"nfl": 5, "ncaaf": 6, "ncaab": 6, "nba": 3}[key])
    if big:
        L.append("MAJOR GAMES (box score notes; favorites first):")
        for g in big:
            L.append("- " + (source(f"{cfg['label']} box {g['id']}", lambda g=g: box_notes(key, g), None)
                             or f"BOX {result_line(g)} (box score unavailable)"))
    if stand_out:
        L.append("STANDOUT PERFORMANCES:")
        L += [f"- {x}" for x in stand_out]
    up = [g for g in upcoming if relevant(g)]
    if up:
        horizon = "THIS WEEK" if key in ("nfl", "ncaaf") else "TODAY"
        L.append(f"{horizon} ({len(up)}):")
        L += [f"- {upcoming_line(g, tr, cfg['hfa'])}" for g in up[:20]]

    # favorites
    favs = FAVORITES.get(key, {})
    if favs:
        L.append("FAVORITES:")
        for tid in favs:
            L += source(f"{cfg['label']} fav {favs[tid]}", lambda tid=tid: favorite_team(key, tid), [f"* {favs[tid]}: unavailable"]) or []

    # standings / rankings
    if key in ("nfl", "nba"):
        st = source(f"{cfg['label']} standings", lambda: standings(key), []) or []
        for conf, rows in st:
            top = [r for r in rows if r["seed"] <= (10 if key == "nfl" else 10)]
            L.append(f"{conf} seeds (8-10 = first out): " + "; ".join(
                f"{r['seed']} {r['team']} {r['w']}-{r['l']}" + (f"-{r['t']}" if r.get('t') not in (None, '0', 0) else "")
                for r in top))
        L += record_vs_model(st, tr, "TR")
    else:
        poll, pname = source(f"{cfg['label']} rankings", lambda: rankings(key), ([], "")) or ([], "")
        if poll:
            L.append(f"{pname} top 15: " + "; ".join(
                f"{r['rank']} {r['team']} {r['record']}" + (
                    f" (was {r['prev']})" if r.get('prev') and r['prev'] != r['rank'] else "")
                for r in poll[:15]))
        if tr:
            L += poll_vs_model(poll, tr, "TR")
        if tk:
            L += poll_vs_model(poll, tk, "Torvik")
        if kp:
            L += poll_vs_model(poll, kp, "KenPom")
        if key == "ncaaf":
            cfp = source("NCAAF CFP rankings", cfp_rankings, []) or []
            if cfp:
                L.append("CFP RANKINGS (committee) top 25: " + "; ".join(cfp))
            L += source("NCAAF conference standings", conference_standings, []) or []

    # model rankings
    if tr:
        top = sorted(tr.values(), key=lambda v: v[0])[:10]
        L.append("TeamRankings predictive top 10: " + "; ".join(f"{v[0]} {v[2]} ({v[1]:+.1f})" for v in top))
    if pw:
        top = sorted(pw.values(), key=lambda v: v[0])[:10]
        L.append(f"ESPN {pw_name} top 10: " + "; ".join(f"{v[0]} {v[2]} ({v[1]:+.1f})" for v in top))
    if kp:
        top = sorted(kp.values(), key=lambda v: v[0])[:10]
        L.append("KenPom top 10: " + "; ".join(f"{v[0]} {v[2]} (AdjEM {v[1]:+.1f})" for v in top))
    if key in ("nfl", "ncaaf"):
        q = source(f"{cfg['label']} ESPN QBR", lambda: qbr(key), []) or []
        if q:
            L.append("PLAYER RANKINGS - ESPN QBR (season, opponent-adjusted): " + "; ".join(f"{i}. {x}" for i, x in enumerate(q, 1)))
    board = consensus({"TR": tr, pw_name: pw, "KenPom": kp})
    if board:
        L.append("POWER BOARD (consensus of available models, avg rank):")
        L += [f"- {b}" for b in board]
    L += top25(key, tr, pw, pw_name, kp)
    if tk:
        top = sorted(tk.values(), key=lambda v: v[0])[:10]
        L.append("Torvik T-Rank top 10: " + "; ".join(f"{v[0]} {v[2]} {v[5]} (Barthag {v[1]:.3f})" for v in top))
        for tid, nm in favs.items():
            m = match([nm], tk)
            if m:
                L.append(f"Torvik {nm}: #{m[0]}, AdjOE {m[3]}, AdjDE {m[4]}, {m[5]}")
    if tr and favs:
        fav_tr = [f"{nm} #{m[0]} ({m[1]:+.1f})" for nm in favs.values() if (m := match([nm], tr))]
        if fav_tr:
            L.append("Favorites in TR predictive: " + "; ".join(fav_tr))

    # market
    return L


def section_golf():
    L = []
    for tour in GOLF_TOURS:
        L += source(f"Golf {GOLF_TOURS[tour]}", lambda tour=tour: golf(tour), [f"{GOLF_TOURS[tour]}: unavailable"]) or []
    return L


def chunks(title, lines, limit=3500):
    """Split into ntfy-safe bodies, measured in UTF-8 bytes (ntfy turns >4 KB into attachments)."""
    def size(s):
        return len(s.encode("utf-8"))
    parts, cur = [], ""
    for ln in lines:
        while size(ln) > limit:
            cut = limit - 50
            piece = ln.encode("utf-8")[:cut].decode("utf-8", "ignore")
            sp = piece.rfind(" | ")
            if sp > len(piece) // 2:
                piece = piece[:sp]
            if cur:
                parts.append(cur)
                cur = ""
            parts.append(piece + " …(cont.)\n")
            ln = "…" + ln[len(piece):].lstrip(" |")
        if cur and size(cur) + size(ln) + 1 > limit:
            parts.append(cur)
            cur = ""
        cur += ln + "\n"
    if cur.strip():
        parts.append(cur)
    n = len(parts)
    return [(f"{title}" + (f" ({i}/{n})" if n > 1 else ""), p) for i, p in enumerate(parts, 1)]


POST_FAILS = []  # feed posts that never got through


def post(title, body):
    """POST one message to the ntfy feed. Returns True on success; failures are recorded."""
    if not FEED:
        print(f"===== {title}\n{body}")
        return True
    data = body.encode("utf-8")
    for attempt in range(4):
        req = urllib.request.Request(f"https://ntfy.sh/{FEED}", data=data,
                                     headers={"Title": title, "User-Agent": UA}, method="POST")
        wait = 2 * (attempt + 1)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                r.read()
            print(f"posted: {title} ({len(data)} bytes)")
            time.sleep(0.7)
            return True
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                try:
                    wait = max(wait, min(int(exc.headers.get("Retry-After") or 15), 60))
                except ValueError:
                    wait = max(wait, 15)
            print(f"post failed ({attempt + 1}) {title}: HTTP {exc.code}")
        except Exception as exc:  # noqa: BLE001
            print(f"post failed ({attempt + 1}) {title}: {exc}")
        if attempt < 3:
            time.sleep(wait)
    POST_FAILS.append(title)
    return False


def run():
    now = ct_now()
    tag = " (manual run)" if IS_MANUAL else ""
    stamp = now.strftime("%a %b %-d %Y, %-I:%M %p CT")
    pulse = source("Sleeper fantasy starters", sleeper_fantasy, []) or []
    sections = []
    for key in ("nfl", "ncaaf", "ncaab", "nba"):
        try:
            lines = section_league(key, now)
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            lines = [f"section failed: {exc}"]
            STATUS[f"{LEAGUES[key]['label']} section"] = str(exc)[:140]
        if key == "nfl" and pulse:
            lines = lines + pulse
        sections.append((f"sports {LEAGUES[key]['label']}", lines))
    sections.append(("sports GOLF", section_golf()))
    sections.append(("sports BUZZ", section_buzz()))

    for title, lines in sections:
        for t, body in chunks(f"{title} | {now:%Y-%m-%d}{tag}", lines or ["(no data)"]):
            post(t, body)

    ok = [k for k, v in STATUS.items() if v == "ok"]
    bad = {k: v for k, v in STATUS.items() if v != "ok"}
    core_bad = [k for k in bad if re.search(r"(scoreboard|scores \d|schedule \d)", k)]
    summary = [f"DIGEST COMPLETE {stamp}{tag}", f"sources ok: {len(ok)}, failed: {len(bad)}"]
    summary += [f"FAILED {k}: {v}" for k, v in bad.items()]
    if POST_FAILS:
        summary.append(f"FEED POSTS FAILED ({len(POST_FAILS)}): " + "; ".join(POST_FAILS))
    status_ok = post(f"sports STATUS | {now:%Y-%m-%d}{tag}", "\n".join(summary))
    print("\n".join(summary))
    if not ok:
        raise RuntimeError("all sources failed")
    if POST_FAILS or not status_ok:
        raise RuntimeError(f"feed posts failed: {len(POST_FAILS) + (0 if status_ok else 1)}")
    if core_bad:
        raise RuntimeError("core ESPN scoreboard failed: " + ", ".join(core_bad))


# --------------------------------------------------------------- self-test

def self_test():
    ev = {"id": "1", "date": "2026-11-29T18:00Z", "shortName": "CHI @ DAL",
          "competitions": [{"neutralSite": False, "status": {"type": {"state": "post", "shortDetail": "Final"}},
                            "odds": [{"details": "DAL -3.5", "overUnder": 44.5}],
                            "competitors": [
                                {"homeAway": "home", "score": "27", "winner": True,
                                 "team": {"id": "6", "abbreviation": "DAL", "shortDisplayName": "Cowboys", "location": "Dallas"}},
                                {"homeAway": "away", "score": "20",
                                 "team": {"id": "3", "abbreviation": "CHI", "shortDisplayName": "Bears", "location": "Chicago"}}]}]}
    g = parse_event(ev)
    assert g["home_spread"] == -3.5, g
    line = result_line(g)
    assert line == "Cowboys 27, Bears 20", line
    # ranked upset
    ev2 = json.loads(json.dumps(ev))
    ev2["competitions"][0]["competitors"][1]["curatedRank"] = {"current": 5}
    ev2["competitions"][0]["competitors"][0]["score"] = "30"
    assert "UPSET" in result_line(parse_event(ev2))
    # model spread: home rated 3 better + 1.5 HFA -> home -4.5
    ev3 = json.loads(json.dumps(ev))
    ev3["competitions"][0]["status"]["type"]["state"] = "pre"
    g3 = parse_event(ev3)
    tr = {norm("Dallas"): (5, 4.0, "Dallas"), norm("Chicago"): (12, 1.0, "Chicago")}
    assert model_spread(g3, tr, 1.5) == -4.5
    assert model_vs_market([g3], tr, 1.5, 0.5)  # market -3.5 vs model -4.5 -> 1.0 gap
    assert norm("N Carolina") == norm("North Carolina"), (norm("N Carolina"), norm("North Carolina"))
    assert match(["Miami (OH)"], {norm("Miami (OH)"): (1, 1.0, "Miami (OH)")})
    # chunking
    parts = chunks("t", ["x" * 1000] * 9)
    assert len(parts) >= 3 and all(len(b) <= 3600 for _, b in parts)
    # standouts
    g = parse_event(ev)
    g["leaders"] = [("passingYards", "Dak Prescott", "Cowboys", "28/40, 362 YDS, 3 TD, 1 INT"),
                    ("rushingYards", "D'Andre Swift", "Bears", "18 CAR, 92 YDS"),
                    ("receivingYards", "CeeDee Lamb", "Cowboys", "9 REC, 151 YDS, 1 TD")]
    so = standouts("nfl", [g])
    assert len(so) == 2 and "Prescott" in so[0] and "Swift" not in " ".join(so), so
    g["leaders"] = [("passingYards", "QB", "X", "22/30, 260 YDS, 4 TD")]
    assert standouts("nfl", [g]), "4-TD game should count"
    # consensus
    a = {norm("Houston"): (1, 30.0, "Houston"), norm("Duke"): (2, 29.0, "Duke"), norm("Kansas"): (3, 28.0, "Kansas")}
    b = {norm("Duke"): (1, 25.0, "Duke"), norm("Houston"): (3, 22.0, "Houston"), norm("Kansas"): (2, 24.0, "Kansas")}
    cb = consensus({"TR": a, "KenPom": b, "BPI": {}})
    assert cb[0].startswith("1. Duke") and "KenPom #1" in cb[0], cb
    t = {norm("Buffalo Bills"): (1, 5.9, "Buffalo Bills"), norm("Kansas St Wildcats"): (9, 3.0, "Kansas St"),
         norm("Kansas Jayhawks"): (4, 18.0, "Kansas")}
    assert match(["Buffalo"], t)[2] == "Buffalo Bills"
    assert match(["Kansas"], t)[2] == "Kansas"
    t25 = top25("ncaab", a, {}, "BPI", b)
    assert t25 and "KenPom + TeamRankings" in t25[0] and "1. Duke" in t25[0], t25
    t25 = top25("nfl", a, {}, "FPI", {})
    assert "TeamRankings predictive" in t25[0] and "1. Houston" in t25[0], t25
    t25 = top25("ncaaf", a, {}, "FPI", {})
    assert "TR only" in t25[0], t25
    gf = game_flow({"header": {"competitions": [{"competitors": [
        {"homeAway": "home", "team": {"abbreviation": "DAL"}}, {"homeAway": "away", "team": {"abbreviation": "PHI"}}]}]},
        "scoringPlays": [
            {"homeScore": 7, "awayScore": 0, "period": {"number": 1}, "clock": {"displayValue": "8:50"}, "text": "TD"},
            {"homeScore": 35, "awayScore": 14, "period": {"number": 3}, "clock": {"displayValue": "9:00"}, "text": "TD"},
            {"homeScore": 38, "awayScore": 39, "period": {"number": 4}, "clock": {"displayValue": "0:02"},
             "text": "Elliott 59 yd FG"}]})
    assert "DAL largest lead 21" in gf and "lead changes 1" in gf and "59 yd" in gf, gf
    st = {"rush_yd": 80, "rush_td": 1, "rec": 4, "rec_yd": 16, "pts_ppr": 19.6}
    assert league_points(st, {"rush_yd": 0.1, "rush_td": 6, "rec": 0, "rec_yd": 0.1}) == 15.6
    assert league_points(st, {"rush_yd": 0.1, "rush_td": 6, "rec": 0.5, "rec_yd": 0.1}) == 17.6
    long = chunks("t", ["word | " * 1500])
    assert len(long) >= 3 and all(len(b.encode("utf-8")) <= 3600 for _, b in long), [len(b) for _, b in long]
    uni = chunks("t", ["é" * 3000])
    assert all(len(b.encode("utf-8")) <= 3600 for _, b in uni)
    tnow = datetime(2026, 12, 1, 3, 37, tzinfo=CT)
    assert recent_enough({"date": "2026-12-01T01:15Z"}, tnow, 30)  # MNF still shown Tuesday
    assert not recent_enough({"date": "2026-11-29T18:00Z"}, tnow, 30)  # Sunday games dropped Tuesday
    assert not recent_enough({"date": "bad"}, tnow)
    print("SPORTS SELF-TEST PASSED")
    return 0


def main():
    if "--self-test" in sys.argv:
        return self_test()
    try:
        run()
        return 0
    except Exception as exc:  # noqa: BLE001
        traceback.print_exc()
        post("sports ERROR", f"Digest run failed: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
