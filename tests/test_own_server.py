# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 philymaniz
"""Optional: towncal against a CalDAV server of your own.

Skipped unless these environment variables are set:

    TOWNCAL_TEST_URL         caldav_url, for example http://127.0.0.1:8080
    TOWNCAL_TEST_PARENT      where the user's calendars are, for example /remote.php/dav/calendars/alice/
    TOWNCAL_TEST_USER        the user
    TOWNCAL_TEST_PASSWORD    its password (an app password where the server has them)

It makes one new calendar "towncal-test-..." there, writes made-up events, and removes that calendar at the end.
Nothing else on the server is changed, and no website is contacted.
"""
import contextlib
import io
import os
import re
import secrets
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import test_towncal as tt  # noqa: E402

es = tt.es
URL, PARENT, USER, PASSWORD = (os.environ.get("TOWNCAL_TEST_" + k, "") for k in ("URL", "PARENT", "USER", "PASSWORD"))
NAME = "Exampleton \u00c9v\u00e9nements & <More>"


def quiet(*_a):
    """No log."""


@unittest.skipUnless(URL and PARENT and USER, "TOWNCAL_TEST_URL, _PARENT, _USER, _PASSWORD not set (optional)")
class TestOwnServer(unittest.TestCase):
    def setUp(self):
        self.client = es.CalDAV(URL, USER, PASSWORD)
        self.coll = "%s/towncal-test-%s/" % (PARENT.rstrip("/"), secrets.token_hex(6))
        self.addCleanup(self.remove)

    def remove(self):
        with contextlib.suppress(es.DavError):
            self.client.req("DELETE", self.coll)

    def env(self, **over):
        env = tt.Env(provisioned=False, collection=self.coll, display_name=NAME, **over)
        env.client = self.client
        es.provision(env.cal, env.client, quiet, False)
        return env

    def run_ok(self, env, **kw):
        with contextlib.redirect_stderr(io.StringIO()):
            rc, c = env.run(**kw)
        self.assertEqual((rc, c["write_errors"], c["conflicts"]), (0, 0, 0), env.lines)
        return c

    def test_provision(self):
        self.assertIsNone(self.client.props(self.coll))
        env = self.env()
        props = self.client.props(self.coll)
        self.assertTrue(props["calendar"])
        self.assertEqual(props["displayname"], NAME)
        self.assertEqual(props["calendar-description"], env.cal["description"])
        self.assertEqual(es.provision(env.cal, env.client, quiet, False), "unchanged")
        env.cal["display_name"], env.cal["color"] = "Exampleton", "#112233FF"
        self.assertEqual(es.provision(env.cal, env.client, quiet, False), "updated")
        self.assertEqual(self.client.props(self.coll)["displayname"], "Exampleton")

    def test_add_repeat_change(self):
        env = self.env()
        self.assertEqual(self.run_ok(env)["added"], 3)
        items = self.client.list_items(self.coll)
        self.assertEqual(len(items), 3)
        self.assertTrue(all(h.startswith(self.coll) and e for h, (e, _t) in items.items()), list(items))
        self.assertEqual(self.run_ok(env)["unchanged"], 3)
        self.assertEqual(self.client.list_items(self.coll), items)
        env.web.pages[tt.LIBFEED] = tt.json.dumps([
            tt.lib_event(1, "Winter Story Time", "2026-12-19T15:00:00", "2026-12-19T16:00:00")])
        self.assertEqual(self.run_ok(env)["updated"], 1)
        after = self.client.list_items(self.coll)
        self.assertEqual(set(after), set(items))
        changed = [h for h in after if after[h] != items[h]]
        self.assertEqual(len(changed), 1)
        self.assertRegex(after[changed[0]][1], r"DTSTART[^\r\n]*20261219T150000")
        self.assertEqual(self.run_ok(env)["unchanged"], 3)
        with self.assertRaises(es.DavError):                    # an old ETag, and a file that is there already
            self.client.put(changed[0], after[changed[0]][1], etag=items[changed[0]][0])
        with self.assertRaises(es.DavError):
            self.client.put(changed[0], after[changed[0]][1])

    def test_mirror_delete(self):
        env = self.env(mirror_delete=True, source=[s for s in tt.config()["calendar"][0]["source"] if s["id"] != "chamber"])
        self.run_ok(env)
        self.run_ok(env)
        first = env.web.pages[tt.LIBFEED]
        env.web.pages[tt.LIBFEED] = tt.json.dumps([
            tt.lib_event(7, "Winter Craft Hour", "2026-12-20T15:00:00", "2026-12-20T16:00:00")])
        c = self.run_ok(env)
        self.assertEqual((c["added"], c["deleted"]), (1, 1), env.lines)
        self.assertEqual(len(self.client.list_items(self.coll)), 3)
        env.web.pages[tt.LIBFEED] = first                       # it is back, with the same UID (a server may have a trash bin)
        c = self.run_ok(env)
        self.assertEqual((c["added"], c["deleted"]), (1, 1), env.lines)
        self.assertEqual(self.run_ok(env)["unchanged"], 3)

    def test_letters(self):
        """What is written comes back, also letters outside ASCII and long lines: no update in the next run."""
        title = "F\u00eate d'hiver, caf\u00e9; \"th\u00e9\" \\ \u2744 \U0001f3b6 " + "very long " * 12
        env = self.env()
        env.web.pages[tt.LIBFEED] = tt.json.dumps([tt.lib_event(1, title, "2026-12-19T15:00:00", "2026-12-19T16:00:00")])
        self.run_ok(env)
        text = "".join(re.sub(r"\r?\n[ \t]", "", t) for _e, t in self.client.list_items(self.coll).values())
        self.assertIn("F\u00eate d'hiver\\, caf\u00e9\\; \"th\u00e9\" \\\\ \u2744 \U0001f3b6 very long", text)
        c = self.run_ok(env)
        self.assertEqual((c["added"], c["updated"]), (0, 0), env.lines)

    def test_wrong_password_is_refused(self):
        client = es.CalDAV(URL, USER, "wrong-" + secrets.token_hex(8))
        try:
            client.props(PARENT)
        except es.DavAuthError:
            return
        self.skipTest("this server asks for no password")


if __name__ == "__main__":
    unittest.main()
