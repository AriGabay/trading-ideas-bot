#!/usr/bin/env python3
"""Summarises recent TradingView ideas (long / short / untagged) for a list of coins.

python bot.py                      run the dashboard on http://localhost:8000
python bot.py --build out.html     write a one-off static page instead
    add --no-images for hosts that block remote images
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
DIRECTIONS = {0: "none", 1: "long", 2: "short"}
INIT_DATA = re.compile(
    r'<script type="application/prs\.init-data\+json"[^>]*>(.*?)</script>', re.S
)


class IdeasError(Exception):
    """A page could not be fetched or understood."""


def find_ideas(node):
    """Return the {items, next, ...} object holding the ideas, wherever it is nested."""
    if isinstance(node, dict):
        items = node.get("items")
        if isinstance(items, list) and "next" in node and "total" in node:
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
            return [i for i in map(parse_idea, found["items"]) if i], bool(found["next"])
    raise IdeasError("מבנה העמוד ב-TradingView השתנה, לא נמצאו נתוני ניתוחים")


def parse_idea(raw):
    # Tutorials and indicator scripts are published as ideas too; they are not analyses.
    if raw.get("is_education") or raw.get("is_script"):
        return None
    url = raw["chart_url"]
    if not url.startswith(SITE + "/"):
        return None
    symbol = raw["symbol"]
    return {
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


def fetch(url):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        raise IdeasError(f"TradingView החזיר שגיאה {error.code}") from error
    except OSError as error:
        raise IdeasError(f"אין חיבור ל-TradingView: {error}") from error


def collect_symbol(symbol, since, max_pages, get=fetch, delay=REQUEST_DELAY):
    """Return (ideas since the cutoff, whether the page limit cut the list short)."""
    ideas = []
    for page in range(1, max_pages + 1):
        part = "" if page == 1 else f"page-{page}/"
        html = get(f"{SITE}/symbols/{symbol}/ideas/{part}?sort=recent")
        time.sleep(delay)
        found, has_next = parse_page(html)
        # The list is ordered by last update, so old ideas can sit between new ones.
        recent = [i for i in found if datetime.fromisoformat(i["created"]) >= since]
        ideas += recent
        if not has_next or (found and not recent):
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


def collect(config, get=fetch, delay=REQUEST_DELAY):
    now = datetime.now(timezone.utc)
    since = now - timedelta(days=config["days"])
    coins = []
    for coin in config["coins"]:
        ideas, errors, truncated = [], [], False
        for symbol in coin["symbols"]:
            try:
                found, cut = collect_symbol(symbol, since, config["max_pages"], get, delay)
                ideas += found
                truncated = truncated or cut
            except IdeasError as error:
                errors.append(f"{symbol}: {error}")
        coins.append({"name": coin["name"], "ideas": merge(ideas),
                      "truncated": truncated, "errors": errors})
    return {"updated": now.isoformat(), "days": config["days"], "coins": coins}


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
                fresh = collect(config)
                # Keep the previous results of a coin that could not be read this time.
                old = {c["name"]: c for c in (state["data"] or {"coins": []})["coins"]}
                for coin in fresh["coins"]:
                    if coin["errors"] and not coin["ideas"] and coin["name"] in old:
                        coin["ideas"] = old[coin["name"]]["ideas"]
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
        count = {d: sum(i["direction"] == d for i in coin["ideas"]) for d in DIRECTIONS.values()}
        parts.append(f"{coin['name']} {count['long']} long / {count['short']} short / "
                     f"{count['none']} untagged" + (" [errors]" if coin["errors"] else ""))
    return "; ".join(parts)


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--build", metavar="FILE", help="write a static page and exit")
    parser.add_argument("--no-images", action="store_true", help="leave chart images out")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--config", default=HERE / "coins.json")
    args = parser.parse_args()
    if not args.build:
        serve(args.config, args.port)
        return
    data = collect(load_config(args.config))
    for coin in data["coins"]:
        for error in coin["errors"]:
            print(f"{coin['name']}: {error}", file=sys.stderr)
    if not any(coin["ideas"] for coin in data["coins"]):
        raise SystemExit("No ideas were collected; page not written.")
    if args.no_images:
        for coin in data["coins"]:
            for idea in coin["ideas"]:
                idea["image"] = None
    Path(args.build).write_text(render(data), encoding="utf-8")
    print(summary(data))


if __name__ == "__main__":
    main()
