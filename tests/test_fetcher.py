# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 philymaniz
"""Tests for the robots.txt rules (RFC 9309), POST requests and the API key header.

Run:  python3 -m unittest discover -s tests
"""
import http.server
import json
import os
import tempfile
import threading
import unittest

from test_towncal import BASE, Clock, es

UA = es.DEFAULT_USER_AGENT


def allowed(robots, path, ua=UA):
    return es.Robots(robots, ua).allowed("https://www.example.org" + path)


class TestRobots(unittest.TestCase):
    def test_wildcards_and_end_anchor(self):
        # the form a large site builder ships: query parameters behind a wildcard
        sq = "User-agent: *\nDisallow:/*?format=json\nDisallow:/*&format=json\n"
        self.assertFalse(allowed(sq, "/events?format=json"))
        self.assertFalse(allowed(sq, "/events?view=list&format=json-pretty"))
        self.assertTrue(allowed(sq, "/events?view=list"))
        ics = "User-agent: *\nDisallow: /*.ics$\n"
        self.assertFalse(allowed(ics, "/calendar/feed.ics"))
        self.assertTrue(allowed(ics, "/calendar/feed.ics?x=1"))
        self.assertTrue(allowed(ics, "/calendar/feed.icsx"))
        both = "User-agent: *\nDisallow: /a*b*c$\n"
        self.assertFalse(allowed(both, "/a1b2c"))
        self.assertFalse(allowed(both, "/abcbc"))
        self.assertTrue(allowed(both, "/a1b2cd"))
        self.assertTrue(allowed("User-agent: *\nDisallow: /ab*b$\n", "/ab"))      # parts may not overlap
        self.assertFalse(allowed("User-agent: *\nDisallow: /x$\n", "/x"))
        self.assertTrue(allowed("User-agent: *\nDisallow: /x$\n", "/xy"))
        self.assertFalse(allowed("User-agent: *\nDisallow: *\n", "/any"))

    def test_longest_match_wins_and_allow_wins_a_tie(self):
        r = "User-agent: *\nDisallow: /\nAllow: /events/\nDisallow: /events/export\n"
        self.assertFalse(allowed(r, "/"))
        self.assertTrue(allowed(r, "/events/list"))
        self.assertFalse(allowed(r, "/events/export?id=1"))
        for r in ("User-agent: *\nDisallow: /p\nAllow: /p\n", "User-agent: *\nAllow: /p\nDisallow: /p\n"):
            self.assertTrue(allowed(r, "/p"))

    def test_groups(self):
        r = ("User-agent: OtherBot\nUser-agent: TownCal\nDisallow: /a\n\n"
             "User-agent: *\nDisallow: /\n\nUser-agent: towncal/0.1\nDisallow: /b\n")
        self.assertFalse(allowed(r, "/a"))                # named with others, any case
        self.assertFalse(allowed(r, "/b"))                # two groups for us count together
        self.assertTrue(allowed(r, "/c"))                 # the '*' group is not ours then
        self.assertFalse(allowed(r, "/c", ua="another/1.0"))
        self.assertTrue(allowed("User-agent: town\nDisallow: /\n", "/a"))         # part of our name is not us
        self.assertTrue(allowed("User-agent: 360Spider\nDisallow: /\n", "/a", ua="1x/1"))

    def test_odd_files(self):
        self.assertFalse(allowed("\ufeffUser-agent: *\r\nDisallow: /private\r\n", "/private/x"))
        self.assertFalse(allowed("User-agent: *\n\nDisallow: /private\n", "/private"))
        self.assertTrue(allowed("User-agent: *\nDisallow:\n", "/x"))
        self.assertTrue(allowed("User-agent: * # all\nDisallow: # nothing\n", "/x"))
        self.assertTrue(allowed("<html><body>Not found: 404</body></html>", "/x"))
        self.assertTrue(allowed("Disallow: /x\n", "/x"))                          # a rule without a group
        self.assertTrue(allowed("", "/x"))

    def test_percent_encoding(self):
        r = "User-agent: *\nDisallow: /caf%C3%A9\nDisallow: /q?u=http%3A%2F%2F\n"
        self.assertFalse(allowed(r, "/caf\u00e9/menu"))
        self.assertFalse(allowed(r, "/caf%c3%a9"))
        self.assertFalse(allowed(r, "/q?u=http://x"))

    def test_crawl_delay_and_sitemaps(self):
        r = es.Robots("Sitemap: https://www.example.org/s.xml\nUser-agent: *\nCrawl-delay: 2.5\n"
                      "User-agent: Slowbot\nCrawl-delay: 90\nDisallow: /\n", UA)
        self.assertEqual((r.delay, r.sitemaps), (2.5, ["https://www.example.org/s.xml"]))
        self.assertTrue(r.allowed("https://www.example.org/x"))
        self.assertEqual(es.Robots("User-agent: *\nCrawl-delay: nan\nCrawl-delay: -3\n", UA).delay, 0.0)

    def test_many_wildcards_stay_cheap(self):
        r = es.Robots("User-agent: *\nDisallow: /" + "a*" * 2000 + "b$\n", UA)
        self.assertTrue(r.allowed("https://www.example.org/" + "a" * 20000))


class TestPost(unittest.TestCase):
    def fetcher(self, answer, **kw):
        self.calls = []

        def transport(url, headers, timeout, *data):
            self.calls.append((url, dict(headers), data))
            if url.endswith("/robots.txt"):
                return 200, {}, b"User-agent: *\nDisallow: /no\n"
            return answer(url, data)
        tmp = tempfile.mkdtemp(dir=BASE.name)
        return es.Fetcher(tmp, UA, transport=transport, sleep=lambda s: None, clock=Clock(), **kw)

    def test_post_is_cached_by_body_and_never_conditional(self):
        f = self.fetcher(lambda url, data: (200, {"etag": '"1"'}, b"got " + data[0]))
        url = "https://meetings.example.org/api"
        self.assertEqual(f.get(url, max_age=60, data='{"m":1}'), 'got {"m":1}')
        self.assertEqual(f.get(url, max_age=60, data='{"m":2}'), 'got {"m":2}')
        n = len(self.calls)
        self.assertEqual(f.get(url, max_age=60, data='{"m":1}'), 'got {"m":1}')
        self.assertEqual(len(self.calls), n)
        f.get(url, data='{"m":1}')                        # asked again: no If-None-Match on a POST
        self.assertNotIn("If-None-Match", self.calls[-1][1])
        self.assertEqual(self.calls[-1][1]["Content-Type"], "application/json; charset=utf-8")
        self.assertEqual(self.calls[0][2], ())            # a GET keeps the three-argument transport call
        with self.assertRaises(es.FetchError):
            f.get("https://meetings.example.org/no/api", data="{}")

    def test_api_key_stays_out_of_cache_and_errors(self):
        key = "k3y-f0r-t3sts"
        f = self.fetcher(lambda url, data: (403, {}, b""))
        with self.assertRaises(es.FetchError) as cm:
            f.get("https://api.example.org/events", api_key=key)
        self.assertNotIn(key, str(cm.exception))
        f.transport = lambda url, headers, timeout, *data: (200, {}, b"{}")
        f.get("https://api.example.org/events", api_key=key)
        for name in os.listdir(f.cache_dir):
            with open(os.path.join(f.cache_dir, name)) as fh:
                self.assertNotIn(key, fh.read())

    def test_waiting_stops_at_the_run_deadline(self):
        slept = []
        clock = Clock()
        f = es.Fetcher(tempfile.mkdtemp(dir=BASE.name), UA, sleep=slept.append, clock=clock, deadline=clock.t + 60,
                       transport=lambda url, headers, timeout: (200, {}, b"User-agent: *\nCrawl-delay: 86400\n"))
        with self.assertRaises(es.FetchError) as cm:
            f.get("https://slow.example.org/a")
        self.assertIn("run deadline", str(cm.exception))
        self.assertEqual(slept, [])

    def test_no_wait_after_the_last_try(self):
        """A wait is for the try that follows it. There are three tries and the same errors as ever."""
        no_answer, broken = es.FetchError("network: no answer"), (500, {}, b"")
        half_a_page = 200, {"content-type": "text/html"}, b"<html><body><p>Fair on"
        for last, error in ((no_answer, "no answer"), (broken, "status 500"), (half_a_page, "ended before its </html>")):
            with self.subTest(error=error):
                slept, asked, clock = [], [], Clock()

                def transport(url, headers, timeout):
                    if url.endswith("/robots.txt"):
                        return 404, {}, b""
                    asked.append(url)
                    answer = last if len(asked) == 3 or last is no_answer else broken
                    if isinstance(answer, Exception):
                        raise answer
                    return answer

                def sleep(seconds):
                    slept.append(seconds)
                    clock.t += seconds
                f = es.Fetcher(tempfile.mkdtemp(dir=BASE.name), UA, transport=transport, sleep=sleep, clock=clock,
                               min_delay=0)
                with self.assertRaisesRegex(es.FetchError, error):
                    f.get("https://www.example.org/events")
                self.assertEqual((slept, len(asked)), ([5, 10], 3))


class Handler(http.server.BaseHTTPRequestHandler):
    seen = []

    def _answer(self, body=b""):
        self.seen.append((self.server.server_port, self.command, self.path, self.headers.get("X-Api-Key"), body))
        if self.path == "/robots.txt":
            self.send_response(404)
        elif self.path == "/moved":
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:%d/target" % self.server.other)
        else:
            self.send_response(200)
        self.end_headers()
        if self.path not in ("/robots.txt", "/moved"):
            self.wfile.write(json.dumps({"path": self.path, "body": body.decode()}).encode())

    def do_GET(self):
        self._answer()

    def do_POST(self):
        self._answer(self.rfile.read(int(self.headers["Content-Length"])))

    def log_message(self, *a):
        pass


class TestRealTransport(unittest.TestCase):
    def setUp(self):
        Handler.seen.clear()
        self.srv = [http.server.HTTPServer(("127.0.0.1", 0), Handler) for _ in range(2)]
        self.srv[0].other, self.srv[1].other = self.srv[1].server_port, self.srv[0].server_port
        for s in self.srv:
            threading.Thread(target=s.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.base = "http://127.0.0.1:%d" % self.srv[0].server_port
        self.f = es.Fetcher(tempfile.mkdtemp(dir=BASE.name), UA, min_delay=0, allow_private=["127.0.0.1"])

    def tearDown(self):
        for s in self.srv:
            s.shutdown()
            s.server_close()

    def test_post(self):
        self.assertEqual(json.loads(self.f.get(self.base + "/api", data='{"a":"\u00e9"}')),
                         {"path": "/api", "body": '{"a":"\u00e9"}'})
        self.assertEqual(Handler.seen[-1][1], "POST")

    def test_key_does_not_follow_a_redirect(self):
        self.f.get(self.base + "/api", api_key="k1")
        self.assertEqual(Handler.seen[-1][3], "k1")
        self.assertEqual(json.loads(self.f.get(self.base + "/moved", api_key="k1"))["path"], "/target")
        moved, target = Handler.seen[-2:]
        self.assertEqual((moved[2], moved[3], target[2], target[3]), ("/moved", "k1", "/target", None))
        self.assertNotEqual(moved[0], target[0])


if __name__ == "__main__":
    unittest.main()
