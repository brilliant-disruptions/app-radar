"""Enrichment: real in-app purchase prices, recent reviews and review-gap themes."""
import datetime as dt, html, json, re
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PRICES = ROOT / "data" / "prices.json"
REVIEWS = ROOT / "data" / "reviews"

# ---------------- review themes ----------------
# Each theme: regexes matched against lowercase title+body of 1–3★ reviews, and the wedge it suggests.
THEMES = {
    "Paywall / too expensive": ([r"paywall", r"too expensive", r"overpriced", r"subscription", r"pay to", r"\bprice", r"money grab", r"cash grab", r"free trial", r"charged", r"premium"],
                                "Generous free tier or one‑time purchase; transparent pricing"),
    "Billing / cancel trouble": ([r"cancel", r"refund", r"charged (me )?(twice|again)", r"auto.?renew", r"scam", r"unauthori[sz]ed"],
                                 "Honest billing: easy cancel, trial reminders, no dark patterns"),
    "Ads": ([r"\bads?\b", r"advert", r"commercials?", r"pop.?ups?"], "Ad‑free experience"),
    "Crashes / bugs": ([r"crash", r"bug", r"glitch", r"freez", r"won'?t (open|load|work)", r"doesn'?t work", r"broken", r"not working", r"keeps closing"],
                       "Rock‑solid reliability and fast native performance"),
    "Slow / laggy": ([r"slow", r"lag", r"loading", r"takes forever", r"battery"], "Speed: instant launch, offline‑first"),
    "Sync / data loss": ([r"\bsync", r"lost (all )?(my )?(data|progress|history|notes|photos)", r"backup", r"disappeared", r"deleted my"],
                         "Trustworthy sync and export; never lose user data"),
    "Login / account issues": ([r"log ?in", r"sign ?in", r"password", r"account (locked|deleted|issue)", r"verification"],
                               "Frictionless onboarding, no forced account"),
    "Bad update / removed feature": ([r"update", r"new version", r"used to", r"brought back", r"removed", r"redesign", r"went downhill"],
                                     "Keep the beloved old workflow; stable, opinionated design"),
    "Missing feature": ([r"wish", r"please add", r"would be (nice|great)", r"needs? (a|an|to)", r"no option", r"can'?t (even )?(change|edit|export|customi[sz]e)", r"lack"],
                        "Ship the most‑requested missing feature"),
    "Inaccurate / poor quality": ([r"inaccurate", r"wrong", r"not accurate", r"useless", r"garbage", r"quality", r"blurry", r"robotic"],
                                  "Measurably better accuracy/quality as the headline"),
    "Customer support": ([r"support", r"no response", r"never (heard|replied|responded)", r"customer service", r"contact"],
                         "Responsive, human support as a feature"),
    "Privacy / tracking": ([r"privacy", r"tracking", r"my data", r"permissions", r"location (access|always)"],
                           "Private by design: on‑device, no tracking"),
}
COMPILED = {k: [re.compile(p) for p in v[0]] for k, v in THEMES.items()}


def classify(text):
    t = text.lower()
    return [k for k, pats in COMPILED.items() if any(p.search(t) for p in pats)]


def _days_since(d, today):
    return (dt.date.fromisoformat(today) - dt.date.fromisoformat(d)).days if d else 10**6


# ---------------- reviews ----------------
def fetch_reviews(app_id, fetcher, today):
    out = []
    for page in range(1, 5):
        j = fetcher.get_json(f"/us/rss/customerreviews/page={page}/id={app_id}/sortby=mostrecent/json")
        entries = (j.get("feed") or {}).get("entry") or []
        if isinstance(entries, dict):
            entries = [entries]
        got = 0
        for e in entries:
            if "im:rating" not in e:
                continue
            got += 1
            out.append({"rating": int(e["im:rating"]["label"]),
                        "title": (e.get("title") or {}).get("label", ""),
                        "body": (e.get("content") or {}).get("label", ""),
                        "date": (e.get("updated") or {}).get("label", "")[:10],
                        "version": (e.get("im:version") or {}).get("label", "")})
        if got < 50:
            break
    REVIEWS.mkdir(parents=True, exist_ok=True)
    (REVIEWS / f"{app_id}.json").write_text(json.dumps({"fetched": today, "reviews": out}, separators=(",", ":")))
    return out


def load_reviews(app_id):
    p = REVIEWS / f"{app_id}.json"
    return json.loads(p.read_text()) if p.exists() else None


def review_gaps(app_id):
    """Themes in 1–3★ reviews, with counts, share and two short quotes each."""
    data = load_reviews(app_id)
    if not data or not data["reviews"]:
        return None
    revs = data["reviews"]
    neg = [r for r in revs if r["rating"] <= 3]
    counts, quotes = {}, {}
    for r in neg:
        text = f"{r['title']}. {r['body']}"
        for th in classify(text):
            counts[th] = counts.get(th, 0) + 1
            q = re.sub(r"\s+", " ", r["body"]).strip()
            qs = quotes.setdefault(th, [])
            if 25 <= len(q) and len(qs) < 4 and all(x["text"][:60] != q[:60] for x in qs):
                qs.append({"text": (q[:160] + "…") if len(q) > 160 else q, "rating": r["rating"]})
    themes = sorted(({"theme": k, "count": v, "share": round(100 * v / max(1, len(neg))),
                      "wedge": THEMES[k][1], "quotes": quotes.get(k, [])} for k, v in counts.items()),
                    key=lambda x: -x["count"])
    recent = [r for r in revs if _days_since(r["date"], data["fetched"]) <= 30]
    return {"fetched": data["fetched"], "sampled": len(revs), "negative": len(neg),
            "negativePct": round(100 * len(neg) / len(revs)),
            "recentAvg": round(sum(r["rating"] for r in recent) / len(recent), 2) if recent else None,
            "recentCount": len(recent), "themes": themes[:5]}


# ---------------- prices (App Store product page) ----------------
PRICE_RE = re.compile(r"\$\s?(\d{1,4}(?:,\d{3})*\.\d{2})")


def parse_iaps(page):
    """Pull 'name  $x.xx' pairs from the In‑App Purchases section of an App Store product page."""
    if not page:
        return []
    # Current apps.apple.com layout: <div class="text-pair ..."><span>Name</span> <span>$9.99</span></div>
    pairs = re.findall(r'class="text-pair[^"]*"[^>]*>\s*<span>([^<]{1,80})</span>\s*<span>\$\s?(\d{1,4}(?:,\d{3})*\.\d{2})</span>', page)
    if pairs:
        out, seen = [], set()
        for name, price in pairs:
            name = html.unescape(name).strip()
            if (name, price) not in seen:
                seen.add((name, price))
                out.append({"name": name, "price": float(price.replace(",", ""))})
        return out[:10]
    i = page.find("In-App Purchase")
    if i < 0:
        i = page.find("In‑App Purchase")
    if i < 0:
        return []
    chunk = page[i:i + 20000]
    text = html.unescape(re.sub(r"<[^>]+>", "\n", chunk))
    lines = [l.strip() for l in text.split("\n") if l.strip()]
    items, seen = [], set()
    for j, l in enumerate(lines[:300]):
        m = PRICE_RE.fullmatch(l) or PRICE_RE.search(l)
        if not m:
            continue
        name = PRICE_RE.sub("", l).strip(" -–:") or (lines[j - 1] if j else "")
        if not name or PRICE_RE.search(name) or len(name) > 80:
            continue
        key = (name, m.group(1))
        if key in seen:
            continue
        seen.add(key)
        items.append({"name": name, "price": float(m.group(1).replace(",", ""))})
        if len(items) >= 10:
            break
    return items


def summarize_prices(iaps):
    if not iaps:
        return {}
    def pick(words):
        c = sorted(x["price"] for x in iaps if any(w in x["name"].lower() for w in words))
        return c[len(c) // 2] if c else None   # upper median: skips cheap add-ons like "ad-free for 1 year"
    multi = re.compile(r"\b([2-9]|1[0-9])\s*-?\s*(months?|mo)\b")
    monthly_items = [x for x in iaps if re.search(r"month|\bmo\b", x["name"].lower()) and not multi.search(x["name"].lower())]
    mi = sorted(x["price"] for x in monthly_items)
    monthly = mi[len(mi) // 2] if mi else None
    yearly = pick(["year", "annual", "yearly", "12 mo", "12-mo", "12 month"])
    weekly = pick(["week", "weekly"])
    lifetime = pick(["lifetime", "forever", "one-time", "unlock"])
    ps = [x["price"] for x in iaps]
    return {"weekly": weekly, "monthly": monthly, "yearly": yearly, "lifetime": lifetime,
            "min": min(ps), "max": max(ps), "items": iaps}


def load_prices():
    return json.loads(PRICES.read_text()) if PRICES.exists() else {}


def fetch_price(app_id, fetcher, today, prices):
    page = fetcher.get_text(f"/us/app/id{app_id}", host="https://apps.apple.com")
    iaps = parse_iaps(page)
    prices[str(app_id)] = {"date": today, **summarize_prices(iaps)}
    PRICES.parent.mkdir(exist_ok=True)
    PRICES.write_text(json.dumps(prices, separators=(",", ":")))


def needs_refresh(date, today, days):
    return _days_since(date, today) >= days
