# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 philymaniz
"""Tests for "towncal setup": typed answers against made-up sites. What it writes must run as it is.

Run:  python3 -m unittest discover -s tests
"""
import contextlib
import io
import os
import re
import stat
import sys
import tempfile
import tomllib
import unittest
from unittest import mock

from test_discover import FEED, SOON, STAMP
from test_towncal import PASSWORD, Dav, es

TEAM = "https://team.example/schedule.ics"
SITES = {TEAM: FEED,
         "https://town.example/events": '<script type="application/ld+json">[%s]</script>' % ",".join(
             '{"@type": "Event", "name": "%s", "startDate": "%s", "url": "https://town.example/e/%d"}' % (n, STAMP, i)
             for i, n in enumerate(("Tree lighting", "Lantern walk"))) + '<a href="https://town.example/all.ics">iCal</a>',
         "https://town.example/all.ics": FEED.replace("UID:a", "UID:b").replace("Game night", "Book sale"),
         "https://many.example/all.ics": FEED.replace("UID:a", "UID:c").replace("END:VEVENT", "CATEGORIES:Arts & Crafts\\, Kids,Teens\nEND:VEVENT", 1)
             .replace("END:VCALENDAR", "BEGIN:VEVENT\nUID:d\nDTSTAMP:20260101T000000Z\nDTSTART;VALUE=DATE:%s\nSUMMARY:Tax help\nCATEGORIES:Seniors\n"
                      "END:VEVENT\nEND:VCALENDAR" % SOON.strftime("%Y%m%d")),
         "https://plain.example": "<html><body>Welcome to our shop</body></html>"}


class TestSetup(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = os.path.realpath(tmp.name)
        self.env = {"HOME": self.home, "TOWNCAL_PASSWORD": PASSWORD}
        self.conf = self.home + "/.config/towncal/towncal.toml"
        self.ics = self.home + "/family.ics"
        self.cron = None                 # the crontab, None: there is none
        self.cron_error = ""             # what "crontab -l" says instead

    def crontab(self, *args, text=None):
        """Stands for the program crontab: no test may touch a real one."""
        if self.cron_error:
            return 1, "", self.cron_error
        if args == ("-l",):
            return (0, self.cron, "") if self.cron is not None else (1, "", "no crontab for me\n")
        self.assertEqual(args, ("-",))
        self.cron = text
        return 0, "", ""

    def main(self, argv, answers=(), dav=None):
        """(exit code, stdout with the questions, stderr) of one call; an answer may be an exception."""
        answers = iter(answers)
        out, err = io.StringIO(), io.StringIO()

        def transport(url, headers, timeout, data=None):
            """Serve SITES; everything else is a 404."""
            return (200, {}, SITES[url].encode()) if url in SITES else (404, {}, b"")

        def typed(question):
            """The next answer; no more of them is the end of the input."""
            out.write(question + "\n")
            a = next(answers, EOFError())
            if isinstance(a, BaseException):
                raise a
            return a

        with mock.patch.dict(os.environ, self.env), mock.patch("builtins.input", typed), \
                mock.patch.object(es.time, "sleep"), mock.patch.object(es.Fetcher, "_wait", lambda *a: None), \
                mock.patch.object(es, "default_resolver", lambda host: ["192.0.2.1"]), \
                mock.patch.object(es, "crontab", self.crontab), mock.patch.object(sys, "argv", ["/opt/my env/tests"]), \
                mock.patch.object(es, "system_timezone", lambda: "America/New_York"), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = es.main(argv, transport=transport, dav_transport=dav, environ=self.env)
        self.assertEqual(list(answers), [], "every answer was asked for:\n" + out.getvalue())
        return rc, out.getvalue(), err.getvalue()

    def files(self):
        """All files below the home folder."""
        return sorted(os.path.join(d, f)[len(self.home) + 1:] for d, _s, names in os.walk(self.home) for f in names)

    def config(self, path=None):
        with open(path or self.conf, "rb") as f:
            return tomllib.load(f)

    def test_a_file_then_two_runs_without_an_edit(self):
        rc, out, _err = self.main(["setup"], ["Our Family", "", TEAM, "town.example/events", "all", "", "", "", ""])
        self.assertEqual(rc, 0, out)
        cal, = self.config()["calendar"]
        self.assertEqual((cal["name"], cal["display_name"], cal["timezone"], cal["file"]),
                         ("our-family", "Our Family", "America/New_York", self.home + "/our-family.ics"))
        self.assertEqual([s["type"] for s in cal["source"]], ["ics_feed", "ics_feed", "jsonld_page"])
        self.assertEqual(os.stat(self.conf).st_mode & 0o777, 0o600)
        self.assertEqual(self.files(), [".config/towncal/towncal.toml"])
        self.assertIn("  towncal run --dry-run   # shows", out)
        rc, out, err = self.main(["run", "--dry-run"])
        self.assertEqual((rc, out.count("WOULD ADD")), (0, 4), err)
        for added, unchanged in ((4, 0), (0, 4)):
            rc, out, err = self.main(["run"])
            self.assertEqual(rc, 0, err)
            self.assertNotIn("level=warn", err)
            self.assertIn("Our Family: %d events added, 0 changed, %d as before." % (added, unchanged), out)
            with open(cal["file"]) as f:
                text = f.read()
            self.assertEqual(sorted(re.findall(r"SUMMARY:(.*)", text)), ["Book sale", "Game night", "Lantern walk", "Tree lighting"])

    def test_wrong_answers_are_explained_and_asked_again(self):
        with open(self.ics, "w") as f:
            f.write("mine")
        rc, out, _err = self.main(["setup"], [
            "", "New York", "America/New_Yrok", "Europe/Berlin", "", "not a site", "plain.example", "https://gone.example/",
            TEAM, TEAM, "", "3", "1", "~/family.ics", "~/nowhere/x.ics", "~/family.txt", "~/family2.ics", "yes"])
        self.assertEqual(rc, 0, out)
        for words in ("There is no time zone 'New York'. Did you mean America/New_York", "Did you mean America/New_York?",
                      "At least one is needed", "That is not the address of a website", "This site cannot be used: it has no calendar",
                      "towncal could not read it, see above", "status 404", "This one is in the calendar already",
                      "Write numbers from 1 to 2", "family.ics exists already and stays as it is",
                      "nowhere does not exist. Create it first", "not the name of an .ics file"):
            self.assertIn(words, out)
        cal, = self.config()["calendar"]
        self.assertEqual((cal["timezone"], cal["file"], len(cal["source"])), ("Europe/Berlin", self.home + "/family2.ics", 1))
        with open(self.ics) as f:
            self.assertEqual(f.read(), "mine")

    def test_giving_up_at_any_question_writes_nothing(self):
        full = ["Family", "", TEAM, "", "1", "", "yes"]
        for stop, want in ((EOFError(), 1), (KeyboardInterrupt(), 130)):
            for n in range(len(full)):
                rc, out, _err = self.main(["setup"], full[:n] + [stop])
                self.assertEqual((rc, self.files()), (want, []), (n, out))
                self.assertIn("Stopped, nothing was written.", out)
        rc, out, _err = self.main(["setup"], full[:-1] + ["no"])
        self.assertEqual((rc, self.files()), (1, []))

    def test_an_existing_config_stays_and_the_second_has_its_own_state(self):
        answers = ["Family", "", TEAM, "", "", "", ""]
        self.assertEqual(self.main(["setup"], answers)[0], 0)
        with open(self.conf) as f:
            before = f.read()
        second = self.home + "/second one.toml"
        rc, out, _err = self.main(["setup"], [self.conf, second] + answers[:5] + ["~/two.ics", ""])
        self.assertEqual(rc, 0, out)
        self.assertIn("There is a config already, it stays as it is: " + self.conf, out)
        self.assertIn("  towncal --config '%s' run --dry-run" % second, out)
        with open(self.conf) as f:
            self.assertEqual(f.read(), before)
        for argv in (["run"], ["--config", second, "run"]):       # the same calendar name, no shared state
            rc, out, err = self.main(argv)
            self.assertIn("Family: 1 event added", out, err)
        # a file that appears while the questions are asked is not overwritten either
        third = self.home + "/third.toml"

        def late(path):
            with open(third, "w") as f:
                f.write("x")
            return real(path)
        real = es.load_config
        with mock.patch.object(es, "load_config", late):
            rc, out, _err = self.main(["--config", third, "setup"], answers[:5] + ["~/three.ics", ""])
        self.assertEqual(rc, 1)
        self.assertIn("Nothing was written: ", out)
        with open(third) as f:
            self.assertEqual(f.read(), "x")

    def test_a_calendar_on_a_server(self):
        dav = Dav()
        rc, out, _err = self.main(["setup"], ["Exampleton Events", "", TEAM, "", "2", "http://dav.example.org", "http://127.0.0.1:5232",
                                              "", "towncal", "/x", "", "", ""])
        self.assertEqual(rc, 0, out)
        self.assertIn("sends the password unencrypted", out)
        self.assertIn("collection must look like /user/name/", out)
        self.assertNotIn(PASSWORD, out)
        cfg = self.config()
        self.assertEqual((cfg["global"]["caldav_url"], cfg["calendar"][0]["collection"]),
                         ("http://127.0.0.1:5232", "/towncal/exampleton-events/"))
        self.assertLess(out.index("cat > "), out.index("towncal provision"))
        with open(self.home + "/.config/towncal/caldav.pass", "w") as f:
            f.write(PASSWORD + "\n")
        os.chmod(f.name, 0o600)
        for argv, words in ((["provision"], "created"), (["run"], "1 event added"), (["run"], "0 events added, 0 changed, 1 as before")):
            rc, out, err = self.main(argv, dav=dav)
            self.assertEqual(rc, 0, err)
            self.assertIn(words, out)
        self.assertEqual(len(dav.items), 1)

    def test_text_that_would_break_the_config(self):
        rc, out, _err = self.main(["setup"], ['A "b" \\ ü\x7f', "", TEAM, "", "", "~/a.ics", ""])
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.config()["calendar"][0]["display_name"], 'A "b" \\ ü\x7f')

    def test_categories(self):
        """The choice becomes only_category, and a run with it takes exactly those events."""
        url = "https://many.example/all.ics"
        rc, out, _err = self.main(["setup"], ["", "", url, "none", "9", "1,4", "", "", "", ""])
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"1\. Arts & Crafts   \(such as: Game night\)\n +2\. Kids .*\n +3\. Seniors   \(such as: Tax help\)\n +4\. Teens")
        self.assertEqual(out.count("Write numbers from 1 to 4, such as \"1\" or \"1,2\", or \"all\"."), 2)
        src, = self.config()["calendar"][0]["source"]
        self.assertEqual(src["only_category"], [es.category_pattern("Arts & Crafts"), es.category_pattern("Teens")])
        self.main(["run"])
        with open(self.ics) as f:
            self.assertEqual(re.findall(r"SUMMARY:(.*)", f.read()), ["Game night"])
        for answer in ("", "all"):
            os.unlink(self.conf)
            os.unlink(self.ics) if os.path.exists(self.ics) else None
            self.assertEqual(self.main(["setup"], ["", "", url, answer, "", "", "", ""])[0], 0)
            self.assertNotIn("only_category", self.config()["calendar"][0]["source"][0])

    def test_categories_of_civicplus_and_too_many(self):
        q = es.Questions(lambda text: said.append(text))
        said, keys = [], {"base_url": "https://town.example", "categories": {"25": "Events", "7": "Parks", "9": "Events"}}
        with mock.patch("builtins.input", lambda text: "2-3" if not said[-1].startswith("  Write") else "2,3"):
            got = es.setup_categories(q, "civicplus_calendar", keys, {"Parks": "Picnic"})
        self.assertEqual(got, {"base_url": "https://town.example", "categories": {"7": "Parks", "9": "Events"}})
        self.assertIn("    2. Parks   (such as: Picnic)", said)
        many = {"C%d" % n: "x" for n in range(es.SETUP_CATEGORIES + 1)}
        self.assertIs(es.setup_categories(q, "ics_feed", keys, many), keys)
        self.assertIn("too many to choose from", said[-1])
        self.assertIs(es.setup_categories(q, "ics_feed", keys, {"One": "x"}), keys)

    def test_a_category_is_not_found_in_another(self):
        for name in ("Art", "A+B (x)", "Kid's", "K-5", "a.b", "Caf\u00e9"):
            pat = re.compile(es.category_pattern(name))
            for text in (name, "X, " + name, name + ", X", "X, %s, Y" % name, "X,  %s ,Y" % name, name + "\u00a0", "X,%s" % name):
                self.assertTrue(pat.search(text), (name, text))
            for text in ("", name + "s", "X" + name, "Smart" + name, "X %s Y" % name, "aXb", "AB (x)"):
                self.assertFalse(pat.search(text), (name, text))

    def ready(self, *answers):
        """A config made by setup, with these answers to its question about the schedule."""
        rc, out, _err = self.main(["setup"], ["Family", "", TEAM, "", "", "", "yes"] + list(answers))
        self.assertEqual(rc, 0, out)
        return out

    MINE = "# my jobs\nMAILTO=me\n5 4 * * * backup --at 100\\%\n"

    def test_setup_offers_the_schedule(self):
        self.cron = self.MINE
        out = self.ready("", "maybe", "yes")
        self.assertIn("Write yes or no.", out)
        self.assertTrue(self.cron.startswith(self.MINE))
        line, = self.cron[len(self.MINE):].splitlines()
        self.assertRegex(line, r"^\d+ 6,11,16,21 \* \* \* \S+ \S+/towncal\.py --config %s run > %s/last-run\.txt 2>&1 # towncal schedule [0-9a-f]{12}$" % (
            re.escape(self.conf), re.escape(self.home + "/.local/state/towncal")))
        self.assertLess(out.index(line), out.index("Add it?"))       # shown before the question
        self.assertNotIn("towncal schedule        #", out)
        self.assertTrue(os.path.isdir(self.home + "/.local/state/towncal"))
        rc, out, _err = self.main(["schedule"])                      # a second time: nothing to do
        self.assertEqual((rc, self.cron.count("towncal schedule")), (0, 1))
        self.assertIn("It is in your crontab already", out)
        rc, out, _err = self.main(["schedule", "--remove"])
        self.assertEqual((rc, self.cron), (0, self.MINE))
        self.assertIn("There is no line", self.main(["schedule", "--remove"])[1])
        self.assertEqual(self.cron, self.MINE)

    def test_no_or_giving_up_leaves_the_crontab_and_the_config(self):
        for answer in ("no", EOFError(), KeyboardInterrupt()):
            for cron in (None, self.MINE):
                self.cron = cron
                out = self.ready(answer)
                self.assertEqual(self.cron, cron)
                self.assertIn("  towncal schedule        #", out)
                self.assertNotIn("nothing was written", out)
                rc, out, _err = self.main(["schedule"], [answer])
                self.assertEqual((rc, self.cron), (130 if isinstance(answer, KeyboardInterrupt) else 1, cron))
                os.unlink(self.conf)

    def test_a_crontab_that_cannot_be_read_is_not_replaced(self):
        self.ready("no")
        self.cron, self.cron_error = self.MINE, "crontab: you are not allowed to use this program\n"
        rc, out, _err = self.main(["schedule"])
        self.assertEqual((rc, self.cron), (1, self.MINE))
        self.assertIn("not allowed to use this program", out)
        self.assertIn("6,11,16,21 * * *", out)                       # to do it by hand
        self.assertEqual(self.main(["schedule", "--remove"])[0], 1)

    def test_a_crontab_that_changes_meanwhile(self):
        self.ready("no")
        texts = iter([(0, "a\n", ""), (0, "b\n", "")])
        with mock.patch.object(self, "crontab", lambda *a, text=None: next(texts)):       # a write would be a third call
            rc, out, _err = self.main(["schedule"], ["yes"])
        self.assertEqual(rc, 1)
        self.assertIn("changed by something else", out)

    def test_an_old_line_is_replaced_and_no_newline_at_the_end(self):
        self.ready("no")
        mark = es.schedule_mark(self.conf)
        self.cron = "1 1 * * * old " + mark + "\n2 2 * * * other # towncal schedule 000000000000\n3 3 * * * last"
        rc, out, _err = self.main(["schedule"], ["y"])
        self.assertEqual(rc, 0, out)
        self.assertIn("it replaces the one that is there", out)
        rows = self.cron.splitlines()
        self.assertEqual(rows[:2], ["2 2 * * * other # towncal schedule 000000000000", "3 3 * * * last"])
        self.assertEqual((len(rows), rows[2].endswith(mark), self.cron[-1]), (3, True, "\n"))

    def test_spaces_around_categories(self):
        """A feed may write "Kids , Seniors": what was chosen must still be found."""
        url = "https://many.example/all.ics"
        for text in ("Kids, Seniors", "Kids , Seniors", "Seniors\u00a0,Kids"):
            for answer in ("1", "2"):
                with self.subTest(text=text, answer=answer), mock.patch.dict(SITES, {url: FEED.replace("END:VEVENT", "CATEGORIES:%s\nEND:VEVENT" % text)}):
                    self.assertEqual(self.main(["setup"], ["", "", url, answer, "", "", "", ""])[0], 0)
                    self.assertIn("1 event added", self.main(["run"])[1])
                    os.unlink(self.conf)
                    os.unlink(self.ics)

    def test_foreign_lines_keep_every_byte(self):
        """Carriage returns and form feeds are part of a line, and a header of the program is not the user's."""
        self.ready("no")
        mine = "A=1\r\n0 1 * * * a\rb\n\x0c\u2028x " + es.schedule_mark(self.conf) + "y\n"
        self.cron = mine
        self.assertEqual(self.main(["schedule"], ["yes"])[0], 0)
        self.assertTrue(self.cron.startswith(mine))
        self.assertEqual((self.main(["schedule", "--remove"])[0], self.cron), (0, mine))
        head = "# DO NOT EDIT THIS FILE - edit the master and reinstall.\n# (- installed on Thu)\n# (Cron version V5.0)\n"
        real = self.crontab

        def with_header(*args, text=None):
            """A crontab program that prints its header."""
            rc, out, err = real(*args, text=text)
            return rc, head + out if args == ("-l",) and not rc else out, err
        with mock.patch.object(self, "crontab", with_header):
            self.assertIn("Added.", self.main(["schedule"], ["yes"])[1])
            self.assertIn("Taken out.", self.main(["schedule", "--remove"])[1])
        self.assertEqual(self.cron, mine)

    def test_what_is_said_after_a_write_that_went_wrong(self):
        """What the crontab holds afterwards counts, not how the program ended."""
        self.ready("no")
        real = self.crontab
        for trouble in (KeyboardInterrupt(), es.ScheduleError("timeout")):
            for written in ("all", "nothing", "half"):
                def broken(*args, text=None, trouble=trouble, written=written):
                    """Writes all, nothing or a part, and then fails."""
                    if args == ("-l",):
                        return real(*args)
                    self.cron = {"all": text, "nothing": self.cron, "half": text[:9]}[written]
                    raise trouble
                for argv, answers, good in ((["schedule"], ["yes"], "Added."), (["schedule", "--remove"], [], "Taken out.")):
                    with self.subTest(trouble=trouble, written=written, argv=argv):
                        self.cron = self.MINE
                        if not answers:
                            self.main(["schedule"], ["yes"])
                        with mock.patch.object(self, "crontab", broken):
                            rc, out, _err = self.main(argv, answers)
                        self.assertEqual(rc, 0 if written == "all" else 1, out)
                        self.assertIn({"all": good, "nothing": "No schedule was added" if answers else "Nothing was changed",
                                       "half": "Look at your crontab"}[written], out)

    def test_the_command_to_type(self):
        """The name alone only when the shell finds this towncal by it."""
        folder = self.home + "/my venv"
        os.mkdir(folder)
        tool = folder + "/towncal"
        with open(tool, "w") as f:
            f.write("#!/bin/sh\n")
        os.chmod(tool, 0o755)
        default = es.default_config_path(self.env)
        for path, argv0, want in (("/nothing", tool, "'%s'" % tool), (folder, tool, "towncal"), ("/nothing", "/x/tests", "towncal"),
                                  (folder, es.__file__, "towncal"), ("/nothing", es.__file__, es.shlex.join([sys.executable, es.__file__]))):
            with mock.patch.dict(os.environ, {"PATH": path}), mock.patch.object(sys, "argv", [argv0]):
                self.assertEqual(es.towncal_command(default, self.env), want)
                self.assertEqual(es.towncal_command("/c d", self.env), want + " --config '/c d'")

    def test_what_cron_does_not_have(self):
        """No environment: a password or key from there, and XDG_STATE_HOME."""
        self.ready("no")
        with open(self.conf) as f:
            text = f.read()
        with open(self.conf, "w") as f:
            f.write(text.replace("file = ", 'collection = "/u/c/"\n# ').replace("[global]", '[global]\ncaldav_url = "https://dav.example.org"\ncaldav_user = "u"'))
        rc, out, _err = self.main(["schedule"])
        self.assertEqual((rc, self.cron), (1, None))
        self.assertIn("Set password_file in [global] first", out)
        with open(self.conf, "w") as f:
            f.write(text.replace("[global]", '[global]\nstate_dir = "state"'))
        self.assertIn("must be a full path", self.main(["schedule"])[1])
        self.assertIsNone(self.cron)
        self.assertEqual(self.main(["--config", self.home + "/none.toml", "schedule"])[0], 3)
        line, output = es.schedule_line("/a b/50%.toml", "/st", {"XDG_STATE_HOME": "/x y"})
        self.assertIn(" env 'XDG_STATE_HOME=/x y' ", line)
        self.assertIn(" --config '/a b/50\\%.toml' run > /st/last-run.txt 2>&1 # ", line)
        with self.assertRaises(es.ScheduleError):
            es.schedule_line("/a\nb", "/st", {})

    def test_the_real_calls(self):
        """The program crontab itself, as a script in PATH that keeps its table in a file."""
        self.ready("no")
        table, tool = self.home + "/table", self.home + "/crontab"
        with open(tool, "w") as f:
            f.write('#!/bin/sh\ncase "$1" in\n-l) [ -f "%s" ] || { echo "no crontab for $LC_ALL" >&2; exit 1; }; /bin/cat "%s";;\n'
                    '-) /bin/cat > "%s";;\nesac\n' % (table, table, table))
        os.chmod(tool, stat.S_IRWXU)
        with mock.patch.dict(os.environ, {"PATH": self.home}):
            es.write_crontab(es.read_crontab(), "caf\udce9\r\n")          # a byte that is no UTF-8
            self.assertEqual(es.read_crontab(), "caf\udce9\r\n")
        with open(table, "rb") as f:
            self.assertEqual(f.read(), b"caf\xe9\r\n")
        with mock.patch.dict(os.environ, {"PATH": self.home + "/nothing"}), self.assertRaisesRegex(es.ScheduleError, "does not work here"):
            es.read_crontab()


if __name__ == "__main__":
    unittest.main()
