# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 philymaniz
"""A fake town and a fake CalDAV server on this computer, which misbehave when they are told to. To try towncal with
them by hand:

    python3 tests/fake_machines.py

It starts both, says which commands to type in another terminal, and then takes these orders:

    FEED 404             (410, 500, 503, ...) this answer in place of the feed
    FEED 503 7200        the same with Retry-After: 7200 seconds
    FEED cut             the answer ends in the middle
    FEED slow 60         the answer takes 60 seconds
    FEED empty           a feed without events
    FEED short           only its first event
    FEED changed         the team only: a score, a new time, a cancellation, a new game, and one that is gone
    FEED ok              all is well again
    robots.txt disallow  nothing may be read (the other orders work for robots.txt as well)
    caldav password      the server wants another password
    caldav 500 2         it takes two more changes, and answers every later one with 500
    caldav edit          somebody edits every entry, just after the next run has read the calendar
    caldav silent        it does not answer
    caldav ok            all is well again
    show                 the entries on the CalDAV server

FEED is the name of a file in examples/feeds. The files are read for each request, so a change in one of them counts
at once. Both listen on 127.0.0.1 only, on ports that the system picks. tests/test_fake_machines.py gives them the same
orders.
"""
import hashlib
import http.server
import json
import os
import re
import sys
import tempfile
import threading

from test_examples import EXAMPLES, FEEDS, FIXTURES, NAMES, ROOT, read
from test_towncal import PASSWORD, Dav

CHANGED = {"team-schedule.ics": "team-schedule-changed.ics"}


def first_events(name, body, count):
    """A feed with only its first events (none with 0)."""
    text = body.decode()
    if name.endswith(".json"):
        return json.dumps(json.loads(text)[:count]).encode()
    if name.endswith(".html"):
        return re.sub(r"(?s)(ld\+json\">)(.*?)(</script>)",
                      lambda m: m[1] + json.dumps(json.loads(m[2])[:count]) + m[3], text).encode()
    event = r"(?s)BEGIN:VEVENT.*?END:VEVENT\r\n" if name.endswith(".ics") else r"(?s)<item>.*?</item>\n"
    for more in re.findall(event, text)[count:]:
        text = text.replace(more, "")
    return text.encode()


class Machine(http.server.ThreadingHTTPServer):
    """A web server on a free port of 127.0.0.1, from "with" to its end. stopping ends every wait."""

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.stopping = threading.Event()
        self.url = "http://127.0.0.1:%d" % self.server_port

    def __enter__(self):
        threading.Thread(target=self.serve_forever, args=(0.02,), daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.stopping.set()
        self.shutdown()
        self.server_close()

    def handle_error(self, request, client_address):
        """A client that hangs up, as after a timeout, is no error here. Everything else is one."""
        if not isinstance(sys.exception(), ConnectionError):
            super().handle_error(request, client_address)


class Handler(http.server.BaseHTTPRequestHandler):
    """Hands each request to the machine, whose answer is (status, headers, body), or None for no answer."""

    def handle_any(self):
        """Any method."""
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        answer = self.server.answer(self.command, self.path, self.headers, body)
        if answer is None:
            return
        status, headers, body = answer
        self.send_response(status)
        for name, value in {"Content-Length": str(len(body)), **headers}.items():
            self.send_header(name, value)
        self.end_headers()
        if status != 304:
            self.wfile.write(body)

    do_GET = do_PUT = do_DELETE = do_PROPFIND = do_PROPPATCH = do_REPORT = do_MKCALENDAR = handle_any

    def log_message(self, *args):
        """No log."""


class Town(Machine):
    """The websites of the town, the library, and the team. pages: a body for a name, in place of the file."""

    def __init__(self):
        super().__init__()
        self.pages, self.orders, self.asked = {}, {}, []

    def tell(self, name, what, number=""):
        """An order of the list at the top, for one feed."""
        if name != "robots.txt" and name not in os.listdir(FEEDS):
            raise ValueError("no such feed")
        if not (what in ("ok", "cut", "empty", "short", "disallow") or what.isdecimal() and 200 <= int(what) < 600 or
                what == "slow" and float(number) >= 0 or what == "changed" and name in CHANGED):
            raise ValueError("no such order")
        self.orders[name] = (what, number)

    def page(self, name, what):
        """The body of a feed."""
        if name == "robots.txt":
            return b"User-agent: *\nDisallow: /\n" if what == "disallow" else b"User-agent: *\nAllow: /\n"
        body = read(FIXTURES, CHANGED[name]) if what == "changed" else self.pages.get(name) or read(FEEDS, name)
        return first_events(name, body, {"empty": 0, "short": 1}[what]) if what in ("empty", "short") else body

    def answer(self, _method, path, headers, _body):
        """The feed, or what was ordered in its place."""
        name = path.partition("?")[0][1:]
        self.asked.append(name)
        if name != "robots.txt" and name not in os.listdir(FEEDS):
            return 404, {}, b""
        what, number = self.orders.get(name, ("ok", ""))
        if what.isdecimal():
            return int(what), {"Retry-After": number} if number else {}, b""
        if what == "slow":
            self.stopping.wait(float(number))
        body = self.page(name, what)
        if what == "cut":
            return 200, {"Content-Length": str(len(body))}, body[:len(body) // 2]
        etag = '"%s"' % hashlib.sha256(body).hexdigest()[:16]
        return (304 if headers.get("If-None-Match") == etag else 200), {"ETag": etag}, body


class CalDAVServer(Machine):
    """The calendars of the user towncal, each the in-memory one of test_towncal.py."""

    def __init__(self):
        super().__init__()
        self.calendars, self.order, self.lock = {}, ("ok", ""), threading.Lock()
        self.left = 0                                    # changes that it still takes before it fails
        self.asked = []                                  # the method of each request

    def tell(self, what, number=""):
        """An order of the list at the top, for the server."""
        if not (what in ("ok", "password", "edit", "silent") or what.isdecimal() and 400 <= int(what) < 600):
            raise ValueError("no such order")
        self.order, self.left = (what, number), int(number or 0)

    def calendar(self, path):
        """The calendar that a path is in: /user/calendar/entry.ics."""
        collection = "/".join(path.split("/")[:3]) + "/"
        return self.calendars.setdefault(collection, Dav(collection))

    def answer(self, method, path, headers, body):
        """What the calendar says, or what was ordered in its place."""
        what = self.order[0]
        self.asked.append(method)
        if what == "silent":
            self.stopping.wait()
            return None
        with self.lock:
            dav = self.calendar(path)
            dav.password = "another password" if what == "password" else PASSWORD
            if what.isdecimal() and method in ("PUT", "DELETE"):
                if not self.left:
                    return int(what), {}, b""
                self.left -= 1
            # the in-memory calendar knows itself by the address that the other tests give it
            answer = dav(method, "http://127.0.0.1:5232" + path, headers, body, 0)
            if what == "edit" and method == "REPORT":
                self.order = ("ok", "")
                for href, (etag, text) in dav.items.items():
                    dav.items[href] = ('"edited-%s' % etag[1:], text.replace("\r\nSUMMARY:", "\r\nSUMMARY:My note. "))
            return answer

    def show(self):
        """The entries as text, a line for each."""
        return "\n".join("%s %s %s" % (path, *entry) for path, dav in sorted(self.calendars.items())
                         for entry in dav.summaries()) or "no entries"


def write_config(folder, town, caldav, names=NAMES):
    """The configs of examples/ as one, with both machines in place of the websites and the calendar files."""
    password, config = os.path.join(folder, "caldav.pass"), os.path.join(folder, "towncal.toml")
    with open(os.open(password, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        f.write(PASSWORD + "\n")
    text = ('[global]\ncaldav_url = "%s"\ncaldav_user = "towncal"\npassword_file = "%s"\nstate_dir = "%s/state"\n'
            'allow_private_hosts = ["127.0.0.1"]\nmin_delay = 0\n' % (caldav.url, password, folder))
    for name in names:
        calendar = read(EXAMPLES, name + ".toml").decode().partition("[[calendar]]")[2]
        calendar = re.sub(r"(?m)^file = .*", 'collection = "/towncal/%s/"' % name, calendar)
        calendar = calendar.replace('"jsonld_page"\n', '"jsonld_page"\npage_max_age_hours = 0\n')    # ask in every run
        text += "\n[[calendar]]" + calendar.replace("http://127.0.0.1:8000", town.url)
    with open(config, "w", encoding="utf-8") as f:
        f.write(text)
    return config


def main():
    """By hand: start both, say what to type, and take orders until the end of the input."""
    with Town() as town, CalDAVServer() as caldav, tempfile.TemporaryDirectory() as folder:
        config = write_config(folder, town, caldav)
        command = "python3 %s --config %s" % (os.path.join(ROOT, "towncal.py"), config)
        print("The fake town is at %s, the fake CalDAV server at %s." % (town.url, caldav.url))
        print("Type in another terminal:\n\n  %s provision\n  %s run\n" % (command, command))
        print("Orders for both are typed here, such as: team-schedule.ics changed")
        print("\"help\" lists them, and Ctrl-D ends it.", flush=True)
        for line in sys.stdin:
            words = line.split()
            try:
                if words == ["show"]:
                    print(caldav.show(), flush=True)
                elif words == ["help"]:
                    print(__doc__.partition("orders:\n\n")[2], flush=True)
                elif words:
                    caldav.tell(*words[1:]) if words[0] == "caldav" else town.tell(*words)
                    print("done", flush=True)
            except (TypeError, ValueError):
                print("I do not know this order, \"help\" lists them", flush=True)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print()
