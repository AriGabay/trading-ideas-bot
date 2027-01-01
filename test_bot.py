import json
import unittest
from datetime import datetime, timedelta, timezone

import bot

NOW = datetime.now(timezone.utc)


def raw(id, direction=1, hours=1, **extra):
    return {"id": id, "name": f"idea {id}", "description": "text",
            "chart_url": f"https://www.tradingview.com/chart/X/{id}/",
            "created_at": (NOW - timedelta(hours=hours)).isoformat(),
            "symbol": {"name": "BINANCE:XUSDT", "short_name": "XUSDT", "interval": "60",
                       "direction": direction, "base_currency_logo_id": "crypto/X"},
            "user": {"username": f"user{id}"}, "image": {"big": "https://img"},
            "likes_count": 2, **extra}


def page(items, next=None):
    data = {"k": {"data": {"ideas": {"data": {"items": items, "total": 9,
                                                **({"next": next} if next else {})}}}}}
    return ('<script type="application/prs.init-data+json">{"other":1}</script>'
            f'<script type="application/prs.init-data+json">{json.dumps(data)}</script>')


class BotTest(unittest.TestCase):
    def test_directions(self):
        ideas, more = bot.parse_page(page([raw(1, 1), raw(2, 2), raw(3, 0)]))
        self.assertEqual([i["direction"] for i in ideas], ["long", "short", "none"])
        self.assertFalse(more)

    def test_skips_education_scripts_and_foreign_links(self):
        ideas, _ = bot.parse_page(page([raw(1, is_education=True), raw(2, is_script=True),
                                        raw(3, chart_url="javascript:alert(1)"), raw(4)]))
        self.assertEqual([i["id"] for i in ideas], [4])

    def test_changed_page_is_an_error_not_zero_ideas(self):
        with self.assertRaises(bot.IdeasError):
            bot.parse_page("<html></html>")
        self.assertEqual(bot.parse_page(page([])), ([], False))

    def test_paging_stops_when_page_is_all_old(self):
        pages = [page([raw(1), raw(2, hours=999)], "n"), page([raw(3, hours=999)], "n")]
        urls = []

        def get(url):
            urls.append(url)
            return pages[len(urls) - 1]

        ideas, cut = bot.collect_list("symbols/X", NOW - timedelta(days=7), 5, get, 0)
        self.assertEqual(([i["id"] for i in ideas], cut), ([1], False))
        self.assertIn("/symbols/X/ideas/page-2/", urls[1])

    def test_page_limit_is_reported(self):
        _, cut = bot.collect_list("symbols/X", NOW - timedelta(days=7), 2,
                                    lambda url: page([raw(1)], "n"), 0)
        self.assertTrue(cut)

    def test_merge_removes_repeats_and_sorts(self):
        ideas, _ = bot.parse_page(page([raw(1, hours=5), raw(2, hours=1), raw(2, hours=1),
                                        raw(3, hours=9, name="IDEA 2", user={"username": "user2"})]))
        self.assertEqual([i["id"] for i in bot.merge(ideas)], [2, 1])

    def test_failed_symbol_does_not_hide_the_other(self):
        def get(url):
            if "/BAD/" in url:
                raise bot.IdeasError("404")
            return page([raw(1)])

        config = {"days": 7, "max_pages": 1, "coins": [{"name": "C", "symbols": ["BAD", "OK"]}]}
        coin = bot.collect(config, get, 0)["coins"][0]
        self.assertEqual((len(coin["ideas"]), coin["errors"]), (1, ["BAD: 404"]))

    def test_other_coins_come_from_the_all_crypto_feed(self):
        def symbol(short, logo):
            return {"name": short, "short_name": short, "direction": 1,
                    "base_currency_logo_id": logo}

        feed = [raw(1, symbol=symbol("HYPEHUSD", "crypto/H")),
                raw(2, symbol=symbol("HYPEUSDT.P", "crypto/H")),
                raw(3, symbol=symbol("XAUUSDT.P", None)), raw(4), raw(5)]

        def get(url):
            return page(feed if "/markets/" in url else [raw(4)])

        config = {"days": 7, "max_pages": 1, "coins": [{"name": "X", "symbols": ["XUSDT"]}]}
        data = bot.collect(config, get, 0, {"crypto/OLD": "OLD"})
        self.assertEqual({c["name"]: len(c["ideas"]) for c in data["coins"]},
                         {"X": 2, "HYPE": 2, "OLD": 0})
        self.assertEqual(data["defaults"], ["X"])

    def test_configured_gold_is_read_from_its_own_page(self):
        gold = raw(1, symbol={"name": "OANDA:XAUUSD", "short_name": "XAUUSD", "direction": 2})

        def get(url):
            return page([gold] if "/symbols/XAUUSD/" in url else [])

        config = {"days": 7, "max_pages": 1, "coins": [{"name": "XAU", "symbols": ["XAUUSD"]}]}
        data = bot.collect(config, get, 0)
        self.assertEqual([(c["name"], [i["direction"] for i in c["ideas"]]) for c in data["coins"]],
                         [("XAU", ["short"])])

    def test_coin_pages_add_what_the_feed_misses(self):
        def get(url):
            if "/markets/" in url:
                return page([raw(1)])
            if "/symbols/XUSDT/" in url:
                return page([raw(1), raw(2)])
            raise bot.NoSuchPage("404")

        data = bot.collect({"days": 7, "max_pages": 1, "coins": []}, get, 0)
        self.assertEqual([(c["name"], len(c["ideas"]), c["errors"]) for c in data["coins"]],
                         [("X", 2, [])])

    def test_coins_are_read_in_turns_within_the_request_limit(self):
        known = {f"crypto/{n}": f"C{n}" for n in range(100)}
        urls, previous = [], []

        def get(url):
            urls.append(url)
            return page([])

        for run in range(1, 4):
            previous = [bot.collect({"days": 7, "max_pages": 1, "coins": [], "often": ["C5"]},
                                    get, 0, dict(known), previous)]
            self.assertLessEqual(len(urls), run * (bot.REQUESTS_PER_RUN + 1))
        for name in known.values():
            times = sum(f"/{name}USDT/" in url for url in urls)
            self.assertIn(times, (3,) if name == "C5" else (1, 2))

    def test_block_stops_the_run_and_keeps_earlier_ideas(self):
        ideas, _ = bot.parse_page(page([raw(1)]))
        previous = {"coins": [{"name": "X", "ideas": ideas}]}
        calls = []

        def get(url):
            calls.append(url)
            raise bot.Blocked("403")

        config = {"days": 7, "max_pages": 3, "coins": [{"name": "X", "symbols": ["XUSDT", "XUSD"]}]}
        data = bot.collect(config, get, 0, {"crypto/Y": "Y"}, [previous])
        self.assertEqual((len(calls), len(data["errors"]), data["read_at"]), (1, 1, {}))
        self.assertEqual((len(data["coins"][0]["ideas"]), data["coins"][0]["errors"]), (1, []))

    def test_one_configured_coin_per_run_is_read_to_the_end(self):
        ideas, _ = bot.parse_page(page([raw(1)]))
        previous = {"coins": [{"name": "A", "ideas": ideas}], "read_at": {"A": "2026"}}
        urls = []

        def get(url):
            urls.append(url)
            return page([raw(1)], "n")

        config = {"days": 7, "max_pages": 3, "coins": [{"name": n, "symbols": [n]} for n in "AB"]}
        data = bot.collect(config, get, 0, {}, [previous])
        self.assertEqual([sum(f"/symbols/{n}/" in url for url in urls) for n in "AB"], [1, 3])
        self.assertGreater(data["read_at"]["B"], data["read_at"]["A"])

    def test_paging_stops_at_ideas_already_seen(self):
        calls = []

        def get(url):
            calls.append(url)
            return page([raw(len(calls))], "n")

        bot.collect_list("symbols/X", NOW - timedelta(days=7), 9, get, 0, {2, 3})
        self.assertEqual(len(calls), 2)

    def test_previous_ideas_are_kept_while_in_range(self):
        ideas, _ = bot.parse_page(page([raw(1, 0), raw(2, hours=999), raw(3)]))
        ideas[0].update(direction="short", inferred=True)
        previous = {"coins": [{"name": "X", "ideas": ideas}]}
        config = {"days": 7, "max_pages": 1, "coins": [{"name": "X", "symbols": ["XUSDT"]}]}
        coin = bot.collect(config, lambda url: page([raw(3, 2)]), 0, None, [previous])["coins"][0]
        self.assertEqual({i["id"]: i["direction"] for i in coin["ideas"]}, {1: "none", 3: "short"})
        self.assertFalse(any("inferred" in i for i in coin["ideas"]))

    def test_verdicts_fill_only_untagged_ideas(self):
        ideas, _ = bot.parse_page(page([raw(1, 1), raw(2, 0), raw(3, 0), raw(4, 0)]))
        data = {"coins": [{"ideas": ideas}]}
        waiting = bot.apply_verdicts(data, {"1": "short", "2": "short", "3": "none"})
        self.assertEqual([i["direction"] for i in ideas], ["long", "short", "none", "none"])
        self.assertEqual([bool(i.get("inferred")) for i in ideas], [False, True, False, False])
        self.assertEqual([i["id"] for i in waiting], [4])

    def test_render_cannot_be_broken_out_of(self):
        self.assertNotIn("</script><b>", bot.render({"t": "</script><b>"}))


if __name__ == "__main__":
    unittest.main()
