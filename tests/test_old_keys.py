# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 philymaniz
"""Old names of config keys load as the new ones, and a calendar needs no display_name. No network.

Run:  python3 -m unittest discover -s tests
"""
import contextlib
import io
import json
import os
import re
import tempfile
import unittest
from unittest import mock

from test_ics_feed import feed, game
from test_meetings import fetch, load_source
from test_terminal import Terminal
from test_towncal import COLL, PASSWORD, ROOT, Dav, Web, es

URL = "https://data.example.org/events.json?token=S3CRET"
DAY = es.dt.date.today() + es.dt.timedelta(days=9)
ROWS = json.dumps([{"id": 1, "t": "Concert", "s": "%sT18:00" % DAY, "u": "https://data.example.org/1"},
                   {"id": 2, "t": "Lecture", "s": "%sT20:00" % DAY}])
FIELDS = {"id": "id", "title": "t", "start": "s", "url": "u"}
# a good source of each type that has an old name, with the new names
GOOD = {"json_feed": {"type": "json_feed", "feed_url": URL, "fields": FIELDS}}
SENTENCE = ("towncal: the config has url in a source of type json_feed. That is the old name of feed_url, "
            "and it still works\n")
LINE = "level=info config_old_key key=url table=[[calendar.source]] use=feed_url\n"


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir, self.dav = tmp.name, Dav()

    def main(self, *argv, keys=("feed_url",), extra="", title='display_name = "Town"', server=False, terminal=False):
        """(exit code, stdout, stderr) of one call with a json_feed for each of these names of its address."""
        with open(self.dir + "/c.toml", "w", encoding="utf-8") as f:
            f.write('[global]\nstate_dir = "%s/state"\ncaldav_url = "http://127.0.0.1:5232"\ncaldav_user = "towncal"\n'
                    '[[calendar]]\nname = "town"\n%s\ntimezone = "America/New_York"\n%s\n' % (
                        self.dir, title, 'collection = "%s"' % COLL if server else 'file = "%s/town.ics"' % self.dir))
            for n, key in enumerate(keys):
                f.write('[[calendar.source]]\nid = "s%d"\ntype = "json_feed"\n%s = "%s"\n%s\n'
                        'fields = {id = "id", title = "t", start = "s", url = "u"}\n' % (n, key, URL, extra))
        out, err = io.StringIO(), Terminal() if terminal else io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch.object(es, "default_resolver", lambda host: ["192.0.2.1"]), \
                mock.patch.object(es.Fetcher, "_wait", lambda *a: None):
            rc = es.main(["--config", self.dir + "/c.toml", *argv], transport=Web({URL: ROWS}), dav_transport=self.dav,
                         environ={"TOWNCAL_PASSWORD": PASSWORD}, log_handlers=[])
        return rc, out.getvalue(), err.getvalue()

    def calendar(self):
        """The calendar file without its time stamps."""
        with open(self.dir + "/town.ics", encoding="utf-8") as f:
            return re.sub(r"(?m)^(DTSTAMP|CREATED|LAST-MODIFIED):.*$", "", f.read())


class TestOldKeys(Case):
    def test_every_old_name_loads_as_the_new_one(self):
        self.assertEqual(set(GOOD), set(es.OLD_KEYS))
        for typ, names in es.OLD_KEYS.items():
            for key, new in names.items():
                self.assertIn(new, es.SOURCE_KEYS[typ])
                self.assertNotIn(key, es.SOURCE_KEYS[typ])
                src = dict(GOOD[typ])
                want = load_source(src)
                old = {key if k == new else k: v for k, v in src.items()}
                got = load_source(old)
                self.assertEqual(got, want)
                self.assertEqual(es.unknown_keys(got), [])
                both = {**src, key: src[new]}
                with self.assertRaises(ValueError) as e:
                    load_source(both)
                self.assertEqual(str(e.exception), "source 's': it has both %s and %s. %s is the old name of "
                                                   "%s, so keep only %s" % (key, new, key, new, new))

    def test_an_old_name_gives_the_same_plan_and_the_same_entries(self):
        plans, files = [], []
        for key in ("url", "feed_url"):
            rc, out, _err = self.main("run", "--dry-run", keys=(key,))
            self.assertEqual((rc, out.count("ADD ")), (0, 2), out)
            plans.append(out)
            self.assertEqual(self.main("run", keys=(key,))[0], 0)
            files.append(self.calendar())
            os.unlink(self.dir + "/town.ics")
        self.assertEqual(plans[0], plans[1])
        self.assertEqual(files[0], files[1])
        self.assertEqual(files[0].count("BEGIN:VEVENT"), 2)
        self.main("run")                                    # from the new name to the old one: nothing changes
        self.assertIn("0 events added, 0 changed, 2 as before", self.main("run", keys=("url",))[1])

    def test_a_run_says_it_once_and_never_the_value(self):
        for argv in (("run", "--dry-run"), ("run",), ("status",), ("provision",)):
            _rc, out, err = self.main(*argv, keys=("url", "url"))
            self.assertEqual(err.count(LINE), 1, err)
            self.assertEqual(err.count("config_old_key"), 1, err)
            self.assertNotIn("config_unknown_key", err)
            self.assertNotIn("S3CRET", out + err)
        self.assertNotIn("config_old_key", self.main("run")[2])

    def test_a_terminal_gets_one_plain_sentence(self):
        err = self.main("run", keys=("url", "url"), terminal=True)[2]
        self.assertEqual(err.count(SENTENCE), 1, err)
        self.assertNotIn("level=", err)
        err = self.main("run", "--verbose", keys=("url",), terminal=True)[2]
        self.assertEqual((err.count(LINE), err.count(SENTENCE)), (1, 0), err)
        self.assertNotIn("old name", self.main("run", terminal=True)[2])

    def test_old_and_new_together_stop_the_run(self):
        rc, _out, err = self.main("run", keys=("url",), extra='feed_url = "%s"' % URL)
        self.assertEqual(rc, 3)
        self.assertIn("config_invalid", err)
        self.assertIn("source 's0': it has both url and feed_url. url is the old name of feed_url, so keep only "
                      "feed_url]", err)
        self.assertNotIn("S3CRET", err)

    def test_the_documentation_lists_them_all(self):
        with open(os.path.join(ROOT, "docs", "configuration.md"), encoding="utf-8") as f:
            part = f.read().split("\n## Older names\n")[1].split("\n## ")[0]
        self.assertEqual(set(re.findall(r"(?m)^\| `(\w+)` \| `(\w+)` \| `(\w+)` \|$", part)),
                         {(key, new, typ) for typ, names in es.OLD_KEYS.items() for key, new in names.items()})


class TestTwoLinks(unittest.TestCase):
    """site_url and website are two keys with two meanings, so neither is an old name of the other: website gives every
    entry a line, site_url gives none."""

    def test_site_url_is_a_link_and_website_a_line_of_every_event(self):
        rss = "<rss><channel>%s</channel></rss>" % "".join(
            "<item><title>%s</title>%s<guid>%s</guid><startdate>%sT18:00:00</startdate></item>" % (t, link, t, DAY)
            for t, link in (("Concert", "<link>https://data.example.org/1</link>"), ("Lecture", "")))
        for src, page in ((GOOD["json_feed"], json.loads(ROWS)), ({"type": "rss_feed", "feed_url": URL}, rss)):
            for keys, want in (                                   # (the line "Website:", the link of the source)
                    ({"site_url": "https://site.example/"},
                     [("", "https://data.example.org/1"), ("", "https://site.example/")]),
                    ({"website": "https://web.example/"},
                     [("https://web.example/", "https://data.example.org/1"),
                      ("https://web.example/", "https://web.example/")]),
                    ({"site_url": "https://site.example/", "website": "https://web.example/"},
                     [("https://web.example/", "https://data.example.org/1"),
                      ("https://web.example/", "https://site.example/")])):
                occs = fetch({**src, **keys}, [("events.json", page)])[0]
                self.assertEqual([(o.website_line, o.source_url) for o in occs], want, (src["type"], keys))

    def test_site_url_of_an_ics_feed(self):
        day = DAY.strftime("%Y%m%d")
        page = feed(game("a@example.org", "Game", day + "T180000Z", day + "T190000Z"))
        o, = fetch({"type": "ics_feed", "feed_url": URL, "site_url": "https://site.example/"},
                   [("events.json", page)])[0]
        self.assertEqual((o.website, o.source_url), ("", "https://site.example/"))


class TestNoDisplayName(Case):
    def test_it_is_the_name(self):
        for title in ("", 'display_name = ""'):
            self.assertEqual(self.main("status", title=title)[0], 0)
            self.assertEqual(es.load_config(self.dir + "/c.toml")["calendar"][0]["display_name"], "town")
        self.main("status")
        self.assertEqual(es.load_config(self.dir + "/c.toml")["calendar"][0]["display_name"], "Town")

    def test_the_file_the_result_and_the_status(self):
        rc, out, err = self.main("run", title="", terminal=True)
        self.assertEqual(rc, 0, err)
        self.assertIn("town: 2 events added, 0 changed, 0 as before.\n", out)
        self.assertIn("reading the sources of town. ", err)
        self.assertIn("X-WR-CALNAME:town\n", self.calendar())
        self.assertIn("calendar town (", self.main("status", title="")[1])

    def test_provision(self):
        self.dav.coll = None
        rc, out, err = self.main("provision", title="", server=True)
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.dav.coll["displayname"], "town", out)


if __name__ == "__main__":
    unittest.main()
