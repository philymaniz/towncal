# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 philymaniz
"""Tests for hostile and half-broken answers, and for sentences of the README and docs/ that had no test.

Run:  python3 -m unittest discover -s tests
"""
import datetime as dt
import unittest

from test_discover import discover
from test_meetings import TODAY, fetch
from test_towncal import es

SOON = TODAY + dt.timedelta(days=10)


class TestXmlEntities(unittest.TestCase):
    DOCTYPE = '<!DOCTYPE rss [<!ENTITY a "EXPANDED">]>'

    def test_declarations_far_behind_the_start(self):
        for feed in (" " * 5001 + self.DOCTYPE + "<rss><channel/></rss>",
                     "<!--%s-->%s<rss><channel/></rss>" % ("c" * 9000, self.DOCTYPE),
                     '<!--%s--><!DOCTYPE rss [<!ENTITY %% p "x">]><rss/>' % ("c" * 9000)):
            with self.assertRaisesRegex(es.SourceError, "own entities"):
                es.rss_items(feed)

    def test_doctype_without_entities_and_the_word_in_a_text_are_fine(self):
        head = '<!DOCTYPE rss PUBLIC "-//Netscape//DTD RSS 0.91//EN" "http://x.example/rss.dtd">'
        item = "<item><title>About &lt;!ENTITY</title><description><![CDATA[<!ENTITY a>]]></description></item>"
        self.assertEqual(len(es.rss_items("%s<rss><channel>%s</channel></rss>" % (head, item))), 1)

    def test_not_xml(self):
        with self.assertRaisesRegex(es.SourceError, "feed is not XML"):
            es.rss_items("<rss><channel>")

    def test_sitemap(self):
        body = " " + self.DOCTYPE + "<urlset>&a;</urlset>"
        with self.assertRaisesRegex(es.SourceError, "sitemap defines its own entities"):
            fetch({"type": "jsonld_sitemap", "sitemap_url": "https://x.example/s.xml"}, [("s.xml", body)])


class TestDeepJson(unittest.TestCase):
    def test_json_feed_is_a_source_error(self):
        with self.assertRaisesRegex(es.SourceError, "not JSON"):
            fetch({"type": "json_feed", "feed_url": "https://x.example/e.json", "fields": {"title": "t", "start": "s"}},
                  [("e.json", "[" * 100000)])

    def test_page_block_is_skipped(self):
        page = '<script type="application/ld+json">%s</script>' % ("[" * 100000)
        self.assertEqual(es.page_jsonld(page), [])

    def test_discover(self):
        rc, src, _text, _c = discover("https://x.example/e.json", {"https://x.example/e.json": "[" * 100000})
        self.assertEqual((rc, src), (1, []))


class TestDiscoverHostile(unittest.TestCase):
    def run_key(self, key):
        url = "https://x.example/e.json"
        day = dt.date.today() + dt.timedelta(days=5)
        return discover(url, {url: {key: [{"title": "A", "start": "%sT19:00:00" % day}]}})

    def test_keys_that_cannot_be_named(self):
        for key in ("ev\x7fents", "my.events", "ev\x00ents", "ev\ud800ents"):
            rc, src, text, _c = self.run_key(key)
            self.assertEqual((rc, src), (1, []), repr(key))
            self.assertIn("nothing found", text)

    def test_del_is_escaped_in_the_block(self):
        block = es.toml_source("apptegy", {"organization": 1, "website": "https://x.example/a\x7fb"})
        self.assertNotIn("\x7f", block)
        self.assertIn("a\\u007fb", block)

    def test_broken_feed_as_the_address(self):
        url = "https://x.example/rss"
        rc, src, text, _c = discover(url, {url: "<rss><channel>"})
        self.assertEqual((rc, src), (1, []), text)
        self.assertIn("feed is not XML", text)


class TestLocalistBadInstance(unittest.TestCase):
    def test_the_other_days_stay(self):
        def inst(n, start):
            return {"event_instance": {"id": n, "start": start, "end": None, "all_day": False}}
        ev = {"event": {"title": "Series", "event_instances": [
            inst(1, "%sT19:00:00-05:00" % SOON), inst(2, "not a date"), {},
            inst(3, "%sT19:00:00-05:00" % (SOON + dt.timedelta(days=7)))]}}
        occs, ctx, _c = fetch({"type": "localist", "base_url": "https://x.example"},
                              [("api/2/events", {"events": [ev], "page": {"total": 1}})])
        self.assertEqual((len(occs), ctx.items_seen, ctx.parse_errors), (2, 3, 2))


class TestEscapedTags(unittest.TestCase):
    def test_title_and_texts(self):
        items = [{"id": 1, "title": "&lt;script&gt;alert(1)&lt;/script&gt; Fair <b>bold</b>",
                  "start": "%sT19:00:00" % SOON, "venue": "&lt;img src=x onerror=alert(1)&gt;Hall",
                  "description": "&lt;p&gt;Hi&lt;/p&gt;&lt;svg/onload=a()&gt;"}]
        occs, _ctx, _c = fetch({"type": "json_feed", "feed_url": "https://x.example/e.json", "fields": {
            "id": "id", "title": "title", "start": "start", "venue": "venue", "description": "description"}},
            [("e.json", items)])
        self.assertEqual((occs[0].title, occs[0].venue, occs[0].description), ("Fair bold", "Hall", "Hi"))

    def test_escaped_twice_and_nested(self):
        for text in ("&amp;lt;img src=x onerror=a()&amp;gt;Fair", "<<b>img src=x onerror=a()>Fair",
                     "&lt;scr&lt;b&gt;ipt&gt;Fair"):
            self.assertNotRegex(es.clean_title(es.html_to_text(text)), r"<\w", text)
        deep = "<" * 50 + "b>" * 50
        self.assertNotIn("<b>", es.clean_title(deep))

    def test_angle_brackets_that_are_no_markup_stay(self):
        for text in ("<The Tempest>", "Ages <5 and >60", "Ann <ann@x.example>", "<https://x.example/?a=1>", "A < B = C > D"):
            self.assertEqual(es.clean_title(text), text)


class TestReadmeSentences(unittest.TestCase):
    def test_json_path_into_a_list_and_the_other_fields(self):
        items = [{"t": "Fair", "s": "%sT19:00:00" % SOON, "places": [{"name": "Green"}], "price": "$5", "who": "Club"}]
        occs, _ctx, _c = fetch({"type": "json_feed", "feed_url": "https://x.example/e.json", "fields": {
            "title": "t", "start": "s", "venue": "places.0.name", "cost": "price", "organizer": "who"}},
            [("e.json", items)])
        self.assertEqual((occs[0].venue, occs[0].cost, occs[0].organizer), ("Green", "$5", "Club"))

    def test_rss_date_from_another_field(self):
        item = "<item><title>Fair</title><guid>1</guid><held>%s</held></item>" % SOON
        occs, _ctx, _c = fetch({"type": "rss_feed", "feed_url": "https://x.example/rss", "date_from": "held"},
                               [("rss", "<rss><channel>%s</channel></rss>" % item)])
        self.assertEqual([o.day for o in occs], [SOON])


if __name__ == "__main__":
    unittest.main()
