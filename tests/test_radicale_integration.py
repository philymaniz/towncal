# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 philymaniz
"""Optional: towncal against a real, throwaway Radicale server.

Skipped unless the radicale package is installed (pip install radicale). Starts Radicale on a free
127.0.0.1 port with its own temporary storage and a plain-text users file with a random password,
then runs provision and syncs through the real HTTP CalDAV client (MKCALENDAR, PROPFIND, REPORT,
PUT with If-None-Match / If-Match, DELETE): additions, updates, deletions with mirror_delete, and a
feed that fails. The sources are the made-up ones of test_towncal.py and the team of examples/.
No website is contacted; nothing outside the temporary directory is touched.
"""
import contextlib
import importlib.util
import io
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import test_towncal as tt  # noqa: E402
from test_examples import FEEDS, FIXTURES, read  # noqa: E402

es = tt.es
TEAM = "https://league.example.org/team-schedule.ics"
HAVE_RADICALE = importlib.util.find_spec("radicale") is not None


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@unittest.skipUnless(HAVE_RADICALE, "radicale not installed (optional integration test)")
class TestRadicale(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        t = cls.tmp.name
        cls.password = secrets.token_urlsafe(18)
        with open(os.path.join(t, "users"), "w") as f:
            f.write("towncal:%s\n" % cls.password)
        port = free_port()
        cls.url = "http://127.0.0.1:%d" % port
        with open(os.path.join(t, "config"), "w") as f:
            f.write("[server]\nhosts = 127.0.0.1:%d\n[auth]\ntype = htpasswd\nhtpasswd_filename = %s/users\n"
                    "htpasswd_encryption = plain\n[rights]\ntype = owner_only\n[storage]\n"
                    "filesystem_folder = %s/collections\n[logging]\nlevel = warning\n" % (port, t, t))
        cls.log = open(os.path.join(t, "radicale.log"), "w")
        cls.proc = subprocess.Popen([sys.executable, "-m", "radicale", "--config", os.path.join(t, "config")],
                                    stdout=cls.log, stderr=subprocess.STDOUT)
        for _ in range(100):
            try:
                urllib.request.urlopen(cls.url + "/.web/", timeout=1)
                break
            except urllib.error.HTTPError:
                break
            except OSError:
                time.sleep(0.1)
        else:
            cls.tearDownClass()
            raise RuntimeError("radicale did not start")

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(10)
        cls.log.close()
        cls.tmp.cleanup()

    def test_provision_sync_and_repeat(self):
        env = tt.Env(provisioned=False)
        env.client = es.CalDAV(self.url, "towncal", self.password)
        self.assertEqual(env.client.props(tt.COLL), None)
        es.provision(env.cal, env.client, lambda *a: None, False)
        self.assertEqual(env.client.props(tt.COLL)["displayname"], "Exampleton Events")
        es.provision(env.cal, env.client, lambda *a: None, False)        # idempotent

        rc, c = env.run()
        self.assertEqual(rc, 0, env.lines)
        self.assertEqual(c["added"], 3)
        items = env.client.list_items(tt.COLL)
        self.assertEqual(len(items), 3)
        self.assertTrue(all("X-EVENT-SYNC-KEYS:" in text for _etag, text in items.values()))

        rc, c = env.run()                                                   # nothing new: no writes
        self.assertEqual(rc, 0, env.lines)
        self.assertEqual(env.client.list_items(tt.COLL), items)

        env.web.pages[tt.LIBFEED] = tt.json.dumps([
            tt.lib_event(1, "Winter Story Time", "2026-12-19T15:00:00", "2026-12-19T16:00:00")])
        rc, c = env.run()                                                   # rescheduled: one If-Match update
        self.assertEqual(rc, 0, env.lines)
        after = env.client.list_items(tt.COLL)
        self.assertEqual(set(after), set(items))
        changed = [h for h in after if after[h][0] != items[h][0]]
        self.assertEqual(len(changed), 1)
        self.assertIn("20261219T150000", after[changed[0]][1])

        with self.assertRaises(es.DavError):                                # stale ETag is refused
            env.client.put(changed[0], after[changed[0]][1], etag=items[changed[0]][0])

    def team(self, name):
        """A new calendar with mirror_delete on the server, with the four games of examples/feeds."""
        source = {"id": "otters", "name": "Exampleton Otters", "type": "ics_feed", "feed_url": TEAM}
        env = tt.Env({TEAM: read(FEEDS, "team-schedule.ics")}, provisioned=False, collection="/towncal/%s/" % name,
                     mirror_delete=True, filters={}, source=[source])
        env.client = es.CalDAV(self.url, "towncal", self.password)
        es.provision(env.cal, env.client, lambda *a: None, False)
        self.assertEqual(self.sync(env), (0, 4, 0, 0))
        return env, env.client.list_items(env.cal["collection"])

    def sync(self, env):
        """(exit code, added, updated, deleted) of one run."""
        with contextlib.redirect_stderr(io.StringIO()):          # the warning that mirror_delete deletes
            rc, c = env.run()
        return rc, c["added"], c["updated"], c["deleted"]

    def test_mirror_delete(self):
        """A score, a new time, a cancellation, a new game, and one that left the schedule."""
        env, before = self.team("mirror")
        env.web.pages[TEAM] = read(FIXTURES, "team-schedule-changed.ics")
        self.assertEqual(self.sync(env), (0, 1, 3, 1), env.lines)
        after = env.client.list_items(env.cal["collection"])
        self.assertEqual((len(after), len(set(before) - set(after)), len(set(after) - set(before))), (4, 1, 1))
        gone = before[min(set(before) - set(after))][1]
        self.assertIn("SUMMARY:Otters at Herons", gone)
        text = "".join(t for _etag, t in after.values())
        for title in ("Herons at Otters (2-3)", "CANCELLED: Foxes at Otters", "Moles at Otters"):
            self.assertIn("SUMMARY:" + title, text)
        self.assertEqual(self.sync(env), (0, 0, 0, 0), env.lines)
        self.assertEqual(env.client.list_items(env.cal["collection"]), after)

    def test_a_failed_feed_changes_nothing(self):
        env, before = self.team("failed")
        for answer in (500, 404, "<html>maintenance</html>", ""):
            env.web.pages[TEAM] = answer
            with self.subTest(answer=answer):
                env.clock.t += 86400                             # after the pause of the failure before
                self.assertEqual(self.sync(env), (1, 0, 0, 0), env.lines)
                self.assertEqual(env.client.list_items(env.cal["collection"]), before)

    def test_wrong_password_is_refused(self):
        client = es.CalDAV(self.url, "towncal", "wrong-" + self.password)
        with self.assertRaises(es.DavError):
            client.props(tt.COLL)


if __name__ == "__main__":
    unittest.main()
