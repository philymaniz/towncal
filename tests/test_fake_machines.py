# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 philymaniz
"""towncal as a real process against the fake town and the fake CalDAV server of fake_machines.py: what is written, and
what is left alone when one of them misbehaves. Only this computer is asked.

Run:  python3 -m unittest discover -s tests
"""
import contextlib
import datetime as dt
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from fake_machines import CalDAVServer, Town, write_config
from test_examples import EXAMPLES, FEEDS, FIXTURES, ROOT, plain, read
from test_ics_feed import feed, game
from test_towncal import es

TEAM, LIBRARY = "team-schedule.ics", "library-events.json"
# the program without the pauses between two tries, which add up to half a minute for each feed that fails. As a module
# it also starts faster than as a script: Python keeps it compiled
NO_PAUSE = "import time; time.sleep = lambda s: None; import towncal; towncal.cli()"
# a run that is killed when it has written two entries
KILLED = """import os, signal, towncal
put, done = towncal.CalDAV.put, []
def put_two(*args, **keys):
    if len(done) == 2:
        os.kill(os.getpid(), signal.SIGKILL)
    done.append(put(*args, **keys))
towncal.CalDAV.put = put_two
towncal.cli()"""
WEBSITE = "https://library.example.org/"


def many_games(count):
    """A schedule with this many games."""
    return feed(*(game("g%d@league.example.org" % n, "Game %d" % n, "202705%02dT190000Z" % n, "202705%02dT200000Z" % n)
                  for n in range(10, 10 + count))).encode()


def many_events(count):
    """The feed of the library with this many events, one a day, each with a page of its own."""
    first = json.loads(read(FEEDS, LIBRARY))[0]
    days = [str(dt.date(2027, 5, 1) + dt.timedelta(days=n)) for n in range(count)]
    return json.dumps([dict(first, id=1000 + n, title="Story %d" % n, url="%sevent/%d" % (WEBSITE, n),
                            start_date=day + "T10:00:00", end_date=day + "T10:45:00")
                       for n, day in enumerate(days)]).encode()


def events(calendar, town=""):
    """{UID: event} of a calendar text, without line folds, what differs from run to run, and the port of the town."""
    text = re.sub(r"(?m)^X-EVENT-SYNC-HASH:.*\n", "", plain(calendar.encode()).replace("\r\n ", ""))
    text = text.replace(town or "http://127.0.0.1:8000", "TOWN")
    return {re.search(r"(?m)^UID:(.*)\r", e)[1]: e for e in re.findall(r"(?s)BEGIN:VEVENT.*?END:VEVENT", text)}


class TestFakeMachines(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.town = self.enterContext(Town())
        self.caldav = self.enterContext(CalDAVServer())
        self.folder = self.enterContext(tempfile.TemporaryDirectory())

    def start(self, *names, entries=4, **keys):
        """A config with these examples (keys: more for [[calendar]]), its calendars made and filled. This part runs in
        the process of the test, which is faster. Every run that a test looks at is a process of its own."""
        self.config = write_config(self.folder, self.town, self.caldav, names or ("team",))
        self.change(r"(?m)^\[\[calendar\]\]", "[[calendar]]" + "".join("\n%s = %s" % x for x in keys.items()))
        for command in ("provision", "run") if entries else ("provision",):
            with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(es.main(["--config", self.config, command], environ={}), 0)
        if entries:
            self.assertIn("%d events added" % entries, out.getvalue())

    def change(self, pattern, text):
        """Change the config."""
        with open(self.config, encoding="utf-8") as f:
            new = re.sub(pattern, text, f.read())
        with open(self.config, "w", encoding="utf-8") as f:
            f.write(new)

    def towncal(self, *words, rc=0, program=("-c", NO_PAUSE)):
        """What a run of towncal says; rc: the exit code that it has to have."""
        env = {k: v for k, v in os.environ.items() if not k.startswith("TOWNCAL")}
        env.update(PYTHONPATH=ROOT, HOME=self.folder)
        done = subprocess.run([sys.executable, *program, "--config", self.config, *words], text=True, timeout=60,
                              capture_output=True, env=env)
        self.assertEqual(done.returncode, rc, done.stdout + done.stderr)
        self.assertNotIn("Traceback", done.stderr)
        return done.stdout + done.stderr

    def items(self, name="team"):
        """What is in a calendar: {path: (ETag, text)}."""
        return dict(self.caldav.calendar("/towncal/%s/" % name).items)

    def entries(self, name="team"):
        """The entries of a calendar like those of events()."""
        return events("".join(text for _etag, text in self.items(name).values()), self.town.url)

    def writes(self):
        """How many changes the server was asked for until now."""
        return self.caldav.asked.count("PUT") + self.caldav.asked.count("DELETE")

    def test_the_examples_on_a_server(self):
        self.start("library", "team", "town", entries=0)
        self.towncal("run", program=[os.path.join(ROOT, "towncal.py")])
        for name in ("library", "team", "town"):
            self.assertEqual(self.entries(name), events(read(EXAMPLES, "expected", name + ".ics").decode()), name)
        before = self.writes()
        self.assertEqual(self.towncal("run").count(" 0 events added, 0 changed, "), 3)
        self.assertEqual((before, self.writes()), (9, 9))

    def test_added_changed_cancelled_and_deleted(self):
        self.start()
        self.town.tell(TEAM, "changed")
        self.assertIn("1 event added, 3 changed, 1 deleted, 0 as before.", self.towncal("run"))
        self.assertEqual(self.entries(), events(read(FIXTURES, "team-calendar-changed.ics").decode()))

    def test_without_mirror_delete_a_game_that_is_gone_stays(self):
        self.start()
        self.change("mirror_delete = true", "mirror_delete = false")
        self.town.tell(TEAM, "changed")
        self.assertIn("1 event added, 3 changed, 0 as before.", self.towncal("run"))
        self.assertEqual((len(self.entries()), "Otters at Herons" in str(self.entries())), (5, True))

    def test_a_feed_that_fails_changes_nothing(self):
        """Each of the four feeds fails in its own way, and then in another one."""
        names = ("library", "team", "town")
        self.start(*names, entries=3)
        before = {name: self.items(name) for name in names}
        self.assertEqual([len(x) for x in before.values()], [2, 4, 3])
        self.change(r"(?m)^min_delay", "timeout = 1\nmin_delay")
        feeds = "library-events.json", TEAM, "town-events.html", "chamber-events.rss"
        for orders in ((("500", "status 500"), ("cut", "the answer ended after"), ("slow 60", "timed out"),
                        ("410", "status 410")),
                       (("empty", "no items in the source"),) * 3 + (("404", "status 404"),)):
            for feed_name, (order, _words) in zip(feeds, orders):
                self.town.tell(feed_name, *order.split())
            out = self.towncal("run", "--force", rc=1)
            for source, (order, words) in zip(("library", "otters", "town", "chamber"), orders):
                with self.subTest(source=source, order=order):
                    self.assertRegex(out, r"source_failed .*source=%s .*%s" % (source, words))
            self.assertEqual({name: self.items(name) for name in names}, before)
        for feed_name in feeds:
            self.town.tell(feed_name, "ok")
        self.assertEqual(self.towncal("run", "--force").count(" 0 events added, 0 changed, "), 3)
        self.assertEqual({name: self.items(name) for name in names}, before)

    def test_robots_txt_that_refuses(self):
        self.start(entries=0)
        self.town.tell("robots.txt", "disallow")
        self.assertIn("robots.txt disallows", self.towncal("run", rc=1))
        self.assertEqual((self.town.asked, self.items()), (["robots.txt"], {}))

    def test_a_site_that_asks_to_wait(self):
        self.start(entries=0)
        self.town.tell(TEAM, "503", "7200")
        self.assertIn("Retry-After 7200s", self.towncal("run", rc=1))
        self.town.tell(TEAM, "ok")
        asked = self.town.asked.count(TEAM)
        self.assertIn("asked us to wait", self.towncal("run", "--force", rc=1))
        self.assertEqual((asked, self.town.asked.count(TEAM), self.items()), (1, 1, {}))

    def test_a_schedule_that_is_suddenly_much_shorter(self):
        self.town.pages[TEAM] = many_games(8)
        self.start(entries=8)
        before = self.items()
        self.town.tell(TEAM, "short")
        self.assertIn("source_suspicious", self.towncal("run"))
        self.assertEqual(self.items(), before)

    def test_more_changes_than_the_limit(self):
        self.start(entries=0, max_initial_import=3)
        self.assertIn("nothing was written, 4 changes at once are more than the limit of 3", self.towncal("run", rc=1))
        self.assertEqual(self.items(), {})
        self.assertIn("4 events added", self.towncal("run", "--force"))

    def test_a_server_that_fails_in_the_middle(self):
        """What was written stays, nothing is deleted while a write failed, and the next run does the rest."""
        self.start()
        self.town.tell(TEAM, "changed")
        self.caldav.tell("500", "2")
        self.assertIn("-> 500", self.towncal("run", rc=1))
        self.assertEqual([self.caldav.asked.count(m) for m in ("PUT", "DELETE")], [4 + 4, 0])
        self.assertIn("Otters at Herons", str(self.entries()))
        self.caldav.tell("ok")
        self.assertIn("1 deleted, 2 as before.", self.towncal("run"))
        self.assertEqual(self.entries(), events(read(FIXTURES, "team-calendar-changed.ics").decode()))

    def test_an_entry_that_somebody_edits_during_the_run(self):
        self.start()
        self.town.tell(TEAM, "changed")
        self.caldav.tell("edit")
        self.assertIn("Something else changed the calendar during the run", self.towncal("run"))
        self.assertEqual(str(self.entries()).count("SUMMARY:My note. "), 4)      # no edit is lost
        self.assertNotIn("DELETE", self.caldav.asked)
        self.assertIn("0 events added, 3 changed, 1 deleted, 1 as before.", self.towncal("run"))
        self.assertEqual(self.entries(), events(read(FIXTURES, "team-calendar-changed.ics").decode()))

    def test_a_timeout_of_less_than_a_second(self):
        """It was cut to 0, and then nothing could be reached."""
        self.start(entries=0)
        self.change(r"(?m)^min_delay", "timeout = 0.9\nmin_delay")
        self.assertIn("4 events added", self.towncal("run"))

    def test_a_server_that_refuses_or_is_silent(self):
        self.start()
        before = self.items()
        self.town.tell(TEAM, "changed")
        self.change(r"(?m)^min_delay", "timeout = 1\nmin_delay")
        for order, words in (("password", "check caldav_user and the password"), ("silent", "timed out")):
            with self.subTest(order=order):
                self.caldav.tell(order)
                self.assertIn(words, self.towncal("run", rc=2))
                self.assertEqual(self.items(), before)

    def wait_is_over(self):
        """As if the pause of every source that failed had passed."""
        path = os.path.join(self.folder, "state", "state.json")
        with open(path, encoding="utf-8") as f:
            state = json.load(f)
        for calendar in state["calendars"].values():
            for source in calendar["sources"].values():
                source["next_try"] = 0
        with open(path, "w", encoding="utf-8") as f:
            json.dump(state, f)

    def before_the_update(self, events=65, games=4):
        """A mirror calendar of the library and the team as the version before wrote it: website was the link of every
        entry of its source, also of an event with a page."""
        self.town.pages.update({LIBRARY: many_events(events), TEAM: many_games(games)})
        self.start("library", "team", entries=0)
        self.change(r'(?s)\[\[calendar\]\]\nname = "example-team".*?(?=\[\[calendar.source\]\])', "")
        self.change(r"\[\[calendar\]\]", "[[calendar]]\nmirror_delete = true")
        self.change(r'(?ms)^type = "librarycalendar_json"(.*?)^address.*?\n\n', r"""type = "json_feed"\1website = "%s"
items = ""
fields = {id = "id", title = "title", start = "start_date", end = "end_date", url = "url"}

""" % WEBSITE)
        with mock.patch.object(es, "entry_link", lambda occs: occs[0].website_line or occs[0].source_url), \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(es.main(["--config", self.config, "run"], environ={}), 0)
        self.assertIn("%d events added" % (events + games), out.getvalue())

    def limit(self, number=None):
        """Set max_changes_per_run, or take it out again."""
        self.change(r"(?m)^max_changes_per_run = .*\n", "")
        if number:
            self.change(r"(?m)^mirror_delete", "max_changes_per_run = %d\nmirror_delete" % number)

    def test_an_update_that_writes_more_than_the_limit(self):
        """The way of the changelog: look, raise the limit for one run, set it back. In that run the team cannot be
        read, and one event has left the library."""
        self.before_the_update()
        items = self.caldav.calendar("/towncal/library/").items
        mine = feed(game("mine", "Dentist", "20270510T100000Z", "20270510T110000Z"))
        items["/towncal/library/mine.ics"] = '"mine"', mine
        for name in ("Story 1", "Game 10"):                     # edits by hand: one entry will be written, one not
            path, = [p for p, (_etag, text) in items.items() if "SUMMARY:%s\r\n" % name in text]
            items[path] = '"edited %s"' % name, items[path][1].replace("SUMMARY:", "SUMMARY:My note. ")
        before, writes = self.items("library"), self.writes()

        out = self.towncal("run", rc=1)
        self.assertIn("nothing was written, 65 changes at once are more than the limit of 60", out)
        self.assertIn("raise max_changes_per_run", out)
        self.assertNotIn("--force", out)
        out = self.towncal("run", "--dry-run", rc=1)
        self.assertEqual([out.count("WOULD " + x) for x in ("UPDATE", "ADD", "DELETE")], [65, 0, 0])
        self.assertEqual((self.items("library"), self.writes()), (before, writes))

        self.limit(100)
        self.assertIn("0 events would be added, 65 changed, 4 as before", self.towncal("run", "--dry-run"))
        self.town.tell(TEAM, "500")
        self.town.pages[LIBRARY] = many_events(64)
        self.assertIn(" 0 events added, 64 changed, 0 as before, 4 kept, source not reached.", self.towncal("run", rc=1))
        self.limit()
        after = self.items("library")
        self.assertEqual((set(after), "DELETE" in self.caldav.asked), (set(before), False))
        entries = self.entries("library")
        self.assertEqual(sum("\r\nURL;VALUE=URI:%sevent/" % WEBSITE in e for e in entries.values()), 64)
        # as they were: the team, the event that left, and the dentist
        self.assertEqual(sum(before[p] == after[p] for p in before), 4 + 1 + 1)
        self.assertEqual([x in str(entries) for x in ("My note. Story 1", "My note. Game 10")], [False, True])

        self.town.tell(TEAM, "ok")
        self.wait_is_over()
        self.assertIn(" 0 events added, 0 changed, 1 deleted, 68 as before.", self.towncal("run"))
        self.assertIn(" 0 events added, 0 changed, 68 as before.", self.towncal("run"))
        self.assertEqual(set(before) - set(self.items("library")),
                         {p for p, (_etag, text) in before.items() if "SUMMARY:Story 64\r\n" in text})

    def test_what_force_does_beside_the_limit(self):
        """A higher limit lets the changes through and nothing else. --force also believes a big drop, whose events a
        mirror calendar then deletes, and asks a source that has a pause."""
        self.before_the_update(games=8)
        self.town.tell(TEAM, "short")
        self.limit(100)
        out = self.towncal("run")
        self.assertIn(" 0 events added, 65 changed, 1 as before.", out)
        self.assertIn("source_suspicious", out)
        out = self.towncal("run", "--force")
        self.assertIn(" 0 events added, 0 changed, 7 deleted, 66 as before.", out)
        self.assertIn("source_drop_accepted", out)
        self.town.tell(LIBRARY, "500")
        self.towncal("run", rc=1)
        self.town.tell(LIBRARY, "ok")
        asked = self.town.asked.count(LIBRARY)
        self.assertIn("has a pause until", self.towncal("run"))
        self.assertEqual(self.town.asked.count(LIBRARY), asked)
        self.towncal("run", "--force")
        self.assertEqual(self.town.asked.count(LIBRARY), asked + 1)

    def test_a_run_that_is_killed_while_it_writes(self):
        """The next run does the rest. Nothing is written twice, and nothing is deleted while the source is down."""
        self.start()
        self.town.tell(TEAM, "changed")
        before = self.items()
        self.towncal("run", rc=-9, program=("-c", KILLED))
        half = self.items()
        self.assertEqual((len(set(half.items()) - set(before.items())), set(before) - set(half)), (2, set()))
        self.town.tell(TEAM, "500")
        self.towncal("run", rc=1)
        self.assertEqual(self.items(), half)
        self.town.tell(TEAM, "ok")
        self.town.tell(TEAM, "changed")
        self.wait_is_over()
        self.assertIn("1 deleted, 2 as before.", self.towncal("run"))
        self.assertEqual(self.entries(), events(read(FIXTURES, "team-calendar-changed.ics").decode()))

    def test_a_first_run_that_is_killed(self):
        self.start(entries=0)
        self.towncal("run", rc=-9, program=("-c", KILLED))
        self.assertEqual(len(self.items()), 2)
        self.assertIn(" 2 events added, 0 changed, 2 as before.", self.towncal("run"))
        self.assertEqual(self.entries(), events(read(EXAMPLES, "expected", "team.ics").decode()))

    def test_a_source_that_comes_back(self):
        """After two failures the feed lists far fewer games: they stay. Then it is whole but for one: that one goes."""
        self.town.pages[TEAM] = many_games(8)
        self.start(entries=8)
        before = self.items()
        self.town.tell(TEAM, "500")
        for _n in range(2):
            self.towncal("run", rc=1)
            self.wait_is_over()
        self.town.tell(TEAM, "short")
        self.assertIn("source_suspicious", self.towncal("run"))
        self.assertEqual((self.items(), "DELETE" in self.caldav.asked), (before, False))
        self.town.pages[TEAM] = many_games(7)
        self.town.tell(TEAM, "ok")
        self.assertIn(" 0 events added, 0 changed, 1 deleted, 7 as before.", self.towncal("run"))
        gone, = set(before) - set(self.items())
        self.assertIn("SUMMARY:Game 17\r\n", before[gone][1])


class TestByHand(unittest.TestCase):
    def test_the_commands_that_it_prints(self):
        """fake_machines.py as a contributor starts it: its two commands work, and it takes orders."""
        with subprocess.Popen([sys.executable, os.path.join(ROOT, "tests", "fake_machines.py")], text=True,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as p:
            self.addCleanup(p.kill)
            text = "".join(iter(p.stdout.readline, '"help" lists them, and Ctrl-D ends it.\n'))
            commands = re.findall(r"(?m)^  python3 (.*)$", text)
            self.assertEqual([c.split()[-1] for c in commands], ["provision", "run"])
            for command in commands:
                subprocess.run([sys.executable, *command.split()], check=True, capture_output=True, timeout=60)
            out = p.communicate("show\nteam-schedule.ics 404\ncaldav\nnonsense 500\n", timeout=60)[0].splitlines()
        self.assertEqual((len(out), out[-3]), (9 + 3, "done"))
        self.assertTrue(all("do not know this order" in x for x in out[-2:]), out)
        self.assertFalse(os.path.exists(commands[0].split()[2]))         # its folder is gone with it


if __name__ == "__main__":
    unittest.main()
