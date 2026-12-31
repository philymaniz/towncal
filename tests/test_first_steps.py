# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 philymaniz
"""What a newcomer meets when something is not set up yet: each message must say what to do."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest import mock

from test_sports import nhl
from test_towncal import ROOT, Dav, Web, es


class TestQuickStart(unittest.TestCase):
    """The config of the README's quick start, copied out of it, with made-up games."""

    def test_the_config_runs_twice_without_a_second_entry(self):
        with open(os.path.join(ROOT, "README.md"), encoding="utf-8") as f:
            part = f.read().split("## Quick start")[1].split("\n## ")[0]
        conf = part.split("<<'END'\n")[1].split("\nEND\n")[0]
        soon = es.dt.date.today() + es.dt.timedelta(days=5)
        games = {"games": [nhl(n, "%sT23:00:00Z" % d, str(d)) for n, d in enumerate(soon + es.dt.timedelta(days=2 * k) for k in range(3))]}
        web = Web({"https://api-web.nhle.com/v1/club-schedule-season/BOS/now": json.dumps(games)})
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"HOME": home}), \
                mock.patch.object(es, "default_resolver", lambda host: ["192.0.2.1"]):
            path = es.default_config_path({})
            self.assertIn("cat > ~" + path[len(home):], part)
            os.makedirs(os.path.dirname(path))
            with open(path, "w", encoding="utf-8") as f:
                f.write(conf)
            for words in ("Family: 3 events added, 0 changed, 0 as before.", "Family: 0 events added, 0 changed, 3 as before."):
                self.assertIn(words.replace("3", "45"), part)
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    rc = es.main(["run"], transport=web, environ={})
                self.assertEqual(rc, 0, err.getvalue())
                self.assertNotIn("level=warn", err.getvalue())
                self.assertIn("%s\n  Calendar: %s/family.ics\n" % (words, home), out.getvalue())
                with open(home + "/family.ics", encoding="utf-8") as f:
                    self.assertEqual(f.read().count("BEGIN:VEVENT"), 3)


class TestFirstSteps(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        with open(os.path.join(ROOT, "towncal.example.toml"), encoding="utf-8") as f:
            self.text = f.read().replace("~/.local/state/towncal", self.dir + "/state").replace(
                "~/.config/towncal", self.dir)
        self.secret(0o600)

    def secret(self, mode):
        path = os.path.join(self.dir, "caldav.pass")
        with open(path, "w") as f:
            f.write("s3cret-test-password\n")
        os.chmod(path, mode)
        return path

    def main(self, *argv, text=None, dav=None):
        """(exit code, stderr) of one call with the config text."""
        conf = os.path.join(self.dir, "towncal.toml")
        with open(conf, "w", encoding="utf-8") as f:
            f.write(self.text if text is None else text)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = es.main(["--config", conf, *argv], transport=Web({}), dav_transport=dav or Dav())
        return rc, err.getvalue()

    def test_config_trouble_is_one_line_that_says_what_to_do(self):
        for text, words in (
                ("a = = b", ("config_invalid", "line 1")),
                (self.text.replace("America/Chicago", "America/Chicgo", 1), ("exampleton-events", "America/Chicgo", "Europe/Berlin")),
                (self.text.replace('timezone = "America/Chicago"', "timezone = 5", 1), ("unknown time zone 5",)),
                (self.text.replace('timezone = "America/Chicago"', "", 1), ("'exampleton-events' needs timezone",))):
            rc, err = self.main("run", text=text)
            self.assertEqual((rc, err.count("\n")), (3, 1), err)
            self.assertNotIn("crashed", err)
            for w in ("towncal.toml",) + words:
                self.assertIn(w, err)

    def test_no_config_file_names_the_example(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = es.main(["--config", self.dir + "/none.toml", "status"])
        self.assertEqual(rc, 3)
        for w in ("none.toml", "towncal.example.toml", "--config"):
            self.assertIn(w, err.getvalue())

    def test_an_unknown_calendar_name_is_an_error(self):
        for cmd in ("run", "provision", "status"):
            rc, err = self.main(cmd, "--calendar", "nope")
            self.assertEqual(rc, 3, cmd)
            self.assertIn("'nope'; there is: exampleton-events", err)

    def test_password_file(self):
        path = self.secret(0o644)
        rc, err = self.main("run", "--dry-run")
        self.assertEqual(rc, 2)
        self.assertIn("chmod 600 " + path, err)
        os.remove(path)
        rc, err = self.main("run", "--dry-run")
        self.assertEqual(rc, 2)
        self.assertIn("there is no such file; write the password", err)

    def test_login_refused_and_foreign_collection(self):
        dav = Dav()
        dav.password = "another"
        rc, err = self.main("run", "--dry-run", dav=dav)
        self.assertEqual(rc, 2)
        self.assertIn("check caldav_user and the password", err)
        rc, err = self.main("provision", dav=lambda *a: (403, {}, b""))
        self.assertEqual(rc, 2)
        self.assertIn("check collection in the config", err)
        rc, err = self.main("provision", dav=lambda *a: (405, {}, b""))
        self.assertEqual(rc, 2)
        self.assertIn("is caldav_url a CalDAV server?", err)

    def test_a_calendar_without_sources_says_so(self):
        """The example's sources are deleted and no other one is there yet: "ok" alone would puzzle."""
        rc, err = self.main("run", "--dry-run", text=self.text[:self.text.index("[[calendar.source]]")])
        self.assertEqual((rc, err.count("no_sources")), (0, 1), err)
        self.assertIn("there is no [[calendar.source]] below it", err)

    def test_discover_on_a_private_address(self):
        """It has no config, so it must not send the user to a setting there."""
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = es.main(["discover", "http://127.0.0.1:9/"])
        self.assertEqual(rc, 1)
        self.assertIn("discover reads public addresses only", out.getvalue())
        self.assertNotIn("allow_private_hosts", out.getvalue())

    def test_unreachable_server_is_named_without_a_password(self):
        with self.assertRaises(es.DavError) as e:
            es.http_transport("PROPFIND", "http://alice:hidden@127.0.0.1:9/x/", {}, None, 5)
        self.assertIn("http://127.0.0.1:9 unreachable", str(e.exception))
        self.assertNotIn("hidden", str(e.exception))


if __name__ == "__main__":
    unittest.main()
