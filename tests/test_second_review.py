# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 philymaniz
"""Tests for the fixes from the second review: several events on one page without their own URL,
dead sitemap pages, control characters, long or reversed spans, linear HTML parsing, page cap and
run deadline, dry-run plan over the limit, DNS rebinding, foreign hrefs, caldav_url checks, The
Events Calendar field shapes, transport errors, cache pruning, robots.txt status codes, time-range
false positives, log escaping, ongoing CivicPlus events. Same fakes as test_towncal.

Run:  python3 -m unittest discover -s tests
"""
import datetime as dt
import http.client
import http.server
import json
import os
import re
import tempfile
import threading
import time
import unittest
from unittest import mock

from test_towncal import (BASE, COLL, HF, ME, SITEMAP, TZ, Clock, Env, Web, base_web, cp_li, cp_page, es,
                          sitemap, tribe, tribe_event)

SM = SITEMAP


def unfold(t):
    return re.sub(r"\r\n[ \t]", "", t)


def ld_objs(*objs):
    return "".join('<script type="application/ld+json">%s</script>' % json.dumps(o) for o in objs)


def ld_ev(name, start, end=None, venue="Example Hall", **extra):
    d = {"@context": "https://schema.org", "@type": "Event", "name": name, "startDate": start,
         "location": {"@type": "Place", "name": venue, "address": "12 Example Rd"}}
    if end:
        d["endDate"] = end
    d.update(extra)
    return d


def keys_of(env):
    out = []
    for _h, (_e, t) in env.dav.items.items():
        m = re.search(r"X-EVENT-SYNC-KEYS:(.*)", unfold(t))
        out.append(m.group(1).strip())
    return out


class TestT1PageWithoutUrls(unittest.TestCase):
    """T1: several events on one page without their own url/@id keep separate, stable entries."""

    def test_events_without_url_stay_stable(self):
        pages = base_web()
        p = ME + "upcoming"
        pages[SM] = sitemap([(HF, "2026-01-31"), (p, "2026-11-01")])
        pages[p] = ld_objs(ld_ev("Winter Concert", "2026-12-18T19:00:00", "2026-12-18T21:00:00"),
                           ld_ev("Spring Fair", "2027-04-18T10:00:00", "2027-04-18T14:00:00"),
                           ld_ev("Summer Picnic", "2027-06-20T12:00:00", "2027-06-20T15:00:00"),
                           ld_ev("Puppet Show", "2026-12-18T10:00:00", "2026-12-18T11:00:00", venue="Library"),
                           ld_ev("Story Time", "2026-12-19T10:00:00", "2026-12-19T10:30:00", venue="Library"),
                           ld_ev("Story Time", "2026-12-26T10:00:00", "2026-12-26T10:30:00", venue="Library"))
        env = Env(pages)
        rc, c = env.run()
        want = {("20261218T190000", "Winter Concert"), ("20270418T100000", "Spring Fair"),
                ("20270620T120000", "Summer Picnic"), ("20261218T100000", "Puppet Show"),
                ("20261219T100000", "Story Time"), ("20261226T100000", "Story Time")}
        first = env.dav.summaries()
        self.assertTrue(want <= set(first), first)
        self.assertEqual(c["conflicts"], 0, env.lines)
        for _ in range(2):
            rc, c = env.run()
            self.assertEqual((c["added"], c["updated"], c["conflicts"]), (0, 0, 0), env.out)
            self.assertEqual(env.dav.summaries(), first)

    def test_single_event_page_keeps_its_key(self):
        env = Env()
        env.run()
        self.assertIn("festivals:events.example.org/events/exampleton-holiday-festival-"
                      "december-12th-december-13th#0", " ".join(keys_of(env)))


class TestT3DeadPage(unittest.TestCase):
    """T3: one dead page does not fail the whole sitemap source; all dead pages do."""

    def test_one_dead_page(self):
        pages = base_web()
        pages[SM] = sitemap([(HF, "2026-01-31"), (ME + "gone", "2026-11-01")])
        env = Env(pages)
        rc, c = env.run()
        self.assertEqual(c["sources_failed"], 0, env.lines)
        self.assertIn(("20261212T150000", "Exampleton Holiday Festival"), env.dav.summaries())

    def test_all_pages_dead(self):
        pages = base_web()
        pages[SM] = sitemap([(ME + "gone", "2026-11-01"), (ME + "gone2", "2026-11-01")])
        env = Env(pages)
        rc, c = env.run()
        self.assertEqual(c["sources_failed"], 1, env.lines)


class TestT4ControlCharacters(unittest.TestCase):
    """T4: no control or line-separator character reaches a content line; parsing splits on CRLF."""

    def test_escape_every_separator(self):
        for ch in "\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029\x00\x1b":
            out = es.ical_escape("a" + ch + "b")
            self.assertEqual(len(out.splitlines()), 1, repr(ch))
            self.assertNotIn(ch, out)

    def test_venue_cannot_claim_other_keys(self):
        pages = base_web()
        p = ME + "evil"
        pages[SM] = sitemap([(p, "2026-11-01")])
        pages[p] = ld_objs(ld_ev("Fair", "2026-12-18T19:00:00", "2026-12-18T21:00:00",
                                 venue="Hall\u2028X-EVENT-SYNC-KEYS:victim:99", url=p + "/fair"))
        env = Env(pages)
        env.run()
        for h, (e, t) in env.dav.items.items():
            self.assertNotIn("victim:99", es.parse_existing(h, e, t).keys)


class TestT5Spans(unittest.TestCase):
    """T5: an end before the start, a huge span or an overflowing date cannot hang or invert."""

    def test_timed_start_date_only_end(self):
        pages = base_web()
        p = ME + "talk"
        pages[SM] = sitemap([(p, "2026-11-01")])
        pages[p] = ld_objs(ld_ev("Talk", "2026-12-18T10:00:00", "2026-12-18", url=p))
        env = Env(pages)
        env.run()
        t = unfold(env.dav.get("SUMMARY:Talk"))
        s = re.search(r"DTSTART[^:]*:(\S+)", t).group(1)
        e = re.search(r"DTEND[^:]*:(\S+)", t).group(1)
        self.assertLess(s, e)

    def test_huge_span_is_bounded(self):
        pages = base_web()
        p = ME + "forever"
        pages[SM] = sitemap([(HF, "2026-01-31"), (p, "2026-11-01")])
        pages[p] = ld_objs(ld_ev("Forever", "2026-12-18T10:00:00", "9999-12-31T10:00:00", url=p + "/1"),
                           ld_ev("Long", "2026-12-18T10:00:00", "2400-01-01T10:00:00", url=p + "/2"),
                           ld_ev("Overflow", "9999-12-31T23:00:00", "9999-12-31", url=p + "/3"))
        env = Env(pages)
        t0 = time.monotonic()
        rc, c = env.run()
        self.assertLess(time.monotonic() - t0, 5)
        titles = {s[1] for s in env.dav.summaries()}
        self.assertNotIn("Forever", titles)
        self.assertNotIn("Long", titles)
        self.assertIn("Exampleton Holiday Festival", titles)
        with self.assertRaises(ValueError):
            es.split_days("x", "x:1", "X", dt.datetime(2026, 12, 18, 10, tzinfo=TZ),
                          dt.datetime(2400, 1, 1, 10, tzinfo=TZ), TZ)

    def test_reversed_times(self):
        occs = es.split_days("x", "x:1", "X", dt.datetime(2026, 12, 18, 10, tzinfo=TZ),
                             dt.datetime(2026, 12, 17, 9, tzinfo=TZ), TZ)
        self.assertEqual(len(occs), 1)
        self.assertIsNone(occs[0].end)


class TestT6LinearParsing(unittest.TestCase):
    """T6/T18: hostile pages parse in linear time; page size cap; run deadline."""

    def test_unclosed_script_openers(self):
        page = '<script type="application/ld+json">' * 40000
        t0 = time.monotonic()
        self.assertEqual(list(es.jsonld_blocks(page)), [])
        self.assertLess(time.monotonic() - t0, 1.0)
        good = 'x<SCRIPT type=application/ld+json >{"a": 1}</script ><script>no</script>'
        self.assertEqual(list(es.jsonld_blocks(good)), ['{"a": 1}'])

    def test_civicplus_detail_openers(self):
        t0 = time.monotonic()
        es.civicplus_detail('<span itemprop="address">' * 20000 + '<div itemprop="description">' * 20000)
        self.assertLess(time.monotonic() - t0, 1.0)

    def mk(self, pages, **kw):
        return es.Fetcher(tempfile.mkdtemp(dir=BASE.name), "towncal/test", transport=Web(pages),
                          sleep=lambda s: None, clock=Clock(), **kw)

    def test_page_size_cap(self):
        f = self.mk({"https://example.org/big": "x" * 5000})
        with self.assertRaises(es.FetchError):
            f.get("https://example.org/big", max_bytes=1000)
        self.assertEqual(len(f.get("https://example.org/big")), 5000)

    def test_deadline(self):
        f = self.mk({"https://example.org/a": "ok"}, deadline=1)
        with self.assertRaises(es.FetchError):
            f.get("https://example.org/a")
        self.assertEqual(f.transport.calls, [])


class TestT7DryRunPlan(unittest.TestCase):
    """T7: a dry run over the change limit still shows its plan."""

    def test_plan_shown(self):
        env = Env(max_initial_import=1)
        rc, c = env.run(dry_run=True)
        self.assertEqual(rc, 1)
        self.assertIn("WOULD ADD", env.out)
        self.assertTrue(any("too_many_changes" in t for t in env.levels("warn")))
        self.assertEqual(env.dav.items, {})


class _Quiet(http.server.BaseHTTPRequestHandler):
    hits = []

    def do_GET(self):
        _Quiet.hits.append(self.path)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"inside")

    def log_message(self, *a):
        pass


class TestT8Rebinding(unittest.TestCase):
    """T8: the address actually connected to is checked, not only the first DNS answer."""

    @classmethod
    def setUpClass(cls):
        cls.srv = http.server.HTTPServer(("127.0.0.1", 0), _Quiet)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.url = "http://127.0.0.1:%d/page" % cls.srv.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def test_rebinding_refused_at_connect(self):
        _Quiet.hits.clear()
        f = es.Fetcher(tempfile.mkdtemp(dir=BASE.name), "towncal/test", sleep=lambda s: None,
                       resolver=lambda host: ["93.184.216.34"])         # lies: public first
        with self.assertRaises(es.FetchError):
            f.get(self.url)
        self.assertEqual(_Quiet.hits, [])

    def test_allowed_private_host_connects(self):
        _Quiet.hits.clear()
        f = es.Fetcher(tempfile.mkdtemp(dir=BASE.name), "towncal/test", sleep=lambda s: None,
                       allow_private=["127.0.0.1"])
        self.assertEqual(f.get(self.url), "inside")

    def test_nat64(self):
        self.assertFalse(es.public_address("64:ff9b::7f00:1"))
        self.assertFalse(es.public_address("64:ff9b::a00:1"))
        self.assertTrue(es.public_address("64:ff9b::5db8:d822"))


class TestT9ForeignHref(unittest.TestCase):
    """T9: an entry under a foreign href is never written and does not abort the run."""

    def test_foreign_href_skipped(self):
        env = Env()
        env.run()
        old = next(h for h, (e, t) in env.dav.items.items() if "Holiday Festival" in t and "20261212" in t)
        etag, text = env.dav.items.pop(old)
        text = re.sub(r"X-EVENT-SYNC-HASH:\S+", "X-EVENT-SYNC-HASH:stale", text)
        env.dav.items[COLL + "made-by-another-client.ics"] = (etag, text)
        rc, c = env.run()
        self.assertEqual(env.dav.items[COLL + "made-by-another-client.ics"], (etag, text))
        self.assertTrue(any("foreign_href" in t for t in env.levels("warn")), env.lines)


class TestT10CaldavUrl(unittest.TestCase):
    """T10: caldav_url must be http(s); a password over plain http only to a loopback host."""

    def load(self, url, extra=""):
        fd, p = tempfile.mkstemp(suffix=".toml", dir=BASE.name)
        with os.fdopen(fd, "w") as f:
            f.write('[global]\ncaldav_url = "%s"\ncaldav_user = "u"\npassword_file = "p"\n'
                    'state_dir = "s"\nuser_agent = "ua"\n%s\n[[calendar]]\nname = "c"\n'
                    'timezone = "America/New_York"\ncollection = "/u/c/"\ndisplay_name = "C"\n' % (url, extra))
        return es.load_config(p)

    def test_urls(self):
        for bad in ("file:///etc", "ftp://h/", "http://cal.example.org", "http:///x"):
            with self.assertRaises(ValueError, msg=bad):
                self.load(bad)
        for ok in ("https://cal.example.org", "http://127.0.0.1:5232", "http://localhost:5232",
                   "http://[::1]:5232"):
            self.load(ok)
        self.load("http://cal.example.org", "allow_insecure_caldav = true")


class TestT11TribeShapes(unittest.TestCase):
    """T11: tribe ids and categories of an unexpected shape cannot inject keys or crash the source."""

    def test_shapes(self):
        pages = base_web()
        bad = tribe_event("7 fake:999", "Bad Id Fair", "2026-12-20 10:00:00", "2026-12-20 12:00:00")
        strcat = tribe_event(55, "String Category Fair", "2026-12-21 10:00:00", "2026-12-21 12:00:00")
        strcat["categories"] = ["Music", {"name": "Fair"}]
        good = tribe_event(56, "Good Fair", "2026-12-22 10:00:00", "2026-12-22 12:00:00")
        pages["CHAMBER"] = tribe([bad, strcat, good])
        env = Env(pages)
        env.run()
        self.assertFalse(any("bug:" in t for _l, t in env.lines), env.lines)
        allkeys = " ".join(keys_of(env))
        self.assertNotIn("fake:999", allkeys)
        titles = {s[1] for s in env.dav.summaries()}
        self.assertIn("String Category Fair", titles)
        self.assertIn("Good Fair", titles)


class TestT13HttpExceptions(unittest.TestCase):
    """T13: http.client errors become FetchError / DavError."""

    def test_fetch(self):
        class Op:
            def open(self, req, timeout):
                raise http.client.IncompleteRead(b"x")
        with self.assertRaises(es.FetchError):
            es.urllib_transport("https://example.org/", {}, 5, Op())

    def test_dav(self):
        with mock.patch("urllib.request.urlopen", side_effect=http.client.BadStatusLine("x")):
            with self.assertRaises(es.DavError):
                es.http_transport("GET", "http://127.0.0.1:1/", {}, None, 5)


class TestT14CachePrune(unittest.TestCase):
    """T14: old cache entries are removed."""

    def test_prune(self):
        d = tempfile.mkdtemp(dir=BASE.name)
        f = es.Fetcher(d, "ua", transport=Web({}), sleep=lambda s: None)
        old = time.time() - 90 * 86400
        for name in ("a.meta", "a.body", "b.body"):
            open(os.path.join(d, name), "w").close()
            os.utime(os.path.join(d, name), (old, old))
        for name in ("c.meta", "c.body"):
            open(os.path.join(d, name), "w").close()
        self.assertEqual(f.prune(30), 3)
        self.assertEqual(sorted(os.listdir(d)), ["c.body", "c.meta"])


class TestT15Robots(unittest.TestCase):
    """T15: robots.txt 4xx means no rules (RFC 9309); 5xx still stops."""

    def mk(self, status):
        def tr(url, headers, timeout):
            if url.endswith("/robots.txt"):
                return status, {}, b""
            return 200, {}, b"page"
        return es.Fetcher(tempfile.mkdtemp(dir=BASE.name), "ua", transport=tr, sleep=lambda s: None,
                          clock=Clock())

    def test_codes(self):
        for st in (401, 403, 404, 410):
            self.assertEqual(self.mk(st).get("https://example.org/x"), "page", st)
        with self.assertRaises(es.FetchError):
            self.mk(500).get("https://example.org/x")


class TestT16TimeRanges(unittest.TestCase):
    """T16: ages, grades and dates are not read as time ranges."""

    def test_not_times(self):
        for t in ("Ages 3 - 5 pm", "June 3 - 5 pm", "Grades 6 to 8 p.m.", "ages 2-4pm", "Dec 3-5pm"):
            self.assertEqual(es.find_time_ranges(t), [], t)
        self.assertEqual(es.find_time_ranges("Open 3 - 5 pm"), [(dt.time(15), dt.time(17))])
        self.assertEqual(es.find_time_ranges("12-6pm"), [(dt.time(12), dt.time(18))])


class TestT17LogEscaping(unittest.TestCase):
    """T17: titles and URLs in log lines cannot carry control characters or forge lines."""

    def test_escaped(self):
        log = es.Logger(True, quiet=True)
        log("info", "title=[a\x1b[31mb\nlevel=crit c\u2028d]")
        _lv, text = log.lines[-1]
        for ch in "\x1b\n\u2028":
            self.assertNotIn(ch, text)


class TestT19CivicPlusOngoing(unittest.TestCase):
    """T19: a timed CivicPlus event over several days that started in the past is kept."""

    def test_ongoing(self):
        pages = base_web()
        pages["TOWN-12-2026"] = cp_page({25: [cp_li(
            390, "Holiday Art Show", "December 5, 2026, 10:00 AM - December 12, 2026, 4:00 PM")]})
        env = Env(pages)
        env.run()
        days = {s[0][:8] for s in env.dav.summaries() if s[1] == "Holiday Art Show"}
        self.assertIn("20261210", days)
        self.assertNotIn("20261205", days)


if __name__ == "__main__":
    unittest.main()
