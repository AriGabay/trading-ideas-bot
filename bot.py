#!/usr/bin/env python3
"""Summarises recent TradingView ideas (long / short / untagged) for a list of coins.

python bot.py                      run the dashboard on http://localhost:8000
python bot.py --build out.html     write a one-off static page instead
    add --no-images for hosts that block remote images

Judging ideas whose author set no direction (done by a reader, not by keywords):
python bot.py --collect data.json            collect, and list untagged ideas not judged yet
python bot.py --verdict 123=short 456=none   record what their text says
python bot.py --build out.html --from data.json

--previous FILE keeps the ideas of an earlier --collect or --data file that are still in
range. TradingView's lists sometimes skip ideas, so one pass alone can miss some.
"""
import argparse
import json
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
SITE = "https://www.tradingview.com"
USER_AGENT = "trading-ideas-bot/1.0"
REQUEST_DELAY = 1.0
# TradingView refuses a build server after about 60 requests in a row. The configured coins
# come first, and the others share what is left of this many, longest wait first.
REQUESTS_PER_RUN = 45
VERDICTS = HERE / "verdicts.json"
KNOWN_COINS = HERE / "known_coins.json"  # shipped starting list, {logo id: name}
SEEN_COINS = HERE / "seen_coins.json"  # coins met since then, local only
ALL_CRYPTO = "markets/cryptocurrencies"
ALL_CRYPTO_PAGES = 25
PAIR = re.compile(r"(.+?)(USDT|USDC|USD|EUR|BTC|ETH)(\.P)?")
DIRECTIONS = {0: "none", 1: "long", 2: "short"}
INIT_DATA = re.compile(
    r'<script type="application/prs\.init-data\+json"[^>]*>(.*?)</script>', re.S
)


class IdeasError(Exception):
    """A page could not be fetched or understood."""


class Blocked(IdeasError):
    """TradingView refuses this server for now."""


class NoSuchPage(IdeasError):
    """TradingView has no such page, for example a pair that is not traded."""


def find_ideas(node):
    """Return the {items, next, ...} object holding the ideas, wherever it is nested.

    The last page has no "next".
    """
    if isinstance(node, dict):
        items = node.get("items")
        if isinstance(items, list) and "total" in node:
            if not items or (isinstance(items[0], dict) and "chart_url" in items[0]):
                return node
        node = list(node.values())
    if isinstance(node, list):
        for child in node:
            found = find_ideas(child)
            if found is not None:
                return found
    return None


def parse_page(html):
    """Return (ideas, has_next_page). Raises if the page has no ideas data at all."""
    for blob in INIT_DATA.findall(html):
        try:
            found = find_ideas(json.loads(blob))
        except json.JSONDecodeError:
            continue
        if found is not None:
            return [i for i in map(parse_idea, found["items"]) if i], bool(found.get("next"))
    raise IdeasError("מבנה העמוד ב-TradingView השתנה, לא נמצאו נתוני ניתוחים")


def parse_idea(raw):
    # Tutorials and indicator scripts are published as ideas too; they are not analyses.
    if raw.get("is_education") or raw.get("is_script"):
        return None
    url = raw["chart_url"]
    if not url.startswith(SITE + "/"):
        return None
    symbol = raw["symbol"]
    logo = symbol.get("base_currency_logo_id") or ""
    pair = PAIR.fullmatch(symbol.get("short_name") or "")
    return {
        # Gold, stocks and market indexes also appear in the crypto feed, without a coin logo.
        "coin": [logo, pair[1]] if logo.startswith("crypto/") and pair else None,
        "id": raw["id"],
        "title": raw["name"].strip(),
        "text": re.sub(r"\n{3,}", "\n\n", raw.get("description") or "").strip(),
        "url": url,
        "image": (raw.get("image") or {}).get("big"),
        "author": raw["user"]["username"],
        "created": raw["created_at"],
        "symbol": symbol["name"],
        "interval": symbol.get("interval") or "",
        "direction": DIRECTIONS.get(symbol.get("direction"), "none"),
        "likes": raw.get("likes_count") or 0,
    }


def fetch(url, tries=2):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        if error.code == 404:
            raise NoSuchPage("TradingView החזיר שגיאה 404") from error
        if error.code in (403, 429):  # asking again would only make it worse
            raise Blocked(f"TradingView החזיר שגיאה {error.code}") from error
        problem = IdeasError(f"TradingView החזיר שגיאה {error.code}")
    except OSError as error:
        problem = IdeasError(f"אין חיבור ל-TradingView: {error}")
    if tries > 1:
        time.sleep(5)
        return fetch(url, tries - 1)
    raise problem


def collect_list(path, since, max_pages, get=fetch, delay=REQUEST_DELAY, seen=()):
    """Return (ideas since the cutoff, whether the page limit cut the list short).

    Stops at a page that adds nothing to the idea ids in seen.
    """
    ideas = []
    for page in range(1, max_pages + 1):
        part = "" if page == 1 else f"page-{page}/"
        html = get(f"{SITE}/{path}/ideas/{part}?sort=recent")
        time.sleep(delay)
        found, has_next = parse_page(html)
        # The list is ordered by last update, so old ideas can sit between new ones.
        recent = [i for i in found if datetime.fromisoformat(i["created"]) >= since]
        ideas += recent
        # The all-crypto feed also has gold and stocks, which are not kept and so never seen.
        new = [i for i in recent if i["id"] not in seen and (i["coin"] or path != ALL_CRYPTO)]
        if not has_next or (found and not new):
            return ideas, False
    return ideas, True


def merge(ideas):
    """Newest first, without repeats: same idea, or same author re-posting a title."""
    ids, posts, result = set(), set(), []
    for idea in sorted(ideas, key=lambda i: i["created"], reverse=True):
        post = (idea["author"], idea["title"].casefold())
        if idea["id"] not in ids and post not in posts:
            result.append(idea)
        ids.add(idea["id"])
        posts.add(post)
    return result


def name_coins(ideas, known):
    """Add the coins of these ideas to known, {logo id: name}.

    Exchanges spell a coin differently (HYPEUSDT, HYPEHUSD) but share its logo. The
    shortest spelling is the usual ticker.
    """
    for idea in ideas:
        if idea["coin"]:
            logo, name = idea["coin"]
            if logo not in known or len(name) < len(known[logo]):
                known[logo] = name


def still_recent(previous, since):
    """Return {coin name: ideas} of earlier results that are still in range."""
    kept = {}
    for coin in [coin for data in previous for coin in data["coins"]]:
        for idea in coin["ideas"]:
            if datetime.fromisoformat(idea["created"]) >= since:
                idea = dict(idea)
                if idea.pop("inferred", False):
                    idea["direction"] = "none"  # verdicts are applied again later
                kept.setdefault(coin["name"], []).append(idea)
    return kept


def collect(config, get=fetch, delay=REQUEST_DELAY, known=None, previous=()):
    """Collect new ideas and add them to those of the previous results.

    The all-crypto feed misses about a quarter of the ideas, so coins are also read from
    their own pages: the configured ones every time, the others in turns.
    """
    known = {} if known is None else known
    now = datetime.now(timezone.utc)
    since = now - timedelta(days=config["days"])
    kept = still_recent(previous, since)
    seen = {idea["id"] for ideas in kept.values() for idea in ideas}
    read_at = {}  # {coin name: when its own pages were last read}
    for data in previous:
        for name, when in data.get("read_at", {}).items():
            read_at[name] = max(when, read_at.get(name, ""))
    defaults = [coin["name"] for coin in config["coins"]]
    blocked = []
    requests = 0

    def counted(url):
        nonlocal requests
        requests += 1
        return get(url)

    def read(path, seen=seen):
        if blocked:
            return [], False, blocked[0]
        limit = ALL_CRYPTO_PAGES if path == ALL_CRYPTO else config["max_pages"]
        try:
            return *collect_list(path, since, limit, counted, delay, seen), None
        except IdeasError as error:
            if isinstance(error, Blocked):
                blocked.append(error)
            return [], False, error

    # Stopping early can leave a hole further down, so one configured coin per run is read
    # to the end.
    whole = min(defaults, key=lambda name: read_at.get(name, ""), default=None)
    by_name = {}
    for coin in config["coins"]:
        entry = by_name[coin["name"]] = {"name": coin["name"], "ideas": [], "truncated": False,
                                         "errors": []}
        for symbol in coin["symbols"]:
            ideas, cut, error = read(f"symbols/{symbol}", () if coin["name"] == whole else seen)
            entry["ideas"] += ideas
            entry["truncated"] |= cut
            if error and not isinstance(error, Blocked):
                entry["errors"].append(f"{symbol}: {error}")
    if whole and not blocked:
        read_at[whole] = now.isoformat()
    feed, _, error = read(ALL_CRYPTO)
    errors = [f"רשימת כל המטבעות: {error}"] if error and not blocked else []
    name_coins(feed, known)

    active = {known[idea["coin"][0]] for idea in feed if idea["coin"]} | set(kept)
    often = [name for name in config.get("often", []) if name not in defaults]
    waiting = sorted(set(known.values()) - set(defaults) - set(often),
                     key=lambda name: (read_at.get(name, ""), name))
    busy = [name for name in waiting if name in active]
    quiet = [name for name in waiting if name not in active]
    turn = []
    while busy or quiet:  # two coins with recent ideas for each quiet one
        turn += busy[:2] + quiet[:1]
        busy, quiet = busy[2:], quiet[1:]
    problems = {}
    for name in often + turn:
        if blocked or (requests >= REQUESTS_PER_RUN and name not in often):
            break
        # The USD pair of a quiet coin is almost always empty; the feed covers it.
        for quote in ("USDT", "USD") if name in active or name in often else ("USDT",):
            ideas, _, error = read(f"symbols/{name}{quote}")
            feed += ideas
            if error and not isinstance(error, (NoSuchPage, Blocked)):
                problems.setdefault(name, []).append(f"{name}{quote}: {error}")
        if not blocked:
            read_at[name] = now.isoformat()
    if blocked:
        errors.append(f"{blocked[0]}, ולכן העדכון הזה חלקי. מה שנאסף קודם נשאר.")

    name_coins(feed, known)
    for name in sorted(set(known.values()) - set(defaults)):
        by_name[name] = {"name": name, "ideas": [], "truncated": False,
                         "errors": problems.get(name, [])}
    for idea in feed:
        if idea["coin"]:
            by_name[known[idea["coin"][0]]]["ideas"].append(idea)
    for name, coin in by_name.items():
        # Kept ideas come last, so the fresh copy of an idea wins.
        coin["ideas"] = [{k: v for k, v in idea.items() if k != "coin"}
                         for idea in merge(coin["ideas"] + kept.get(name, []))]
    return {"updated": now.isoformat(), "days": config["days"], "defaults": defaults,
            "errors": errors, "coins": list(by_name.values()), "read_at": read_at}


def collect_and_remember(config, previous=()):
    known = {}
    for path in (KNOWN_COINS, SEEN_COINS):
        if path.exists():
            known.update(json.loads(path.read_text(encoding="utf-8")))
    data = collect(config, known=known, previous=previous)
    SEEN_COINS.write_text(json.dumps(known, indent=1, sort_keys=True), encoding="utf-8")
    return data


def load_verdicts(path=VERDICTS):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def save_verdicts(pairs, path=VERDICTS):
    verdicts = load_verdicts(path)
    for pair in pairs:
        match = re.fullmatch(r"(\d+)=(long|short|none)", pair)
        if not match:
            raise SystemExit(f"Expected ID=long|short|none, got {pair!r}")
        verdicts[match[1]] = match[2]
    path.write_text(json.dumps(verdicts, indent=1), encoding="utf-8")


def apply_verdicts(data, verdicts):
    """Fill in untagged ideas from verdicts. A direction the author set is never changed.

    Returns the untagged ideas that nobody has judged yet.
    """
    waiting = {}
    for coin in data["coins"]:
        for idea in coin["ideas"]:
            if idea["direction"] != "none":
                continue
            verdict = verdicts.get(str(idea["id"]))
            if verdict is None:
                waiting[idea["id"]] = idea
            elif verdict != "none":
                idea["direction"], idea["inferred"] = verdict, True
    return list(waiting.values())


def load_config(path):
    config = json.loads(Path(path).read_text(encoding="utf-8"))
    for coin in config["coins"]:
        for symbol in coin["symbols"]:
            if not re.fullmatch(r"[A-Za-z0-9.\-]+", symbol):
                raise SystemExit(f"Invalid symbol in {path}: {symbol!r}")
    return config


def render(data):
    """Dashboard page; data=None makes the page poll the server for it."""
    template = (HERE / "dashboard.html").read_text(encoding="utf-8")
    # "<" is escaped so that idea text can never close the script element.
    payload = json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")
    return template.replace("__DATA__", payload)


def serve(config_path, port):
    state = {"data": None}

    def refresh_forever():
        while True:
            minutes = 30
            try:
                config = load_config(config_path)  # re-read, so list edits apply live
                minutes = max(5, config["refresh_minutes"])
                fresh = collect_and_remember(config, [state["data"]] if state["data"] else [])
                apply_verdicts(fresh, load_verdicts())
                state["data"] = fresh
                print("Updated:", summary(fresh), flush=True)
            except (Exception, SystemExit) as error:
                print("Update failed:", error, file=sys.stderr, flush=True)
            time.sleep(minutes * 60)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/":
                body, kind = render(None), "text/html"
            elif self.path == "/data.json":
                body, kind = json.dumps(state["data"]), "application/json"
            else:
                self.send_error(404)
                return
            body = body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", f"{kind}; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=refresh_forever, daemon=True).start()
    print(f"Dashboard: http://localhost:{port}  (first load takes about a minute)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


def summary(data):
    parts = []
    for coin in data["coins"]:
        if coin["name"] not in data["defaults"]:
            continue
        count = {d: sum(i["direction"] == d for i in coin["ideas"]) for d in DIRECTIONS.values()}
        parts.append(f"{coin['name']} {count['long']} long / {count['short']} short / "
                     f"{count['none']} untagged" + (" [errors]" if coin["errors"] else ""))
    others = [c for c in data["coins"] if c["name"] not in data["defaults"] and c["ideas"]]
    return "; ".join(parts) + f"; {len(others)} other coins with ideas"


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--build", metavar="FILE", help="write a static page and exit")
    parser.add_argument("--collect", metavar="FILE", help="save collected ideas and exit")
    parser.add_argument("--from", dest="source", metavar="FILE", help="build from --collect output")
    parser.add_argument("--previous", metavar="FILE", nargs="+", default=[],
                        help="earlier results to keep ideas from; missing files are skipped")
    parser.add_argument("--data", metavar="FILE", help="with --build, also save the page's data")
    parser.add_argument("--verdict", nargs="+", metavar="ID=DIR", help="record directions and exit")
    parser.add_argument("--no-images", action="store_true", help="leave chart images out")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--config", default=HERE / "coins.json")
    args = parser.parse_args()
    if args.verdict:
        save_verdicts(args.verdict)
        return
    if not args.build and not args.collect:
        serve(args.config, args.port)
        return
    if args.source:
        data = json.loads(Path(args.source).read_text(encoding="utf-8"))
    else:
        previous = [json.loads(Path(name).read_text(encoding="utf-8"))
                    for name in args.previous if Path(name).exists()]
        data = collect_and_remember(load_config(args.config), previous)
    for error in data["errors"]:
        print(error, file=sys.stderr)
    for coin in data["coins"]:
        for error in coin["errors"]:
            print(f"{coin['name']}: {error}", file=sys.stderr)
    if not any(coin["ideas"] for coin in data["coins"]):
        raise SystemExit("No ideas were collected; nothing written.")
    if args.collect:
        Path(args.collect).write_text(json.dumps(data), encoding="utf-8")
    waiting = apply_verdicts(data, load_verdicts())
    if args.collect:
        for idea in waiting:
            print(f"UNTAGGED {idea['id']} {idea['title']} || {' '.join(idea['text'].split())}\n")
        print(summary(data))
        return
    if args.no_images:
        for coin in data["coins"]:
            for idea in coin["ideas"]:
                idea["image"] = None
    Path(args.build).write_text(render(data), encoding="utf-8")
    if args.data:
        Path(args.data).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    print(summary(data))


if __name__ == "__main__":
    main()
