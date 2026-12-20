# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 philymaniz
"""Optional: towncal against a real, throwaway Radicale server.

Skipped unless the radicale package is installed (pip install radicale). Starts Radicale on a free
127.0.0.1 port with its own temporary storage and a plain-text users file with a random password,
then runs provision and two syncs with the made-up fixture sources of test_towncal.py through the
real HTTP CalDAV client (MKCALENDAR, PROPFIND, REPORT, PUT with If-None-Match / If-Match).
No website is contacted; nothing outside the temporary directory is touched.
"""
import importlib.util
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

es = tt.es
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

    def test_wrong_password_is_refused(self):
        client = es.CalDAV(self.url, "towncal", "wrong-" + self.password)
        with self.assertRaises(es.DavError):
            client.props(tt.COLL)


if __name__ == "__main__":
    unittest.main()
