# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 philymaniz
"""Tests for the fixes from the outside review: event identity, date-only dates, several events
per page, merging, held cancellations, dry run before provision, URL safety. Same fakes as
test_towncal.

Run:  python3 -m unittest discover -s tests
"""
import datetime as dt
import json
import os
import re
import tempfile
import unittest
import urllib.request

from test_towncal import (BASE, COLL, HF, LIBFEED, ME, PASSWORD, SITEMAP, Clock, Dav, Env, Web,  # noqa: F401
                          base_web, cp_li, cp_page, es, ld_page, lib_event, sitemap)

SM = SITEMAP
LIB = LIBFEED


def unfold(t):
    return re.sub(r"\r\n[ \t]", "", t)


def ld_objs(*objs):
    return "".join('<script type="application/ld+json">%s</script>' % json.dumps(o) for o in objs)


def ld_event(name, start, end=None, **extra):
    d = {"@context": "https://schema.org", "@type": "Event", "name": name, "startDate": start,
         "location": {"@type": "Place", "name": "Exampleton Town Park", "address": "1 Park Road"}}
    if end:
        d["endDate"] = end
    d.update(extra)
    return d


class TestIdentity(unittest.TestCase):
    """Finding 1: the JSON-LD identity is the full URL (or @id / url), not the last path part."""

    def test_same_slug_next_year_is_imported(self):
        pages = base_web()
        y26, y27 = ME + "2026/christmas-fair", ME + "2027/christmas-fair"
        pages[SM] = sitemap([(y26, "2026-11-01")])
        pages[y26] = ld_page("Christmas Fair", "2026-12-12T10:00:00-05:00", "2026-12-12T14:00:00-05:00")
        env = Env(pages)
        env.run()
        self.assertIn(("20261212T100000", "Christmas Fair"), env.dav.summaries())
        env.today = dt.date(2027, 1, 5)
        pages[SM] = sitemap([(y26, "2026-11-01"), (y27, "2026-12-30")])
        pages[y27] = ld_page("Christmas Fair", "2027-12-11T10:00:00-05:00", "2027-12-11T14:00:00-05:00")
        rc, c = env.run()
        self.assertIn(("20271211T100000", "Christmas Fair"), env.dav.summaries(), env.out)
        self.assertIn(("20261212T100000", "Christmas Fair"), env.dav.summaries())   # history kept

    def test_reused_url_next_year_gets_a_new_entry(self):
        pages = base_web()
        u = ME + "christmas-fair"
        pages[SM] = sitemap([(u, "2026-11-01")])
        pages[u] = ld_page("Christmas Fair", "2026-12-12T10:00:00-05:00", "2026-12-12T14:00:00-05:00")
        env = Env(pages)
        env.run()
        n = len(env.dav.items)
        env.today = dt.date(2027, 1, 5)
        pages[u] = ld_page("Christmas Fair", "2027-12-11T10:00:00-05:00", "2027-12-11T14:00:00-05:00")
        pages[SM] = sitemap([(u, "2027-01-02")])
        env.run()
        sums = env.dav.summaries()
        self.assertIn(("20271211T100000", "Christmas Fair"), sums)
        self.assertIn(("20261212T100000", "Christmas Fair"), sums)       # the old one is not moved
        self.assertGreater(len(env.dav.items), n)

    def test_legacy_keys_are_migrated_in_place(self):
        env = Env()
        env.run()
        # turn the stored keys back into the old form (last path part) as the live calendar has them
        slug = HF.rstrip("/").rsplit("/", 1)[-1]
        for h, (e, t) in list(env.dav.items.items()):
            if "festivals:" not in unfold(t):
                continue
            t2 = re.sub(r"festivals:[^ \r\n]*?(#\d)", r"festivals:%s\1" % slug, unfold(t))
            t2 = re.sub(r"X-EVENT-SYNC-HASH:\w+", "X-EVENT-SYNC-HASH:" + "0" * 32, t2)   # hash of the old keys
            env.dav.items[h] = (e, t2)
        hrefs = set(env.dav.items)
        rc, c = env.run()
        self.assertEqual((rc, c["added"], c["updated"]), (0, 0, 2), env.out)
        self.assertEqual(set(env.dav.items), hrefs)
        for h, (e, t) in env.dav.items.items():
            keys = re.search(r"X-EVENT-SYNC-KEYS:(.*)", unfold(t)).group(1)
            self.assertNotIn("festivals:" + slug, keys)
        rc, c = env.run()
        self.assertEqual((c["added"], c["updated"]), (0, 0))              # stable afterwards

    def test_identity_from_id_and_url(self):
        ctx = es.Ctx(None, es.ZoneInfo("America/New_York"), dt.date(2026, 12, 8), dt.date(2027, 12, 8),
                     lambda *a: True)
        src = {"id": "x"}
        k1 = es._jsonld_event(src, ctx, "https://Example.org/2026/fair/", ld_event("Fair", "2026-12-12T10:00:00"))[0].key
        k2 = es._jsonld_event(src, ctx, "https://example.org/2027/fair", ld_event("Fair", "2026-12-12T10:00:00"))[0].key
        self.assertNotEqual(k1, k2)
        self.assertEqual(k1, "x:example.org/2026/fair")
        k3 = es._jsonld_event(src, ctx, "https://example.org/p", ld_event(
            "Fair", "2026-12-12T10:00:00", **{"@id": "https://example.org/p#ev 1"}))[0].key
        self.assertEqual(k3, "x:example.org/p%23ev%201")
        self.assertNotIn("#", k3.split(":", 1)[1])
        self.assertNotIn(" ", k3)


class TestDateOnly(unittest.TestCase):
    """Finding 2: a JSON-LD date without a time is an all-day entry."""

    def test_date_only_is_all_day(self):
        pages = base_web()
        a, b = ME + "craft-fair", ME + "two-day-sale"
        pages[SM] = sitemap([(a, "2026-11-01"), (b, "2026-11-01")])
        pages[a] = ld_objs(ld_event("Craft Fair", "2026-12-19"))
        pages[b] = ld_objs(ld_event("Two Day Sale", "2026-12-26", "2026-12-27"))
        env = Env(pages)
        env.run()
        t = unfold(env.dav.get("Craft Fair"))
        self.assertIn("DTSTART;VALUE=DATE:20261219", t)
        self.assertIn("DTEND;VALUE=DATE:20261220", t)
        self.assertNotIn("T000000", t)
        sums = env.dav.summaries()
        self.assertIn(("20261226", "Two Day Sale"), sums)
        self.assertIn(("20261227", "Two Day Sale"), sums)


class TestJsonLdPages(unittest.TestCase):
    """Finding 3: every event on a page, @graph, Event subtypes."""

    def test_several_events_graph_and_subtypes(self):
        pages = base_web()
        p = ME + "winter-series"
        pages[SM] = sitemap([(p, "2026-11-01")])
        pages[p] = ld_objs({"@context": "https://schema.org", "@graph": [
            {"@type": "WebPage", "name": "Winter Series"},
            ld_event("Winter Concert", "2026-12-18T19:00:00", "2026-12-18T21:00:00",
                     **{"@type": "MusicEvent", "url": p + "/concert"}),
            ld_event("Ice Sculpture Show", "2026-12-21T12:00:00", "2026-12-21T15:00:00",
                     **{"@type": ["Event", "Festival"], "url": p + "/ice"}),
        ]}, ld_event("Winter Concert", "2026-12-18T19:00:00", "2026-12-18T21:00:00",
                     **{"@type": "MusicEvent", "url": p + "/concert"}))      # repeated: counted once
        env = Env(pages)
        rc, c = env.run()
        sums = env.dav.summaries()
        self.assertIn(("20261218T190000", "Winter Concert"), sums)
        self.assertIn(("20261221T120000", "Ice Sculpture Show"), sums)
        self.assertEqual(len([s for s in sums if s[1] == "Winter Concert"]), 1)


class TestDedupe(unittest.TestCase):
    """Finding 4: no merge across conflicting venues; the fallback to stored entries checks the time."""

    def test_same_title_other_venue_not_merged(self):
        pages = base_web()
        pages["TOWN-12-2026"] = cp_page({25: [
            cp_li(390, "Holiday Story Time", "December 19, 2026, 2:00 PM - 3:00 PM", venue="Riverside Park")]})
        pages[LIB] = json.dumps([lib_event(1, "Holiday Story Time", "2026-12-19T14:00:00", "2026-12-19T15:00:00")])
        pages[SM] = sitemap([])
        env = Env(pages, match_ignore_words=["exampleton"])
        env.cfg["calendar"][0]["source"][0]["allow_empty"] = True
        rc, c = env.run()
        sums = [s for s in env.dav.summaries() if s[1] == "Holiday Story Time"]
        self.assertEqual(len(sums), 2, env.out)
        self.assertEqual(c["duplicates"], 0)

    def test_same_venue_still_merged_with_reason(self):
        pages = base_web()
        pages["TOWN-12-2026"] = cp_page({25: [
            cp_li(390, "Holiday Story Time", "December 19, 2026, 2:00 PM - 3:00 PM",
                  venue="Exampleton Public Library")]})
        pages[LIB] = json.dumps([lib_event(1, "Holiday Story Time", "2026-12-19T14:00:00", "2026-12-19T15:00:00")])
        env = Env(pages)
        rc, c = env.run()
        self.assertEqual(len([s for s in env.dav.summaries() if s[1] == "Holiday Story Time"]), 1)
        merges = [t for lv, t in env.lines if t.startswith("merge ")]
        self.assertTrue(any("Holiday Story Time" in t and "score=" in t for t in merges), env.lines)

    def test_stored_entry_fallback_checks_time(self):
        pages = base_web()
        pages[LIB] = json.dumps([lib_event(1, "Holiday Story Time", "2026-12-19T10:00:00", "2026-12-19T11:00:00")])
        env = Env(pages)
        env.run()
        # the library entry is gone from the feed; the town lists one in the evening
        pages[LIB] = json.dumps([])
        pages["TOWN-12-2026"] = cp_page({25: [
            cp_li(390, "Holiday Story Time", "December 19, 2026, 6:00 PM - 7:00 PM",
                  venue="Exampleton Public Library")]})
        env.cfg["calendar"][0]["source"][1]["allow_empty"] = True
        rc, c = env.run()
        sums = env.dav.summaries()
        self.assertIn(("20261219T100000", "Holiday Story Time"), sums)
        self.assertIn(("20261219T180000", "Holiday Story Time"), sums)

    def test_location_conflict(self):
        O = lambda v, a="": es.Occ("s", "s:1", "T", dt.date(2026, 12, 1), venue=v, address=a)
        ig = frozenset(["exampleton"])
        self.assertTrue(es.locations_conflict(O("Riverside Park"), O("Exampleton Public Library")))
        self.assertTrue(es.locations_conflict(O("Riverside Park, Exampleton"), O("Exampleton Public Library"), ig))
        self.assertFalse(es.locations_conflict(O("Exampleton Town Park", "1 Park Road, Exampleton, ST 00000"),
                                               O("Exampleton Town Park"), ig))
        self.assertFalse(es.locations_conflict(O(""), O("Riverside Park")))
        self.assertFalse(es.locations_conflict(O("Public Library", "1 Library Lane"),
                                               O("Library", "1 Library Ln."), ig))


class TestHeldCancellation(unittest.TestCase):
    """Finding 5: a cancellation from a healthy higher-priority source goes through while a lower one is down."""

    def test_cancel_passes_while_secondary_down(self):
        env = Env()
        env.run()
        pages = env.web.pages
        for k in list(pages):
            if k.startswith("TOWN-"):
                pages[k] = 500
        pages[HF] = ld_page("Exampleton Holiday Festival", "2026-12-12T15:00:00-05:00",
                             "2026-12-13T20:00:00-05:00", "3pm - 8pm", status="EventCancelled")
        pages[SM] = sitemap([(HF, "2026-12-09")])
        rc, c = env.run()
        t = unfold(env.dav.get("20261212T150000"))
        self.assertIn("STATUS:CANCELLED", t)
        self.assertIn("SUMMARY:CANCELLED: Exampleton Holiday Festival", t)
        self.assertIn("Calendar.aspx?EID=101", t)        # the down source's line is kept
        self.assertIn("X-EVENT-SYNC-KEYS:", t)
        self.assertEqual(c["updated"], 2, env.out)
        rc, c = env.run()                                # still down: nothing more to write
        self.assertEqual(c["updated"], 0)

    def test_lower_priority_cancel_is_held(self):
        env = Env()
        env.run()
        before = dict(env.dav.items)
        pages = env.web.pages
        pages[SM] = 500
        pages["TOWN-12-2026"] = cp_page({25: [
            cp_li(101, "Town Holiday Festival - CANCELLED", "December 12, 2026, 3:00 PM - 8:00 PM"),
            cp_li(102, "Town Holiday Festival - CANCELLED", "December 13, 2026, 3:00 PM - 8:00 PM")]})
        rc, c = env.run()
        self.assertEqual(env.dav.items, before)


class TestDryRunMissingCollection(unittest.TestCase):
    """Finding 6: --dry-run before provision treats a missing collection as empty."""

    def test_dry_run_without_collection(self):
        env = Env(provisioned=False)
        rc, c = env.run(dry_run=True)
        self.assertEqual(rc, 0, env.lines)
        self.assertIn("WOULD ADD", env.out)
        self.assertEqual(env.dav.items, {})
        self.assertIsNone(env.dav.coll)
        rc, c = env.run()                                # a real run still refuses
        self.assertEqual(rc, 2)


class TestUrlSafety(unittest.TestCase):
    """Finding 7: http/https only, sitemap hosts, private targets, redirects, URL property, caps."""

    def mk(self, pages, **kw):
        tmp = tempfile.mkdtemp(dir=BASE.name)
        return es.Fetcher(tmp, "towncal/test", transport=Web(pages), sleep=lambda s: None,
                          clock=Clock(), **kw)

    def test_scheme_refused(self):
        f = self.mk({})
        for u in ("file:///etc/passwd", "ftp://example.org/x", "data:text/plain,hi", "gopher://x/"):
            with self.assertRaises(es.FetchError):
                f.get(u)
        self.assertEqual(f.transport.calls, [])          # refused before any request

    def test_private_target_refused_unless_allowed(self):
        res = lambda host: ["127.0.0.1"] if host == "intranet.example" else ["93.184.216.34"]
        f = self.mk({"https://intranet.example/x": "secret", "https://example.org/x": "ok"}, resolver=res)
        with self.assertRaises(es.FetchError):
            f.get("https://intranet.example/x")
        self.assertEqual(f.get("https://example.org/x"), "ok")
        f2 = self.mk({"https://intranet.example/x": "fine"}, resolver=res, allow_private=["intranet.example"])
        self.assertEqual(f2.get("https://intranet.example/x"), "fine")
        for ip in ("10.1.2.3", "169.254.169.254", "::1", "fe80::1", "172.31.255.1", "0.0.0.0", "100.64.0.1"):
            self.assertFalse(es.public_address(ip), ip)
        self.assertTrue(es.public_address("93.184.216.34"))

    def test_redirect_target_checked(self):
        seen = []

        def check(url):
            seen.append(url)
            if "169.254" in url:
                raise es.FetchError("refused")
        h = es.CheckedRedirect(check)
        req = urllib.request.Request("https://example.org/a")
        with self.assertRaises(es.FetchError):
            h.redirect_request(req, None, 302, "Found", {}, "http://169.254.169.254/latest")
        self.assertTrue(seen)
        r = h.redirect_request(req, None, 302, "Found", {}, "https://www.example.org/a")
        self.assertEqual(r.full_url, "https://www.example.org/a")

    def test_sitemap_other_host_skipped_and_page_cap(self):
        pages = base_web()
        evil = "https://evil.example/events/x"
        extra = [(ME + "p%d" % i, "2026-11-01") for i in range(5)]
        pages[SM] = sitemap([(HF, "2026-01-31"), (evil, "2026-11-01")] + extra)
        pages[evil] = ld_page("Evil Fair", "2026-12-15T10:00:00-05:00", "2026-12-15T11:00:00-05:00")
        for u, _ in extra:
            pages[u] = ld_page("Fair " + u[-2:], "2026-12-15T10:00:00-05:00", "2026-12-15T11:00:00-05:00")
        env = Env(pages)
        env.cfg["calendar"][0]["source"][0]["max_pages"] = 3
        env.run()
        self.assertFalse([u for u, _ in env.web.calls if "evil.example" in u])
        fetched = [u for u, _ in env.web.calls if u.startswith(ME)]
        self.assertLessEqual(len(set(fetched)), 3)
        self.assertTrue([t for lv, t in env.lines if "page_cap" in t], env.lines)

    def test_url_property_validated(self):
        self.assertEqual(es.safe_url("https://example.org/a?b=1"), "https://example.org/a?b=1")
        for bad in ("javascript:alert(1)", "https://example.org/a\r\nX-INJ:1", "ftp://example.org", "https:///x",
                    "https://example.org/a b", ""):
            self.assertEqual(es.safe_url(bad), "", bad)
        e = es.Entry("0" * 32, ["s:1"], "T", dt.date(2026, 12, 20), None, None, "", "d",
                     "https://example.org/a\r\nATTENDEE:mailto:x@example.org", "CONFIRMED", [])
        t = es.to_ical(e, "America/New_York")
        self.assertNotIn("ATTENDEE", t)
        self.assertNotIn("URL", t)

    def test_config_refuses_non_http_sources(self):
        tmp = tempfile.mkdtemp(dir=BASE.name)
        p = os.path.join(tmp, "c.toml")
        with open(p, "w") as f:
            f.write('[global]\ncaldav_url="http://127.0.0.1:5232"\ncaldav_user="u"\npassword_file="x"\n'
                    'state_dir="x"\nuser_agent="t"\n[[calendar]]\nname="c"\ncollection="/u/c/"\n'
                    'display_name="C"\ntimezone="America/New_York"\n[[calendar.source]]\nid="s"\ntype="jsonld_sitemap"\n'
                    'sitemap_url="file:///etc/passwd"\n')
        with self.assertRaises(ValueError):
            es.load_config(p)

    def test_event_cap(self):
        pages = base_web()
        pages[LIB] = json.dumps([lib_event(i, "Show %d" % i, "2026-12-19T14:00:00", "2026-12-19T15:00:00")
                                 for i in range(1, 8)])
        env = Env(pages)
        env.cfg["calendar"][0]["source"][1]["max_events"] = 5
        rc, c = env.run()
        self.assertEqual(rc, 1)
        self.assertTrue([t for lv, t in env.lines if "source_failed" in t and "max_events" in t], env.lines)
        self.assertFalse([s for s in env.dav.summaries() if s[1].startswith("Show")])


if __name__ == "__main__":
    unittest.main(verbosity=1)
