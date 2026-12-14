"""
Sales Watch (GitHub Actions)
----------------------------
Checks the owner's Shopify-based brands every 30 minutes for qualifying sales.

Two outputs:
  * PHONE_TOPIC (ntfy, high priority): one push per new qualifying sale, straight
    to the owner's phone. Tapping it opens the product.
  * NTFY_TOPIC (ntfy feed): full details + a heartbeat every run, which Claude
    reads, organizes and relays in Duet.

Brands: Duck Head, Rhoback, Greyson Clothiers, Holderness & Bourne, Bluegrass Fairway.
(Peter Millar, Titleist, Scotty Cameron and Nike block scripts; Claude covers those
through Gmail.)

Standard library only. State (price history + already-reported sales) is kept in
./state, committed to the repo's `state` branch after each successful run.
"""

import json
import os
import statistics
import sys
import time
import traceback
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

CT = ZoneInfo("America/Chicago")
NTFY_TOPIC = os.getenv("NTFY_TOPIC", "").strip()
PHONE_TOPIC = os.getenv("PHONE_TOPIC", "").strip()
IS_MANUAL = os.getenv("IS_MANUAL", "false").lower() == "true"
STATE_DIR = Path(os.getenv("STATE_DIR", "state"))
HISTORY_DAYS = 60
ACTIVE_HOURS = (5, 24)  # run 5:00 AM - 11:59 PM Central; cron covers both CST and CDT
UA = "Mozilla/5.0 (compatible; personal-sales-watch/1.1; single user, every 30 min)"

HIDDEN_TAGS = {"b2b", "autohide", "bis-hidden"}
FINAL_SALE_TAGS = ("final sale", "badge::final sale", "last call")
SALE_SECTION_TAGS = {"sale", "all-sale", "mens-sale", "sale-mens", "clearance", "outlet"}
NON_APPAREL_TYPES = ("gwp", "gift card", "e-gift card", "merchandising")

# ---------------------------------------------------------------- brand rules


def _type(p):
    return (p.get("product_type") or "").lower()


def _title(p):
    return (p.get("title") or "").lower()


def dh_is_gold_school(p):
    return "gold school" in _title(p)


BRANDS = {
    "duckhead": {
        "name": "Duck Head",
        "base": "https://duckhead.com",
        "is_mens": lambda p: True,  # Duck Head is a men's brand
        "rules": [
            # (category label, matcher, min %, strict >, include clearance?)
            ("Gold School chinos (32 waist)", dh_is_gold_school, 15, False, True),
            ("other men's items", lambda p: not dh_is_gold_school(p), 20, True, False),
        ],
        "sitewide_min": 15,  # sitewide discount over 15%
        "sitewide_strict": True,
    },
    "rhoback": {
        "name": "Rhoback",
        "base": "https://shop.rhoback.com",
        "is_mens": lambda p: _type(p).startswith("men's") or "genderfilter::men's" in p["_tags"],
        "rules": [
            ("polos", lambda p: "polo" in _type(p), 15, True, False),
            ("t-shirts", lambda p: "tee" in _type(p) or "t-shirt" in _type(p), 15, True, False),
            ("golf shorts", lambda p: "short" in _type(p) and "gym" not in _type(p), 15, True, False),
        ],
    },
    "greyson": {
        "name": "Greyson Clothiers",
        "base": "https://greysonclothiers.com",
        "is_mens": lambda p: _type(p).startswith("mens "),
        "rules": [
            ("polos", lambda p: _type(p) == "mens polos", 15, False, False),
            ("t-shirts", lambda p: _type(p) == "mens tshirts", 15, False, False),
        ],
    },
    "hb": {
        "name": "Holderness & Bourne",
        "base": "https://holdernessandbourne.com",
        "is_mens": lambda p: _type(p).startswith("mens"),
        "rules": [
            ("men's items", lambda p: True, 15, False, False),
        ],
    },
    "bluegrass": {
        # Leather golf accessories. Most of their sales are checkout codes (email);
        # this catches real price markdowns. Threshold set by the owner Nov 29, 2026.
        "name": "Bluegrass Fairway",
        "base": "https://www.bluegrassfairway.com",
        "is_mens": lambda p: True,
        "rules": [
            ("golf accessories", lambda p: True, 20, False, False),
        ],
        "min_items": 2,
        "sitewide_min": 20,
        "sitewide_min_catalog": 10,
    },
}

# ------------------------------------------------------------------- fetching


RATE_LIMIT_CODES = (429, 503)
# Total seconds one run may spend waiting out store rate limits. Past this, a
# rate-limited store fails fast, so a throttled run doesn't burn 10+ billed minutes.
RL_BUDGET_S = 150
_rl = {"slept": 0.0}


def http_get_json(url, timeout=30, retries=2, rl_retries=3, sleep=time.sleep):
    """GET JSON. Store rate limits (429/503) get longer waits that honor Retry-After,
    because GitHub runners share IPs and Shopify throttles them now and then."""
    last = None
    attempt = rl_attempt = 0
    while True:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            last = exc
            if (exc.code in RATE_LIMIT_CODES and rl_attempt < rl_retries
                    and _rl["slept"] < RL_BUDGET_S):
                try:
                    wait = float(exc.headers.get("Retry-After") or 0)
                except (TypeError, ValueError):
                    wait = 0
                wait = min(max(wait, (20, 40, 60)[min(rl_attempt, 2)]), 60)
                rl_attempt += 1
                _rl["slept"] += wait
                sleep(wait)
                continue
            if exc.code in RATE_LIMIT_CODES:
                raise RuntimeError(f"GET failed: {url} (HTTP Error {exc.code}: rate limited)") from exc
            if exc.code == 403:
                # A bot-check page won't change on retry from the same runner; stop asking.
                _log_403(url, exc)
                raise RuntimeError(f"GET failed: {url} (HTTP Error 403: Forbidden)") from exc
        except Exception as exc:  # noqa: BLE001
            last = exc
        if attempt >= retries:
            raise RuntimeError(f"GET failed: {url} ({last})")
        attempt += 1
        sleep(2 * attempt)


def _log_403(url, exc):
    """Print what a 403 looked like (in the run log only), to tell a bot wall from a real block."""
    try:
        h = exc.headers or {}
        keys = ("server", "cf-ray", "cf-mitigated", "x-shopid", "x-request-id", "content-type", "x-sorting-hat-shopid")
        info = ", ".join(f"{k}={h.get(k)}" for k in keys if h.get(k))
        body = (exc.read() or b"")[:200].decode("utf-8", "replace").replace("\n", " ")
        print(f"403 detail {url.split('/products')[0]}: {info} | body: {body}")
    except Exception:  # noqa: BLE001
        pass


HOME_CATALOG_HOSTS = ("ntfy.sh",)


def load_home_catalog(url, opener=urllib.request.urlopen):
    """Catalogs posted by the owner's laptop (a zip on ntfy, read by laptop_fallback). Returns {base_url: [products]}. Each zip entry is named <host>_<page>.json."""
    import io
    import zipfile
    from urllib.parse import urlparse
    host = urlparse(url).hostname or ""
    if urlparse(url).scheme != "https" or not any(host == h or host.endswith("." + h) for h in HOME_CATALOG_HOSTS):
        raise RuntimeError(f"home catalog URL not allowed: {host}")
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with opener(req, timeout=60) as r:
        data = r.read()
    out = {}
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = sorted(z.namelist(), key=lambda n: (n.rsplit("_", 1)[0], int(n.rsplit("_", 1)[1].split(".")[0])))
        for name in names:
            h = name.rsplit("_", 1)[0]
            raw = z.read(name).decode("utf-8-sig")
            prods = json.loads(raw).get("products") or []
            out.setdefault(h, []).extend(prods)
    return out


LAPTOP_TOPIC = os.getenv("LAPTOP_TOPIC", "").strip()
LAPTOP_MAX_AGE_S = 2 * 3600  # older laptop copies are ignored


def latest_laptop_catalog_url(topic, opener=urllib.request.urlopen, now=None):
    """Newest catalog zip the laptop posted to its ntfy topic in the last 2 hours."""
    req = urllib.request.Request(f"https://ntfy.sh/{topic}/json?poll=1&since=2h",
                                 headers={"User-Agent": UA})
    with opener(req, timeout=30) as r:
        lines = r.read().decode("utf-8").splitlines()
    now = now or time.time()
    best = None
    for line in lines:
        try:
            m = json.loads(line)
        except ValueError:
            continue
        url = (m.get("attachment") or {}).get("url")
        if url and now - m.get("time", 0) <= LAPTOP_MAX_AGE_S:
            if best is None or m["time"] > best[0]:
                best = (m["time"], url)
    if not best:
        raise RuntimeError("no laptop copy in the last 2 hours")
    return best[1]


def laptop_fallback(topic):
    """fallback(base) for run(): loads the laptop's newest catalog once, on first use."""
    cache = {}

    def fb(base):
        if "fetch" not in cache:
            try:
                cache["fetch"] = home_fetch(load_home_catalog(latest_laptop_catalog_url(topic)))
            except Exception as exc:  # noqa: BLE001
                cache["fetch"] = exc
        if isinstance(cache["fetch"], Exception):
            raise cache["fetch"]
        return cache["fetch"](base)
    return fb


def home_fetch(catalogs):
    def fetch(base):
        from urllib.parse import urlparse
        prods = catalogs.get(urlparse(base).hostname)
        if not prods:
            raise RuntimeError(f"GET failed: {base} (not in home catalog)")
        return prods
    return fetch


def is_rate_limit(err):
    return "429" in err or "rate limited" in err or "Too Many Requests" in err


def is_blocked(err):
    """A store's bot wall turned this runner away (403). When every store does it in
    the same run, it is the shared GitHub runner IP being blocked, not a code fault,
    so it is treated like a rate limit: a quiet skip unless it keeps happening."""
    return "403" in err or "Forbidden" in err


def fetch_catalog(base, max_pages=40):
    products = []
    for page in range(1, max_pages + 1):
        data = http_get_json(f"{base}/products.json?limit=250&page={page}")
        batch = data.get("products") or []
        if not batch:
            break
        products.extend(batch)
        time.sleep(0.6)
    if not products:
        raise RuntimeError(f"empty catalog from {base}")
    return products

# ------------------------------------------------------------------ analysis


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def normalize(p):
    p = dict(p)
    p["_tags"] = {t.strip().lower() for t in (p.get("tags") or [])}
    return p


def option_index(p, name):
    for i, o in enumerate(p.get("options") or []):
        if (o.get("name") or "").strip().lower() == name:
            return i
    return None


def variant_option(v, idx):
    return (v.get(f"option{idx + 1}") or "").strip() if idx is not None else ""


def product_price(p):
    """Return (typical current price, store compare-at, available variants)."""
    variants = [v for v in p.get("variants") or [] if (_f(v.get("price")) or 0) > 0]
    avail = [v for v in variants if v.get("available")]
    pool = avail or variants
    if not pool:
        return None, None, []
    price = statistics.median(_f(v["price"]) for v in pool)
    cmps = [_f(v.get("compare_at_price")) for v in pool]
    cmps = [c for c in cmps if c and c > 0]
    cmp_ = statistics.median(cmps) if cmps else None
    return price, cmp_, avail


def update_history(hist, pid, price, today):
    """hist[pid] = [[date, price], ...] (only changes, last HISTORY_DAYS)."""
    rows = hist.get(pid) or []
    if not rows or abs(rows[-1][1] - price) > 0.009:
        rows.append([today, round(price, 2)])
    cutoff = (datetime.fromisoformat(today) - timedelta(days=HISTORY_DAYS)).date().isoformat()
    # keep the last row before cutoff so we still know the price entering the window
    keep = [r for r in rows if r[0] >= cutoff]
    older = [r for r in rows if r[0] < cutoff]
    if older:
        keep.insert(0, older[-1])
    hist[pid] = keep
    return keep


FAKE_COMPARE_DAYS = 14


def reference_price(rows, store_cmp, price, today=None):
    """Normal price = highest price seen in the window, or the store's compare-at.

    A store "compare at" price is only trusted while an item is newly tracked. Once we've
    watched it for FAKE_COMPARE_DAYS and never seen it sell above today's price, the
    compare-at is treated as a permanent fake markdown and ignored.
    """
    seen_max = max((r[1] for r in rows), default=None)
    if seen_max and seen_max > price + 0.009:
        return seen_max, "price history"
    if not (store_cmp and store_cmp > price):
        return None, None
    if today and rows:
        tracked = (datetime.fromisoformat(today) - datetime.fromisoformat(rows[0][0])).days
        if tracked > FAKE_COMPARE_DAYS:
            return None, None
    return store_cmp, "store list price"


def markdown_age_days(rows, price, today):
    """Days the item has been at or below the current price (from our history)."""
    if not rows:
        return None
    start = None
    saw_higher = False
    for d, pr in reversed(rows):
        if pr <= price + 0.009:
            start = d
        else:
            saw_higher = True
            break
    if not saw_higher:
        return None  # we never saw it at a higher price: treat as an old markdown
    if start is None:
        return 0
    return (datetime.fromisoformat(today) - datetime.fromisoformat(start)).days


def analyze_brand(key, raw_products, hist, today, first_seen_brand):
    cfg = BRANDS[key]
    groups = {}
    eligible_nonclear = 0
    discounted_nonclear = 0
    for raw in raw_products:
        p = normalize(raw)
        if p["_tags"] & HIDDEN_TAGS:
            continue
        if any(t in _type(p) for t in NON_APPAREL_TYPES):
            continue
        if not cfg["is_mens"](p):
            continue
        price, store_cmp, avail = product_price(p)
        if price is None:
            continue
        pid = f"{key}:{p.get('id')}"
        rows = update_history(hist, pid, price, today)
        if not avail:
            continue
        final_sale = any(any(f in t for f in FINAL_SALE_TAGS) for t in p["_tags"])
        sale_section = bool(p["_tags"] & SALE_SECTION_TAGS)
        ref, ref_src = reference_price(rows, store_cmp, price, today)
        pct = round(100 * (1 - price / ref), 1) if ref else 0.0

        if not final_sale:
            eligible_nonclear += 1
            sw = cfg.get("sitewide_min", 999)
            if (pct > sw) if cfg.get("sitewide_strict") else (pct >= sw):
                discounted_nonclear += 1

        for label, match, min_pct, strict, incl_clear in cfg["rules"]:
            if not match(p):
                continue
            if (final_sale or sale_section) and not incl_clear:
                # Sale-section markdowns count only if they are new (a fresh promo),
                # never on the first run for this brand (avoid old clearance).
                if final_sale or first_seen_brand:
                    break
                age = markdown_age_days(rows, price, today)
                if age is None or age > 21:
                    break
            item_price, item_ref, item_pct, item_src = price, ref, pct, ref_src
            note = ""
            if key == "duckhead" and dh_is_gold_school(p):
                wi = option_index(p, "waist")
                ii = option_index(p, "inseam")
                w32 = [v for v in avail if variant_option(v, wi) == "32"]
                if not w32:
                    break
                # Price the 32 waist itself: other sizes can be marked down while 32 isn't.
                item_price = statistics.median(_f(v["price"]) for v in w32)
                c32 = [c for c in (_f(v.get("compare_at_price")) for v in w32) if c and c > 0]
                item_ref, item_src = reference_price(rows, statistics.median(c32) if c32 else None,
                                                     item_price, today)
                item_pct = round(100 * (1 - item_price / item_ref), 1) if item_ref else 0.0
                has_3232 = any(variant_option(v, ii) == "32" for v in w32)
                note = "32x32 in stock" if has_3232 else "32 waist in stock (not 32x32)"
                if final_sale:
                    note += "; final sale"
            elif final_sale:
                note = "final sale"
            elif sale_section:
                note = "sale section, new markdown"
            ok = item_pct > min_pct if strict else item_pct >= min_pct
            if not ok:
                break
            size_idx = option_index(p, "size")
            sizes = sorted({variant_option(v, size_idx if size_idx is not None else 0) for v in avail})
            groups.setdefault(label, []).append({
                "pid": pid,
                "title": p.get("title", "").strip(),
                "price": round(item_price, 2),
                "ref": round(item_ref, 2),
                "ref_src": item_src,
                "pct": item_pct,
                "url": f"{cfg['base']}/products/{p.get('handle')}",
                "n_avail": len(avail),
                "note": note,
                "sizes": [s for s in sizes if s][:8],
            })
            break
    # Some brands only count as a sale when several items are marked down (the owner's
    # Bluegrass rule is "sitewide or multi-product").
    min_items = cfg.get("min_items", 1)
    groups = {k: v for k, v in groups.items() if len(v) >= min_items}
    sitewide = None
    if "sitewide_min" in cfg and eligible_nonclear >= cfg.get("sitewide_min_catalog", 30):
        share = discounted_nonclear / eligible_nonclear
        if share >= 0.6:
            sitewide = round(100 * share)
    return groups, sitewide


def top_items(items, n=3):
    return sorted(items, key=lambda i: (-i["pct"], -i["n_avail"]))[:n]


def summarize_group(brand_name, label, items, total=None):
    """Feed text for the newly qualifying items in a category."""
    total = total or len(items)
    pcts = [i["pct"] for i in items]
    lo, hi = min(pcts), max(pcts)
    srcs = {i["ref_src"] for i in items}
    rng = f"{lo:.0f}%" if round(lo) == round(hi) else f"{lo:.0f}-{hi:.0f}%"
    lines = [f"{brand_name} | {label} | {rng} off | {len(items)} new item(s), {total} qualifying in stock"]
    for i in top_items(items):
        extra = f" [{i['note']}]" if i["note"] else ""
        lines.append(f"- {i['title']}: ${i['price']:.2f} vs ${i['ref']:.2f} ({i['pct']:.0f}%){extra} {i['url']}")
    lines.append("Reference: " + ", ".join(sorted(srcs)))
    return "\n".join(lines), rng


def phone_message(brand_name, label, items, rng, total=None):
    """Short, scannable push for the phone lock screen."""
    total = total or len(items)
    title = f"{brand_name}: {label} {rng} off"
    lines = []
    for i in top_items(items):
        extra = f" ({i['note']})" if i["note"] else ""
        lines.append(f"{i['title']}: ${i['price']:.0f} (was ${i['ref']:.0f}){extra}")
    if total > 3:
        lines.append(f"{total} items on sale in this category")
    return title, "\n".join(lines), top_items(items, 1)[0]["url"]


# ------------------------------------------------------------------- state


def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return default


def save_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
    tmp.replace(path)

# ------------------------------------------------------------------- output


def _ntfy(topic, title, body, headers):
    body = body if len(body) <= 3800 else body[:3790] + "\n...(truncated)"
    if not topic:
        print(f"[no topic] {title}\n{body}\n")
        return True
    h = {"Title": title, "User-Agent": UA}
    h.update(headers)
    req = urllib.request.Request(f"https://ntfy.sh/{topic}", data=body.encode("utf-8"), headers=h, method="POST")
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                r.read()
            return True
        except Exception as exc:  # noqa: BLE001
            print(f"ntfy post failed (attempt {attempt + 1}): {exc}")
            time.sleep(3 * (attempt + 1))
    return False


def post_feed(title, body, tags="shopping"):
    return _ntfy(NTFY_TOPIC, title, body, {"Tags": tags})


def post_phone(title, body, click=None, priority="high", tags="moneybag"):
    headers = {"Priority": priority, "Tags": tags}
    if click:
        headers["Click"] = click
    return _ntfy(PHONE_TOPIC, title, body, headers)

# --------------------------------------------------------------------- main


DOWN_AFTER_HOURS = 12  # page once a day if no scan has worked for this long


def run(fetch=fetch_catalog, post=post_feed, phone=post_phone, now=None, fallback=None):
    now = now or datetime.now(CT)
    today = now.date().isoformat()
    stamp = now.strftime("%Y-%m-%d %H:%M CT")
    hist = load_json(STATE_DIR / "history.json", {})
    sent = load_json(STATE_DIR / "sent.json", {})
    seen_brands = set(load_json(STATE_DIR / "brands_seen.json", []))
    meta = load_json(STATE_DIR / "meta.json", {})
    # If the saved state is gone, don't page: record prices quietly for one run
    # instead of re-announcing every sale that's already running.
    bootstrap = not hist and not seen_brands
    # sent.json v2 tracks each product that has been alerted. An older-format file is
    # converted on one quiet run (no phone pushes), so running sales aren't re-announced.
    migrating = bool(sent) and sent.get("v") != 2
    if sent.get("v") != 2:
        sent = {"v": 2, "items": {}, "sitewide": {}}
    items_sent, sw_sent = sent["items"], sent["sitewide"]

    new_alerts = []   # dicts: feed title/text, phone title/body/click, page, pids, prev
    errors = []
    counts = {}
    live_blocked = False
    from_laptop = []
    for n, (key, cfg) in enumerate(BRANDS.items()):
        err = None
        if live_blocked:
            # The first store's bot check turned this runner away: don't keep knocking
            # on the rest this run.
            err = f"{cfg['name']}: skipped (runner blocked, HTTP Error 403: Forbidden)"
        else:
            if n and fetch is fetch_catalog:
                time.sleep(3)  # spread requests out a little
            try:
                products = fetch(cfg["base"])
            except Exception as exc:  # noqa: BLE001
                err = f"{cfg['name']}: {exc}"
                if n == 0 and is_blocked(err):
                    live_blocked = True
        if err:
            # Store turned GitHub away: use the laptop's recent copy of it, if there is one.
            products = None
            if fallback and (is_blocked(err) or is_rate_limit(err)):
                try:
                    products = fallback(cfg["base"])
                except Exception as exc:  # noqa: BLE001
                    err += f" | laptop copy: {exc}"
            if products is None:
                errors.append(err)
                continue  # that brand's sent entries are left untouched
            from_laptop.append(cfg["name"])
        first_run = key not in seen_brands
        groups, sitewide = analyze_brand(key, products, hist, today, first_run)
        seen_brands.add(key)
        counts[cfg["name"]] = sum(len(v) for v in groups.values())
        page = not (bootstrap or first_run or migrating)
        if sitewide:
            k = f"{key}|sitewide"
            if k not in sw_sent:
                text = (f"{cfg['name']} | sitewide | {sitewide}% of in-stock non-clearance items are "
                        f"{cfg['sitewide_min']}%+ off ({cfg['base']})")
                new_alerts.append({"title": f"{cfg['name']} sitewide sale", "text": text,
                                   "pt": f"{cfg['name']}: sitewide sale ({cfg['sitewide_min']}%+ off)",
                                   "pb": f"{sitewide}% of in-stock items are marked down.",
                                   "click": cfg["base"], "page": page, "sw": k, "prev": {}})
            sw_sent[k] = today
        for label, items in groups.items():
            # Alert on products not alerted before, or now at least 5 points deeper.
            fresh = [i for i in items
                     if i["pid"] not in items_sent or i["pct"] >= items_sent[i["pid"]]["pct"] + 5]
            prev = {i["pid"]: items_sent.get(i["pid"]) for i in fresh}
            for i in items:
                old = items_sent.get(i["pid"], {})
                items_sent[i["pid"]] = {"pct": max(i["pct"], old.get("pct", 0)), "last": today}
            if fresh:
                text, rng = summarize_group(cfg["name"], label, fresh, len(items))
                pt, pb, click = phone_message(cfg["name"], label, fresh, rng, len(items))
                new_alerts.append({"title": f"{cfg['name']}: {label}", "text": text, "pt": pt, "pb": pb,
                                   "click": click, "page": page, "prev": prev})

    # Cooldown: forget products and sitewide sales not seen for 3+ days, so a sale that
    # flickers (sizes selling out and restocking) doesn't re-page, but a later sale does.
    def recent(d):
        return (datetime.fromisoformat(today) - datetime.fromisoformat(d)).days <= 3
    sent["items"] = {k: v for k, v in items_sent.items() if recent(v["last"])}
    sent["sitewide"] = {k: v for k, v in sw_sent.items() if recent(v)}

    tag = " (manual run)" if IS_MANUAL else ""
    paged = 0
    for al in new_alerts:
        label = "SALE" if al["page"] else "SALE (first scan, not paged)"
        post(f"{label}{tag}: {al['title']}", al["text"], "moneybag")
        if al["page"] and not IS_MANUAL:
            if phone(al["pt"], al["pb"], al["click"]):
                paged += 1
            else:
                # Push failed: un-mark these products so the next run tries again.
                for pid, old in al["prev"].items():
                    if old is None:
                        sent["items"].pop(pid, None)
                    else:
                        sent["items"][pid] = old
                if al.get("sw"):
                    sent["sitewide"].pop(al["sw"], None)

    # Manual test runs leave the down-streak alone, so a test can't push it to a page.
    if IS_MANUAL:
        pass
    elif len(errors) == len(BRANDS):
        meta["consecutive_failures"] = meta.get("consecutive_failures", 0) + 1
    else:
        meta["consecutive_failures"] = 0
        meta["last_ok"] = now.isoformat()
    meta["last_run"] = stamp

    all_failed = len(errors) == len(BRANDS)
    rate_limited = all_failed and all(is_rate_limit(e) or is_blocked(e) for e in errors)
    if rate_limited:
        status = "SKIPPED (stores rate-limited this run; retrying next run)"
    elif all_failed:
        status = "SKIPPED (no store answered this run; retrying next run)"
    else:
        status = "OK" if not errors else f"PARTIAL ({len(errors)} brand error(s))"
    if migrating:
        status += " | MIGRATED alert log to per-product format (no phone alerts this run)"
    if bootstrap:
        status += " | BOOTSTRAP (state was empty; prices recorded, no phone alerts)"
    hb = [f"HEARTBEAT {stamp}{tag} | status {status} | new alerts {len(new_alerts)} | phone pushes {paged}"]
    hb.append("Qualifying in-stock items: " + ", ".join(f"{b} {n}" for b, n in counts.items()))
    if from_laptop:
        hb.append("From the laptop's copy (store blocked GitHub): " + ", ".join(from_laptop))
    hb += [f"ERROR {e}" for e in errors]
    post(f"heartbeat{tag}", "\n".join(hb), "heartbeat")

    if all_failed:
        # A run where no store answered (bot check, rate limit, outage) never fails the
        # job, because a failed job emails the owner and the stores turning GitHub away is
        # expected now. Only a long gap with no good scan from any source (GitHub or the
        # home laptop) pages, at most once a day. Code bugs still fail the run in main().
        if not IS_MANUAL:
            last_ok = meta.get("last_ok")
            if not last_ok:
                meta["last_ok"] = now.isoformat()  # first run with this field: start the clock
            elif (now - datetime.fromisoformat(last_ok) >= timedelta(hours=DOWN_AFTER_HOURS)
                  and meta.get("down_paged") != today):
                meta["down_paged"] = today
                phone("Sales watch is down",
                      f"No store scan has worked in over {DOWN_AFTER_HOURS} hours. Claude will look into it.",
                      None, "default", "warning")
        save_json(STATE_DIR / "meta.json", meta)
        print("\n".join(hb))
        return new_alerts, errors

    save_json(STATE_DIR / "history.json", hist)
    save_json(STATE_DIR / "sent.json", sent)
    save_json(STATE_DIR / "brands_seen.json", sorted(seen_brands))
    save_json(STATE_DIR / "meta.json", meta)
    print("\n".join(hb))
    for al in new_alerts:
        print(f"\n== {al['title']}\n{al['text']}")
    return new_alerts, errors


def validate_state():
    """Refuse to commit state that looks broken (empty or unreadable)."""
    hist = load_json(STATE_DIR / "history.json", None)
    seen = load_json(STATE_DIR / "brands_seen.json", None)
    sent = load_json(STATE_DIR / "sent.json", None)
    if not isinstance(hist, dict) or len(hist) < 50:
        raise SystemExit(f"state invalid: history has {len(hist) if isinstance(hist, dict) else 'no'} items")
    if not isinstance(seen, list) or not seen or not isinstance(sent, dict):
        raise SystemExit("state invalid: brands_seen/sent missing")
    print(f"state OK: {len(hist)} items tracked, {len(sent)} active sales, brands {seen}")
    return 0

# ---------------------------------------------------------------- self-test


def _p(pid, title, ptype, price, cmp_=None, tags=(), avail=True, options=None, variants=None):
    if variants is None:
        variants = [{"price": f"{price:.2f}", "compare_at_price": f"{cmp_:.2f}" if cmp_ else None,
                     "available": avail, "option1": "M"}]
    return {"id": pid, "title": title, "handle": f"h{pid}", "product_type": ptype, "tags": list(tags),
            "options": options or [{"name": "Size"}], "variants": variants}


def self_test():
    import tempfile
    global STATE_DIR, IS_MANUAL
    orig = STATE_DIR
    orig_manual = IS_MANUAL
    IS_MANUAL = False  # tests must behave the same on manual and scheduled runs
    with tempfile.TemporaryDirectory() as tmp:
        STATE_DIR = Path(tmp)
        posts, pushes = [], []
        catalogs = {
            "https://duckhead.com": [
                _p(1, "Gold School Chino - Khaki", "Pants", 0, options=[{"name": "Color"}, {"name": "Waist"}, {"name": "Inseam"}],
                   tags=["Final Sale"], variants=[
                       {"price": "80.00", "compare_at_price": "118.00", "available": True, "option1": "Khaki", "option2": "32", "option3": "32"},
                       {"price": "80.00", "compare_at_price": "118.00", "available": True, "option1": "Khaki", "option2": "34", "option3": "32"}]),
                _p(2, "Gold School Chino - Navy", "Pants", 0, options=[{"name": "Color"}, {"name": "Waist"}, {"name": "Inseam"}],
                   variants=[{"price": "90.00", "compare_at_price": "118.00", "available": True, "option1": "Navy", "option2": "34", "option3": "32"}]),
                _p(3, "Oxford Shirt", "Wovens", 70, 98),          # 28.6% > 20 -> qualifies
                _p(4, "Tee", "T-Shirts", 40, 45),                  # 11% -> no
                _p(5, "Final sale sweater", "Sweaters", 30, 100, tags=["Final Sale"]),  # clearance -> no
                _p(6, "Gift", "GWP", 0, 50),
            ],
            "https://shop.rhoback.com": [
                _p(10, "Snowman Polo", "Men's Short Sleeve Performance Polo", 68.6, 98),    # 30%
                _p(11, "Women's Polo", "Women's Short Sleeve Performance Polo", 68.6, 98),  # not men's
                _p(12, "Gym Short", "Men's Grit Gym Short", 40, 80),                        # gym excluded
                _p(13, "Patriot Poly", "Men's Short Sleeve Performance Polo", 83.3, 98),    # exactly 15% -> not > 15
            ],
            "https://greysonclothiers.com": [
                _p(20, "Old Clearance Polo", "mens polos", 60, 120, tags=["mens-sale"]),  # first run sale-section -> no
                _p(21, "Icon Polo", "mens polos", 120),
            ],
            "https://holdernessandbourne.com": [
                _p(30, "Chapman Shirt", "Mens Shirts Polos", 110),
            ],
            "https://www.bluegrassfairway.com": [
                _p(40, "Leather Scorecard Holder", "Scorecard Holder", 85),
                _p(41, "Putter Cover", "Headcover", 90),
            ],
        }
        fetch = lambda base: catalogs[base]
        post = lambda t, b, tags="": posts.append((t, b))
        phone = lambda t, b, click=None, priority="high", tags="": pushes.append((t, b, click, priority)) or True
        t0 = datetime(2026, 11, 28, 12, 0, tzinfo=CT)

        T = lambda al: [a["title"] for a in al]
        X = lambda al, word: [a["text"] for a in al if word in a["title"]][0]

        # 1) empty state -> bootstrap: everything recorded, feed only, no phone pushes
        alerts, errors = run(fetch, post, phone, t0)
        titles = T(alerts)
        assert not errors, errors
        assert pushes == [], pushes
        assert any("BOOTSTRAP" in b for t, b in posts if t == "heartbeat")
        assert all(t.startswith("SALE (first scan") or t == "heartbeat" for t, _ in posts), posts
        assert "Duck Head: Gold School chinos (32 waist)" in titles, titles
        gs = X(alerts, "Gold School")
        assert "Khaki" in gs and "Navy" not in gs and "32x32 in stock" in gs, gs
        dh_other = X(alerts, "other men's")
        assert "Oxford" in dh_other and "Tee" not in dh_other and "sweater" not in dh_other
        rb = X(alerts, "Rhoback: polos")
        assert "Snowman" in rb and "Women's" not in rb and "Patriot" not in rb, rb
        assert not any("golf shorts" in t for t in titles)
        assert not any("Greyson" in t for t in titles), titles
        assert not any("Holderness" in t for t in titles)
        assert not any("Bluegrass" in t for t in titles)

        # 2) second run, same data: nothing new (dedup), nothing paged
        posts.clear()
        alerts2, _ = run(fetch, post, phone, t0 + timedelta(hours=1))
        assert alerts2 == [] and pushes == [], (alerts2, pushes)

        # 3) price drops next day -> detected from history, posted AND pushed to phone
        catalogs["https://holdernessandbourne.com"] = [_p(30, "Chapman Shirt", "Mens Shirts Polos", 88)]
        catalogs["https://greysonclothiers.com"] = [
            _p(20, "Old Clearance Polo", "mens polos", 60, 120, tags=["mens-sale"]),
            _p(21, "Icon Polo", "mens polos", 90, None, tags=["mens-sale"]),
        ]
        catalogs["https://www.bluegrassfairway.com"] = [
            _p(40, "Leather Scorecard Holder", "Scorecard Holder", 68),  # 20% -> qualifies (>= 20)
            _p(41, "Putter Cover", "Headcover", 72),                     # 20% -> qualifies; 2 items = multi-product
        ]
        alerts3, _ = run(fetch, post, phone, t0 + timedelta(days=1))
        t3 = T(alerts3)
        assert "Holderness & Bourne: men's items" in t3, t3
        hb = X(alerts3, "Holderness")
        assert "$88.00 vs $110.00 (20%)" in hb and "price history" in hb, hb
        gy = X(alerts3, "Greyson")
        assert "Icon Polo" in gy and "Old Clearance" not in gy, gy
        bg = X(alerts3, "Bluegrass")
        assert "Scorecard" in bg and "Putter Cover" in bg, bg
        assert len(pushes) == 3, pushes
        hbp = [p for p in pushes if p[0].startswith("Holderness")][0]
        assert hbp[0] == "Holderness & Bourne: men's items 20% off", hbp
        assert "was $110" in hbp[1] and hbp[2].endswith("/products/h30") and hbp[3] == "high", hbp

        # 3b) Bluegrass with only ONE item marked down is not a multi-product sale
        pushes.clear()
        catalogs["https://www.bluegrassfairway.com"] = [
            _p(40, "Leather Scorecard Holder", "Scorecard Holder", 85),
            _p(41, "Putter Cover", "Headcover", 90),
            _p(42, "Valuables Pouch", "Pouch", 40, 60),
        ]
        a3b, _ = run(fetch, post, phone, t0 + timedelta(days=1, hours=1))
        assert not any("Bluegrass" in t for t in T(a3b)), T(a3b)

        # 3c) a NEW product joining an existing category sale alerts again (per-product dedup)
        pushes.clear()
        catalogs["https://holdernessandbourne.com"] = [
            _p(30, "Chapman Shirt", "Mens Shirts Polos", 88),
            _p(31, "Merrill Polo", "Mens Shirts Polos", 80, 100),
        ]
        a3c, _ = run(fetch, post, phone, t0 + timedelta(days=1, hours=2))
        hbn = X(a3c, "Holderness")
        assert "Merrill" in hbn and "Chapman" not in hbn and "1 new item(s), 2 qualifying" in hbn, hbn
        assert len(pushes) == 1, pushes

        # 3d) flicker: item drops out of stock and back within the cooldown -> no re-page
        pushes.clear()
        catalogs["https://holdernessandbourne.com"] = [_p(30, "Chapman Shirt", "Mens Shirts Polos", 88)]
        run(fetch, post, phone, t0 + timedelta(days=1, hours=3))
        catalogs["https://holdernessandbourne.com"] = [
            _p(30, "Chapman Shirt", "Mens Shirts Polos", 88),
            _p(31, "Merrill Polo", "Mens Shirts Polos", 80, 100),
        ]
        a3d, _ = run(fetch, post, phone, t0 + timedelta(days=1, hours=4))
        assert not any("Holderness" in t for t in T(a3d)) and pushes == [], (T(a3d), pushes)

        # 3e) the same product going 5+ points deeper alerts again
        catalogs["https://holdernessandbourne.com"] = [
            _p(30, "Chapman Shirt", "Mens Shirts Polos", 77),   # 30% vs 110 -> 10 points deeper
            _p(31, "Merrill Polo", "Mens Shirts Polos", 80, 100),
        ]
        a3e, _ = run(fetch, post, phone, t0 + timedelta(days=1, hours=5))
        assert "Chapman" in X(a3e, "Holderness") and len(pushes) == 1, (T(a3e), pushes)

        # 3f) a failed phone push is retried on the next run
        pushes.clear()
        catalogs["https://shop.rhoback.com"].append(_p(15, "Retry Polo", "Men's Short Sleeve Performance Polo", 49, 98))
        run(fetch, post, lambda *a, **k: False, t0 + timedelta(days=1, hours=6))
        run(fetch, post, phone, t0 + timedelta(days=1, hours=7))
        assert any("Rhoback" in p[0] and "Retry Polo" in p[1] for p in pushes), pushes

        # 4) sale ends for 4+ days, then returns -> alerts again
        pushes.clear()
        catalogs["https://holdernessandbourne.com"] = [_p(30, "Chapman Shirt", "Mens Shirts Polos", 110)]
        run(fetch, post, phone, t0 + timedelta(days=2))
        run(fetch, post, phone, t0 + timedelta(days=6))
        catalogs["https://holdernessandbourne.com"] = [_p(30, "Chapman Shirt", "Mens Shirts Polos", 88)]
        alerts5, _ = run(fetch, post, phone, t0 + timedelta(days=7))
        assert any("Holderness" in t for t in T(alerts5))
        assert any(p[0].startswith("Holderness") for p in pushes)

        # 5) one brand failing -> partial heartbeat with ERROR, others still run
        def flaky(base):
            if "rhoback" in base:
                raise RuntimeError("HTTP 503")
            return catalogs[base]
        posts.clear()
        run(flaky, post, phone, t0 + timedelta(days=7, hours=1))
        hbtext = [b for t, b in posts if t == "heartbeat"][0]
        assert "PARTIAL" in hbtext and "ERROR Rhoback" in hbtext, hbtext
        assert load_json(STATE_DIR / "history.json", {}), "history lost after partial run"

        # 6) all brands failing (any reason) is a quiet skip: no raise, history untouched,
        #    no page while a good scan happened in the last 12 hours
        run(fetch, post, phone, t0 + timedelta(days=8))
        pushes.clear(); posts.clear()
        before = (STATE_DIR / "history.json").read_text()
        down = lambda b: (_ for _ in ()).throw(RuntimeError("down"))
        for n in (1, 2, 3):
            new_al, errs = run(down, post, phone, t0 + timedelta(days=8, hours=n))
            assert len(errs) == len(BRANDS) and new_al == []
        assert (STATE_DIR / "history.json").read_text() == before
        assert all("SKIPPED" in b for t, b in posts if t == "heartbeat"), posts
        assert pushes == [], pushes
        run(fetch, post, phone, t0 + timedelta(days=8, hours=4))
        assert load_json(STATE_DIR / "meta.json", {})["consecutive_failures"] == 0

        # 6b) every store rate-limited or blocked (403), or a mix: quiet skip, never raises
        pushes.clear(); posts.clear()
        throttled = lambda b: (_ for _ in ()).throw(RuntimeError("GET failed: x (HTTP Error 429: Too Many Requests)"))
        blocked = lambda b: (_ for _ in ()).throw(RuntimeError("GET failed: x (HTTP Error 403: Forbidden)"))
        mixed = lambda b: (_ for _ in ()).throw(RuntimeError(
            "GET failed: x (HTTP Error 403: Forbidden)" if "duckhead" in b else "GET failed: x (HTTP Error 429: Too Many Requests)"))
        for n, f in enumerate((throttled, blocked, mixed, blocked, blocked)):
            run(f, post, phone, t0 + timedelta(days=8, hours=4, minutes=30 * (n + 1)))
        assert not any(t.startswith("ERROR") for t, b in posts)
        assert all("SKIPPED" in b for t, b in posts if t == "heartbeat"), posts
        assert pushes == [] and (STATE_DIR / "history.json").read_text() == before

        # 6b2) Dec 11 pattern: an occasional run gets through between blocked ones.
        #      That used to make every 3rd blocked run fail and page; now nothing does.
        run(fetch, post, phone, t0 + timedelta(days=8, hours=8))
        for n in range(1, 4):
            run(blocked, post, phone, t0 + timedelta(days=8, hours=8, minutes=30 * n))
        run(fetch, post, phone, t0 + timedelta(days=8, hours=10))
        for n in range(1, 4):
            run(blocked, post, phone, t0 + timedelta(days=8, hours=10, minutes=30 * n))
        assert pushes == [], pushes

        # 6b3) 12+ hours with no good scan from any source pages once, then not again
        #      that day; it pages again the next day only if still nothing worked
        for h in range(1, 15):
            run(blocked, post, phone, t0 + timedelta(days=8, hours=12 + h))
        assert [p[0] for p in pushes] == ["Sales watch is down"], pushes
        for h in range(1, 4):
            run(blocked, post, phone, t0 + timedelta(days=9, hours=2 + h))
        assert len(pushes) == 1, pushes
        run(blocked, post, phone, t0 + timedelta(days=10, hours=1))
        assert len(pushes) == 2, pushes
        pushes.clear()
        run(fetch, post, phone, t0 + timedelta(days=10, hours=2))
        m = load_json(STATE_DIR / "meta.json", {})
        assert m["consecutive_failures"] == 0 and m["last_ok"].startswith((t0 + timedelta(days=10)).date().isoformat())
        run(blocked, post, phone, t0 + timedelta(days=10, hours=3))
        assert pushes == [], pushes

        # 6c) http_get_json waits out a 429 (honoring Retry-After) and then succeeds
        import io, unittest.mock as um
        calls, waits = [], []
        def fake_open(req, timeout=30):
            calls.append(1)
            if len(calls) < 3:
                raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {"Retry-After": "5"}, None)
            return io.BytesIO(b'{"products": []}')
        with um.patch("urllib.request.urlopen", fake_open):
            assert http_get_json("https://x.test/p.json", sleep=waits.append) == {"products": []}
        assert waits == [20, 40], waits

        # 6d) once the run's rate-limit wait budget is spent, a 429 fails fast
        calls.clear(); waits.clear()
        _rl["slept"] = RL_BUDGET_S
        def always_429(req, timeout=30):
            raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {}, None)
        with um.patch("urllib.request.urlopen", always_429):
            try:
                http_get_json("https://x.test/p.json", sleep=waits.append)
                raise AssertionError("expected rate-limit failure")
            except RuntimeError as exc:
                assert "rate limited" in str(exc)
        assert waits == [], waits
        _rl["slept"] = 0.0

        # 6e) a home catalog zip loads per store host, pages in order; other hosts refused
        import io as _io, zipfile as _zf
        buf = _io.BytesIO()
        with _zf.ZipFile(buf, "w") as z:
            z.writestr("duckhead.com_2.json", json.dumps({"products": [{"id": 2}]}))
            z.writestr("duckhead.com_1.json", "\ufeff" + json.dumps({"products": [{"id": 1}]}))
            z.writestr("duckhead.com_3.json", json.dumps({"products": []}))
        class _R:
            def __init__(self, b): self.b = b
            def read(self): return self.b
            def __enter__(self): return self
            def __exit__(self, *a): return False
        cat = load_home_catalog("https://ntfy.sh/file/abc.zip", opener=lambda req, timeout=60: _R(buf.getvalue()))
        assert [p["id"] for p in cat["duckhead.com"]] == [1, 2], cat
        assert home_fetch(cat)("https://duckhead.com")[0]["id"] == 1
        try:
            home_fetch(cat)("https://shop.rhoback.com")
            raise AssertionError("expected missing-store error")
        except RuntimeError as exc:
            assert "not in home catalog" in str(exc)
        try:
            load_home_catalog("https://evil.example/x.zip")
            raise AssertionError("expected host refusal")
        except RuntimeError as exc:
            assert "not allowed" in str(exc)

        # 7) manual runs never page the phone
        IS_MANUAL = True
        pushes.clear()
        catalogs["https://shop.rhoback.com"] = [_p(14, "New Polo", "Men's Short Sleeve Performance Polo", 50, 98)]
        run(fetch, post, phone, t0 + timedelta(days=9))
        assert pushes == [], pushes
        m = load_json(STATE_DIR / "meta.json", {}); m["consecutive_failures"] = 2
        save_json(STATE_DIR / "meta.json", m)
        blocked = lambda b: (_ for _ in ()).throw(RuntimeError("GET failed: x (HTTP Error 403: Forbidden)"))
        run(blocked, post, phone, t0 + timedelta(days=9, hours=1))
        assert load_json(STATE_DIR / "meta.json", {})["consecutive_failures"] == 2
        assert pushes == [], pushes
        m["consecutive_failures"] = 0; save_json(STATE_DIR / "meta.json", m)
        IS_MANUAL = False

        # 8) a brand added later gets a quiet first scan (no page)
        pushes.clear()
        (STATE_DIR / "brands_seen.json").write_text(json.dumps(["duckhead", "rhoback", "greyson", "hb"]))
        catalogs["https://www.bluegrassfairway.com"] = [
            _p(40, "Leather Scorecard Holder", "Scorecard Holder", 60, 85),
            _p(41, "Putter Cover", "Headcover", 60, 90),
        ]
        run(fetch, post, phone, t0 + timedelta(days=10))
        assert not any(p[0].startswith("Bluegrass") for p in pushes), pushes

        # 9) an old-format alert log is migrated on one quiet run
        pushes.clear()
        (STATE_DIR / "sent.json").write_text(json.dumps({"hb|men's items|20": "2026-11-28"}))
        catalogs["https://holdernessandbourne.com"] = [_p(32, "Brand New Shirt", "Mens Shirts Polos", 70, 100)]
        posts.clear()
        run(fetch, post, phone, t0 + timedelta(days=11))
        assert pushes == [] and any("MIGRATED" in b for t, b in posts if t == "heartbeat"), pushes
        assert load_json(STATE_DIR / "sent.json", {}).get("v") == 2

        # 10) Gold School priced on the 32 waist: other sizes on sale but 32 at full price -> no alert
        with tempfile.TemporaryDirectory() as tmp2:
            STATE_DIR = Path(tmp2)
            gs_only = {base: [] for base in catalogs}
            gs_only["https://duckhead.com"] = [
                _p(7, "Gold School Chino - Olive", "Pants", 0, options=[{"name": "Color"}, {"name": "Waist"}, {"name": "Inseam"}],
                   variants=[
                       {"price": "118.00", "compare_at_price": "118.00", "available": True, "option1": "Olive", "option2": "32", "option3": "32"},
                       {"price": "70.00", "compare_at_price": "118.00", "available": True, "option1": "Olive", "option2": "38", "option3": "32"},
                       {"price": "70.00", "compare_at_price": "118.00", "available": True, "option1": "Olive", "option2": "40", "option3": "32"}]),
                _p(8, "Filler", "Pants", 100),
            ]
            gfetch = lambda base: gs_only[base] or [_p(999, "x", "mens polos", 1)]
            ga, _ = run(gfetch, post, phone, t0)
            assert not any("Gold School" in t for t in T(ga)), T(ga)

        # 11) fake permanent compare-at is ignored after 14 days of tracking
        rows = [["2026-11-01", 70.0]]
        assert reference_price(rows, 100.0, 70.0, "2026-11-10") == (100.0, "store list price")
        assert reference_price(rows, 100.0, 70.0, "2026-11-20") == (None, None)

        # 12) stores that turn GitHub away are filled from the laptop's recent copy
        posts.clear()
        calls = []

        def first_blocked(b):
            calls.append(b)
            raise RuntimeError("GET failed: x (HTTP Error 403: Forbidden)")
        run(first_blocked, post, phone, t0 + timedelta(days=30), fallback=fetch)
        assert len(calls) == 1, calls  # stops knocking on stores after the first 403
        hb = [b for t, b in posts if t == "heartbeat"][-1]
        assert "status OK" in hb and "laptop's copy" in hb, hb
        assert load_json(STATE_DIR / "meta.json", {})["consecutive_failures"] == 0
        #     no recent laptop copy: same quiet skip as before
        posts.clear()

        def no_copy(b):
            raise RuntimeError("no laptop copy in the last 2 hours")
        run(first_blocked, post, phone, t0 + timedelta(days=30, hours=1), fallback=no_copy)
        hb = [b for t, b in posts if t == "heartbeat"][-1]
        assert "SKIPPED" in hb and "laptop copy" in hb, hb
        #     a store error that isn't a block (e.g. 500) doesn't use the laptop copy
        posts.clear()
        boom = lambda b: (_ for _ in ()).throw(RuntimeError("GET failed: x (HTTP Error 500)"))
        run(boom, post, phone, t0 + timedelta(days=30, hours=2), fallback=fetch)
        hb = [b for t, b in posts if t == "heartbeat"][-1]
        assert "laptop's copy" not in hb, hb
        #     newest attachment under 2 hours old wins; older ones and plain messages are ignored
        feed = "\n".join(json.dumps(m) for m in [
            {"time": 1000, "attachment": {"url": "https://ntfy.sh/file/old.zip"}},
            {"time": 9000, "attachment": {"url": "https://ntfy.sh/file/new.zip"}},
            {"time": 9500, "message": "no attachment"},
        ]).encode()
        op = lambda req, timeout=30: _R(feed)
        assert latest_laptop_catalog_url("t", opener=op, now=9600) == "https://ntfy.sh/file/new.zip"
        try:
            latest_laptop_catalog_url("t", opener=op, now=9000 + LAPTOP_MAX_AGE_S + 1)
            raise AssertionError("expected stale copy to be refused")
        except RuntimeError as exc:
            assert "no laptop copy" in str(exc)
    STATE_DIR = orig
    IS_MANUAL = orig_manual
    print("SELF-TEST PASSED")
    return 0


def in_active_hours(now=None):
    h = (now or datetime.now(CT)).hour
    return ACTIVE_HOURS[0] <= h < ACTIVE_HOURS[1]


def main():
    if "--self-test" in sys.argv:
        return self_test()
    if "--validate-state" in sys.argv:
        return validate_state()
    if "--test-phone" in sys.argv:
        ok = post_phone("Test: deal alerts are connected",
                        "This is what a sale alert looks like. Tap to open the product page.",
                        "https://www.bluegrassfairway.com")
        return 0 if ok else 1
    if not IS_MANUAL and not in_active_hours():
        print(f"outside active hours ({datetime.now(CT):%H:%M CT}); skipping")
        return 0
    try:
        run(fallback=laptop_fallback(LAPTOP_TOPIC) if LAPTOP_TOPIC else None)
        return 0
    except Exception as exc:  # noqa: BLE001
        traceback.print_exc()
        post_feed("ERROR: sales watch run failed", f"ERROR {datetime.now(CT):%Y-%m-%d %H:%M CT} | {exc}", "warning")
        return 1


if __name__ == "__main__":
    sys.exit(main())
