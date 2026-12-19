#!/usr/bin/env python3
"""Job alert watcher.

Polls public job-board feeds (Greenhouse, Lever, Ashby), filters for data/AI
roles that fit your location rules, remembers what it has already seen, and
sends new postings to Telegram. It never applies for you.

Usage:
  python job_watcher.py --get-chat-id      # find your Telegram chat id
  python job_watcher.py --test-telegram    # send a hello message
  python job_watcher.py --check            # see which company slugs work
  python job_watcher.py --dry-run          # print alerts instead of sending
  python job_watcher.py                    # normal run (one pass)
  python job_watcher.py --loop 120         # run forever, every 120 seconds
"""
import argparse
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CONFIG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
SEEN_PATH = ROOT / "seen.json"
UA = "Mozilla/5.0 (compatible; job-alert-bot/1.0)"
HTTP_TIMEOUT = 15

STATE_CODES = (
    "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO "
    "MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC"
).split()
STATE_RE = re.compile(r"(?:,|\s|\()(?:" + "|".join(STATE_CODES) + r")\b")
US_RE = re.compile(r"\b(united states|usa|us|u\.s|americas|north america|nationwide)\b")


# ---------------------------------------------------------------- helpers

def http_json(url, retries=1):
    last = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": UA, "Accept": "application/json"}
            )
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise
            last = e
        except Exception as e:  # network hiccup
            last = e
        time.sleep(1.5)
    raise last


def strip_html(s):
    s = html.unescape(s or "")
    s = re.sub(r"<(script|style).*?</\1>", " ", s, flags=re.S | re.I)
    s = re.sub(r"<br\s*/?>|</p>|</li>|</h\d>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    return re.sub(r"[ \t]+", " ", s).strip()


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_dt(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def ago(value):
    dt = parse_dt(value)
    if not dt:
        return None
    secs = max(0, (datetime.now(timezone.utc) - dt).total_seconds())
    if secs < 3600:
        return f"{int(secs // 60)} min ago"
    if secs < 86400:
        return f"{int(secs // 3600)} h ago"
    return f"{int(secs // 86400)} d ago"


def company_name(slug):
    return slug.replace("-", " ").replace("_", " ").title()


# ---------------------------------------------------------------- fetchers

def fetch_greenhouse(slug):
    data = http_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true")
    for j in data.get("jobs", []):
        yield {
            "id": f"greenhouse:{slug}:{j['id']}",
            "company": company_name(slug),
            "title": j.get("title", ""),
            "location": (j.get("location") or {}).get("name", ""),
            "url": j.get("absolute_url", ""),
            "posted": j.get("updated_at"),  # Greenhouse exposes last-updated only
            "description": strip_html(j.get("content", "")),
        }


def fetch_lever(slug):
    data = http_json(f"https://api.lever.co/v0/postings/{slug}?mode=json")
    for j in data:
        cats = j.get("categories") or {}
        loc = cats.get("location") or ""
        if j.get("workplaceType"):
            loc = f"{loc} ({j['workplaceType']})".strip()
        created = j.get("createdAt")
        posted = (
            datetime.fromtimestamp(created / 1000, timezone.utc).isoformat()
            if created
            else None
        )
        yield {
            "id": f"lever:{slug}:{j['id']}",
            "company": company_name(slug),
            "title": j.get("text", ""),
            "location": loc,
            "url": j.get("hostedUrl", ""),
            "posted": posted,
            "description": j.get("descriptionPlain") or strip_html(j.get("description", "")),
        }


def fetch_ashby(slug):
    data = http_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
    for j in data.get("jobs", []):
        if j.get("isListed") is False:
            continue
        loc = j.get("location") or ""
        if j.get("isRemote"):
            loc = f"{loc} (Remote)".strip()
        yield {
            "id": f"ashby:{slug}:{j['id']}",
            "company": company_name(slug),
            "title": j.get("title", ""),
            "location": loc,
            "url": j.get("jobUrl", ""),
            "posted": j.get("publishedAt"),
            "description": j.get("descriptionPlain") or strip_html(j.get("descriptionHtml", "")),
        }


FETCHERS = {"greenhouse": fetch_greenhouse, "lever": fetch_lever, "ashby": fetch_ashby}


def fetch_board(item):
    source, slug = item
    try:
        return source, slug, list(FETCHERS[source](slug)), None
    except urllib.error.HTTPError as e:
        return source, slug, None, f"HTTP {e.code}"
    except Exception as e:
        return source, slug, None, f"{type(e).__name__}: {e}"


# ---------------------------------------------------------------- filters

def title_ok(title):
    t = title.lower()
    if any(re.search(p, t) for p in CONFIG["exclude_title_patterns"]):
        return False
    return any(re.search(p, t) for p in CONFIG["include_title_patterns"])


PREFERRED_CITIES = [
    c.lower()
    for c in CONFIG.get("preferred_cities", ["portland", "vancouver, wa", "vancouver, washington"])
]

# Washington / Oregon: onsite, hybrid and remote all count here.
WA_OR_CITIES = [
    "seattle", "portland", "vancouver", "bellevue", "redmond", "tacoma", "spokane",
    "eugene", "beaverton", "hillsboro", "kirkland", "olympia", "tigard", "renton", "bothell",
]
WA_OR_STATE_RE = re.compile(r"(?:,|\(|-)\s*(?:WA|OR)\b")
REMOTE_WORDS = ("remote", "anywhere", "work from home", "wfh", "distributed", "telecommute", "virtual")
COUNTRY_ONLY = {
    "united states", "united states of america", "usa", "us", "u.s.", "u.s.a.", "u.s",
    "north america", "americas", "nationwide", "us nationwide", "usa nationwide",
}


def is_wa_or(location):
    low = location.lower()
    if WA_OR_STATE_RE.search(location) or "oregon" in low:
        return True
    if re.search(r"washington(?!,?\s*d\.?c)", low):
        return True
    for city in WA_OR_CITIES:
        if re.search(rf"\b{city}\b", low):
            if city == "vancouver" and re.search(r"\b(bc|b\.c\.|canada|british columbia)\b", low):
                continue
            if city == "portland" and re.search(r"\b(me|maine)\b", low):
                continue
            return True
    return False


def is_remote(location, title=""):
    text = f"{location} {title}".lower()
    return any(w in text for w in REMOTE_WORDS)


def is_preferred(location):
    low = location.lower()
    return is_wa_or(location) and any(c in low for c in PREFERRED_CITIES)


def location_ok(location, title=""):
    """WA/OR: any work mode. Everywhere else in the US: remote roles only."""
    if not location.strip():
        return True  # unknown location: let it through, you decide
    if is_wa_or(location):
        return True
    low = location.lower()
    us = bool(US_RE.search(low) or STATE_RE.search(location))
    non_us = any(re.search(rf"\b{re.escape(m)}\b", low) for m in CONFIG["non_us_markers"])
    if is_remote(location, title):
        return us or not non_us
    parts = [p.strip(" ()") for p in re.split(r"[;|\u2022/]", low) if p.strip(" ()")]
    if parts and all(p in COUNTRY_ONLY for p in parts):
        return True  # country-level only, usually means remote/nationwide
    return False


LOCAL_PATTERNS = CONFIG.get("local_title_patterns", [r"\bdata\b", r"\banaly(st|tic|tics|tical|sis)\b", r"\bintern(ship)?s?\b"])
LOCAL_ALLOW_SENIOR = CONFIG.get("local_allow_senior", False)


def job_passes(job):
    """Normal rules everywhere; a broader title net for your preferred cities."""
    if not location_ok(job["location"], job["title"]):
        return False
    t = job["title"].lower()
    excluded = any(re.search(p, t) for p in CONFIG["exclude_title_patterns"])
    if is_preferred(job["location"]):
        if excluded and not LOCAL_ALLOW_SENIOR:
            return False
        pats = CONFIG["include_title_patterns"] + LOCAL_PATTERNS
        return any(re.search(p, t) for p in pats)
    return (not excluded) and any(re.search(p, t) for p in CONFIG["include_title_patterns"])


# ---------------------------------------------------------------- adzuna

def adzuna_ready():
    return bool(
        CONFIG.get("adzuna", {}).get("enabled")
        and os.environ.get("ADZUNA_APP_ID")
        and os.environ.get("ADZUNA_APP_KEY")
    )


def adzuna_queries(az):
    return [
        (what, where)
        for where in az.get("locations", ["Portland, OR", "Vancouver, WA"])
        for what in az.get("titles", ["data analyst", "data engineer", "analytics engineer"])
    ]


def fetch_adzuna(az, what, where):
    params = {
        "app_id": os.environ["ADZUNA_APP_ID"],
        "app_key": os.environ["ADZUNA_APP_KEY"],
        "results_per_page": 50,
        "what": what,
        "where": where,
        "distance": az.get("distance_km", 40),
        "max_days_old": az.get("max_days_old", 3),
        "sort_by": "date",
        "content-type": "application/json",
    }
    url = f"https://api.adzuna.com/v1/api/jobs/{az.get('country', 'us')}/search/1?" + urllib.parse.urlencode(params)
    data = http_json(url)
    for j in data.get("results", []):
        loc = (j.get("location") or {}).get("display_name", "")
        yield {
            "id": f"adzuna:{j['id']}",
            "company": (j.get("company") or {}).get("display_name", "Unknown"),
            "title": strip_html(j.get("title", "")),
            # the search area is appended so nearby suburbs count as "near you"
            "location": f"{loc} [{where}]".strip(),
            "url": j.get("redirect_url", ""),
            "posted": j.get("created"),
            "description": strip_html(j.get("description", "")),
        }


# ---------------------------------------------------------------- keywords

def find_terms(text, vocab=None):
    vocab = vocab or CONFIG["skill_keywords"]
    low = text.lower()
    found = []
    for term in vocab:
        pat = r"(?<![a-z0-9+#])" + re.escape(term.lower()) + r"(?![a-z0-9+#])"
        if re.search(pat, low):
            found.append(term)
    return found


def keyword_gap(description, resume):
    job_terms = find_terms(description)
    if not resume.strip():
        return job_terms, [], job_terms
    have = set(find_terms(resume))
    matched = [t for t in job_terms if t in have]
    missing = [t for t in job_terms if t not in have]
    return job_terms, matched, missing


def resume_text():
    env = os.environ.get("RESUME_TEXT")
    if env:
        return env
    path = ROOT / "resume.txt"
    return path.read_text(encoding="utf-8") if path.exists() else ""


# ---------------------------------------------------------------- telegram

def tg_call(method, params):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not set")
    data = urllib.parse.urlencode(params).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}", data=data)
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
        return json.loads(r.read().decode())


def tg_send(text):
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    if not chat:
        raise RuntimeError("TELEGRAM_CHAT_ID is not set")
    return tg_call(
        "sendMessage",
        {
            "chat_id": chat,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": "true",
        },
    )


def build_alert(job, resume):
    esc = html.escape
    _, matched, missing = keyword_gap(job["description"], resume)
    star = "⭐ NEAR YOU · " if is_preferred(job["location"]) else ""
    lines = [
        f"🆕 {star}<b>{esc(job['title'])}</b> — {esc(job['company'])}",
        f"📍 {esc(job['location'] or 'Location not listed')}"
        + (f" · 🕒 {ago(job['posted'])}" if ago(job["posted"]) else ""),
        f"🔗 {esc(job['url'])}",
    ]
    if job["id"].startswith("adzuna:"):
        lines.append("<i>via Adzuna (search site); the company's own page may have it too</i>")
    if matched:
        lines.append("✅ On your resume: " + esc(", ".join(matched[:12])))
    if missing:
        lines.append("➕ In posting, not on resume: " + esc(", ".join(missing[:12])))
        lines.append("<i>Add only what you genuinely have.</i>")
    lines.append(f'Tailor: python tailor.py --url "{esc(job["url"])}"')
    return "\n".join(lines)


# ---------------------------------------------------------------- state

def load_seen():
    if SEEN_PATH.exists():
        data = json.loads(SEEN_PATH.read_text(encoding="utf-8"))
        data.setdefault("seeded", [])
        data.setdefault("jobs", {})
        return data
    return {"seeded": [], "jobs": {}}


def save_seen(seen):
    seen["seeded"] = sorted(set(seen["seeded"]))
    SEEN_PATH.write_text(json.dumps(seen, indent=1, sort_keys=True), encoding="utf-8")


# ---------------------------------------------------------------- run

def all_boards():
    return [(src, slug) for src, slugs in CONFIG["companies"].items() for slug in slugs]


def check():
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(fetch_board, all_boards()))
    for source, slug, jobs, err in results:
        if jobs is None:
            print(f"  FAIL  {source}:{slug}  ({err})")
        else:
            matching = [j for j in jobs if job_passes(j)]
            print(f"  ok    {source}:{slug}  {len(jobs)} jobs, {len(matching)} match your filters")
    az = CONFIG.get("adzuna", {})
    if az.get("enabled"):
        if not adzuna_ready():
            print("  adzuna: enabled, but ADZUNA_APP_ID / ADZUNA_APP_KEY are not set")
        else:
            for what, where in adzuna_queries(az):
                try:
                    jobs = list(fetch_adzuna(az, what, where))
                    n = len([j for j in jobs if job_passes(j)])
                    print(f"  ok    adzuna:{what} | {where}  {len(jobs)} jobs, {n} match your filters")
                except Exception as e:
                    print(f"  FAIL  adzuna:{what} | {where}  ({type(e).__name__})")
                time.sleep(1)


def run_once(dry_run=False, alert_existing=False):
    seen = load_seen()
    resume = resume_text()
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(fetch_board, all_boards()))

    new_jobs, failed = [], []
    for source, slug, jobs, err in results:
        board = f"{source}:{slug}"
        if jobs is None:
            failed.append(f"{board} ({err})")
            continue
        first_time = board not in seen["seeded"] and not alert_existing
        for job in jobs:
            if not job_passes(job):
                continue
            if job["id"] in seen["jobs"]:
                continue
            if first_time:  # first time we see this company: don't flood you
                seen["jobs"][job["id"]] = now_iso()
            else:
                new_jobs.append(job)
        seen["seeded"].append(board)

    az = CONFIG.get("adzuna", {})
    if adzuna_ready():
        last = parse_dt(seen.get("adzuna_last"))
        wait = az.get("min_minutes_between_runs", 120) * 60
        due = dry_run or last is None or (datetime.now(timezone.utc) - last).total_seconds() >= wait
        if due:
            queued = {j["id"] for j in new_jobs}
            for what, where in adzuna_queries(az):
                board = f"adzuna:{what}|{where}"
                try:
                    jobs = list(fetch_adzuna(az, what, where))
                except Exception as e:
                    failed.append(f"{board} ({type(e).__name__})")
                    continue
                first_time = board not in seen["seeded"] and not alert_existing
                for job in jobs:
                    if not job_passes(job) or job["id"] in seen["jobs"] or job["id"] in queued:
                        continue
                    if first_time:
                        seen["jobs"][job["id"]] = now_iso()
                    else:
                        new_jobs.append(job)
                        queued.add(job["id"])
                seen["seeded"].append(board)
                time.sleep(1)
            seen["adzuna_last"] = now_iso()

    new_jobs.sort(key=lambda j: parse_dt(j["posted"]) or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    cap = CONFIG.get("max_alerts_per_run", 30)
    sent = 0
    for job in new_jobs[:cap]:
        text = build_alert(job, resume)
        if dry_run:
            print(text, "\n" + "-" * 40)
        else:
            try:
                tg_send(text)
            except Exception as e:
                print(f"Telegram send failed for {job['url']}: {e}", file=sys.stderr)
                continue  # not marked seen, so it retries next run
            time.sleep(0.4)
        seen["jobs"][job["id"]] = now_iso()
        sent += 1

    if not dry_run:
        save_seen(seen)
    print(f"[{now_iso()}] boards={len(results)} failed={len(failed)} new={len(new_jobs)} alerted={sent}")
    for f in failed:
        print(f"  skipped {f}")


def get_chat_id():
    data = tg_call("getUpdates", {})
    chats = {}
    for upd in data.get("result", []):
        msg = upd.get("message") or upd.get("channel_post") or {}
        chat = msg.get("chat") or {}
        if chat.get("id"):
            chats[chat["id"]] = chat.get("first_name") or chat.get("title") or ""
    if not chats:
        print("No messages found. Open your bot in Telegram, press Start, send 'hi', then rerun.")
    for cid, name in chats.items():
        print(f"chat id: {cid}  ({name})")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", action="store_true", help="test every company slug")
    ap.add_argument("--dry-run", action="store_true", help="print alerts, send nothing, save nothing")
    ap.add_argument("--alert-existing", action="store_true", help="alert on currently open postings too")
    ap.add_argument("--loop", type=int, metavar="SECONDS", help="run repeatedly")
    ap.add_argument("--test-telegram", action="store_true")
    ap.add_argument("--get-chat-id", action="store_true")
    args = ap.parse_args()

    if args.get_chat_id:
        return get_chat_id()
    if args.test_telegram:
        tg_send("✅ Job alert bot is connected.")
        print("Sent.")
        return
    if args.check:
        return check()
    if args.loop:
        while True:
            try:
                run_once(args.dry_run, args.alert_existing)
            except Exception as e:
                print(f"run failed: {e}", file=sys.stderr)
            time.sleep(args.loop)
    run_once(args.dry_run, args.alert_existing)


if __name__ == "__main__":
    main()
