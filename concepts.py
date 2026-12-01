"""Concept-level opportunity scoring.

Groups top-grossing apps into jobs-to-be-done (concepts.json), then ranks concepts by
expected value = reachable revenue x chance of winning / build effort.
Shared by the daily pipeline (radar.py) and ad-hoc builds.
"""
import datetime as dt, json, re
from pathlib import Path

ROOT = Path(__file__).resolve().parent
EFFORT_FACTOR = {1: 1.0, 2: 1.3, 3: 1.8, 4: 2.6, 5: 4.0}
COUNTRIES = ["gb", "ca", "au", "de"]

# Common feature asks found in reviews (label: regex)
FEATURE_ASKS = {
    "Apple Watch app": r"apple watch|\bwatch app",
    "Widgets": r"widget",
    "iPad / Mac version": r"\bipad\b|\bmac\b version|for mac",
    "Dark mode": r"dark mode",
    "Offline mode": r"offline|without (internet|wifi|service)",
    "Export / backup": r"export|backup|csv|download my",
    "Sync across devices": r"\bsync|across (devices|my)",
    "Family / sharing": r"family shar|share with|multiple users|partner",
    "Better notifications / alerts": r"notification|alert",
    "Customization": r"customi[sz]|change the (color|layout)|personali[sz]",
    "Fewer ads / ad‑free option": r"remove ads|ad-?free|too many ads",
    "One‑time purchase option": r"one[- ]time|lifetime|buy it outright|no subscription",
    "Accuracy improvements": r"more accurate|accuracy|inaccurate",
    "Search / filters": r"search|filter|sort by",
    "Integrations (Health, calendar…)": r"apple health|healthkit|calendar|google fit|integrat",
}
ASK_RE = re.compile(r"\b(wish|please add|would (love|like|be (nice|great|awesome))|should (add|have|let|be able)|needs? (a|an|to)|if only|can you (add|please)|add (a|an|the|support)|i'?d love|missing)\b", re.I)


def load_concepts():
    data = json.loads((ROOT / "concepts.json").read_text())
    for c in data["concepts"]:
        c["_re"] = re.compile(c["match"], re.I)
    return data["concepts"]


def assign(name, concepts, desc="", ratings=0):
    """Title first; if the title is just a brand, fall back to the description's first sentence."""
    t = name.lower()
    for c in concepts:
        if c["_re"].search(t):
            return c
    if ratings >= 100000:   # big brands with no descriptive title stay unclustered
        return None
    first = re.split(r"(?<=[.!?\n])\s", (desc or "").strip().lower(), maxsplit=1)[0][:160]
    for c in concepts:
        if first and c["_re"].search(first):
            return c
    return None


def clamp(x, lo=0.0, hi=1.0):
    return max(lo, min(hi, x))


def feature_requests(reviews):
    """Counts of common feature asks + up to 4 verbatim request sentences."""
    counts, samples = {}, []
    for r in reviews:
        text = f"{r.get('title', '')}. {r.get('body', '')}"
        if not ASK_RE.search(text):
            continue
        low = text.lower()
        for label, pat in FEATURE_ASKS.items():
            if re.search(pat, low):
                counts[label] = counts.get(label, 0) + 1
        for s in re.split(r"(?<=[.!?])\s+", r.get("body", "")):
            if ASK_RE.search(s) and 30 <= len(s) <= 180 and len(samples) < 4 and all(s[:40] != x[:40] for x in samples):
                samples.append(s.strip())
    return sorted(({"ask": k, "count": v} for k, v in counts.items()), key=lambda x: -x["count"]), samples


def score_concepts(apps, today, gaps_by_id=None, reviews_by_id=None, prices_by_id=None, intl=None,
                   keywords=None, weeks_in_chart=None):
    """apps: dicts with id, category, app, grossingRank, freeRank, rating, ratingCount, daysSinceUpdate,
    released, estMrrLow/Mid/High, oppScore. Returns (concept_rows, member_rows, unclustered)."""
    gaps_by_id = gaps_by_id or {}
    reviews_by_id = reviews_by_id or {}
    prices_by_id = prices_by_id or {}
    intl = intl or {}
    weeks_in_chart = weeks_in_chart or {}
    today_d = dt.date.fromisoformat(today)
    concepts = load_concepts()
    groups, unclustered = {}, []
    for a in apps:
        c = assign(a["app"], concepts, a.get("desc", ""), a.get("ratingCount", 0))
        if c:
            groups.setdefault(c["id"], (c, []))[1].append(a)
        else:
            unclustered.append(a)

    rows, members = [], []
    for cid, (c, L) in groups.items():
        L = sorted(L, key=lambda a: -a["estMrrMid"])
        market = sum(a["estMrrMid"] for a in L)
        weak = []
        for a in L:
            g = gaps_by_id.get(a["id"]) or {}
            falling = bool(g.get("recentAvg")) and g["recentAvg"] < a["rating"] - 0.2
            is_weak = (a["oppScore"] >= 30 or (0 < a["rating"] < 4.3) or a["daysSinceUpdate"] > 365 or falling) and a["ratingCount"] < 500000
            a["_weak"] = is_weak
            if is_weak:
                weak.append(a)
        weak_mrr = sum(a["estMrrMid"] for a in weak)
        leader_share = L[0]["estMrrMid"] / market if market else 0
        reachable = 0.35 * weak_mrr + 0.05 * (market - weak_mrr)

        # entry test: are newcomers (released in the last 24 months) earning in this concept?
        def age_days(a):
            return (today_d - dt.date.fromisoformat(a["released"])).days if a.get("released") else None
        ages = [age_days(a) for a in L if age_days(a) is not None]
        newcomers = [a for a in L if age_days(a) is not None and age_days(a) <= 730]
        best_new = min((a["grossingRank"] for a in newcomers), default=None)
        entry = clamp(len(newcomers) / max(1, len(L)) * 1.5) * (1.0 if best_new and best_new <= 30 else 0.7 if best_new else 0.3)

        # durability: apps in the concept have been earning for years (median age) and, with history, weeks in chart
        med_age_y = sorted(ages)[len(ages) // 2] / 365 if ages else 0
        wk = [weeks_in_chart.get(a["id"]) for a in L if weeks_in_chart.get(a["id"]) is not None]
        weeks = round(sum(wk) / len(wk), 1) if wk else None
        durability = clamp(0.5 * clamp(med_age_y / 4) + 0.5 * (clamp(weeks / 8) if weeks is not None else clamp(med_age_y / 4)))

        # pain intensity from pooled reviews
        reviewed = [gaps_by_id[a["id"]] for a in L if gaps_by_id.get(a["id"])]
        neg = (sum(g["negativePct"] for g in reviewed) / len(reviewed) / 100) if reviewed else None
        pooled = {}
        for g in reviewed:
            for t in g["themes"]:
                p = pooled.setdefault(t["theme"], {"theme": t["theme"], "count": 0, "wedge": t["wedge"], "quote": ""})
                p["count"] += t["count"]
                if not p["quote"] and t["quotes"]:
                    p["quote"] = t["quotes"][0]["text"]
        pains = sorted(pooled.values(), key=lambda x: -x["count"])
        all_reviews = [r for a in L for r in reviews_by_id.get(a["id"], [])]
        asks, ask_samples = feature_requests([r for r in all_reviews if r["rating"] <= 4])

        # keyword difficulty for this concept's terms
        kd = [k["difficulty"] for k in (keywords or []) if k.get("difficulty") is not None and c["_re"].search(k["keyword"])]
        kw_diff = sum(kd) / len(kd) if kd else None
        kw_terms = sorted([k for k in (keywords or []) if k.get("difficulty") is not None and c["_re"].search(k["keyword"])], key=lambda k: k["difficulty"])[:4]

        # international demand
        intl_hits = [sum(1 for cc in COUNTRIES if a["id"] in intl.get(cc, set())) for a in L]
        intl_score = (sum(intl_hits) / (len(L) * len(COUNTRIES))) if intl else None
        countries_present = sorted({cc for cc in COUNTRIES for a in L if a["id"] in intl.get(cc, set())})

        # monetization signals
        weekly = sum(1 for a in L if (prices_by_id.get(a["id"]) or {}).get("weekly"))
        priced = [prices_by_id[a["id"]] for a in L if prices_by_id.get(a["id"])]
        monthly_eq = []
        for p in priced:
            m = p.get("monthly") or (p["yearly"] / 12 if p.get("yearly") else None) or (p["weekly"] * 4.33 if p.get("weekly") else None)
            if m:
                monthly_eq.append(m)
        ratio = [a["freeRank"] / a["grossingRank"] for a in L if a.get("freeRank")]
        monetization = "High ARPU (earns more than downloads suggest)" if ratio and sum(ratio) / len(ratio) > 3 else \
                       "Volume‑driven" if ratio else "Few downloads, still earning"

        weak_share = weak_mrr / market if market else 0
        win = clamp(0.15 + 0.25 * weak_share + 0.2 * (neg if neg is not None else 0.3) + 0.15 * entry
                    + 0.1 * (1 - (kw_diff if kw_diff is not None else 80) / 100) + 0.15 * (1 - leader_share), 0.05, 0.85)
        ef = EFFORT_FACTOR[c["effort"]]
        ev = reachable * win / ef
        conf_bits = sum([len(reviewed) >= 2, len(L) >= 3, intl_score is not None and intl_score >= 0.25, weeks is not None and weeks >= 4])
        confidence = "High" if conf_bits >= 3 else "Medium" if conf_bits >= 2 else "Low"

        rows.append({
            "concept": c["id"], "name": c["name"], "effort": c["effort"], "flags": ", ".join(c["flags"]),
            "categories": ", ".join(sorted({a["category"] for a in L})), "apps": len(L), "weakApps": len(weak),
            "marketMrr": round(market, -3), "weakMrr": round(weak_mrr, -3), "leaderShare": round(100 * leader_share),
            "leader": L[0]["app"], "reachableMrr": round(reachable, -3), "winProb": round(100 * win),
            "ev": round(ev, -2), "entryScore": round(100 * entry), "newcomers": len(newcomers), "bestNewcomerRank": best_new,
            "medianAgeYears": round(med_age_y, 1), "weeksInChart": weeks, "durability": round(100 * durability),
            "intlScore": round(100 * intl_score) if intl_score is not None else None, "countries": ", ".join(c2.upper() for c2 in countries_present),
            "kwDifficulty": round(kw_diff) if kw_diff is not None else None, "keywords": ", ".join(k["keyword"] for k in kw_terms),
            "negPct": round(100 * neg) if neg is not None else None, "reviewedApps": len(reviewed), "reviews": len(all_reviews),
            "topPain": pains[0]["theme"] if pains else "", "topPainQuote": pains[0]["quote"] if pains else "",
            "pains": " | ".join(f"{p['theme']} ({p['count']})" for p in pains[:4]),
            "wedge": " · ".join(dict.fromkeys(p["wedge"] for p in pains[:3])),
            "asks": " | ".join(f"{x['ask']} ({x['count']})" for x in asks[:4]), "askQuotes": " ¶ ".join(ask_samples[:3]),
            "medianMonthlyPrice": round(sorted(monthly_eq)[len(monthly_eq) // 2], 2) if monthly_eq else None,
            "weeklySubApps": weekly, "monetization": monetization, "confidence": confidence,
            "smallCategory": all(a["category"] not in ("Health & Fitness", "Productivity", "Photo & Video", "Education", "Entertainment", "Social Networking", "Lifestyle", "Music", "Utilities") for a in L),
        })
        for a in L:
            members.append({"concept": c["id"], "conceptName": c["name"], "id": a["id"], "app": a["app"], "category": a["category"],
                            "grossingRank": a["grossingRank"], "freeRank": a.get("freeRank"), "rating": a["rating"], "ratingCount": a["ratingCount"],
                            "estMrrMid": a["estMrrMid"], "released": a.get("released"), "daysSinceUpdate": a["daysSinceUpdate"],
                            "weak": a["_weak"], "intl": ", ".join(cc.upper() for cc in COUNTRIES if a["id"] in intl.get(cc, set()))})
    rows.sort(key=lambda r: -r["ev"])
    for i, r in enumerate(rows, 1):
        r["rank"] = i
    return rows, members, unclustered
