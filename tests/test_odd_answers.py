# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 philymaniz
"""Answers that look like good ones and are not: a page cut off without a word, a maintenance page with
status 200, a packed answer, one that is far too long; and a clock that was wrong.

Run:  python3 -m unittest discover -s tests
"""
import contextlib
import gzip
import io
import json
import os
import tempfile
import time
import types
import unittest
import zlib
from unittest import mock

from test_faults import A, B, C, FEED, MAINTENANCE, SITE, RawServer, run, sources, world
from test_ics_feed import feed, game, source
from test_towncal import BASE, Env, cp_li, cp_page, es, ld_page, sitemap

URL = SITE + "p"
PAGE = "<!DOCTYPE html>\n<html><body>%s</body></html>"


class Page:
    """A fetcher with a fake clock and a site of one page: what the next requests get, and how they asked."""

    def __init__(self, robots=(404, {}, b"")):
        self.clock, self.asked, self.answers, self.robots, self.slept = [1e9], [], [], robots, []
        self.f = es.Fetcher(tempfile.mkdtemp(dir=BASE.name), "ua", transport=self.site,
                            sleep=lambda s: self.slept.append(s) if s >= 5 else None,      # not min_delay
                            clock=lambda: self.clock[0])

    def site(self, url, headers, timeout):
        if url.endswith("/robots.txt"):
            if isinstance(self.robots, Exception):
                raise self.robots
            return self.robots
        self.asked.append(headers.get("If-None-Match"))
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        rh, body = answer if isinstance(answer, tuple) else ({}, answer)
        if asked := headers.get("If-None-Match"):
            if asked == rh.get("etag"):
                return 304, {}, b""
        return rh.get("status", 200), rh, body.encode() if isinstance(body, str) else body

    def get(self, *answers, hours=1, **kw):
        """One run of the source: the text or the error, and the number of requests."""
        self.clock[0] += hours * 3600
        self.answers, n = list(answers), len(self.asked)
        try:
            return self.f.get(URL, **kw), len(self.asked) - n
        except es.FetchError as e:
            return e, len(self.asked) - n


class TestPageCutOff(unittest.TestCase):
    """An HTML page without its </html> from a server that names no length and sends no chunks."""
    WHOLE = PAGE % "<p>one</p><p>two</p>"
    CUT = WHOLE[:45]

    def test_it_is_asked_for_again(self):
        p = Page()
        self.assertEqual(p.get(self.CUT, self.WHOLE), (self.WHOLE, 2))
        self.assertEqual(p.slept, [5])
        err, n = p.get(self.CUT)
        self.assertIn("ended before its </html>", str(err))
        self.assertEqual((n, err.status, p.slept), (2, None, [5, 5]))
        self.assertEqual(p.f.last_copy(URL), self.WHOLE)
        self.assertEqual([p.get(self.CUT)[1], p.slept], [1, [5, 5]])               # known: once, without a wait
        self.assertEqual(p.get(self.WHOLE), (self.WHOLE, 1))

    def test_it_costs_no_more_than_a_good_page(self):
        """Requests and seconds of waiting over 12 days of a run every hour, for a page that is read every
        12 or 72 hours: what the page cost before it lost the tag, and one second try."""
        for age in (12, 72):
            cost = []
            for later in (self.WHOLE, self.CUT):
                p, told = Page(), []
                for hour in range(12 * 24):
                    r, _n = p.get(self.WHOLE if hour < 48 else later, max_age=age * 3600)
                    if hour < 200:               # a week after the last whole one it is believed
                        told += [r.told] if isinstance(r, es.FetchError) else []
                        self.assertEqual(p.f.last_copy(URL), self.WHOLE)
                self.assertEqual(r, later)
                self.assertEqual(told.count(False), int(later == self.CUT))
                cost.append((len(p.asked), sum(p.slept)))
            self.assertEqual(cost, [(12 * 24 // age, 0), (12 * 24 // age + 1, 5)])

    def test_every_page_of_a_site(self):
        """The site changed the template of some: the second page is not asked for twice to find that out."""
        def page(name, day):
            return PAGE % ld_page(name, "2026-12-%dT19:00:00-05:00" % day, None).replace("<html>", "").replace("</html>", "")

        pages = [("e/one", page("Concert", 10)), ("e/two", page("Lecture", 14)), ("e/three", page("Market", 20))]
        e = world("jsonld_sitemap", {"sitemap_url": SITE + "sitemap.xml"},
                  [("sitemap.xml", sitemap([(SITE + part, "2026-12-01") for part, _body in pages])), *pages])
        before, asked, slept, site, real = dict(e.dav.items), [], [], e.web, es.Fetcher

        def web(url, headers, timeout):
            asked.append(url)
            return site(url, headers, timeout)

        def fetcher(*a, **kw):
            return real(*a, **dict(kw, sleep=slept.append))

        e.web = web
        for part in ("e/one", "e/two"):
            site.faults[part] = dict(pages)[part][:-len("</body></html>")]
        cost, said = [], 0
        with mock.patch.object(es, "Fetcher", fetcher):
            for _n in range(28):                 # 7 days
                asked.clear()
                slept.clear()
                rc, c = run(e, advance_h=6)
                self.assertEqual((rc, c["deleted"], e.dav.items), (0, 0, before), e.lines)
                cost.append((sum("/e/one" in u or "/e/two" in u for u in asked), sum(s >= 5 for s in slept)))
                said += sum("page_unavailable" in t for t in e.levels("info"))
        self.assertEqual((cost[:4], sum(n for n, _s in cost), sum(s for _n, s in cost)), ([(3, 1), (0, 0), (2, 0), (0, 0)], 29, 1))
        self.assertEqual(said, 2)

    def test_it_is_not_believed_sooner(self):
        """A week without a run, one cut answer: that is not the site's new way yet, a second one is."""
        p = Page()
        p.get(self.WHOLE)
        self.assertEqual(p.get(self.CUT)[1], 2)
        self.assertEqual(p.get(self.CUT, self.WHOLE, hours=200), (self.WHOLE, 2))
        # two tries that fail in another way before it
        for answers in ((OSError, OSError, self.CUT), (self.CUT, OSError, self.CUT)):
            p = Page()
            p.get(self.WHOLE)
            self.assertEqual(p.get(*(es.FetchError("network: x") if a is OSError else a for a in answers))[1], 3)
            self.assertEqual(p.get(self.CUT)[1], 1)
            self.assertEqual(p.f.last_copy(URL), self.WHOLE)

    def test_an_old_note_does_not_come_back(self):
        """Cut in three runs, whole again; then the source cannot use its answers and forgets them: the next
        answer without the tag gets its second try like the first one ever."""
        for headers in ({}, {"etag": '"1"'}):        # the last whole one in full, or "not modified"
            p, whole = Page(), (headers, self.WHOLE)
            p.get(whole)
            for _n in range(3):
                p.get(self.CUT)
            p.f.used.clear()                         # the next run
            self.assertEqual(p.get(whole), (self.WHOLE, 1))
            p.f.forget()
            self.assertEqual(p.get(self.CUT, self.WHOLE), (self.WHOLE, 2))
            self.assertEqual(p.f.last_copy(URL), self.WHOLE)

    def test_a_damaged_note(self):
        """Counts as not there."""
        for beside, field in (("\nbig", "cut"), ("\nfail", "fails")):
            p = Page()
            p.get(self.WHOLE)
            p.f._save(URL + beside, {"fetched": 2e9, "why": "x", field: "three"}, b"")
            self.assertEqual(p.get(self.CUT, self.WHOLE, back_off=True), (self.WHOLE, 2))

    def test_a_site_that_never_writes_the_tag(self):
        """Taken when it came so twice; from then on asked for once, like any other page."""
        p = Page()
        self.assertEqual([p.get(self.CUT), p.get(self.CUT + "x"), p.get(self.CUT)],
                         [(self.CUT, 2), (self.CUT + "x", 1), (self.CUT, 1)])

    def test_a_site_that_stops_writing_the_tag(self):
        p = Page()
        p.get(self.WHOLE)
        self.assertIsInstance(p.get(self.CUT, hours=100)[0], es.FetchError)
        self.assertEqual(p.get(self.CUT, hours=100), (self.CUT, 2))                # over a week after the last whole one
        self.assertEqual(p.get(self.CUT), (self.CUT, 1))

    def test_what_is_not_looked_at(self):
        for answer in (({"content-length": "45"}, self.CUT), ({"transfer-encoding": "chunked"}, self.CUT), ({}, "<p>a part"),
                       ({}, '{"html": "<b>"}'), ({}, "<?xml version='1.0'?><rss></rss>")):
            p = Page()
            p.get(self.WHOLE)
            self.assertEqual(p.get(answer), (answer[1], 1))
        p = Page()
        p.f.min_age = 3600                       # discover asks no address twice
        self.assertEqual(p.get(self.CUT), (self.CUT, 1))
        p = Page(robots=(200, {}, self.CUT.encode()))    # a robots.txt that is a page
        self.assertEqual((p.get(self.WHOLE), p.f.stats["requests"]), ((self.WHOLE, 1), 2))

    def test_over_a_socket(self):
        srv = RawServer(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n\r\n" + self.CUT.encode())
        self.addCleanup(srv.sock.close)
        f = es.Fetcher(tempfile.mkdtemp(dir=BASE.name), "ua", min_delay=0, allow_private=["127.0.0.1"], sleep=lambda s: None)
        self.assertEqual((f.get(srv.url), srv.asked), (self.CUT, 2))

    def test_no_event_is_deleted(self):
        """A mirror calendar; every page of every HTML type is cut at many places."""
        def whole(body):
            return PAGE % body.replace("<html>", "").replace("</html>", "")

        for typ in ("civicplus_calendar", "jsonld_sitemap", "jsonld_page", "iqm2", "assabet"):
            keys, pages = sources()[typ]
            pages = [(part, body if "sitemap" in part else whole(body)) for part, body in pages]
            for part, body in pages:
                if "sitemap" in part:
                    continue
                e = world(typ, {**keys, "page_max_age_hours": 0}, pages)
                before = dict(e.dav.items)
                for n in range(20, len(body) - 8, max(1, len(body) // 25)):
                    e.web.faults[part] = body[:n]
                    run(e, force=True)
                    self.assertEqual(e.dav.items, before, "%s, %s cut at %d\n%s" % (typ, part, n, e.lines))
                e.web.faults.clear()
                rc, _c = run(e, advance_h=30)
                self.assertEqual((rc, e.dav.items), (0, before), e.lines)


class TestPageThatFails(unittest.TestCase):
    """One page of many that cannot be read, for good or for a while. Its source counts as read, so the page
    itself has to back off."""
    SHORT = es.FetchError("network: the answer ended after 10 of 20 bytes")
    FAULTS = (500, SHORT, 403, es.FetchError("network: timed out"))

    def runs(self, fault, n=32, hours=6, first=0, **keys):
        """(requests for the page and seconds of waiting for a second try, by run; page_unavailable lines) of n
        runs of a sitemap source in which the page e/one has the fault from run first on; None: a good page."""
        cfg, pages = sources()["jsonld_sitemap"]
        e = world("jsonld_sitemap", {**cfg, **keys}, pages)
        before, asked, slept, site, real = dict(e.dav.items), [], [], e.web, es.Fetcher

        def web(url, headers, timeout):
            asked.append(url)
            return site(url, headers, timeout)

        cost, said = [], 0
        e.web = web
        with mock.patch.object(es, "Fetcher", lambda *a, **kw: real(*a, **dict(kw, sleep=slept.append))):
            for k in range(n):
                if fault is not None and k == first:
                    site.faults["e/one"] = fault
                asked.clear()
                slept.clear()
                rc, c = run(e, advance_h=hours)
                self.assertEqual((rc, c["sources_failed"]), (0, 0), e.lines)
                if fault != 404:
                    self.assertEqual((c["deleted"], e.dav.items), (0, before), e.lines)
                cost.append((sum("/e/one" in u for u in asked), sum(s for s in slept if s >= 5)))
                said += sum("page_unavailable" in t for t in e.levels("info"))
        return cost, said

    def total(self, cost):
        return tuple(map(sum, zip(*cost)))

    def test_it_costs_no_more_than_a_good_page(self):
        """Eight days, a run every 6 hours: three tries in the first run, then one after 1, 2, 4 ... 24 hours."""
        self.assertEqual(self.total(self.runs(None)[0]), (16, 0))
        for fault in self.FAULTS:
            cost, said = self.runs(fault)
            first = (1, 0) if fault == 403 else (3, 35)            # it answered: a second try in the same run says the same
            self.assertEqual([k for k, (n, _s) in enumerate(cost) if n], [0, 1, 2, 3, 5, 8, 12, 16, 20, 24, 28], fault)
            self.assertEqual((cost[0], set(cost[1:]), said), (first, {(1, 0), (0, 0)}, 2), fault)
            self.assertLessEqual(self.total(cost)[0], 16)

    def test_a_run_that_starts_a_little_early(self):
        p = Page()
        self.assertEqual([p.get(self.SHORT, hours=h, back_off=True)[1] for h in (1, 0.9, 0.03, 1.9, 0.03)], [3, 0, 1, 0, 1])

    def test_a_page_that_is_read_less_often(self):
        """Every 72 hours: the waiting goes on to that."""
        cost, _said = self.runs(500, n=60, hours=24, page_max_age_hours=72)
        self.assertEqual([k for k, (n, _s) in enumerate(cost) if n][-6:], [42, 45, 48, 51, 54, 57])

    def test_a_page_that_is_gone_is_looked_at_in_every_run(self):
        """404 takes the event away, so the page must not be missed when it is back: once per run, no waiting."""
        self.assertEqual(self.total(self.runs(404)[0]), (32, 0))
        for status in (404, 410):
            p = Page()
            p.get("x")
            asked = [p.get(({"status": status}, ""), back_off=True) for _n in range(5)]
            self.assertEqual([(n, e.status) for e, n in asked], [(1, status)] * 5)
            self.assertEqual(p.get("y", back_off=True), ("y", 1))

    def test_a_page_that_only_adds_text_waits_when_it_is_gone(self):
        """No delete hangs on it (gone_waits). It stays "gone" while it waits, so that its old text does not come and go."""
        for status in (404, 410):
            p = Page()
            p.get("x")
            asked = [p.get(({"status": status}, ""), back_off=True, gone_waits=True) for _n in range(32)]
            self.assertEqual({e.status for e, _n in asked}, {status})
            self.assertEqual([k for k, (_e, n) in enumerate(asked) if n], [0, 1, 3, 7, 15, 31])
            self.assertEqual(sum(not e.told for e, _n in asked), 1)
            late = next(n for n in range(1, 40) if p.get("y", back_off=True, gone_waits=True)[0] == "y")
            self.assertLessEqual(late, 24)
            self.assertEqual(p.get(({"status": status}, ""), back_off=True, gone_waits=True)[1], 1)       # from the beginning
            self.assertEqual(p.get("z", back_off=True, gone_waits=True), ("z", 1))

    def test_gone_after_another_fault_and_back(self):
        """What the page answered last is what it is while it waits."""
        p = Page()
        p.get("x")
        for fault, status in ((self.SHORT, None), (({"status": 404}, ""), 404), (self.SHORT, None)):
            while not (got := p.get(fault, back_off=True, gone_waits=True))[1]:
                pass
            self.assertEqual(got[0].status, status)
            err, n = p.get(fault, hours=0.01, back_off=True, gone_waits=True)
            self.assertEqual((err.status, n), (status, 0))

    def test_a_page_that_comes_back(self):
        """It is read by itself, after no longer than the fault has lasted and one run, and never over a day later;
        the next fault begins at the beginning."""
        for lasted in (1, 2, 5, 9, 30, 100, 300):
            p = Page()
            p.get("old", max_age=12 * 3600)
            p.clock[0] += 12 * 3600                  # so the copy is not what is read below
            for _n in range(lasted):
                p.get(self.SHORT, max_age=0, back_off=True)
            self.assertEqual(p.f.last_copy(URL), "old")
            late = next(n for n in range(1, 99) if p.get("new", max_age=12 * 3600, back_off=True)[0] == "new")
            self.assertLessEqual(late, min(lasted + 1, 24), lasted)
            self.assertEqual(p.get("new", hours=1, max_age=12 * 3600, back_off=True), ("new", 0))
            p.slept.clear()
            self.assertEqual((p.get(self.SHORT, hours=12, back_off=True)[1], p.slept), (3, [5, 10, 20]))

    def test_a_newer_date_in_the_sitemap_asks_at_once(self):
        p = Page()
        for _n in range(20):
            p.get(self.SHORT, back_off=True)
        self.assertEqual(p.get("new", back_off=True)[1], 0)
        self.assertEqual(p.get("new", hours=0, stale_before=p.clock[0], back_off=True), ("new", 1))

    def test_an_answer_ends_the_count(self):
        """Also one that cannot be taken: then the page did come."""
        p = Page()
        p.get(TestPageCutOff.WHOLE)
        for _n in range(20):
            p.get(self.SHORT, back_off=True)
        p.get(TestPageCutOff.CUT, hours=24, back_off=True)
        self.assertEqual(p.get(self.SHORT, back_off=True)[1], 3)
        # one try for a page that failed before, but a cut one gets its second
        self.assertEqual(p.get(self.SHORT, back_off=True)[1], 1)
        self.assertEqual(p.get(TestPageCutOff.CUT, hours=200, back_off=True), (TestPageCutOff.CUT, 2))

    def test_forgotten_with_the_copy(self):
        p = Page()
        p.get(self.SHORT, back_off=True)
        p.f.used.clear()
        p.get("x", back_off=True)
        p.f.forget()
        self.assertEqual(p.get(self.SHORT, "x", hours=0, back_off=True), ("x", 2))

    def test_a_request_to_wait_is_not_counted(self):
        p = Page()
        self.assertEqual([p.get(({"status": 429}, ""), hours=2, back_off=True)[1] for _n in range(4)], [1] * 4)

    def test_what_a_source_reads_as_a_whole(self):
        """The source backs off; the page does not wait on top of that, also when it is a page of another source."""
        p = Page()
        self.assertEqual([p.get(self.SHORT, back_off=True)[1] for _n in range(4)], [3, 1, 0, 1])
        self.assertEqual([p.get(self.SHORT)[1] for _n in range(4)], [3] * 4)
        self.assertEqual(p.get("x"), ("x", 1))

    def test_the_deletes_wait_all_the_time(self):
        """A page that never could be read may list the event that left the sitemap: also in the runs that do not
        ask for it. When it is read the deletes go on."""
        cfg, pages = sources()["jsonld_sitemap"]
        for fault in self.FAULTS:
            e = world("jsonld_sitemap", cfg, pages)
            before, asked, site = set(e.dav.items), [], e.web
            site.pages[0][1] = sitemap([(SITE + "e/one", "2026-12-01"), (SITE + "e/three", "2026-12-01")])
            site.pages.append(["e/three", ld_page("Market", "2026-12-20T19:00:00-05:00", None)])
            site.faults["e/three"] = fault

            def web(url, headers, timeout):
                asked.append(url)
                return site(url, headers, timeout)

            e.web = web
            for _n in range(32):
                rc, c = run(e, advance_h=6)
                self.assertEqual((rc, c["deleted"], set(e.dav.items)), (0, 0, before), e.lines)
                self.assertTrue(any("mirror_delete_held" in t and "could not be read" in t for t in e.levels("info")), e.lines)
            self.assertLess(sum("e/three" in u for u in asked), 16)
            del site.faults["e/three"]
            done = [run(e, advance_h=6)[1] for _n in range(5)]
            self.assertEqual((sum(c["added"] for c in done), sum(c["deleted"] for c in done), len(e.dav.items)), (1, 1, 2))


class TestForcedRun(unittest.TestCase):
    """run --force asks the site now, also for the pages that wait: once each, and it deletes nothing sooner."""
    SHORT = TestPageThatFails.SHORT

    def site_down(self, runs=8, names=("one", "two"), **keys):
        """A mirror calendar on a sitemap after so many runs, 6 hours apart, in which every event page failed;
        and the list of the event pages asked for since."""
        pages = [["sitemap.xml", sitemap([(SITE + "e/" + n, "2026-12-01") for n in names])]]
        pages += [["e/" + n, ld_page("Event " + n, "2026-12-%dT19:00:00-05:00" % (10 + i), None)] for i, n in enumerate(names)]
        e = world("jsonld_sitemap", {"sitemap_url": SITE + "sitemap.xml", **keys}, pages)
        site, asked = e.web, []

        def web(url, headers, timeout):
            asked.extend([url] if "/e/" in url else [])
            return site(url, headers, timeout)

        e.web = web
        site.faults.update({"e/" + n: 500 for n in names})
        for _n in range(runs):
            run(e)
        asked.clear()
        return e, site, asked

    def test_after_an_outage(self):
        """The site is back: one forced run reads every page and the calendar is right, an hour after the last run."""
        e, site, asked = self.site_down()
        site.faults.clear()
        site.pages[1][1] = site.pages[1][1].replace("Event one", "Event one moved")
        rc, c = run(e, advance_h=1, force=True)
        self.assertEqual((rc, c["sources_failed"], c["updated"], c["deleted"]), (0, 0, 1, 0), e.lines)
        self.assertEqual(sorted(asked), [SITE + "e/one", SITE + "e/two"])
        self.assertIn("Event one moved", str(e.dav.items))

    def test_while_it_lasts(self):
        """One try for each page, and nothing changes in the calendar."""
        e, _site, asked = self.site_down()
        before = dict(e.dav.items)
        for n in range(1, 4):
            rc, c = run(e, advance_h=1, force=True)
            self.assertEqual((c["sources_failed"], c["deleted"], e.dav.items), (1, 0, before), e.lines)
            self.assertEqual(sorted(asked), sorted([SITE + "e/one", SITE + "e/two"] * n))

    def test_from_the_command_line(self):
        tmp = tempfile.mkdtemp(dir=BASE.name)
        asked, down = [], [True]
        pages = {SITE + "e/one": ld_page("Concert", "2026-12-10T19:00:00-05:00", None),
                 SITE + "sitemap.xml": sitemap([(SITE + "e/one", "2026-12-01")])}

        def web(url, headers, timeout):
            if "/e/" in url:
                asked.append(url)
                if down[0]:
                    return 403, {}, b""
            return (200, {}, pages[url].encode()) if url in pages else (404, {}, b"")

        with open(tmp + "/c.toml", "w") as f:
            f.write('[global]\nstate_dir = %s\nmin_delay = 0\n[[calendar]]\nname = "c"\nfile = %s\ndisplay_name = "C"\n'
                    'timezone = "America/New_York"\nhorizon_days = 3000\npast_days = 3660\n[[calendar.source]]\nid = "s"\n'
                    'name = "S"\ntype = "jsonld_sitemap"\nsitemap_url = "%ssitemap.xml"\n' % (
                        json.dumps(tmp + "/state"), json.dumps(tmp + "/c.ics"), SITE))
        for argv, n in ((["run"], 1), (["run"], 0), (["run", "--force"], 1)):
            if "--force" in argv:
                down[0] = False
            asked.clear()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                es.main(["--config", tmp + "/c.toml", *argv], transport=web, environ={}, log_handlers=[])
            self.assertEqual(len(asked), n, argv)
        with open(tmp + "/c.ics") as f:
            self.assertIn("Concert", f.read())

    def forced(self, p, *answers, hours=1):
        """One forced run that asks for the page twice."""
        p.f.forced_at = p.clock[0] + hours * 3600
        first = p.get(*answers, hours=hours, back_off=True)
        again = p.get(*answers, hours=0, back_off=True)
        p.f.forced_at = 0
        return first, again

    def test_one_try_and_no_longer_wait(self):
        """However often it is forced in a short time: one request per run, and the wait stays as long as it was."""
        p = Page()
        for _n in range(3):                              # it waits 2 hours now
            p.get(self.SHORT, back_off=True)
        p.slept.clear()
        for _n in range(6):
            first, again = self.forced(p, self.SHORT, hours=0.1)
            self.assertEqual((first[1], again[1], p.slept), (1, 0, []))
            self.assertRegex(str(again[0]), r"^not asked again before 20\d\d-\d\d-\d\d \d\d:\d\d: network: the answer ended")
            p.slept.clear()
        self.assertEqual([p.get("x", hours=h, back_off=True)[1] for h in (1, 1)], [0, 1])

    def test_a_wait_that_is_over_counts(self):
        p = Page()
        p.get(self.SHORT, back_off=True)
        self.forced(p, self.SHORT)                       # due by itself: the second failure
        self.assertEqual([p.get(self.SHORT, back_off=True)[1] for _n in range(2)], [0, 1])

    def test_a_site_that_asks_to_wait_is_not_asked(self):
        p = Page()
        p.get(self.SHORT, back_off=True)
        p.f.hosts[URL.split("/")[2]] = {"blocked_until": p.clock[0] + 9000}
        (err, n), _again = self.forced(p, "x", hours=0.1)
        self.assertEqual(n, 0)
        self.assertIn("asked us to wait", str(err))

    def test_gone_is_not_believed_sooner(self):
        """Three of five pages fail for 36 hours and are then gone. Their entries are deleted in the same run with
        and without a forced run in the time the pages wait."""
        ended = []
        for forced in (None, 0, 1):
            e, site, asked = self.site_down(runs=0, names=("one", "two", "three", "four", "five"))
            gone = ["e/one", "e/two", "e/three"]
            site.faults = dict.fromkeys(gone, 500)
            for _n in range(6):
                run(e)
            before = dict(e.dav.items)
            site.faults = dict.fromkeys(gone, 404)
            for n in range(40):
                asked.clear()
                c = run(e, force=n == forced)[1]
                if n == forced:
                    self.assertEqual((c["deleted"], e.dav.items, [asked.count(SITE + g) for g in gone]), (0, before, [1, 1, 1]), e.lines)
                if c["deleted"]:
                    break
            ended.append((n, c["deleted"], len(e.dav.items)))
        self.assertEqual(ended, [ended[0]] * 3)
        self.assertEqual(ended[0][1:], (3, 2))

    def test_gone_without_a_copy_holds_the_deletes(self):
        """The page that never could be read answers 404 in a forced run while it waits: still not read."""
        e, site, _asked = self.site_down(runs=0)
        site.faults.clear()
        before = set(e.dav.items)
        site.pages[0][1] = sitemap([(SITE + "e/one", "2026-12-01"), (SITE + "e/three", "2026-12-01")])
        site.pages.append(["e/three", ld_page("Market", "2026-12-20T19:00:00-05:00", None)])
        site.faults = {"e/three": 500}
        for _n in range(4):
            run(e)
        site.faults = {"e/three": 404}
        c = run(e, advance_h=1, force=True)[1]
        self.assertEqual((c["deleted"], set(e.dav.items)), (0, before), e.lines)
        self.assertTrue(any("mirror_delete_held" in t and "could not be read" in t for t in e.levels("info")), e.lines)


class TestAnotherPage(unittest.TestCase):
    """A maintenance page with status 200 in place of the detail page of an event."""
    KEYS = {"base_url": "https://town.example", "categories": {"25": "Events"}, "months_ahead": 0, "detail_max_age_hours": 72}
    LIST = ("month=12", cp_page({25: [cp_li(1, "Concert", "December 12, 2026, 3:00 PM - 8:00 PM")]}))

    @staticmethod
    def detail(text):
        return ('<html><h1>Concert</h1><div itemprop="description">%s</div><ul itemprop="documents"></ul><div>'
                '<span itemprop="address"><span itemprop="streetAddress">Bandstand<br>1 Main St</span></span></div></html>' % text)

    def world(self):
        e = world("civicplus_calendar", self.KEYS, [("EID=1", self.detail("Bring a chair.")), self.LIST])
        self.assertIn("Bring a chair.", str(e.dav.items))
        asked, site = [], e.web

        def web(url, headers, timeout):
            asked.append(url)
            return site(url, headers, timeout)

        e.web = web
        return e, site, lambda: sum("EID=1" in u for u in asked)

    def test_the_text_of_the_entry_stays(self):
        e, site, asked = self.world()
        before = dict(e.dav.items)
        site.faults["EID=1"] = MAINTENANCE
        said = []
        for n in range(5):
            rc, c = run(e, advance_h=73 if n == 0 else 6)
            self.assertEqual((rc, c["updated"], e.dav.items), (0, 0, before), e.lines)
            said.append(sum("page_unavailable" in t and "another page came" in t and "last copy is used" in t for t in e.levels("info")))
        self.assertEqual((asked(), said), (3, [1, 0, 0, 0, 0]))        # asked again after 12 hours, not in every run
        site.faults["EID=1"] = self.detail("Bring two chairs.")
        rc, c = run(e, advance_h=12)
        self.assertEqual((rc, c["updated"]), (0, 1), e.lines)
        self.assertIn("Bring two chairs.", str(e.dav.items))

    def test_the_first_time(self):
        """No copy yet: the entry has what the list says, and the page is read when it is there again."""
        e = world("civicplus_calendar", self.KEYS, [("EID=1", MAINTENANCE), self.LIST])
        self.assertIn("Concert", str(e.dav.items))
        e.web.pages[0][1] = self.detail("Bring a chair.")
        run(e, advance_h=6)
        self.assertIn("Bring a chair.", str(e.dav.items))

    def test_a_page_with_the_title_is_the_page(self):
        """The town took text and place out: they go."""
        e, site, _asked = self.world()
        site.faults["EID=1"] = "<html><h1>CONCERT</h1></html>"
        rc, c = run(e, advance_h=73)
        self.assertEqual((rc, c["updated"]), (0, 1), e.lines)
        self.assertNotIn("Bring a chair.", str(e.dav.items))

    def test_the_title_as_a_page_writes_it(self):
        for page in ("<html><h1>Bach &amp; Friends</h1></html>", "<html><h1>Bach\n   &#38;&nbsp;Friends</h1></html>",
                     "<html><h1><b>Bach</b> &amp; <i>FRIENDS</i></h1></html>"):
            self.assertTrue(es._is_event_page("Bach & Friends", page), page)
        self.assertFalse(es._is_event_page("Bach & Friends", MAINTENANCE))


class TestPacked(unittest.TestCase):
    """gzip or deflate although "Accept-Encoding: identity" was sent."""
    TEXT = feed(game(*A), game(*B)) + "\u00e9" * 50

    def test_it_is_unpacked(self):
        raw = self.TEXT.encode()
        bare = zlib.compressobj(wbits=-15)
        for rh, body in (({"content-encoding": "gzip"}, gzip.compress(raw)), ({}, gzip.compress(raw)),
                         ({"content-type": "application/gzip"}, gzip.compress(raw[:90]) + gzip.compress(raw[90:])),
                         ({"content-encoding": "gzip"}, gzip.compress(raw) + b"\0" * 9),
                         ({"content-encoding": "deflate"}, zlib.compress(raw)),
                         ({"content-encoding": "Deflate"}, bare.compress(raw) + bare.flush()),
                         ({"content-encoding": "gzip", "content-type": "text/calendar; charset=iso-8859-1"},
                          gzip.compress(self.TEXT.encode("latin-1"))),
                         *(({"content-encoding": label}, raw) for label in ("gzip", "deflate", "br", "zstd", "utf-8", "identity", ""))):
            p = Page()
            self.assertEqual(p.get((rh, body)), (self.TEXT, 1), rh)
            self.assertEqual(p.get("", max_age=9e9), (self.TEXT, 0))

    def test_half_of_it_is_asked_for_again(self):
        whole = gzip.compress(self.TEXT.encode())
        wrong = whole[:-6] + b"abcdef"                       # its own check sum says so
        for part in (whole[:60], whole[:-1], wrong, whole[:20]):
            p = Page()
            err, n = p.get(({"etag": '"1"'}, part))
            self.assertRegex(str(err), "packed answer (ended too early|is damaged)")
            self.assertEqual((n, p.f.last_copy(URL)), (3, None))
            self.assertEqual(p.get(whole), (self.TEXT, 1))
            self.assertEqual(p.get(part, whole), (self.TEXT, 2))

    def test_what_cannot_be_unpacked_is_an_error(self):
        for label in ("br", "zstd", "deflate"):
            err, n = Page().get(({"content-encoding": label}, b"\xff\x00 no text"))
            self.assertIn("packed (%s)" % label, str(err))
            self.assertEqual((n, err.status), (1, 200))

    def test_it_is_not_asked_for_more_often(self):
        """Packed, damaged, too slow: like a good page, and once when it is due again."""
        for answer, first in ((lambda: ({"content-encoding": "br"}, b"\x8b\x00\xff"), 1), (lambda: gzip.compress(b"x" * 99)[:-1], 3),
                              (lambda: es.FetchError("answer not finished after 300 s", 200), 1)):
            p = Page()
            p.get("good")
            asked = [p.get(answer(), hours=h, max_age=12 * 3600) for h in (13, 1, 10, 2)]
            self.assertEqual([n for _e, n in asked], [first, 0, 0, 1])
            self.assertEqual([e.told for e, _n in asked], [False, True, True, True])
            self.assertEqual(len({str(e) for e, _n in asked}), 1)
            self.assertEqual(p.f.last_copy(URL), "good")
            self.assertEqual(p.get("good again", hours=13, max_age=12 * 3600), ("good again", 1))

    def test_plain_text_behind_a_wrong_label(self):
        """Not UTF-8: read as without the label. Packed data is not text."""
        page = "<html><body>Caf\u00e9 \u2013 entr\u00e9e libre</body></html>"
        for label in ("br", "deflate", "gzip", "zstd", "compress"):
            for charset in ("windows-1252", "utf-16"):
                rh = {"content-type": "text/html; charset=%s" % charset, "content-encoding": label}
                self.assertEqual(Page().get((rh, page.encode(charset))), (page, 1), (label, charset))
        for text in ("BEGIN:VCALENDAR", "User-agent: *\nDisallow: /p\n", page * 50):
            bare = zlib.compressobj(wbits=-15)
            for body in (zlib.compress(text.encode()), zlib.compress(text.encode(), 0), bare.compress(text.encode()) + bare.flush()):
                self.assertEqual(es.unpack(body, "deflate"), text.encode())
        # brotli (stored), zstd and compress of a short text
        for body in (b"\x0b\x07\x80User-agent: *\n\x03", b"\x28\xb5\x2f\xfd\x20\x0eq\x00\x00User-agent: *\n",
                     b"\x1f\x9d\x90U\xe6\x94\x91\x23", bytes(range(0x80, 0xa0))):
            self.assertFalse(es.is_text(body), body)
        self.assertFalse(es.is_text(b"%PDF-1.7\n\x00\xe2\xe3"))       # begins like a text

    def test_many_small_parts(self):
        """The time grows with the size, and there is an end."""
        for part in (b"", b"x"):
            packed = gzip.compress(part, mtime=0)
            self.assertEqual(es.unpack(packed * 1000, ""), part * 1000)
            start = time.perf_counter()
            with self.assertRaisesRegex(es.FetchError, "in more than 1000 parts") as cm:
                es.unpack(packed * ((2 << 20) // len(packed)), "gzip")
            self.assertEqual(cm.exception.status, 200)
            self.assertLess(time.perf_counter() - start, 2)
        whole = os.urandom(1000) * 200               # parts longer than the pieces it goes in by
        self.assertEqual(es.unpack(gzip.compress(whole, 0) * 3, ""), whole * 3)

    def test_an_error_page_stays_one(self):
        """A 404 with a damaged packed body: the page is gone."""
        for rh, body in (({"content-encoding": "gzip"}, gzip.compress(b"x" * 99)[:-4]), ({"content-encoding": "br"}, b"\xff\x00")):
            err, n = Page().get((dict(rh, status=404), body))
            self.assertEqual((n, err.status), (1, 404))

    def test_a_small_answer_that_unpacks_to_a_giant(self):
        with mock.patch.object(es, "ANSWER_MAX_BYTES", 100_000):
            for bomb in (gzip.compress(b"x" * 5_000_000), gzip.compress(b"x" * 60_000) * 2):
                err, n = Page().get(({"content-encoding": "gzip"}, bomb))
                self.assertIn("answer over", str(err))
                self.assertEqual((n, err.size), (1, 100_001))
            self.assertEqual(len(Page().get(gzip.compress(b"x" * 100_000))[0]), 100_000)

    def test_the_rules_of_a_packed_robots_txt_count(self):
        err, n = Page(robots=(200, {"content-encoding": "gzip"}, gzip.compress(b"User-agent: *\nDisallow: /p\n"))).get("x")
        self.assertEqual((str(err), n), ("robots.txt disallows " + URL, 0))

    def test_a_robots_txt_that_cannot_be_read(self):
        """Never "no rules" by itself; the source's option says so, for every type; a rule that is read counts."""
        packed = (200, {"content-encoding": "br"}, b"\x8b\x0c\x80\xff\x03")
        for robots in (packed, es.answer_too_long(200, 1 << 30)):
            p = Page(robots=robots)
            err, n = p.get("x")
            self.assertRegex(str(err), "^robots.txt of .* unavailable .*: not fetching .robots_unavailable_ok = true in the source")
            self.assertEqual(n, 0)
            p.f.robots_unavailable_ok = True
            self.assertEqual(p.get("x"), ("x", 1))
        for status, option in ((429, True), (301, True), (500, False)):
            p = Page(robots=(status, {}, b""))
            p.f.robots_unavailable_ok = option
            err, n = p.get("x")
            self.assertEqual((n, "robots_unavailable_ok" in str(err)), (0, False))
        p = Page(robots=(200, {"content-encoding": "gzip"}, gzip.compress(b"User-agent: *\nDisallow: /p\n")))
        p.f.robots_unavailable_ok = True
        self.assertEqual(p.get("x")[1], 0)

    def test_a_packed_robots_txt_without_a_label(self):
        """Noise is not "no rules"; a text in an old character set is a text."""
        rules = "# caf\u00e9\nUser-agent: *\nDisallow: /p\n"
        noise = b"\x8b\x0c\x80\xff\x03" * 9
        p = Page(robots=(200, {}, noise))
        for _n in range(2):                          # also from the cache
            p.f.robots.clear()
            err, n = p.get("x")
            self.assertRegex(str(err), "unavailable .the answer is no text.: not fetching .robots_unavailable_ok = true")
            self.assertEqual(n, 0)
        p.f.robots_unavailable_ok = True
        self.assertEqual(p.get("x"), ("x", 1))
        for text in (rules, rules[2:]):
            self.assertIn("disallows", str(Page(robots=(200, {}, text.encode("latin-1"))).get("x")[0]))
        self.assertEqual(Page().get(({}, noise)), (es.decode_body(noise), 1))        # a page: its source judges it

    def test_the_last_rules_count_when_the_option_is_on(self):
        """A robots.txt that was read before and cannot be now: its rules, not "no rules"."""
        noise = b"\x8b\x0c\x80\xff\x03" * 9
        for fault in ((500, {}, b""), es.FetchError("network: timed out"), (200, {"content-encoding": "br"}, noise), (200, {}, noise)):
            p = Page(robots=(200, {}, b"User-agent: *\nDisallow: /p\n"))
            p.f.robots_unavailable_ok = True
            for robots in (p.robots, fault, fault):
                p.robots = robots
                p.f.robots.clear()                   # the next run
                err, n = p.get("x", hours=30)
                self.assertTrue(str(err).startswith("robots.txt disallows " + URL), err)
                self.assertEqual(n, 0)
                self.assertEqual("the rules of its copy from 20" in str(err), robots is fault, err)

    def test_noise_that_an_older_version_kept(self):
        """It is still no "no rules", also while that copy is fresh."""
        p = Page(robots=(500, {}, b""))
        p.f._save(SITE + "robots.txt", {"fetched": p.clock[0]}, b"\x8b\x0c\x80\xff\x03" * 9)
        err, n = p.get("x")
        self.assertEqual((n, "the answer is no text" in str(err)), (0, True), err)

    def test_the_option_is_for_one_source(self):
        """Two sources on one site: only the one that has the option is read."""
        ld = [("e/one", ld_page("Concert", "2026-12-10T19:00:00-05:00", None)), ("e/two", ld_page("Lecture", "2026-12-14T19:00:00-05:00", None))]
        srcs = [{"id": i, "name": i, "type": "jsonld_page", "page_url": SITE + part} for i, (part, _b) in zip("ab", ld)]
        srcs[0]["robots_unavailable_ok"] = True
        e = Env({SITE + part: body for part, body in ld}, filters={}, source=srcs)
        site = e.web
        e.web = lambda url, h, t: (200, {"content-encoding": "br"}, b"\x8b\x0c\x80\xff\x03") if url.endswith("robots.txt") else site(url, h, t)
        _rc, c = run(e)
        self.assertEqual((c["sources_failed"], c["added"]), (1, 1), e.lines)
        self.assertIn("Concert", str(e.dav.items))

    def test_a_calendar_is_filled(self):
        e = Env({FEED: gzip.compress(feed(game(*A), game(*B)).encode())}, filters={}, source=source())
        self.assertEqual((run(e)[0], len(e.dav.items)), (0, 2), e.lines)


    def test_a_sitemap_that_is_a_gz_file(self):
        keys, pages = sources()["jsonld_sitemap"]
        e = world("jsonld_sitemap", keys, [(part, body) for part, body in pages])
        before = dict(e.dav.items)
        e.web.pages[0][1] = gzip.compress(e.web.pages[0][1].encode())
        rc, c = run(e, advance_h=30)
        self.assertEqual((rc, c["unchanged"], e.dav.items), (0, 2, before), e.lines)


class TestFarTooLong(unittest.TestCase):
    """Over 16 MiB (here 100 kB): not asked for more often than another page, not in full when it has an ETag."""

    def setUp(self):
        patch = mock.patch.object(es, "ANSWER_MAX_BYTES", 100_000)
        patch.start()
        self.addCleanup(patch.stop)

    def test_it_is_remembered(self):
        for etag in ("", '"long"'):
            for limit in (None, 5000, 10**9):
                p = Page()
                long = es.answer_too_long(200, 200_000, {"etag": etag} if etag else {})
                p.get(({"etag": '"short"'}, "short"))
                asked = [p.get(long, hours=h, max_age=12 * 3600, max_bytes=limit) for h in (13, 1, 10)]
                self.assertEqual([n for _e, n in asked], [1, 0, 0])
                self.assertTrue(all("answer over" in str(e) for e, _n in asked))
                self.assertEqual([e.told for e, _n in asked], [False, True, True])
                self.assertEqual(p.f.last_copy(URL), "short")
                err, n = p.get(({"etag": '"long"'}, "never sent"), hours=13, max_age=12 * 3600, max_bytes=limit) if etag else (long, 1)
                self.assertEqual((str(err), n), (str(long), 1))
                self.assertEqual(p.get("short again", hours=13, max_age=12 * 3600, max_bytes=limit), ("short again", 1))
                self.assertEqual(p.asked[1:], ['"short"'] + (['"long"', '"long"'] if etag else ['"short"']))

    def test_a_copy_over_a_new_limit(self):
        """The copy in the cache is too long itself: said once a week, and no request more or less."""
        for headers in ({}, {"etag": '"long"'}):
            p = Page()
            kw = {"hours": 6, "max_age": 12 * 3600}
            answer = (headers, "x" * 5000)
            self.assertEqual(p.get(answer, **kw)[1], 1)
            asked = [p.get(answer, max_bytes=1000, **kw) for _n in range(40)]
            self.assertTrue(all("page too large: 5000 bytes > 1000" in str(e) for e, _n in asked))
            self.assertEqual([n for _e, n in asked], [0, 1] * 20)
            self.assertEqual([n for n, (e, _n) in enumerate(asked) if not e.told], [0, 28])
            self.assertEqual(p.get(answer, hours=0, max_age=12 * 3600, max_bytes=9000)[0], "x" * 5000)

    def test_a_copy_over_a_new_limit_after_another_fault(self):
        """That fault was said, this one was not; and a run without the network leaves the note of the fault."""
        p, whole = Page(), PAGE % ("x" * 5000)
        kw = {"hours": 1, "max_age": 12 * 3600}
        p.get(whole)
        self.assertEqual(p.get(whole[:4000], hours=13, max_age=12 * 3600)[1], 2)
        p.f.offline = True
        self.assertIn("page too large", str(p.get("", max_bytes=1000, **kw)[0]))
        p.f.offline = False
        err, n = p.get(whole, **kw)
        self.assertEqual(("ended before its </html>" in str(err), n), (True, 0))
        self.assertEqual(p.get(whole, hours=13, max_age=12 * 3600), (whole, 1))
        self.assertEqual([p.get(whole, max_bytes=1000, **kw)[0].told for _n in range(2)], [False, True])

    def test_then_another_reason(self):
        """A page that was too long and is now another page: the ETag of the long one says nothing any more."""
        p = Page()
        p.get(({"etag": '"short"'}, "short"))
        p.get(({"etag": '"long"'}, "x" * 200_000))
        err, _n = p.get(({"etag": '"long"'}, "x" * 200_000))
        self.assertIn("answer over", str(err))
        p.get(({"etag": '"other"'}, "maintenance"), wanted=lambda text: "short" in text)
        err, n = p.get(({"etag": '"long"'}, "maintenance"), wanted=lambda text: "short" in text)
        self.assertIn("another page", str(err))
        self.assertEqual((n, p.asked), (1, [None, '"short"', '"long"', '"long"', '"short"']))

    def test_over_a_socket(self):
        """The length is named: broken off before the first byte of the body."""
        for head in (b"Content-Length: 200000\r\n", b""):
            srv = RawServer(b"HTTP/1.1 200 OK\r\nETag: \"long\"\r\n" + head + b"\r\n" + b"x" * 200_000)
            self.addCleanup(srv.sock.close)
            f = es.Fetcher(tempfile.mkdtemp(dir=BASE.name), "ua", min_delay=0, allow_private=["127.0.0.1"], sleep=lambda s: None)
            for _n in range(3):
                with self.assertRaisesRegex(es.FetchError, "answer over"):
                    f.get(srv.url, max_age=3600)
            self.assertEqual(srv.asked, 1)
            note = f._load(srv.url + "\nbig")[0]
            self.assertEqual((note["etag"], note["size"] == 200_000), ('"long"', bool(head)))

    def test_a_length_that_is_no_number(self):
        srv = RawServer(b"HTTP/1.1 200 OK\r\nContent-Length: \xb2\r\n\r\nshort")
        self.addCleanup(srv.sock.close)
        f = es.Fetcher(tempfile.mkdtemp(dir=BASE.name), "ua", min_delay=0, allow_private=["127.0.0.1"], sleep=lambda s: None)
        self.assertEqual(f.get(srv.url), "short")

    def test_not_a_byte_is_read_when_the_length_says_it(self):
        def read1(_n):
            raise AssertionError("read")

        r = types.SimpleNamespace(headers={"Content-Length": "100001"}, chunked=False, status=200, read1=read1)
        with self.assertRaisesRegex(es.FetchError, "answer over"):
            es.read_answer(r)

    def test_a_page_of_a_site_is_named_once(self):
        keys, pages = sources()["jsonld_sitemap"]
        e = world("jsonld_sitemap", keys, pages)
        before = dict(e.dav.items)
        e.web.faults["e/one"] = es.answer_too_long(200, 200_000)
        said = []
        for _n in range(4):
            self.assertEqual((run(e, advance_h=30)[0], e.dav.items), (0, before), e.lines)
            said.append(sum("page_unavailable" in t for t in e.levels("info")))
        self.assertEqual(said, [1, 0, 0, 0])


class TestWrongClock(unittest.TestCase):
    """A small computer without a battery clock ran once in the year 2099; now the time is right again."""
    LATER = 73 * 365 * 86400

    def test_nothing_waits_for_that_year(self):
        e = Env({FEED: feed(game(*A), game(*B))}, filters={}, source=source())
        now = e.clock.t
        e.web.pages[FEED] = 500
        e.clock.t += self.LATER
        run(e)
        e.web.pages[FEED] = 429
        run(e, force=True)
        self.assertTrue(e.state.data["hosts"])
        e.clock.t = now
        e.web.pages[FEED] = feed(game(*A), game(*B))
        rc, c = run(e)
        self.assertEqual((rc, c["added"]), (0, 2), e.lines)

    def test_the_cache(self):
        p = Page()
        p.get("old", hours=9e5)
        p.clock[0] = 1e9
        self.assertEqual(p.get("new", max_age=3600), ("new", 1))

    def test_a_drop_is_held_three_days_and_no_longer(self):
        games = [game("g%d" % n, "GAME %d" % n, "202612%dT020000Z" % (10 + n), "202612%dT033000Z" % (10 + n)) for n in range(8)]
        e = world("ics_feed", {"feed_url": FEED}, [["schedule", feed(*games)]])
        e.web.pages[0][1] = feed(games[0])
        now = e.clock.t
        e.clock.t += self.LATER
        self.assertEqual(run(e)[1]["deleted"], 0)
        e.clock.t = now
        self.assertEqual([run(e, advance_h=30)[1]["deleted"] for _n in range(4)], [0, 0, 0, 7], e.lines)


class TestStateLeftovers(unittest.TestCase):
    def test_a_damaged_state_file_is_kept_beside(self):
        path = os.path.join(tempfile.mkdtemp(dir=BASE.name), "state.json")
        for text, damaged in (('{"calendars": [', True), ('{"calendars": {"c": {"sources": {"s": {"next_try": Infinity}}}}}', True),
                              ('{"calendars": {"c": {"sources": {"s": {"last_seen": NaN}}}}}', True),
                              ('{"calendars": {"c": {"deletes_waited": "3"}}}', True), ("{}", False)):
            with open(path, "w") as f:
                f.write(text)
            state = es.State(path)
            self.assertEqual((state.damaged, state.cal("c")["sources"].get("s", {})), (damaged, {}), text)
            self.assertNotIn("deletes_waited", state.cal("c"))
            state.save()
            state.save()                         # the good one does not take its place
            self.assertEqual(os.path.exists(path + ".damaged"), damaged)
            if damaged:
                with open(path + ".damaged") as f:
                    self.assertEqual(f.read(), text)
                os.unlink(path + ".damaged")
            with open(path) as f:
                json.load(f)


    def test_a_giant_number_of_failures(self):
        """Another failure of the source: it waits a day, and the run goes on."""
        for n in (1e300, 5000):
            e = Env({FEED: 500}, filters={}, source=source())
            run(e)
            source_state = lambda: next(iter(e.state.data["calendars"].values()))["sources"]["team"]
            source_state()["failures"] = n
            e.state.save()
            run(e, force=True)
            self.assertEqual(source_state()["next_try"], e.clock.t + 24 * 3600 - 300, e.lines)


class TestWritesThatFail(unittest.TestCase):
    def test_a_write_refused_for_good_is_a_warning_in_the_end(self):
        """One entry that the server never takes holds the deletes: not unseen for ever."""
        e = Env({FEED: feed(game(*A), game(*B))}, filters={}, mirror_delete=True, source=source())
        run(e)
        real = e.client.transport
        e.client.transport = lambda m, url, h, body, t: (507, {}, b"") if m == "PUT" else real(m, url, h, body, t)
        e.web.pages[FEED] = feed(game(*A), game(*C))
        held = []
        for _n in range(5):
            self.assertEqual(run(e)[1]["deleted"], 0)
            held += [(level, "runs=%d" % (len(held) + 1) in t) for level, t in e.lines if "mirror_delete_held" in t]
        self.assertEqual(held, [("info", True)] * 3 + [("warn", True), ("info", True)])
        e.client.transport = real
        self.assertEqual((run(e)[1]["deleted"], len(e.dav.items)), (1, 2), e.lines)
        self.assertNotIn("deletes_waited", e.state.data["calendars"]["exampleton-events"])

    def test_a_conflict_is_an_answer(self):
        """No answer, no answer, "changed meanwhile", no answer: the server is there."""
        games = [("g%d@x" % n, "GAME %d" % n, "202612%dT020000Z" % (10 + n), "202612%dT033000Z" % (10 + n)) for n in range(9)]
        e = Env({FEED: feed(*(game(*g) for g in games))}, filters={}, source=source())
        real, seen = e.client.transport, []

        def transport(m, *rest):
            if m == "PUT":
                seen.append(m)
                if len(seen) % 3:
                    raise es.DavUnreachable("timed out")
                return 412, {}, b""
            return real(m, *rest)

        e.client.transport = transport
        _rc, c = run(e)
        self.assertEqual((len(seen), c["conflicts"], c["write_errors"]), (9, 3, 6))
        self.assertFalse([t for t in e.levels("warn") if "caldav_gone" in t])


if __name__ == "__main__":
    unittest.main()
