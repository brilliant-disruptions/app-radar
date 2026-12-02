#!/usr/bin/env python3
"""App Opportunity Radar — token-free daily collector + trend builder.

Usage:
  python radar.py collect      # fetch today's snapshot from Apple (throttled)
  python radar.py build        # compute trends + write docs/data.json
  python radar.py run          # collect then build

Standard library only. Designed to run once a day (GitHub Actions or cron).
"""
import csv, datetime as dt, gzip, json, math, os, random, re, sys, time, urllib.parse, urllib.request
from pathlib import Path
import enrich, concepts

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
DAILY = DATA / "daily"
KW_STATE = DATA / "keywords_state.json"
RUN_LOG = DATA / "run_log.json"
DOCS = ROOT / "docs"
RULES = ROOT / "companion_rules.json"
INTL = DATA / "intl"
OVERRIDES = DATA / "revenue_overrides.json"     # optional {app_id: monthly_revenue_usd}, e.g. from an Appfigures export
CONCEPT_HISTORY = DATA / "concept_history.json"
AI_LABELS = DATA / "ai_labels"

COUNTRY = "us"
CATEGORIES = {
    6013: "Health & Fitness", 6007: "Productivity", 6017: "Education", 6008: "Photo & Video",
    6012: "Lifestyle", 6015: "Finance", 6002: "Utilities", 6016: "Entertainment",
    6005: "Social Networking", 6011: "Music", 6020: "Medical", 6000: "Business",
    6010: "Navigation", 6006: "Reference", 6003: "Travel", 6023: "Food & Drink",
    6027: "Graphics & Design", 6001: "Weather", 6004: "Sports", 6009: "News",
    6024: "Shopping", 6018: "Books",
}
LARGE = {"Health & Fitness", "Productivity", "Photo & Video", "Education", "Entertainment",
         "Social Networking", "Lifestyle", "Music", "Utilities"}

# ---- Rate-limit policy (protects the runner's IP) ----
MAX_REQUESTS = int(os.environ.get("RADAR_MAX_REQUESTS", 160))  # per run: 66 US charts/lookups + 22 intl (one country/day) + keywords + pages + reviews
PRICE_PAGES_PER_DAY = int(os.environ.get("RADAR_PRICE_PAGES_PER_DAY", 15))
REVIEW_APPS_PER_DAY = int(os.environ.get("RADAR_REVIEW_APPS_PER_DAY", 8))
REVIEW_PAGES = 4            # 50 reviews per page
REVIEW_REFRESH_DAYS = 7
PRICE_REFRESH_DAYS = 14
KEYWORDS_PER_DAY = int(os.environ.get("RADAR_KEYWORDS_PER_DAY", 20))
MIN_GAP_S = float(os.environ.get("RADAR_MIN_GAP_S", 5.0))        # >=5s between requests (~12/min, Apple guides ~20/min)
RESCORE_AFTER_DAYS = 28
UA = "AppOpportunityRadar/1.0 (personal research; low-rate)"

STOP = set("the and for your with app apps by of to a my in on you plus pro new all one best free more from at ai is it "
           "daily easy simple smart official tv us live".split())


class RateLimited(Exception):
    pass


class Fetcher:
    """One request at a time, fixed gap + jitter, hard budget, stop on first sign of throttling."""
    def __init__(self, fixture_dir=None):
        self.n = 0
        self.last = 0.0
        self.stopped = None
        self.fixture_dir = Path(fixture_dir) if fixture_dir else None

    def get_json(self, path, host="https://itunes.apple.com"):
        body = self.get_text(path, host, accept="application/json")
        try:
            return json.loads(body)
        except ValueError:
            self.stopped = f"non-JSON reply on {path}: {body[:60]!r}"
            raise RateLimited(self.stopped)

    def get_text(self, path, host="https://itunes.apple.com", accept="text/html"):
        if self.stopped:
            raise RateLimited(self.stopped)
        if self.n >= MAX_REQUESTS:
            raise RateLimited("request budget reached")
        if self.fixture_dir:
            self.n += 1
            f = self.fixture_dir / (re.sub(r"[^A-Za-z0-9]+", "_", path)[:150] + ".json")
            return f.read_text() if f.exists() else ("{}" if "json" in accept else "")
        wait = self.last + MIN_GAP_S + random.uniform(0, 1.5) - time.time()
        if wait > 0:
            time.sleep(wait)
        self.n += 1
        self.last = time.time()
        req = urllib.request.Request(host + path, headers={"User-Agent": UA, "Accept": accept})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                body = r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code in (403, 429, 503):
                self.stopped = f"HTTP {e.code} on {path}"
                raise RateLimited(self.stopped)
            if e.code == 404:
                return "{}" if "json" in accept else ""
            raise
        if "rate limit" in body[:200].lower():
            self.stopped = f"rate-limit text on {path}"
            raise RateLimited(self.stopped)
        return body


# ---------------- companion-app filter ----------------
def load_rules():
    return json.loads(RULES.read_text())


def companion_reason(app, rules):
    if str(app["id"]) in rules.get("exclude_ids", {}):
        return "manual: " + rules["exclude_ids"][str(app["id"])]
    if str(app["id"]) in rules.get("include_ids", {}):
        return None
    hay = " ".join([app.get("name", ""), app.get("seller", ""), app.get("desc", "")[:1500]]).lower()
    for label, pats in rules["patterns"].items():
        for p in pats:
            if re.search(p, hay):
                return label
    return None


# ---------------- collect ----------------
def collect(today, fetcher):
    rules = load_rules()
    rows, excluded = [], []
    for gid, cat in CATEGORIES.items():
        feed = fetcher.get_json(f"/{COUNTRY}/rss/topgrossingapplications/limit=100/genre={gid}/json")
        entries = (feed.get("feed") or {}).get("entry") or []
        if isinstance(entries, dict):
            entries = [entries]
        ids = [e["id"]["attributes"]["im:id"] for e in entries]
        if not ids:
            continue
        free = fetcher.get_json(f"/{COUNTRY}/rss/topfreeapplications/limit=200/genre={gid}/json")
        fe = (free.get("feed") or {}).get("entry") or []
        if isinstance(fe, dict):
            fe = [fe]
        free_rank = {e["id"]["attributes"]["im:id"]: i for i, e in enumerate(fe, 1)}
        look = fetcher.get_json(f"/lookup?country={COUNTRY}&id=" + ",".join(ids))
        by_id = {str(x.get("trackId")): x for x in look.get("results", [])}
        for rank, aid in enumerate(ids, 1):
            x = by_id.get(aid)
            if not x:
                continue
            app = {
                "date": today, "category": cat, "rank": rank, "id": int(aid),
                "name": x.get("trackName", ""), "seller": x.get("sellerName") or x.get("artistName", ""),
                "rating": round(float(x.get("averageUserRating") or 0), 2),
                "ratings": int(x.get("userRatingCount") or 0),
                "updated": (x.get("currentVersionReleaseDate") or "")[:10],
                "released": (x.get("releaseDate") or "")[:10],
                "price": float(x.get("price") or 0),
                "freeRank": free_rank.get(aid, ""),
                "desc": (x.get("description") or "").replace("\n", " "),
                "desc160": (x.get("description") or "").replace("\n", " ")[:160],
            }
            reason = companion_reason(app, rules)
            app["companion"] = reason or ""
            if reason:
                excluded.append({"id": app["id"], "name": app["name"], "category": cat, "reason": reason})
            rows.append(app)
    return rows, excluded


def write_daily(today, rows):
    DAILY.mkdir(parents=True, exist_ok=True)
    cols = ["date", "category", "rank", "id", "name", "seller", "rating", "ratings", "updated", "released", "price", "freeRank", "companion", "desc160"]
    with gzip.open(DAILY / f"{today}.csv.gz", "wt", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def read_daily(day):
    p = DAILY / f"{day}.csv.gz"
    if not p.exists():
        return None
    with gzip.open(p, "rt", encoding="utf-8") as f:
        out = []
        for r in csv.DictReader(f):
            r["rank"] = int(r["rank"]); r["id"] = int(r["id"]); r["rating"] = float(r["rating"] or 0)
            r["ratings"] = int(r["ratings"] or 0); r["price"] = float(r["price"] or 0)
            r["freeRank"] = int(r["freeRank"]) if r.get("freeRank") else None
            out.append(r)
        return out


# ---------------- keywords ----------------
def mine_terms(rows):
    """1–2 word terms from the descriptive part of non-companion grossing app titles."""
    counts = {}
    for a in rows:
        if a["companion"]:
            continue
        t = a["name"].lower()
        parts = re.split(r"[:\-–—|]", t)
        desc = " ".join(parts[1:]) if len(parts) > 1 else parts[0]
        w = [x for x in re.sub(r"[^a-z0-9 &']", " ", desc).split() if x not in STOP and len(x) > 2]
        grams = set(w) | {f"{w[i]} {w[i+1]}" for i in range(len(w) - 1)}
        for g in grams:
            k = f"{a['category']}|{g}"
            c = counts.setdefault(k, {"category": a["category"], "term": g, "apps": 0, "rankSum": 0})
            c["apps"] += 1
            c["rankSum"] += a["rank"]
    return {k: v for k, v in counts.items() if v["apps"] >= 3}


def score_keywords(today, rows, fetcher, log):
    state = json.loads(KW_STATE.read_text()) if KW_STATE.exists() else {}
    terms = mine_terms(rows)
    for k, v in terms.items():
        s = state.setdefault(k, {"category": v["category"], "term": v["term"], "seen": [], "history": []})
        if today not in s["seen"]:
            s["seen"] = (s["seen"] + [today])[-90:]
        s["apps"] = v["apps"]
        s["avgRank"] = round(v["rankSum"] / v["apps"])
    # pick what to score today: never scored first (most apps first), then stalest
    today_d = dt.date.fromisoformat(today)
    def due(s):
        if not s["history"]:
            return True
        return (today_d - dt.date.fromisoformat(s["history"][-1]["date"])).days >= RESCORE_AFTER_DAYS
    todo = [k for k in terms if due(state[k])]
    todo.sort(key=lambda k: (bool(state[k]["history"]), -state[k]["apps"]))
    scored = 0
    for k in todo[:KEYWORDS_PER_DAY]:
        s = state[k]
        try:
            res = fetcher.get_json("/search?" + urllib.parse.urlencode(
                {"country": COUNTRY, "entity": "software", "limit": 10, "term": s["term"]}))
        except RateLimited as e:
            log["stopped"] = str(e)
            break
        top = res.get("results", [])
        if not top:
            s["history"].append({"date": today, "empty": True})
            s["history"] = s["history"][-12:]
            continue
        rc = sorted(int(x.get("userRatingCount") or 0) for x in top) or [0]
        med = rc[len(rc) // 2]
        stale = sum(1 for x in top if x.get("currentVersionReleaseDate") and
                    (today_d - dt.date.fromisoformat(x["currentVersionReleaseDate"][:10])).days > 365)
        low = sum(1 for x in top if x.get("averageUserRating") and float(x["averageUserRating"]) < 4.3)
        weak = sum(1 for x in top if int(x.get("userRatingCount") or 0) < 5000)
        s["history"].append({"date": today, "median": med, "difficulty": round(100 * min(1, math.log10(med + 1) / 6)),
                             "stale": stale, "low": low, "weak": weak, "top": top[0].get("trackName", "") if top else ""})
        s["history"] = s["history"][-12:]
        scored += 1
    log["keywordsScored"] = scored
    KW_STATE.write_text(json.dumps(state, separators=(",", ":")))
    return state


# ---------------- international charts (one country per day) ----------------
def collect_intl(today, fetcher, log):
    cc = concepts.COUNTRIES[dt.date.fromisoformat(today).toordinal() % len(concepts.COUNTRIES)]
    out = {"date": today, "charts": {}}
    try:
        for gid, cat in CATEGORIES.items():
            feed = fetcher.get_json(f"/{cc}/rss/topgrossingapplications/limit=100/genre={gid}/json")
            entries = (feed.get("feed") or {}).get("entry") or []
            if isinstance(entries, dict):
                entries = [entries]
            out["charts"][cat] = [e["id"]["attributes"]["im:id"] for e in entries]
    except RateLimited as e:
        log["stopped"] = str(e)
        return
    INTL.mkdir(parents=True, exist_ok=True)
    (INTL / f"{cc}.json").write_text(json.dumps(out, separators=(",", ":")))
    log["intl"] = cc


def load_intl():
    out = {}
    for cc in concepts.COUNTRIES:
        p = INTL / f"{cc}.json"
        if p.exists():
            d = json.loads(p.read_text())
            out[cc] = {int(i) for ids in d["charts"].values() for i in ids}
    return out


# ---------------- enrichment (prices + reviews) ----------------
def scored_apps(rows, today):
    """Rows -> app dicts used by concept scoring (non-companion only)."""
    today_d = dt.date.fromisoformat(today)
    overrides = json.loads(OVERRIDES.read_text()) if OVERRIDES.exists() else {}
    out = []
    for a in rows:
        if a["companion"]:
            continue
        days, score = app_score(a, today_d)
        lo, mid, hi = mrr(a["category"], a["rank"])
        src = "model"
        if str(a["id"]) in overrides:
            mid = float(overrides[str(a["id"])]); lo, hi, src = mid * 0.8, mid * 1.2, "override"
        out.append({"id": a["id"], "category": a["category"], "app": a["name"], "grossingRank": a["rank"],
                    "freeRank": a.get("freeRank"), "rating": a["rating"], "ratingCount": a["ratings"],
                    "daysSinceUpdate": days, "released": a.get("released") or None, "desc": a.get("desc") or a.get("desc160", ""),
                    "estMrrLow": lo, "estMrrMid": mid, "estMrrHigh": hi, "oppScore": score, "revenueSource": src})
    return out


def candidate_targets(rows, today):
    """Weak members of the highest-EV concepts first, then the best app-level targets."""
    today_d = dt.date.fromisoformat(today)
    sa = scored_apps(rows, today)
    gaps = {a["id"]: enrich.review_gaps(a["id"]) for a in sa}
    crow, members, _ = concepts.score_concepts(sa, today, gaps_by_id={k: v for k, v in gaps.items() if v})
    by_id = {a["id"]: a for a in rows}
    order = []
    for c in crow[:20]:
        ms = sorted([m for m in members if m["concept"] == c["concept"] and m["weak"]], key=lambda m: -m["estMrrMid"])[:3]
        order += [by_id[m["id"]] for m in ms if m["id"] in by_id]
    rest = sorted([a for a in rows if not a["companion"] and 4 <= a["rank"] <= 60], key=lambda a: -app_score(a, today_d)[1])
    seen, out = set(), []
    for a in order + rest:
        if a["id"] not in seen:
            seen.add(a["id"]); out.append(a)
    return out


def enrich_targets(today, rows, fetcher, log):
    cands = candidate_targets(rows, today)[:60]
    prices = enrich.load_prices()
    log["pricePages"] = log["reviewApps"] = 0
    try:
        for a in cands:
            if log["pricePages"] >= PRICE_PAGES_PER_DAY:
                break
            p = prices.get(str(a["id"]))
            if p and not enrich.needs_refresh(p["date"], today, PRICE_REFRESH_DAYS):
                continue
            enrich.fetch_price(a["id"], fetcher, today, prices)
            log["pricePages"] += 1
        for a in cands:
            if log["reviewApps"] >= REVIEW_APPS_PER_DAY:
                break
            r = enrich.load_reviews(a["id"])
            if r and not enrich.needs_refresh(r["fetched"], today, REVIEW_REFRESH_DAYS):
                continue
            enrich.fetch_reviews(a["id"], fetcher, today)
            log["reviewApps"] += 1
    except RateLimited as e:
        log["stopped"] = str(e)


# ---------------- optional: Claude labels pooled reviews for the top concepts ----------------
def ai_labels_for(concept_id):
    p = AI_LABELS / f"{concept_id}.json"
    return json.loads(p.read_text()) if p.exists() else None


def ai_label_concepts(today, crow, reviews_by_id, members, top_n=8):
    """If ANTHROPIC_API_KEY is set, ask Claude to summarize complaints and feature requests per concept (weekly cache)."""
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        return 0
    AI_LABELS.mkdir(parents=True, exist_ok=True)
    done = 0
    for r in crow[:top_n]:
        old = ai_labels_for(r["concept"])
        if old and not enrich.needs_refresh(old["date"], today, 7):
            continue
        texts = []
        for m in members:
            if m["concept"] != r["concept"]:
                continue
            for rv in reviews_by_id.get(m["id"], []):
                if rv["rating"] <= 3 and len(texts) < 150:
                    texts.append(f"[{m['app']}, {rv['rating']}★] {rv['title']}: {rv['body'][:400]}")
        if len(texts) < 10:
            continue
        prompt = ("These are recent 1–3 star App Store reviews of apps that do the same job: " + r["name"] +
                  ". Return only JSON with keys summary (one sentence on what a better app must do), "
                  "pain_points (up to 5 short phrases, most common first), feature_requests (up to 5 short phrases).\n\n" + "\n".join(texts))
        body = json.dumps({"model": os.environ.get("RADAR_CLAUDE_MODEL", "claude-sonnet-5-5"), "max_tokens": 600,
                           "messages": [{"role": "user", "content": prompt}]}).encode()
        req = urllib.request.Request("https://api.anthropic.com/v1/messages", data=body, method="POST",
                                     headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                out = json.loads(resp.read())
            text = "".join(b.get("text", "") for b in out.get("content", []))
            lab = json.loads(text[text.find("{"): text.rfind("}") + 1])
            lab["date"] = today
            (AI_LABELS / f"{r['concept']}.json").write_text(json.dumps(lab))
            done += 1
        except Exception as e:
            print("AI labeling skipped for", r["concept"], e)
    return done


# ---------------- scoring + trends ----------------
def clamp(x): return max(0.0, min(1.0, x))


def mrr(cat, rank):
    mid = 2.5e6 * (1 if cat in LARGE else 0.4) * rank ** -1.05
    return round(mid * 0.5, -3), round(mid, -3), round(mid * 2, -3)


def app_score(a, today_d):
    days = (today_d - dt.date.fromisoformat(a["updated"])).days if a["updated"] else 0
    rev = 0.2 if a["rank"] <= 3 else 1 if a["rank"] <= 60 else 0.7
    stale = clamp(days / 540)
    qual = clamp((4.7 - a["rating"]) / 1.2) if a["rating"] else 0.5
    beat = clamp(1 - math.log10(a["ratings"] + 1) / 6)
    return days, round(100 * rev * (0.4 * stale + 0.35 * qual + 0.25 * beat))


def category_metrics(rows, today_d):
    out = {}
    for cat in CATEGORIES.values():
        L = [a for a in rows if a["category"] == cat and not a["companion"]]
        if not L:
            continue
        t50 = [a for a in L if a["rank"] <= 50] or L
        tot = sum(a["ratings"] for a in t50) or 1
        t3 = sum(a["ratings"] for a in t50 if a["rank"] <= 3)
        scores = [app_score(a, today_d)[1] for a in t50]
        beat = round(100 * sum(a["ratings"] < 5000 for a in t50) / len(t50))
        conc = round(100 * t3 / tot)
        avg = round(sum(scores) / len(scores))
        room = round(0.35 * avg + 0.25 * beat + 0.2 * (100 - conc) + 0.2 * (100 if cat in LARGE else 40))
        out[cat] = {"category": cat, "room": room, "beatablePct": beat, "top3SharePct": conc,
                    "lowRatedPct": round(100 * sum(0 < a["rating"] < 4.3 for a in L) / len(L)),
                    "stalePct": round(100 * sum(app_score(a, today_d)[0] > 365 for a in L) / len(L)),
                    "mrrAt20": mrr(cat, 20)[1], "apps": len(L)}
    return out


def build(today):
    today_d = dt.date.fromisoformat(today)
    rows = read_daily(today)
    if rows is None:
        sys.exit(f"no snapshot for {today}")
    days = [(today_d - dt.timedelta(days=i)).isoformat() for i in range(0, 56)]
    snaps = {d: read_daily(d) for d in days}
    snaps = {d: s for d, s in snaps.items() if s}
    def find_prior(n):
        for i in range(n, n + 3):  # tolerate a missed day
            d = (today_d - dt.timedelta(days=i)).isoformat()
            if d in snaps:
                return d
        return None
    d1, d7 = find_prior(1), find_prior(7)
    idx = lambda s: {(a["category"], a["id"]): a for a in s} if s else {}
    y, w = idx(snaps.get(d1)), idx(snaps.get(d7))

    # first-seen per app across history
    first_seen = {}
    for d in sorted(snaps):
        for a in snaps[d]:
            first_seen.setdefault((a["category"], a["id"]), d)

    apps = []
    for a in rows:
        if a["companion"]:
            continue
        k = (a["category"], a["id"])
        days_since, score = app_score(a, today_d)
        lo, mid, hi = mrr(a["category"], a["rank"])
        p1, p7 = y.get(k), w.get(k)
        vel7 = round((a["ratings"] - p7["ratings"]) / max(1, (today_d - dt.date.fromisoformat(d7)).days), 1) if p7 else None
        flags = [f for f, c in [("stale 1y+", days_since > 365), ("rating<4.3", 0 < a["rating"] < 4.3),
                                ("<5k ratings", a["ratings"] < 5000), ("paid upfront", a["price"] > 0)] if c]
        apps.append({"id": a["id"], "category": a["category"], "app": a["name"], "seller": a["seller"], "rank": a["rank"],
                     "rankDoD": (p1["rank"] - a["rank"]) if p1 else None,   # + = climbed
                     "rankWoW": (p7["rank"] - a["rank"]) if p7 else None,
                     "ratingsPerDay7": vel7, "rating": a["rating"], "ratings": a["ratings"],
                     "updated": a["updated"], "daysSinceUpdate": days_since, "mrrLow": lo, "mrrMid": mid, "mrrHigh": hi,
                     "freeRank": a.get("freeRank"),
                     "dlPerDayLow": round(vel7 / 0.03) if vel7 else None, "dlPerDayHigh": round(vel7 / 0.01) if vel7 else None,
                     "score": score, "flags": "; ".join(flags), "firstSeen": first_seen.get(k, today),
                     "newToday": bool(d1) and p1 is None, "newThisWeek": bool(d7) and p7 is None})

    # category trends
    cat_series = {}
    for d in sorted(snaps):
        for cat, m in category_metrics(snaps[d], dt.date.fromisoformat(d)).items():
            cat_series.setdefault(cat, []).append({"date": d, "room": m["room"]})
    cm_today = category_metrics(rows, today_d)
    cm_y = category_metrics(snaps[d1], dt.date.fromisoformat(d1)) if d1 else {}
    cm_w = category_metrics(snaps[d7], dt.date.fromisoformat(d7)) if d7 else {}
    cats = []
    for cat, m in cm_today.items():
        m = dict(m)
        m["roomDoD"] = m["room"] - cm_y[cat]["room"] if cat in cm_y else None
        m["roomWoW"] = m["room"] - cm_w[cat]["room"] if cat in cm_w else None
        m["churnWoW"] = sum(1 for a in apps if a["category"] == cat and a["newThisWeek"]) if d7 else None
        m["series"] = cat_series.get(cat, [])
        cats.append(m)
    cats.sort(key=lambda c: -c["room"])

    # keywords
    state = json.loads(KW_STATE.read_text()) if KW_STATE.exists() else {}
    last28 = {(today_d - dt.timedelta(days=i)).isoformat() for i in range(28)}
    kws = []
    for k, s in state.items():
        seen28 = sum(1 for d in s["seen"] if d in last28)
        if today not in s["seen"] and seen28 == 0:
            continue
        h = [x for x in s["history"] if not x.get("empty")]
        if s["history"] and s["history"][-1].get("empty"):
            continue  # App Store search returns nothing: not a real search term
        cur = h[-1] if h else None
        prev = h[-2] if len(h) > 1 else None
        diff = cur["difficulty"] if cur else None
        opp = round(0.45 * (100 - diff) + 0.3 * min(100, s.get("apps", 0) * 10) +
                    0.25 * 100 * (cur["stale"] + cur["low"] + cur["weak"]) / 30) if cur else None
        kws.append({"category": s["category"], "keyword": s["term"], "appsUsing": s.get("apps", 0),
                    "daysSeen28": seen28, "steady": seen28 >= 20, "difficulty": diff,
                    "difficultyChange": (diff - prev["difficulty"]) if prev else None,
                    "under5kTop10": cur["weak"] if cur else None, "staleTop10": cur["stale"] if cur else None,
                    "topResult": cur["top"] if cur else "", "scoredOn": cur["date"] if cur else None, "score": opp})
    kws.sort(key=lambda k: -(k["score"] or -1))

    # opportunity briefs: top targets with real prices + review gaps
    prices = enrich.load_prices()
    kw_by_cat = {}
    for k in kws:
        if k["score"] is not None:
            kw_by_cat.setdefault(k["category"], []).append(k)
    briefs = []
    for a in sorted([a for a in apps if 4 <= a["rank"] <= 60], key=lambda a: -a["score"])[:60]:
        gaps = enrich.review_gaps(a["id"])
        if not gaps:
            continue
        pr = prices.get(str(a["id"]), {})
        sub = pr.get("monthly") or (pr.get("yearly") / 12 if pr.get("yearly") else None) or (pr.get("weekly") * 4.3 if pr.get("weekly") else None)
        payers = round(a["mrrMid"] / sub) if sub else None
        top_kw = sorted(kw_by_cat.get(a["category"], []), key=lambda k: -k["score"])[:3]
        pain = gaps["themes"][0]["share"] if gaps["themes"] else 0
        # the four gates (same as the dashboard playbook)
        gates = {"proven": a["rank"] <= 60,
                 "beatable": a["score"] >= 20 or a["ratings"] < 20000 or (gaps["recentAvg"] or 5) < a["rating"] - 0.2 or a["daysSinceUpdate"] > 365,
                 "pain": pain >= 25 and gaps["negativePct"] >= 15,
                 "notGiant": a["ratings"] < 500000}
        passed = sum(gates.values())
        confidence = "Low" if gaps["sampled"] < 30 or passed < 3 else "High" if passed == 4 and gaps["sampled"] >= 80 else "Medium"
        evidence = 0.6 + 0.4 * min(1, gaps["sampled"] / 100)
        priority = round(evidence * (0.45 * a["score"] + 0.25 * gaps["negativePct"] + 0.2 * pain + 10 * (passed == 4)))
        why = []
        if a["daysSinceUpdate"] > 365: why.append(f"no update in {a['daysSinceUpdate']} days")
        if 0 < a["rating"] < 4.3: why.append(f"rated {a['rating']}")
        if gaps["recentAvg"] and gaps["recentAvg"] < a["rating"] - 0.3: why.append(f"recent reviews avg {gaps['recentAvg']} (falling)")
        if a["ratings"] < 5000: why.append(f"only {a['ratings']:,} ratings to beat")
        if a["rankWoW"] and a["rankWoW"] < 0: why.append(f"down {-a['rankWoW']} ranks this week")
        if gaps["negativePct"] >= 30: why.append(f"{gaps['negativePct']}% of recent reviews are 1–3★")
        briefs.append({**a, "priority": priority, "gates": gates, "gatesPassed": passed, "confidence": confidence, "why": why, "gaps": gaps, "prices": pr,
                       "impliedPayers": payers, "keywords": [{"keyword": k["keyword"], "difficulty": k["difficulty"], "score": k["score"]} for k in top_kw]})
    briefs.sort(key=lambda b: -b["priority"])

    # ---- concepts: jobs-to-be-done ranked by expected value ----
    sa = scored_apps(rows, today)
    gaps_by_id, reviews_by_id = {}, {}
    for a in sa:
        g = enrich.review_gaps(a["id"])
        if g:
            gaps_by_id[a["id"]] = g
            reviews_by_id[a["id"]] = enrich.load_reviews(a["id"])["reviews"]
    seen_days = {}
    for d, snap in snaps.items():
        for a in snap:
            seen_days.setdefault(a["id"], set()).add(d)
    weeks_in_chart = {k: round(len(v) / 7, 1) for k, v in seen_days.items()} if len(snaps) >= 7 else {}
    crow, cmembers, unclustered = concepts.score_concepts(
        sa, today, gaps_by_id=gaps_by_id, reviews_by_id=reviews_by_id,
        prices_by_id={int(k): v for k, v in prices.items()}, intl=load_intl(),
        keywords=[k for k in kws if k["difficulty"] is not None], weeks_in_chart=weeks_in_chart)
    ai_label_concepts(today, crow, reviews_by_id, cmembers)
    dis = json.loads((ROOT / "disruptions.json").read_text()) if (ROOT / "disruptions.json").exists() else {"concepts": {}}
    for r in crow:
        if r["concept"] in dis.get("concepts", {}):
            r["disruption"] = dis["concepts"][r["concept"]]
    for r in crow:
        lab = ai_labels_for(r["concept"])
        if lab:
            r["aiSummary"] = lab.get("summary", "")
            r["aiAsks"] = " | ".join(lab.get("feature_requests", [])[:4])
            r["aiPains"] = " | ".join(lab.get("pain_points", [])[:4])
    # history: did the concept hold up? (EV, rank and weak incumbents over time)
    hist = json.loads(CONCEPT_HISTORY.read_text()) if CONCEPT_HISTORY.exists() else {}
    for r in crow:
        series = [x for x in hist.get(r["concept"], []) if x["date"] != today]
        series.append({"date": today, "rank": r["rank"], "ev": r["ev"], "weakApps": r["weakApps"], "marketMrr": r["marketMrr"]})
        hist[r["concept"]] = series[-120:]
    CONCEPT_HISTORY.write_text(json.dumps(hist, separators=(",", ":")))
    for r in crow:
        s0 = hist[r["concept"]]
        wk = next((x for x in reversed(s0[:-1]) if (today_d - dt.date.fromisoformat(x["date"])).days >= 7), None)
        r["rankWoW"] = (wk["rank"] - r["rank"]) if wk else None
        r["evWoW"] = round(r["ev"] - wk["ev"], -2) if wk else None
        r["daysTracked"] = len(s0)
        r["history"] = [{"date": x["date"], "ev": x["ev"]} for x in s0[-60:]]

    log = json.loads(RUN_LOG.read_text()) if RUN_LOG.exists() else []
    excluded_path = DATA / "excluded_today.json"
    excluded = json.loads(excluded_path.read_text()) if excluded_path.exists() else []
    payload = {
        "generated": today, "comparedDay": d1, "comparedWeek": d7, "snapshots": len(snaps),
        "categories": cats,
        "targets": sorted([a for a in apps if a["rank"] > 3 and a["rank"] <= 60], key=lambda a: -a["score"])[:30],
        "climbers": sorted([a for a in apps if a["rankWoW"]], key=lambda a: -a["rankWoW"])[:20],
        "fastestGrowing": sorted([a for a in apps if a["ratingsPerDay7"] is not None], key=lambda a: -a["ratingsPerDay7"])[:20],
        "newEntrants": sorted([a for a in apps if a["newThisWeek"]], key=lambda a: a["rank"])[:30],
        "briefs": briefs[:15], "concepts": crow, "pattern": dis.get("pattern"), "conceptMembers": cmembers,
        "unclustered": sorted([{"app": a["app"], "category": a["category"], "rank": a["grossingRank"], "mrr": a["estMrrMid"]} for a in unclustered], key=lambda a: -a["mrr"])[:40],
        "keywords": kws, "apps": apps, "excluded": excluded, "runs": log[-14:],
    }
    DOCS.mkdir(exist_ok=True)
    (DOCS / "data.json").write_text(json.dumps(payload, separators=(",", ":")))
    print(f"built {today}: {len(apps)} apps, {len(kws)} keywords, compared to {d1} / {d7}")


def run_collect(today, fixture=None):
    f = Fetcher(fixture)
    log = {"date": today, "requests": 0, "stopped": None}
    try:
        rows, excluded = collect(today, f)
    except RateLimited as e:
        log["stopped"] = str(e)
        rows, excluded = [], []
    if rows:
        write_daily(today, rows)
        (DATA / "excluded_today.json").write_text(json.dumps(excluded))
        if not f.stopped:
            collect_intl(today, f, log)
        if not f.stopped:
            score_keywords(today, rows, f, log)
        if not f.stopped:
            enrich_targets(today, rows, f, log)
    log["requests"] = f.n
    log["apps"] = len(rows)
    log["excluded"] = len(excluded)
    hist = json.loads(RUN_LOG.read_text()) if RUN_LOG.exists() else []
    hist = [h for h in hist if h["date"] != today] + [log]
    RUN_LOG.write_text(json.dumps(hist[-120:], indent=0))
    print(json.dumps(log))
    return bool(rows)


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    today = os.environ.get("RADAR_DATE") or dt.datetime.now(dt.timezone.utc).date().isoformat()
    fixture = os.environ.get("RADAR_FIXTURE")
    DATA.mkdir(exist_ok=True)
    if cmd in ("collect", "run"):
        ok = run_collect(today, fixture)
        if not ok and cmd == "run":
            print("no data collected today; dashboard left unchanged")
            sys.exit(0)
    if cmd in ("build", "run"):
        build(today)
