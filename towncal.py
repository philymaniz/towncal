#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 philymaniz
"""towncal - keep local events and sports schedules in your own CalDAV calendar.

Reads public event sources (CivicPlus calendar pages, JSON-LD event pages from a sitemap, The
Events Calendar REST API, LibraryMarket LibraryCalendar JSON feeds, plain iCalendar feeds), keeps
the events that pass
the configured filters, merges the same event published by several sources into one entry and
writes it to a dedicated calendar over CalDAV (PUT with If-Match / If-None-Match). One config can
hold several calendars (towns), each with its own collection, sources, filters and state.

Usage:    towncal [--config FILE] run [--dry-run] [--calendar NAME] [--force] [--offline]
          towncal [--config FILE] provision [--dry-run] [--calendar NAME]
          towncal [--config FILE] status [--calendar NAME]
Commands: run          fetch the sources, plan, write the changes (adds and updates only; deletes
                       only in a calendar with mirror_delete = true, see "Safety rules")
          provision    create the calendar collection (MKCALENDAR) or correct its name,
                       description, colour (PROPPATCH); never deletes anything
          status       print the saved state: last attempt/success, per-source health, last counts
Options:  --dry-run    fetch and plan, print what would change; no CalDAV writes, no source-health
                       update, no syslog lines (the HTTP cache is still used and refreshed)
          --offline    use only cached source responses (no network requests to the sources)
          --force      ignore source back-off and the change-count safety limit (after checking why)
          --calendar   only this calendar (name from the config)
          --config     default $TOWNCAL_CONFIG, else ~/.config/towncal/towncal.toml

Safety rules built in:
- never DELETE: an event that disappears from a source is counted as "missing", nothing else.
  Special case, opt-in per calendar (mirror_delete = true): the calendar mirrors its sources
  exactly; an entry made by towncal that no source lists any more is DELETED, but only in a run
  where every source of the calendar was fetched and read fine (none failed, skipped, disabled,
  empty, with parse errors or a suspicious drop; not --offline), within max_changes_per_run
  together with the writes, never a frozen past entry; --dry-run lists the deletes ("WOULD
  DELETE") and every delete is logged. Each run says on stderr and in an info line that the
  calendar deletes;
- writes only to <collection>/<32 hex>.ics inside the configured collection, and only to items that
  carry X-EVENT-SYNC-KEYS (made by this tool);
- past events are frozen (not rewritten); past_days = N keeps the last N days current as well
  (scores added to a game's title after it was played);
- a source that suddenly returns nothing, or fails, changes nothing in the calendar;
- more planned writes than max_changes_per_run (or max_initial_import on an empty calendar) -> no
  writes at all and a warning (override: --force);
- the CalDAV password is read from a 0600 file or an environment variable and never logged.
Standard library only (Python 3.11+: tomllib, zoneinfo). POSIX only (fcntl lock).
"""
import argparse
import base64
import contextlib
import dataclasses
import datetime as dt
import email.utils
import fcntl
import functools
import hashlib
import html
import http.client
import ipaddress
import json
import logging
import logging.handlers
import os
import re
import socket
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo

VERSION = "0.3.0"
PROJECT_URL = "https://github.com/philymaniz/towncal"  # goes into the User-Agent
DEFAULT_USER_AGENT = "towncal/%s" % VERSION + (" (+%s)" % PROJECT_URL if PROJECT_URL else "")
# Kept from the tool towncal grew out of, so that calendars written by it stay recognised:
UID_DOMAIN = "event-sync"            # UIDs are <32 hex>@event-sync
KEYS_PROP = "X-EVENT-SYNC-KEYS"      # marker property: only items carrying it are ever rewritten
HASH_PROP = "X-EVENT-SYNC-HASH"
PRODID = "-//towncal//towncal %s//EN" % VERSION
LOCK_NAME = "towncal.lock"


# ----------------------------------------------------------------------------------------------
# errors
class FetchError(Exception):
    """A source request failed (network, HTTP status, robots.txt, back-off); status = the HTTP status
    when the server answered with one."""

    def __init__(self, msg, status=None):
        super().__init__(msg)
        self.status = status


class SourceError(Exception):
    """A source could not be read or parsed as a whole."""


class DavError(Exception):
    """CalDAV server unreachable or returned an unexpected status."""


class DavAuthError(DavError):
    """CalDAV server refused our credentials or rights (401/403)."""


class DavConflict(DavError):
    """If-Match / If-None-Match precondition failed (412)."""


# ----------------------------------------------------------------------------------------------
# small helpers
def now_utc():
    """Current time as an aware UTC datetime."""
    return dt.datetime.now(dt.timezone.utc)


def iso(t):
    """Format an aware datetime as UTC ISO text (empty string for None)."""
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if t else ""


def parse_iso(s):
    """Parse ISO text (also with a trailing Z) to an aware UTC datetime; None when empty or bad."""
    if not s:
        return None
    try:
        t = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


_TAG_BLOCK = re.compile(r"(?i)<\s*(br|/p|/div|/li|/h[1-6]|/tr)\b[^>]*>")
_TAG = re.compile(r"(?s)<[^>]+>")


def html_to_text(s):
    """HTML fragment -> readable plain text (paragraphs kept as blank-line separated blocks)."""
    if not s:
        return ""
    s = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", s)
    s = re.sub(r"(?i)<li\b[^>]*>", "\n- ", s)
    s = _TAG_BLOCK.sub("\n", s)
    s = _TAG.sub("", s)
    s = html.unescape(s).replace("\xa0", " ").replace("\u2009", " ")
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in s.splitlines()]
    out, blank = [], False
    for ln in lines:
        if not ln:
            blank = bool(out)
            continue
        if blank:
            out.append("")
        out.append(ln)
        blank = False
    return "\n".join(out).strip()


def clean_title(s):
    """Unescape HTML, squeeze blanks and turn an ALL-CAPS title into Title Case."""
    s = html.unescape(s or "").replace("\xa0", " ")
    s = re.sub(r"\s+", " ", s).strip()
    if s.isupper() and len(s) > 4:          # "FOODIE FESTIVAL" -> "Foodie Festival"
        small = {"a", "an", "and", "at", "by", "for", "in", "of", "on", "or", "the", "to"}
        words = s.lower().split(" ")
        s = " ".join(w if (i and w in small) else w[:1].upper() + w[1:] for i, w in enumerate(words))
    return s


def fmt_time(t):
    """Clock time like '3:00 PM' (no leading zero)."""
    return t.strftime("%I:%M %p").lstrip("0")


def fmt_day(d):
    """Date like 'Saturday, June 6, 2026' for descriptions."""
    return d.strftime("%A, %B ") + str(d.day) + d.strftime(", %Y")


_TIME_RANGE = re.compile(
    r"(?i)\b(\d{1,2})(?::(\d\d))?\s*([ap])\.?m?\.?\s*(?:-|\u2013|\u2014|to|until)\s*"
    r"(\d{1,2})(?::(\d\d))?\s*([ap])\.?m?\.?"
    r"|\b(\d{1,2})(?::(\d\d))?\s*(?:-|\u2013|\u2014|to)\s*(\d{1,2})(?::(\d\d))?\s*([ap])\.?m\.?")


_NOT_TIME_BEFORE = re.compile(r"(?i)\b(ages?|grades?|jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec|"
                              r"january|february|march|april|june|july|august|september|october|"
                              r"november|december)\.?\s*$")


def find_time_ranges(text):
    """Distinct daily time ranges written in free text: "3pm - 8pm", "12-6pm", "10:00am-5:00pm"."""
    found = []
    for m in _TIME_RANGE.finditer(text or ""):
        if not m.group(1) and _NOT_TIME_BEFORE.search((text or "")[max(0, m.start() - 12):m.start()]):
            continue                     # "Ages 3 - 5 pm", "June 3 - 5 pm", "Grades 6 to 8"
        if m.group(1):
            h1, m1, a1, h2, m2, a2 = m.group(1, 2, 3, 4, 5, 6)
        else:
            h1, m1, h2, m2, a2 = m.group(7, 8, 9, 10, 11)
            a1 = a2
        try:
            s = _hm(int(h1), int(m1 or 0), a1)
            e = _hm(int(h2), int(m2 or 0), a2)
        except ValueError:
            continue
        if not m.group(1) and s >= e and a1.lower() == "p":   # "10-2pm" means 10am-2pm
            s = _hm(int(h1), int(m1 or 0), "a")
        if s < e and (s, e) not in found:
            found.append((s, e))
    return found


def _hm(h, m, ap):
    """Build a time from 12-hour hour, minute and 'a'/'p'; ValueError when out of range."""
    if not 1 <= h <= 12 or not 0 <= m <= 59:
        raise ValueError("bad time")
    h = h % 12 + (12 if ap.lower() == "p" else 0)
    return dt.time(h, m)


def status_from_text(text):
    """Map words such as cancelled or postponed in a text to an iCal STATUS (else empty)."""
    t = (text or "").lower()
    if re.search(r"\bcancel+ed\b|\bcancellation\b", t):
        return "CANCELLED"
    if re.search(r"\bpostponed\b", t):
        return "POSTPONED"
    return ""


# ----------------------------------------------------------------------------------------------
# the event model: one day of one event as one source publishes it
@dataclasses.dataclass
class Occ:
    source: str
    key: str
    title: str
    day: dt.date
    start: dt.datetime = None          # aware; None = time not announced (all-day entry)
    end: dt.datetime = None            # aware; None with a start = end time not announced
    venue: str = ""
    address: str = ""
    description: str = ""
    cost: str = ""
    registration: str = ""
    registration_url: str = ""
    website: str = ""
    organizer: str = ""
    rain_date: str = ""
    status: str = "CONFIRMED"          # CONFIRMED, CANCELLED, POSTPONED
    notes: list = dataclasses.field(default_factory=list)
    source_url: str = ""
    category: str = ""
    priority: int = 0
    source_name: str = ""
    feed_uid: str = ""                 # ics_feed with keep_uids: the feed's own UID kept as the entry UID
    alarms: list = dataclasses.field(default_factory=list)   # ics_feed keep_alarms: relative TRIGGERs
    legacy_key: str = ""               # older key form of the same occurrence (migration)


MAX_SPAN_DAYS = 31
MAX_HTML_BYTES = 2 * 1024 * 1024          # per HTML page (max_page_bytes per source)


def span_days(d1, d2):
    """Number of days from d1 to d2 inclusive (1 when d2 is before d1); ValueError over MAX_SPAN_DAYS,
    so a feed cannot make the run expand years of days."""
    n = max((d2 - d1).days, 0) + 1
    if n > MAX_SPAN_DAYS:
        raise ValueError("event spans %d days (more than %d): skipped" % (n, MAX_SPAN_DAYS))
    return n


def split_days(src, key, title, start, end, tz, text_for_hours="", **fields):
    """One Occ per day. A span over several days becomes one entry per day: with the daily hours
    when the text states exactly one range ("3pm - 8pm"), otherwise all-day entries that say the
    daily hours were not announced. A short overnight span (< 24 h) stays one entry."""
    def mk(k, d, s, e):
        """Make one Occ for a day with the shared fields of the event."""
        f = dict(fields)
        f["notes"] = list(fields.get("notes") or [])        # each day gets its own list
        return Occ(src, k, title, d, s, e, **f)

    start = start.astimezone(tz)
    end = end.astimezone(tz) if end else None
    if end and end <= start:             # reversed or zero-length: the end is not usable
        end = None
    if not end or end.date() == start.date() or (end - start) <= dt.timedelta(hours=24) and \
            end.time() <= dt.time(6, 0):
        return [mk(key, start.date(), start, end)]
    days = span_days(start.date(), end.date())
    ranges = find_time_ranges(text_for_hours)
    out = []
    for i in range(days):
        d = start.date() + dt.timedelta(days=i)
        k = "%s#%d" % (key, i)
        if len(ranges) == 1:
            s, e = ranges[0]
            o = mk(k, d, dt.datetime.combine(d, s, tz), dt.datetime.combine(d, e, tz))
        else:
            o = mk(k, d, None, None)
            o.notes = o.notes + [
                "Daily hours not announced (published as %s, %s to %s, %s)." % (
                    fmt_day(start.date()), fmt_time(start), fmt_day(end.date()), fmt_time(end))]
        out.append(o)
    return out


# ----------------------------------------------------------------------------------------------
# HTTP fetching: robots.txt, crawl delay, conditional GET, cache, back-off, Retry-After
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def public_address(ip):
    """True for a public unicast address; loopback, private, link-local, CGNAT, multicast, reserved
    and unspecified addresses are not (IPv4-mapped IPv6 judged as IPv4)."""
    try:
        a = ipaddress.ip_address(ip.split("%", 1)[0])
    except ValueError:
        return False
    if a.version == 6 and a.ipv4_mapped:
        a = a.ipv4_mapped
    elif a.version == 6 and a in _NAT64:   # NAT64: judge the embedded IPv4 address
        a = ipaddress.IPv4Address(int(a) & 0xFFFFFFFF)
    return a.is_global and not a.is_multicast


def default_resolver(host):
    """Addresses a host name resolves to (getaddrinfo); FetchError when it does not resolve."""
    try:
        return sorted({ai[4][0] for ai in socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)})
    except (socket.gaierror, UnicodeError, OSError) as e:
        raise FetchError("network: cannot resolve %s (%s)" % (host, e))


def check_peer(sock, host, allow):
    """Refuse a connection whose peer is not a public address (unless host is in allow): the check
    at connect time closes the gap between the name check and urllib's own lookup (DNS rebinding).
    Runs before any request byte is sent."""
    if (host or "").lower().strip("[]") in allow:
        return
    ip = sock.getpeername()[0]
    if not public_address(ip):
        sock.close()
        raise FetchError("refusing %s: connected to non-public address %s; allow_private_hosts in "
                         "[global] permits it" % (host, ip))


class CheckedHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection that checks the address it connected to (check_peer)."""

    def __init__(self, *a, allow=(), **kw):
        super().__init__(*a, **kw)
        self.allow = allow

    def connect(self):
        super().connect()
        check_peer(self.sock, self.host, self.allow)


class CheckedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection that checks the address it connected to (check_peer); certificate and SNI as usual."""

    def __init__(self, *a, allow=(), **kw):
        super().__init__(*a, **kw)
        self.allow = allow

    def connect(self):
        super().connect()
        check_peer(self.sock, self.host, self.allow)


class CheckedHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, allow):
        super().__init__()
        self.allow = allow

    def http_open(self, req):
        return self.do_open(functools.partial(CheckedHTTPConnection, allow=self.allow), req)


class CheckedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, allow):
        super().__init__()
        self.allow = allow

    def https_open(self, req):
        return self.do_open(functools.partial(CheckedHTTPSConnection, allow=self.allow), req,
                            context=self._context)


class CheckedRedirect(urllib.request.HTTPRedirectHandler):
    """Redirect handler that runs the fetcher's URL check on every redirect target."""

    def __init__(self, check):
        """check(url) raises FetchError for a target that may not be fetched."""
        super().__init__()
        self.check = check

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        """Check the target, then follow it as urllib does."""
        self.check(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def urllib_transport(url, headers, timeout, opener=None):
    """Default HTTP GET transport: returns (status, lower-case headers, body up to 16 MiB)."""
    req = urllib.request.Request(url, headers=headers)
    try:
        with (opener or urllib.request.build_opener()).open(req, timeout=timeout) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read(16 * 1024 * 1024)
    except urllib.error.HTTPError as e:
        body = b""
        try:
            body = e.read(65536)
        except Exception:
            pass
        return e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, body
    except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError,
            http.client.HTTPException) as e:
        raise FetchError("network: %s" % getattr(e, "reason", e))


class Fetcher:
    def __init__(self, cache_dir, user_agent, timeout=30, min_delay=2.0, offline=False,
                 transport=None, sleep=time.sleep, clock=time.time, host_state=None, resolver=None,
                 allow_private=(), deadline=None):
        """Set up the cache directory, politeness delay, robots cache and clock/transport hooks.
        Only http/https URLs are fetched; with a resolver (the default with the real transport) a
        host that resolves to a non-public address is refused unless it is in allow_private, and
        so is every redirect target; the real transport also checks the address it actually
        connected to (DNS rebinding). deadline: epoch seconds after which no request starts."""
        self.cache_dir = cache_dir
        self.ua = user_agent
        self.timeout = timeout
        self.min_delay = min_delay
        self.offline = offline
        self.resolver = resolver or (default_resolver if transport is None else None)
        self.allow_private = {h.lower() for h in allow_private}
        self.resolved = {}
        self.deadline = deadline
        if transport is None:
            opener = urllib.request.build_opener(CheckedRedirect(self.check_url),
                                                 CheckedHTTPHandler(self.allow_private),
                                                 CheckedHTTPSHandler(self.allow_private))
            transport = lambda url, headers, timeout: urllib_transport(url, headers, timeout, opener)
        self.transport = transport
        self.sleep = sleep
        self.clock = clock
        self.hosts = host_state if host_state is not None else {}   # persisted: blocked_until
        self.robots = {}
        self.last = {}
        self.stats = {"requests": 0, "not_modified": 0, "cache_hits": 0}
        os.makedirs(cache_dir, exist_ok=True)

    def _paths(self, url):
        """Cache file names (meta, body) for a URL."""
        h = hashlib.sha1(url.encode()).hexdigest()
        return os.path.join(self.cache_dir, h + ".meta"), os.path.join(self.cache_dir, h + ".body")

    def _load(self, url):
        """Read a cached response (meta, body) for a URL; (None, None) when missing or unreadable."""
        mp, bp = self._paths(url)
        try:
            with open(mp) as f:
                meta = json.load(f)
            with open(bp, "rb") as f:
                return meta, f.read()
        except (OSError, ValueError):
            return None, None

    def _save(self, url, meta, body):
        """Write a cached response atomically (tmp file, then rename)."""
        mp, bp = self._paths(url)
        for p, data, mode in ((bp, body, "wb"), (mp, json.dumps(meta).encode(), "wb")):
            tmp = p + ".tmp"
            with open(tmp, mode) as f:
                f.write(data)
            os.replace(tmp, p)

    def _wait(self, host, delay):
        """Sleep so that requests to one host are at least delay seconds apart."""
        last = self.last.get(host)
        if last is not None:
            gap = delay - (self.clock() - last)
            if gap > 0:
                self.sleep(gap)
        self.last[host] = self.clock()

    def _robots(self, url, unavailable_ok=False):
        """robots.txt parser of the host (fetched once, cached); a 4xx (not 429) allows everything, any
        other failure stops the fetch, unless unavailable_ok (5xx or no answer = no rules)."""
        p = urllib.parse.urlsplit(url)
        host = p.netloc.lower()
        ck = (host, bool(unavailable_ok))
        if ck in self.robots:
            return self.robots[ck]
        rurl = "%s://%s/robots.txt" % (p.scheme, p.netloc)
        rp = urllib.robotparser.RobotFileParser()
        try:
            body = self._get(rurl, max_age=86400, host=host, delay=self.min_delay, soft=unavailable_ok)
            rp.parse(body.decode("utf-8", "replace").splitlines())
        except FetchError as e:
            # RFC 9309: a 4xx answer means no rules; 429 and 5xx or no answer stop the fetch
            if e.status and 400 <= e.status < 500 and e.status != 429:
                rp.parse([])
            elif unavailable_ok and (e.status is None or e.status >= 500):
                rp.parse([])             # source option robots_unavailable_ok
            else:
                raise FetchError("robots.txt of %s unavailable (%s): not fetching" % (host, e))
        self.robots[ck] = rp
        return rp

    def check_url(self, url, resolve=True):
        """FetchError unless url is http(s) with a host that (when a resolver is set) has only public
        addresses or is listed in allow_private."""
        p = urllib.parse.urlsplit(url)
        host = (p.hostname or "").lower()
        if p.scheme not in ("http", "https") or not host:
            raise FetchError("refusing %r: only http and https URLs with a host are fetched" % url[:200])
        if not resolve or not self.resolver or host in self.allow_private:
            return
        if host not in self.resolved:
            addrs = self.resolver(host)
            self.resolved[host] = [a for a in addrs if not public_address(a)] if addrs else ["none"]
        bad = self.resolved[host]
        if bad:
            raise FetchError("refusing %s: resolves to a non-public address (%s); allow_private_hosts "
                             "in [global] permits it" % (host, ", ".join(bad[:3])))

    def get(self, url, max_age=0, stale_before=None, max_bytes=None, robots_unavailable_ok=False):
        """Body of URL as text. max_age: seconds a cached copy is used without asking the server;
        stale_before: epoch seconds, a cached copy fetched before it is not fresh (sitemap lastmod);
        max_bytes: FetchError for a longer body (HTML pages); robots_unavailable_ok: a robots.txt
        that cannot be read (5xx, no answer) counts as no rules (calendar subscription feeds on
        hosts that answer only the feed paths); a robots.txt that is there is still obeyed."""
        if self.deadline and self.clock() > self.deadline:
            raise FetchError("run deadline reached (run_deadline_minutes): %s not fetched" % url[:200])
        self.check_url(url, resolve=not self.offline)
        host = urllib.parse.urlsplit(url).netloc.lower()
        rp = self._robots(url, robots_unavailable_ok)
        if not rp.can_fetch(self.ua, url):
            raise FetchError("robots.txt disallows %s" % url)
        delay = max(self.min_delay, float(rp.crawl_delay(self.ua) or 0))
        body = self._get(url, max_age, host, delay, stale_before=stale_before)
        if max_bytes and len(body) > max_bytes:
            raise FetchError("page too large: %d bytes > %d (max_page_bytes) for %s" % (len(body), max_bytes, url[:200]))
        return body.decode("utf-8", "replace")

    def prune(self, days):
        """Remove cache entries not refreshed for days (meta file age; bodies without meta by their own
        age); returns the number of files removed."""
        cut, n = time.time() - days * 86400, 0
        try:
            names = os.listdir(self.cache_dir)
        except OSError:
            return 0
        for name in names:
            p = os.path.join(self.cache_dir, name)
            base, ext = os.path.splitext(name)
            try:
                if ext == ".meta" and os.path.getmtime(p) < cut:
                    os.remove(p)
                    n += 1
                    b = os.path.join(self.cache_dir, base + ".body")
                    if os.path.exists(b):
                        os.remove(b)
                        n += 1
                elif ext == ".body" and not os.path.exists(os.path.join(self.cache_dir, base + ".meta")) \
                        and os.path.getmtime(p) < cut:
                    os.remove(p)
                    n += 1
            except OSError:
                continue
        return n

    def _get(self, url, max_age, host, delay, stale_before=None, soft=False):
        """Polite GET: cache, conditional request, per-host delay, Retry-After; offline only the cache.
        A failed request is retried (up to 3 tries); there is no fallback to a stale copy. soft: one
        try, and a 429/503 does not block the host (an optional robots.txt)."""
        meta, body = self._load(url)
        now = self.clock()
        if meta and body is not None:
            fresh = max_age and now - meta.get("fetched", 0) < max_age
            if fresh and not (stale_before and meta.get("fetched", 0) < stale_before):
                self.stats["cache_hits"] += 1
                return body
        if self.offline:
            if body is not None:
                self.stats["cache_hits"] += 1
                return body
            raise FetchError("offline and not cached: %s" % url)
        blocked = self.hosts.get(host, {}).get("blocked_until", 0)
        if blocked > now:
            raise FetchError("%s asked us to wait (Retry-After) until %s" % (
                host, time.strftime("%Y-%m-%d %H:%M", time.localtime(blocked))))
        headers = {"User-Agent": self.ua, "Accept-Encoding": "identity"}
        if meta and body is not None:
            if meta.get("etag"):
                headers["If-None-Match"] = meta["etag"]
            if meta.get("last_modified"):
                headers["If-Modified-Since"] = meta["last_modified"]
        err = None
        for attempt in range(1 if soft else 3):
            self._wait(host, delay)
            self.stats["requests"] += 1
            try:
                status, rh, data = self.transport(url, headers, self.timeout)
            except FetchError as e:
                err = e
                if not soft:
                    self.sleep(5 * 2 ** attempt)
                continue
            if status == 304 and body is not None:
                self.stats["not_modified"] += 1
                meta["fetched"] = self.clock()
                self._save(url, meta, body)
                return body
            if 200 <= status < 300:
                self._save(url, {"url": url, "fetched": self.clock(), "etag": rh.get("etag", ""),
                                 "last_modified": rh.get("last-modified", "")}, data)
                return data
            if status in (429, 503) and not soft:
                ra = retry_after(rh.get("retry-after"), self.clock())
                self.hosts.setdefault(host, {})["blocked_until"] = self.clock() + max(ra, 600)
                raise FetchError("status %d from %s, Retry-After %ds" % (status, host, ra), status)
            if status >= 500:
                err = FetchError("status %d for %s" % (status, url), status)
                if not soft:
                    self.sleep(5 * 2 ** attempt)
                continue
            raise FetchError("status %d for %s" % (status, url), status)
        raise err


def retry_after(value, now):
    """Seconds to wait from a Retry-After header (seconds or HTTP date, relative to now); 3600 when absent or unreadable, capped at 7 days."""
    if not value:
        return 3600
    value = value.strip()
    if value.isdigit():
        return min(int(value), 7 * 86400)
    try:
        t = email.utils.parsedate_to_datetime(value).timestamp()
        return int(max(0, min(t - now, 7 * 86400)))
    except (TypeError, ValueError):
        return 3600


# ----------------------------------------------------------------------------------------------
# source adapters: fetch(src_cfg, ctx) -> list[Occ]; parse errors go to ctx.parse_errors
@dataclasses.dataclass
class Ctx:
    fetcher: Fetcher
    tz: ZoneInfo
    today: dt.date
    horizon: dt.date
    keep: object                         # keep(title, category) -> bool (filters), saves requests
    parse_errors: int = 0
    items_seen: int = 0
    log: object = None


_MONTH_DATE = r"([A-Z][a-z]+ \d{1,2}, \d{4})"
_CP_TIME = r"(\d{1,2}:\d\d [AP]M)"


def civicplus_parse_date(text, tz):
    """'December 12, 2026, 3:00 PM - 8:00 PM' | '..., 6:30 PM' | '..., All Day' |
    'June 1, 2026 - June 3, 2026' (optionally with times) -> (start, end, all_day, end_known)."""
    t = re.sub(r"\s+", " ", html.unescape(text).replace("\xa0", " ").replace("\u2009", " ")).strip()

    def d(s):
        """Parse a date like 'June 6, 2026'."""
        return dt.datetime.strptime(s, "%B %d, %Y").date()

    def tm(s):
        """Parse a time like '3:00 PM'."""
        return dt.datetime.strptime(s, "%I:%M %p").time()

    m = re.fullmatch(_MONTH_DATE + r", All Day", t) or re.fullmatch(_MONTH_DATE, t)
    if m:
        return d(m.group(1)), None, True
    m = re.fullmatch(_MONTH_DATE + ", " + _CP_TIME + r"(?: - " + _CP_TIME + ")?", t)
    if m:
        day = d(m.group(1))
        s = dt.datetime.combine(day, tm(m.group(2)), tz)
        e = dt.datetime.combine(day, tm(m.group(3)), tz) if m.group(3) else None
        if e and e <= s:
            e += dt.timedelta(days=1)
        return s, e, False
    m = re.fullmatch(_MONTH_DATE + "(?:, " + _CP_TIME + ")? - " + _MONTH_DATE + "(?:, " + _CP_TIME + ")?", t)
    if m:
        d1, d2 = d(m.group(1)), d(m.group(3))
        if m.group(2) and m.group(4):
            return (dt.datetime.combine(d1, tm(m.group(2)), tz),
                    dt.datetime.combine(d2, tm(m.group(4)), tz), False)
        return d1, d2, True
    raise ValueError("unknown date format %r" % t)


def _between(text, opener, closer):
    """Every text between an opener and the next closer, found with str.find: linear in the page
    size even when a page repeats an opener without closing it."""
    out, i = [], 0
    while True:
        a = text.find(opener, i)
        if a < 0:
            return out
        a += len(opener)
        b = text.find(closer, a)
        if b < 0:
            return out
        out.append(text[a:b])
        i = b + len(closer)


def _first(pattern, text, anchor):
    """pattern matched only at the first occurrence of the literal anchor (one attempt, so a page
    with thousands of unclosed anchors cannot make the regex quadratic)."""
    i = text.find(anchor)
    return re.compile(pattern, re.S).match(text, i) if i >= 0 else None


def _itemprop(block, name):
    """Text of the first itemprop=NAME element in an HTML block."""
    m = _first(r'itemprop="%s"[^>]*>(.*?)</' % name, block, 'itemprop="%s"' % name)
    return html_to_text(m.group(1)) if m else ""


def fetch_civicplus(src, ctx):
    """Adapter for CivicPlus calendar pages: list pages per month and category plus cached detail pages -> Occ list."""
    base = src["base_url"].rstrip("/")
    cats = {str(k): v for k, v in src["categories"].items()}
    months = int(src.get("months_ahead", 4))
    detail_age = int(src.get("detail_max_age_hours", 72)) * 3600
    raw = []                 # (eid, cid, title, datetext, block)
    y, mo = ctx.today.year, ctx.today.month
    for i in range(months + 1):
        mm, yy = (mo - 1 + i) % 12 + 1, y + (mo - 1 + i) // 12
        url = "%s/Calendar.aspx?CID=%s&view=list&month=%d&year=%d" % (base, ",".join(cats), mm, yy)
        page = ctx.fetcher.get(url, max_bytes=int(src.get("max_page_bytes", MAX_HTML_BYTES)))
        if 'class="calendars"' not in page:
            raise SourceError("calendar list layout not recognised (no div.calendars) in %s" % url)
        parts = re.split(r'<div id="CID(\d+)" class="calendar">', page)
        for j in range(1, len(parts), 2):
            cid, seg = parts[j], parts[j + 1]
            if cid not in cats:              # the page can carry other calendars (holidays, meetings)
                continue
            for li in _between(seg, "<li>", "</li>"):
                m = re.search(r'id="eventTitle_(\d+)"[^>]*><span>(.*?)</span>', li, re.S)
                dm = re.search(r'<div class="date">(.*?)</div>', li, re.S)
                if not m:
                    continue
                ctx.items_seen += 1
                if not dm:
                    ctx.parse_errors += 1
                    continue
                raw.append((m.group(1), cid, clean_title(m.group(2)), dm.group(1), li))
    count = {}
    for eid, _c, _t, dtext, _b in raw:
        count[eid] = count.get(eid, set()) | {dtext}
    out, seen = [], set()
    for eid, cid, title, dtext, li in raw:
        if (eid, dtext) in seen:
            continue
        seen.add((eid, dtext))
        try:
            s, e, all_day = civicplus_parse_date(dtext, ctx.tz)
        except ValueError:
            ctx.parse_errors += 1
            continue
        category = cats.get(cid, cid)
        first = s if all_day else s.date()
        last = (e or s) if all_day else (e or s).astimezone(ctx.tz).date()   # ongoing counts
        if not ctx.keep(title, category) or last < ctx.today or first > ctx.horizon:
            continue
        key = "%s:%s" % (src["id"], eid)
        if len(count[eid]) > 1:                       # one EID on several dates: a series
            key += "@" + (first.isoformat())
        detail_url = "%s/Calendar.aspx?EID=%s" % (base, eid)
        venue, address, desc = _itemprop(li, "streetAddress"), "", _itemprop(li, "description")
        loc = ", ".join(x for x in (_itemprop(li, "addressLocality"),
                                     " ".join(x for x in (_itemprop(li, "addressRegion"),
                                                          _itemprop(li, "postalCode")) if x)) if x)
        if src.get("detail_pages", True):
            try:
                dpage = ctx.fetcher.get(detail_url, max_age=detail_age,
                                        max_bytes=int(src.get("max_page_bytes", MAX_HTML_BYTES)))
                dv, da, dd = civicplus_detail(dpage)
                venue, address, desc = dv or venue, da, dd or desc
            except FetchError as ex:
                if ctx.log:
                    ctx.log("info", "detail_unavailable source=%s eid=%s error=[%s]" % (src["id"], eid, ex))
        if venue.lower() in ("event location", "tbd", ""):
            venue = ""
        if not address and venue and loc:
            address = loc
        fields = dict(venue=venue, address=address, description=desc, source_url=detail_url,
                      website=src.get("website", ""), organizer=src.get("organizer", ""),
                      category=category, status=status_from_text(title) or "CONFIRMED")
        try:
            if all_day:
                d1, d2 = s, (e or s)
                n = span_days(d1, d2)
                for k in range(n):
                    day = d1 + dt.timedelta(days=k)
                    o = Occ(src["id"], key + ("#%d" % k if n > 1 else ""), title, day, **fields)
                    if n == 1:
                        o.notes = ["Time not announced."]
                    else:
                        o.notes = ["Daily hours not announced."]
                    out.append(o)
            else:
                occs = split_days(src["id"], key, title, s, e, ctx.tz, desc, **fields)
                for o in occs:
                    if o.start and not o.end:
                        o.notes.append("End time not announced.")
                out.extend(occs)
        except (ValueError, OverflowError):              # a span over MAX_SPAN_DAYS
            ctx.parse_errors += 1
    return out


def civicplus_detail(page):
    """Detail page -> (venue, street address, description)."""
    venue = address = desc = ""
    m = _first(r'itemprop="address"[^>]*>(.*?)</span>\s*</div>', page, 'itemprop="address"')
    if m:
        blk = m.group(1)
        sm = _first(r'itemprop="streetAddress">(.*?)</span>', blk, 'itemprop="streetAddress"')
        street = [html_to_text(p) for p in re.split(r"(?i)<br\s*/?>", sm.group(1))] if sm else []
        street = [s for s in street if s]
        loc = _itemprop(blk, "addressLocality")
        reg = " ".join(x for x in (_itemprop(blk, "addressRegion"), _itemprop(blk, "postalCode")) if x)
        tail = ", ".join(x for x in (loc, reg) if x)
        if len(street) >= 2:
            venue, address = street[0], ", ".join(street[1:] + ([tail] if tail else []))
        elif street:
            if re.match(r"^\d", street[0]):
                address = ", ".join([street[0]] + ([tail] if tail else []))
            else:
                venue, address = street[0], tail
    dm = _first(r'<div itemprop="description"[^>]*>(.*?)</div>\s*<ul itemprop="documents"', page,
                '<div itemprop="description"')
    if dm:
        desc = html_to_text(dm.group(1))
    return venue, address, desc


_LD_TYPE = re.compile(r"""(?i)\btype\s*=\s*["']?application/ld\+json\b""")


def jsonld_blocks(page):
    """Text of every <script type="application/ld+json"> block, found with str.find on a lower-case
    copy (linear; a regex over unclosed openers took hours on a 16 MiB page)."""
    low = page.lower()
    i = 0
    while True:
        a = low.find("<script", i)
        if a < 0:
            return
        gt = low.find(">", a)
        if gt < 0:
            return
        end = low.find("</script", gt)
        if end < 0:
            return
        if _LD_TYPE.search(low, a, gt):
            yield page[gt + 1:end]
        i = end + 8

_DATE_ONLY = re.compile(r"\d{4}-\d{2}-\d{2}")


def jsonld_events(obj, depth=0):
    """Every schema.org Event (or subtype: MusicEvent, Festival, ...) in a JSON-LD value, also inside
    @graph lists; nested values (performer, location, ...) are not searched."""
    out = []
    if depth > 3:
        return out
    if isinstance(obj, list):
        for x in obj:
            out += jsonld_events(x, depth + 1)
    elif isinstance(obj, dict):
        types = obj.get("@type")
        types = types if isinstance(types, list) else [types]
        if any(isinstance(t, str) and t.rsplit("/", 1)[-1].endswith("Event") for t in types) \
                and obj.get("startDate"):
            out.append(obj)
        if "@graph" in obj:
            out += jsonld_events(obj["@graph"], depth + 1)
    return out


def norm_ident(value, base=""):
    """Stable identity text of an event from its URL or @id: absolute, host lower-case, no scheme, no
    trailing slash; '#', '%' and whitespace percent-encoded so the key has no space and no '#' (the
    day-suffix separator of keys)."""
    v = urllib.parse.urljoin(base, value.strip()) if base else value.strip()
    p = urllib.parse.urlsplit(v)
    if p.scheme in ("http", "https") and p.netloc:
        v = p.netloc.lower() + p.path.rstrip("/") + ("?" + p.query if p.query else "") + \
            ("#" + p.fragment if p.fragment else "")
    return urllib.parse.quote(v, safe="/:?=&;,+@!$'()*~._-")


def host_of(url):
    """Lower-case host name of a URL ('' when none)."""
    return (urllib.parse.urlsplit(url).hostname or "").lower()


def fetch_jsonld_sitemap(src, ctx):
    """Adapter for sites that list event pages in a sitemap and carry JSON-LD Event data -> Occ list.
    Only pages on the sitemap's own host (or allowed_hosts) are read, at most max_pages per run."""
    sm = ctx.fetcher.get(src["sitemap_url"])
    try:
        root = ET.fromstring(sm.encode())
    except ET.ParseError as e:
        raise SourceError("sitemap is not XML: %s" % e)
    ns = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    hosts = {host_of(src["sitemap_url"])} | {h.lower() for h in src.get("allowed_hosts", [])}
    urls, foreign = [], 0
    for u in root.findall("s:url", ns):
        loc = (u.findtext("s:loc", "", ns) or "").strip()
        lm = parse_iso((u.findtext("s:lastmod", "", ns) or "").strip())
        if not loc:
            continue
        if urllib.parse.urlsplit(loc).scheme not in ("http", "https") or host_of(loc) not in hosts:
            foreign += 1
            continue
        urls.append((loc, lm))
    if foreign and ctx.log:
        ctx.log("info", "sitemap_foreign source=%s skipped=%d (other hosts or schemes; allowed_hosts)"
                % (src["id"], foreign))
    if not urls:
        raise SourceError("sitemap lists no pages")
    skip_before = now_utc() - dt.timedelta(days=int(src.get("skip_lastmod_older_than_days", 400)))
    page_age = int(src.get("page_max_age_hours", 12)) * 3600
    max_pages = int(src.get("max_pages", 300))
    max_per_page = int(src.get("max_events_per_page", 50))
    max_bytes = int(src.get("max_page_bytes", MAX_HTML_BYTES))
    out, seen, pages, dead, last_err = [], set(), 0, 0, None
    for loc, lm in urls:
        if lm and lm < skip_before:
            continue
        if pages >= max_pages:
            if ctx.log:
                ctx.log("warn", "page_cap source=%s max_pages=%d (later pages not read this run)"
                        % (src["id"], max_pages))
            break
        pages += 1
        ctx.items_seen += 1
        try:
            page = ctx.fetcher.get(loc, max_age=page_age, stale_before=lm.timestamp() if lm else None,
                                   max_bytes=max_bytes)
        except FetchError as e:          # one dead page is normal in a sitemap
            if "run deadline" in str(e):
                raise
            dead, last_err = dead + 1, e
            if ctx.log:
                ctx.log("info", "page_unavailable source=%s url=%s error=[%s]" % (src["id"], loc, e))
            continue
        evs = []
        for block in jsonld_blocks(page):
            try:
                evs += jsonld_events(json.loads(block))
            except ValueError:
                continue
        if not evs:
            ctx.parse_errors += 1
            if ctx.log:
                ctx.log("info", "no_event_data source=%s url=%s" % (src["id"], loc))
            continue
        if len(evs) > max_per_page:
            if ctx.log:
                ctx.log("info", "event_cap source=%s url=%s events=%d max_events_per_page=%d"
                        % (src["id"], loc, len(evs), max_per_page))
            evs = evs[:max_per_page]
        tags = _page_event_tags(evs, loc)
        for ev, tag in zip(evs, tags):
            try:
                occs = _jsonld_event(src, ctx, loc, ev, tag)
            except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
                ctx.parse_errors += 1
                continue
            mark = (occs[0].key, occs[0].day) if occs else None
            if mark in seen:                 # the same event twice (repeated block, other page)
                continue
            seen.add(mark)
            out.extend(occs)
    if pages and dead == pages:
        raise SourceError("none of the %d pages could be read (last: %s)" % (pages, last_err))
    return out


def _own_ident(ev):
    """The event's own url or @id ('' when it has neither)."""
    for k in ("url", "@id"):
        v = ev.get(k)
        if isinstance(v, str) and v.strip():
            return v
    return ""


def _page_event_tags(evs, url):
    """Per event a discriminator for its key: '' for an event with its own url/@id or when the page
    has only one event without one (the key stays the page URL, as before); otherwise the
    normalised name, plus the start date when the same name is on the page more than once
    (such events shared one key and overwrote each other every run)."""
    bare = [ev for ev in evs if not _own_ident(ev)]
    distinct = {(str(ev.get("name", "")), str(ev.get("startDate", ""))) for ev in bare}
    if len(distinct) <= 1:
        return [""] * len(evs)
    names = {}
    for ev in bare:
        names.setdefault(_slug(ev.get("name", "")), set()).add(str(ev.get("startDate", ""))[:10])
    tags = []
    for ev in evs:
        if _own_ident(ev):
            tags.append("")
            continue
        n = _slug(ev.get("name", ""))
        tags.append(n + ("@" + str(ev.get("startDate", ""))[:10] if len(names[n]) > 1 else ""))
    return tags


def _slug(text):
    """Lower-case a-z0-9 words joined by '-' (no space or '#', safe inside a key)."""
    return "-".join(re.findall(r"[a-z0-9]+", html_to_text(str(text or "")).lower()))[:80] or "event"


def _jsonld_event(src, ctx, url, ev, tag=""):
    """Turn one JSON-LD Event into Occ entries (one per day it spans), applying the title filters.
    Identity: the event's own url or @id, else the page URL (the last path part alone, the older
    key form, made /2026/fair and /2027/fair one event). A date without a time is an all-day entry."""
    sraw, eraw = str(ev["startDate"]).strip(), str(ev.get("endDate") or "").strip()
    date_only = bool(_DATE_ONLY.fullmatch(sraw))
    s = dt.datetime.fromisoformat(sraw)
    e = dt.datetime.fromisoformat(eraw) if eraw else None
    if s.tzinfo is None:
        s = s.replace(tzinfo=ctx.tz)
    if e and e.tzinfo is None:
        e = e.replace(tzinfo=ctx.tz)
    if e and not date_only and _DATE_ONLY.fullmatch(eraw):     # timed start, date-only end
        e = None if e.date() <= s.astimezone(ctx.tz).date() else e.replace(hour=23, minute=59)
    last = (e or s).astimezone(ctx.tz).date() if not date_only else (e or s).date()
    first_day = s.date() if date_only else s.astimezone(ctx.tz).date()
    if last < ctx.today or first_day > ctx.horizon:
        return []
    title = clean_title(re.split(r"\s+\|\s+", ev.get("name", ""))[0])
    if not title or not ctx.keep(title, ""):
        return []
    loc = ev.get("location") or {}
    if isinstance(loc, list):
        loc = loc[0] if loc else {}
    if not isinstance(loc, dict):
        loc = {"name": str(loc)}
    address = loc.get("address", "")
    if isinstance(address, dict):
        address = ", ".join(x for x in (address.get("streetAddress"), address.get("addressLocality"),
                                         " ".join(y for y in (address.get("addressRegion", ""),
                                                              address.get("postalCode", "")) if y))
                            if x)
    address = re.sub(r",?\s*USA$", "", re.sub(r"\s+", " ", address.replace(".  ", ", "))).strip()
    stat = (ev.get("eventStatus") or "").rsplit("/", 1)[-1]
    status = {"EventCancelled": "CANCELLED", "EventPostponed": "POSTPONED"}.get(stat, "CONFIRMED")
    desc_raw = html_to_text(ev.get("description", ""))
    notes = []
    if stat == "EventRescheduled":
        notes.append("The organizer marked this event as rescheduled.")
    cost = ""
    if src.get("use_offers", False) and isinstance(ev.get("offers"), dict):
        o = ev["offers"]
        lo, hi = o.get("lowPrice") or o.get("price"), o.get("highPrice")
        if lo:
            cost = "$%s" % lo + (" - $%s" % hi if hi and hi != lo else "")
    own = ev.get("url") if isinstance(ev.get("url"), str) and ev.get("url").strip() else None
    ident = own or (ev.get("@id") if isinstance(ev.get("@id"), str) and ev.get("@id").strip() else None) or url
    tag = "" if ident != url else tag    # several events on a page without url/@id
    website = safe_url(urllib.parse.urljoin(url, own)) if own else url
    fields = dict(venue=(loc.get("name") or "").strip(), address=address,
                  description=desc_raw if src.get("use_description", True) else "",
                  cost=cost, website=website or url, organizer=src.get("organizer", ""), source_url=url,
                  status=status if status != "CONFIRMED" else (status_from_text(title) or "CONFIRMED"),
                  notes=notes)
    key = "%s:%s" % (src["id"], norm_ident(ident, url)) + ("~" + tag if tag else "")
    legacy = "%s:%s" % (src["id"], url.rstrip("/").rsplit("/", 1)[-1])     # older key form
    if tag:                              # such events never had a key of their own to migrate
        legacy = ""
    if date_only:
        d1 = s.date()
        d2 = e.date() if e and e.date() >= d1 else d1
        n = span_days(d1, d2)
        res = []
        for k in range(n):
            o = Occ(src["id"], key + ("#%d" % k if n > 1 else ""), title, d1 + dt.timedelta(days=k), **fields)
            o.notes = list(notes) + (["Time not announced."] if n == 1 else ["Daily hours not announced."])
            o.legacy_key = legacy + ("#%d" % k if n > 1 else "") if legacy else ""
            res.append(o)
        return res
    res = split_days(src["id"], key, title, s, e, ctx.tz, desc_raw, **fields)
    for o in res:
        o.legacy_key = legacy + o.key[len(key):] if legacy else ""
    return res


def fetch_tribe_events(src, ctx):
    """Adapter for WordPress The Events Calendar (tribe) REST API, paged -> Occ list."""
    base = src["base_url"].rstrip("/")
    url = "%s/wp-json/tribe/events/v1/events?per_page=50&start_date=%s" % (base, ctx.today.isoformat())
    local = bool(src.get("times_are_local", True))
    out = []
    for _page in range(int(src.get("max_pages", 5))):
        try:
            data = json.loads(ctx.fetcher.get(url))
        except ValueError as e:
            raise SourceError("API answer is not JSON: %s" % e)
        if not isinstance(data, dict) or "events" not in data:
            raise SourceError("API answer has no 'events' list")
        for ev in data["events"]:
            ctx.items_seen += 1
            try:
                out.extend(_tribe_event(src, ctx, ev, local))
            except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
                ctx.parse_errors += 1
        url = data.get("next_rest_url")
        if not url:
            break
        if host_of(url) != host_of(base) or urllib.parse.urlsplit(url).scheme not in ("http", "https"):
            raise SourceError("next page on another host: %s" % url[:200])
    return out


def _tribe_event(src, ctx, ev, local):
    """Turn one tribe API event into Occ entries; local=True when its clock times are wall-clock times."""
    eid = ev["id"]
    if not (type(eid) is int or isinstance(eid, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", eid)):
        raise ValueError("tribe event id %r is not a plain id" % (str(eid)[:40],))
    title = clean_title(ev["title"])
    cats = ev.get("categories") if isinstance(ev.get("categories"), list) else []
    if not ctx.keep(title, ", ".join(str(c.get("name", "")) if isinstance(c, dict) else str(c)
                                     for c in cats)):
        return []
    if local:       # site time zone is set wrong (UTC); the clock times are local wall-clock times
        s = dt.datetime.fromisoformat(ev["start_date"]).replace(tzinfo=ctx.tz)
        e = dt.datetime.fromisoformat(ev["end_date"]).replace(tzinfo=ctx.tz)
    else:
        s = dt.datetime.fromisoformat(ev["utc_start_date"]).replace(tzinfo=dt.timezone.utc)
        e = dt.datetime.fromisoformat(ev["utc_end_date"]).replace(tzinfo=dt.timezone.utc)
    if e.astimezone(ctx.tz).date() < ctx.today or s.astimezone(ctx.tz).date() > ctx.horizon:
        return []
    v = ev.get("venue") if isinstance(ev.get("venue"), dict) else {}
    address = ", ".join(x for x in (v.get("address"), v.get("city"),
                                     " ".join(y for y in (v.get("state") or v.get("stateprovince") or "",
                                                          v.get("zip") or "") if y)) if x)
    orgs = [str(o.get("organizer", "")) for o in (ev.get("organizer") if isinstance(ev.get("organizer"), list)
                                                   else []) if isinstance(o, dict)]
    desc = html_to_text(ev.get("description", ""))
    rain = ""
    rm = re.search(r"(?i)rain date:?\s*([^\n]+)", desc)
    if rm:
        rain = rm.group(1).strip()
    fields = dict(venue=html.unescape(v.get("venue", "") or ""), address=html.unescape(address),
                  description=desc, cost=html.unescape(ev.get("cost") or ""),
                  website=ev.get("website") or "", organizer=html.unescape(", ".join(orgs)) or
                  src.get("organizer", ""), source_url=ev.get("url", ""), rain_date=rain,
                  status=status_from_text(title) or "CONFIRMED")
    key = "%s:%s" % (src["id"], eid)
    if ev.get("all_day"):
        d1, d2 = s.date(), e.date()
        n = span_days(d1, d2)
        res = []
        for k in range(n):
            o = Occ(src["id"], key + ("#%d" % k if n > 1 else ""), title, d1 + dt.timedelta(days=k), **fields)
            o.notes = ["Time not announced."] if n == 1 else ["Daily hours not announced."]
            res.append(o)
        return res
    return split_days(src["id"], key, title, s, e, ctx.tz, desc, **fields)


def fetch_librarycalendar(src, ctx):
    """Adapter for LibraryCalendar JSON feeds -> Occ list."""
    try:
        data = json.loads(ctx.fetcher.get(src["feed_url"]))
    except ValueError as e:
        raise SourceError("feed is not JSON: %s" % e)
    if not isinstance(data, list):
        raise SourceError("feed is not a list of events")
    want = set(src.get("include_program_types", []))
    out = []
    for ev in data:
        ctx.items_seen += 1
        try:
            types = set((ev.get("program_type") or {}).values())
            if want and not (types & want):
                continue
            if not ev.get("public", True) or ev.get("moderation_state", "published") != "published":
                continue
            out.extend(_library_event(src, ctx, ev, types))
        except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
            ctx.parse_errors += 1
    return out


def _library_event(src, ctx, ev, types):
    """Turn one LibraryCalendar event into Occ entries, applying the title/type filters."""
    title = clean_title(ev["title"])
    if not ctx.keep(title, ", ".join(sorted(types))):
        return []
    tz = ZoneInfo(ev.get("timezone") or str(ctx.tz))
    s = dt.datetime.fromisoformat(ev["start_date"]).replace(tzinfo=tz)
    e = dt.datetime.fromisoformat(ev["end_date"]).replace(tzinfo=tz) if ev.get("end_date") else None
    if (e or s).astimezone(ctx.tz).date() < ctx.today or s.astimezone(ctx.tz).date() > ctx.horizon:
        return []
    branch = ", ".join((ev.get("branch") or {}).values()) or src.get("venue", "")
    room = ", ".join((ev.get("room") or {}).values())
    venue = branch + (" - " + room if room else "")
    address = src.get("address", "")
    if ev.get("offsite_address"):
        venue, address = html_to_text(str(ev["offsite_address"])), ""
    reg = ""
    if ev.get("registration_enabled"):
        reg = "Required"
        rs, re_ = parse_iso(ev.get("registration_start")), parse_iso(ev.get("registration_end"))
        parts = []
        if rs:
            parts.append("opens %s %s" % (rs.strftime("%b"), rs.day))
        if re_:
            parts.append("closes %s %s" % (re_.strftime("%b"), re_.day))
        if parts:
            reg += " (" + ", ".join(parts) + ")"
        if "(FULL)" in ev["title"].upper():
            reg += "; listed as FULL"
    ages = ", ".join((ev.get("age_group") or {}).values())
    notes = ["Ages: %s." % ages] if ages else []
    fields = dict(venue=venue, address=address, description=html_to_text(ev.get("description", "")),
                  registration=reg, registration_url=ev.get("url", "") if reg else "",
                  website=ev.get("url", ""), organizer=src.get("organizer", ""),
                  source_url=ev.get("url", ""), category=", ".join(sorted(types)), notes=notes,
                  status=status_from_text(title) or "CONFIRMED")
    key = "%s:%s" % (src["id"], ev.get("id") or ev.get("uuid"))
    title = re.sub(r"^\(FULL\)\s*", "", title)
    return split_days(src["id"], key, title, s, e, ctx.tz, "", **fields)


# ----------------------------------------------------------------------------------------------
# plain iCalendar feeds: RFC 5545 text -> VEVENTs -> Occ list
ICS_MAX_BYTES = 5 * 1024 * 1024           # per feed (max_feed_bytes per source)
ICS_MAX_INSTANCES = 500                   # occurrences of one recurring series inside the window
ICS_MAX_STEPS = 20000                     # RRULE periods looked at per series (bounded work)
SAFE_FEED_UID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@+=-]{0,199}")
PLAIN_ITEM_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@+=-]{0,199}\.ics")   # adopt_any_file_name
_ICS_KEY_UID = re.compile(r"[A-Za-z0-9._@+=-]{1,200}")
_ICS_TRIGGER = re.compile(r"-P(\d+W|(\d+D)?(T(\d+H)?(\d+M)?(\d+S)?)?)")
_ICS_DURATION = re.compile(r"\+?P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?")
_WIN_TZ = {"eastern standard time": "America/New_York", "central standard time": "America/Chicago",
           "mountain standard time": "America/Denver", "pacific standard time": "America/Los_Angeles",
           "us eastern standard time": "America/Indiana/Indianapolis", "utc": "UTC",
           "gmt standard time": "Europe/London"}
_WEEKDAYS = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")


def ics_unescape(v):
    """TEXT value of a content line -> plain text (\\n, \\, \\; \\\\ undone) in one linear pass."""
    return re.sub(r"\\([nN,;\\])", lambda m: "\n" if m.group(1) in "nN" else m.group(1), v)


def ics_components(text):
    """Parse iCalendar text into a list of VEVENT dicts: {"NAME": [(params, value), ...],
    "_alarms": [trigger, ...]}. Lines are unfolded (CRLF or LF plus a space or tab); one linear pass;
    other components (VTIMEZONE, VTODO, ...) are skipped. Raises SourceError when it is no
    VCALENDAR."""
    text = text.lstrip("\ufeff")
    if not re.match(r"\s*BEGIN:VCALENDAR\b", text, re.I):
        raise SourceError("not an iCalendar file (no BEGIN:VCALENDAR)")
    events, stack, ev, alarm = [], [], None, None
    for line in re.sub(r"\r?\n[ \t]", "", text).splitlines():
        if not line or ":" not in line:
            continue
        head, value = line.split(":", 1)
        parts = head.split(";")
        name = parts[0].strip().upper()
        if name == "BEGIN":
            comp = value.strip().upper()
            stack.append(comp)
            if comp == "VEVENT" and stack[:-1] == ["VCALENDAR"]:
                ev = {"_alarms": []}
            elif comp == "VALARM" and ev is not None:
                alarm = {}
            continue
        if name == "END":
            comp = value.strip().upper()
            if stack and stack[-1] == comp:
                stack.pop()
            if comp == "VEVENT" and ev is not None:
                events.append(ev)
                ev = None
            elif comp == "VALARM" and ev is not None and alarm is not None:
                ev["_alarms"].append(alarm)
                alarm = None
            continue
        params = {}
        for p in parts[1:]:
            if "=" in p:
                k, v = p.split("=", 1)
                params[k.strip().upper()] = v.strip().strip('"')
        if alarm is not None:
            alarm.setdefault(name, (params, value))
        elif ev is not None and len(stack) == 2:
            ev.setdefault(name, []).append((params, value))
    return events


def ics_zone(tzid, default):
    """ZoneInfo for a TZID parameter: an IANA name, a /vendor/prefixed IANA name or a common Windows
    name; ValueError for anything else."""
    if not tzid:
        return default
    t = tzid.strip()
    if t.lower() in _WIN_TZ:
        return ZoneInfo(_WIN_TZ[t.lower()])
    parts = t.strip("/").split("/")
    for i in range(len(parts)):
        name = "/".join(parts[i:])
        if re.fullmatch(r"[A-Za-z_]+(/[A-Za-z0-9_+-]+){0,2}", name):
            try:
                return ZoneInfo(name)
            except (KeyError, ValueError, OSError):
                continue
    raise ValueError("unknown TZID %r" % tzid[:60])


def ics_value_dt(params, value, tz):
    """(value, is_date) of a DATE or DATE-TIME property: a date, or an aware datetime (UTC for Z,
    its TZID, else the calendar's zone for a floating time)."""
    v = value.strip()
    if params.get("VALUE", "").upper() == "DATE" or re.fullmatch(r"\d{8}", v):
        return dt.datetime.strptime(v[:8], "%Y%m%d").date(), True
    m = re.fullmatch(r"(\d{8}T\d{4}(?:\d\d)?)(Z?)", v)
    if not m:
        raise ValueError("bad date-time %r" % v[:40])
    fmt = "%Y%m%dT%H%M%S" if len(m.group(1)) == 15 else "%Y%m%dT%H%M"
    t = dt.datetime.strptime(m.group(1), fmt)
    if m.group(2):
        return t.replace(tzinfo=dt.timezone.utc), False
    return t.replace(tzinfo=ics_zone(params.get("TZID"), tz)), False


def ics_duration(value):
    """timedelta of a positive DURATION value; ValueError otherwise."""
    m = _ICS_DURATION.fullmatch(value.strip())
    if not m or not any(m.groups()):
        raise ValueError("bad duration %r" % value[:40])
    w, d, h, mi, s = (int(x or 0) for x in m.groups())
    return dt.timedelta(weeks=w, days=d, hours=h, minutes=mi, seconds=s)


def _ics_list(ev, name, tz):
    """All DATE / DATE-TIME values of a (possibly repeated, comma-separated) property."""
    out = []
    for params, value in ev.get(name, []):
        for v in value.split(","):
            if v.strip():
                out.append(ics_value_dt(params, v, tz)[0])
    return out


def _nth_weekdays(year, month, wd, n):
    """Days of a month that are weekday wd (0=Monday); n=0 all of them, n>0 the n-th, n<0 from the end."""
    first = dt.date(year, month, 1)
    nxt = dt.date(year + month // 12, month % 12 + 1, 1)
    days = [first + dt.timedelta(days=i) for i in range((nxt - first).days)
            if (first + dt.timedelta(days=i)).weekday() == wd]
    if n == 0:
        return days
    try:
        return [days[n - 1 if n > 0 else n]]
    except IndexError:
        return []


def rrule_dates(rule, start_day, window_from, window_to):
    """Days of a recurrence (RRULE value) starting on start_day, in order, up to window_to (and
    UNTIL / COUNT); days before window_from are skipped but still counted for COUNT. Supported:
    FREQ=DAILY|WEEKLY|MONTHLY|YEARLY, INTERVAL, COUNT, UNTIL, BYDAY (WEEKLY plain days, MONTHLY and
    YEARLY with an optional ordinal such as 2TU or -1FR), BYMONTHDAY (MONTHLY), BYMONTH, WKST
    (ignored). Anything else (BYSETPOS, BYHOUR, BYWEEKNO, BYYEARDAY, HOURLY, ...) raises ValueError:
    the series is counted as a parse error instead of being guessed."""
    parts = {}
    for p in rule.strip().split(";"):
        if "=" in p:
            k, v = p.split("=", 1)
            parts[k.strip().upper()] = v.strip().upper()
    freq = parts.pop("FREQ", "")
    if freq not in ("DAILY", "WEEKLY", "MONTHLY", "YEARLY"):
        raise ValueError("RRULE FREQ=%s not supported" % freq[:20])
    interval = int(parts.pop("INTERVAL", "1") or 1)
    if not 1 <= interval <= 1000:
        raise ValueError("RRULE INTERVAL out of range")
    count = int(parts.pop("COUNT")) if "COUNT" in parts else None
    until = None
    if "UNTIL" in parts:
        until = dt.datetime.strptime(parts.pop("UNTIL")[:8], "%Y%m%d").date()
    parts.pop("WKST", None)
    byday = []
    for tok in [x for x in parts.pop("BYDAY", "").split(",") if x]:
        m = re.fullmatch(r"([+-]?\d{1,2})?(MO|TU|WE|TH|FR|SA|SU)", tok)
        if not m:
            raise ValueError("RRULE BYDAY %r not supported" % tok[:10])
        byday.append((int(m.group(1) or 0), _WEEKDAYS.index(m.group(2))))
    bymonthday = [int(x) for x in parts.pop("BYMONTHDAY", "").split(",") if x]
    bymonth = [int(x) for x in parts.pop("BYMONTH", "").split(",") if x]
    if parts:
        raise ValueError("RRULE parts not supported: %s" % ",".join(sorted(parts))[:60])
    if freq == "WEEKLY" and any(n for n, _ in byday):
        raise ValueError("RRULE WEEKLY with an ordinal BYDAY")
    if bymonthday and freq != "MONTHLY":
        raise ValueError("RRULE BYMONTHDAY only with FREQ=MONTHLY")
    end = min(window_to, until) if until else window_to

    def period(i):
        """Candidate days of the i-th period (sorted)."""
        if freq == "DAILY":
            return [start_day + dt.timedelta(days=i * interval)]
        if freq == "WEEKLY":
            ws = start_day - dt.timedelta(days=start_day.weekday()) + dt.timedelta(weeks=i * interval)
            wds = sorted({w for _n, w in byday}) or [start_day.weekday()]
            return [ws + dt.timedelta(days=w) for w in wds]
        if freq == "MONTHLY":
            mi = start_day.month - 1 + i * interval
            y, mo = start_day.year + mi // 12, mi % 12 + 1
            months = [(y, mo)]
        else:
            y = start_day.year + i * interval
            months = [(y, m) for m in (bymonth or [start_day.month])]
        out = []
        for y, mo in months:
            nxt = dt.date(y + mo // 12, mo % 12 + 1, 1)
            last = (nxt - dt.timedelta(days=1)).day
            if byday:
                for n, w in byday:
                    out += _nth_weekdays(y, mo, w, n)
            elif bymonthday:
                for md in bymonthday:
                    d = md if md > 0 else last + 1 + md
                    if 1 <= d <= last:
                        out.append(dt.date(y, mo, d))
            elif start_day.day <= last:   # Feb 30 & co. do not exist: skipped, as RFC 5545 says
                out.append(dt.date(y, mo, start_day.day))
        return sorted(set(out))

    first_i = 0
    if count is None and freq in ("DAILY", "WEEKLY") and window_from > start_day:
        step = interval * (1 if freq == "DAILY" else 7)
        first_i = max((window_from - start_day).days // step - 1, 0)   # skip whole periods (no COUNT)
    out, n = [], 0
    for i in range(first_i, first_i + ICS_MAX_STEPS):
        days = period(i)
        if days and days[0] > end:
            return out
        for d in days:
            if d < start_day or d > end:
                continue
            if bymonth and freq != "YEARLY" and d.month not in bymonth:
                continue
            n += 1
            if count is not None and n > count:
                return out
            if d >= window_from:
                out.append(d)
                if len(out) > ICS_MAX_INSTANCES:
                    raise ValueError("more than %d occurrences in the window" % ICS_MAX_INSTANCES)
    raise ValueError("RRULE needs more than %d periods" % ICS_MAX_STEPS)


def fetch_ics_feed(src, ctx):
    """Adapter for a plain iCalendar feed (an .ics URL) -> Occ list. VEVENTs are
    keyed by UID (a recurring series' occurrences by UID plus original day); RRULEs are expanded
    inside today..horizon (rrule_dates), EXDATE and RDATE honoured, RECURRENCE-ID overrides replace
    their occurrence. STATUS:CANCELLED -> cancelled."""
    body = ctx.fetcher.get(src["feed_url"], max_bytes=int(src.get("max_feed_bytes", ICS_MAX_BYTES)),
                           robots_unavailable_ok=bool(src.get("robots_unavailable_ok", False)))
    events = ics_components(body)
    masters, overrides = {}, {}
    for ev in events:
        ctx.items_seen += 1
        try:
            uid = ev.get("UID", [({}, "")])[0][1].strip()
            if not uid:
                raise ValueError("VEVENT without UID")
            if "RECURRENCE-ID" in ev:
                rp, rv = ev["RECURRENCE-ID"][0]
                overrides[(uid, ics_value_dt(rp, rv, ctx.tz)[0])] = ev   # a date or an aware datetime
            elif uid in masters:
                raise ValueError("UID %r twice in the feed" % uid[:60])
            else:
                masters[uid] = ev
        except (KeyError, ValueError, TypeError, IndexError, OverflowError):
            ctx.parse_errors += 1
    out = []
    for uid, ev in masters.items():
        try:
            out.extend(_ics_series(src, ctx, uid, ev, overrides))
        except (KeyError, ValueError, TypeError, IndexError, OverflowError) as e:
            ctx.parse_errors += 1
            if ctx.log:
                ctx.log("info", "parse_error source=%s uid=%s error=[%s]" % (src["id"], log_safe(uid[:60]), e))
    for (uid, rid), ev in overrides.items():     # an override of a series the feed does not carry
        if uid not in masters:
            try:
                s, all_day = ics_value_dt(*ev["DTSTART"][0], ctx.tz)
                out.extend(_ics_occ(src, ctx, uid, ev, s, all_day, _ics_length(ev, s, all_day, ctx.tz),
                                    "%s/%s" % (_ics_key(src, uid), rid.strftime("%Y%m%d")), single=False))
            except (KeyError, ValueError, TypeError, IndexError, OverflowError):
                ctx.parse_errors += 1
    return out


def _ics_key(src, uid):
    """Stable key of a feed UID: the UID itself when it is short and plain, else a hash of it."""
    u = uid if _ICS_KEY_UID.fullmatch(uid) else "h" + hashlib.sha1(uid.encode()).hexdigest()[:32]
    return "%s:%s" % (src["id"], u)


def _ics_length(ev, start, all_day, tz):
    """Length of an event from DTEND or DURATION (all-day default one day; a timed event without
    either has no end: the calendar's default duration applies)."""
    length = None
    if "DTEND" in ev:
        end, _ = ics_value_dt(*ev["DTEND"][0], tz)
        if all_day == (not isinstance(end, dt.datetime)):
            length = end - start
    elif "DURATION" in ev:
        length = ics_duration(ev["DURATION"][0][1])
    if length is None or length <= dt.timedelta(0):
        length = dt.timedelta(days=1) if all_day else None
    return length


def _ics_series(src, ctx, uid, ev, overrides):
    """Occ entries of one VEVENT (and its occurrences when it has an RRULE or RDATE)."""
    start, all_day = ics_value_dt(*ev["DTSTART"][0], ctx.tz)
    length = _ics_length(ev, start, all_day, ctx.tz)
    day0 = start if all_day else start.date()        # recurrence runs in DTSTART's own zone
    tz0 = None if all_day else start.tzinfo
    recurring = "RRULE" in ev or "RDATE" in ev
    base_key = _ics_key(src, uid)
    if not recurring:
        occ_days = [(day0, start, ev, base_key, length)]
    else:
        lo, hi = ctx.today - dt.timedelta(days=MAX_SPAN_DAYS), ctx.horizon
        days = set()
        for _p, rule in ev.get("RRULE", [])[:1]:
            days.update(rrule_dates(rule, day0, lo, hi))
        if "RRULE" not in ev and lo <= day0 <= hi:
            days.add(day0)
        for r in _ics_list(ev, "RDATE", ctx.tz):
            rd = r if not isinstance(r, dt.datetime) else r.astimezone(tz0 or ctx.tz).date()
            if lo <= rd <= hi:
                days.add(rd)
        for x in _ics_list(ev, "EXDATE", ctx.tz):
            days.discard(x if not isinstance(x, dt.datetime) else x.astimezone(tz0 or ctx.tz).date())
        if len(days) > ICS_MAX_INSTANCES:
            raise ValueError("more than %d occurrences in the window" % ICS_MAX_INSTANCES)
        occ_days = []
        for d in sorted(days):
            orig = d if all_day else dt.datetime.combine(d, start.time(), tz0)   # wall-clock time, DST-correct
            o_ev, ln = overrides.get((uid, orig), ev), length
            if o_ev is not ev:
                s2, ad2 = ics_value_dt(*o_ev["DTSTART"][0], ctx.tz)
                if ad2 != all_day:
                    raise ValueError("override changes all-day/timed")
                if "DTEND" in o_ev or "DURATION" in o_ev:
                    ln = _ics_length(o_ev, s2, all_day, ctx.tz)
            else:
                s2 = orig
            occ_days.append((d, s2, o_ev, "%s/%s" % (base_key, d.strftime("%Y%m%d")), ln))
    out = []
    for _d, s, e_ev, key, ln in occ_days:
        out.extend(_ics_occ(src, ctx, uid, e_ev, s, all_day, ln, key, single=not recurring))
    return out


def _ics_text(ev, name):
    """Unescaped TEXT value of the first property NAME of an event ('' when missing)."""
    v = ev.get(name)
    return ics_unescape(v[0][1]).strip() if v else ""


def _ics_occ(src, ctx, uid, ev, start, all_day, length, key, single):
    """Occ entries of one occurrence (several for an event over several days)."""
    title = clean_title(_ics_text(ev, "SUMMARY"))
    if not title:
        raise ValueError("VEVENT without SUMMARY")
    cats = ", ".join(_ics_text(ev, "CATEGORIES").split(","))
    if not ctx.keep(title, cats):
        return []
    end = start + length if length is not None else None
    first_day = start if all_day else start.astimezone(ctx.tz).date()
    last_day = (end - dt.timedelta(days=1) if all_day else end.astimezone(ctx.tz).date()) if end else first_day
    if last_day < ctx.today or first_day > ctx.horizon:
        return []
    url = safe_url(_ics_text(ev, "URL"))
    status = "CANCELLED" if _ics_text(ev, "STATUS").upper() == "CANCELLED" else (
        status_from_text(title) or "CONFIRMED")
    desc = _ics_text(ev, "DESCRIPTION")[:4000] if src.get("use_description", True) else ""
    alarms = []
    if src.get("keep_alarms"):
        for a in ev.get("_alarms", []):
            tp, tv = a.get("TRIGGER", ({}, ""))
            tv = tv.strip().upper()
            if tp.get("VALUE", "DURATION").upper() == "DURATION" and tp.get("RELATED", "START").upper() == "START" \
                    and _ICS_TRIGGER.fullmatch(tv) and tv not in alarms:
                alarms.append(tv)
        alarms = alarms[:3]
    fields = dict(venue=_ics_text(ev, "LOCATION")[:300], description=desc, website=url,
                  organizer=src.get("organizer", ""), source_url=url or src.get("site_url") or src["feed_url"],
                  category=cats, status=status)
    feed_uid = uid if (single and src.get("keep_uids") and SAFE_FEED_UID.fullmatch(uid)) else ""
    if all_day:
        n = span_days(first_day, last_day)
        res = []
        for k in range(n):
            o = Occ(src["id"], key + ("#%d" % k if n > 1 else ""), title, first_day + dt.timedelta(days=k), **fields)
            o.notes = [] if n == 1 else ["Daily hours not announced."]
            res.append(o)
    else:
        res = split_days(src["id"], key, title, start, end, ctx.tz, desc, **fields)
    for o in res:
        o.alarms = list(alarms)
        if len(res) == 1:
            o.feed_uid = feed_uid
    return res


ADAPTERS = {
    "civicplus_calendar": fetch_civicplus,
    "jsonld_sitemap": fetch_jsonld_sitemap,
    "tribe_events": fetch_tribe_events,
    "librarycalendar_json": fetch_librarycalendar,
    "ics_feed": fetch_ics_feed,
}


# ----------------------------------------------------------------------------------------------
# filters, rain dates, merging
class Filters:
    def __init__(self, cal_filters, src_cfg=None):
        """Compile the include/exclude title and category patterns of the calendar and the source."""
        f = cal_filters or {}
        s = src_cfg or {}
        self.exclude = [re.compile(p) for p in list(f.get("exclude_title", [])) + list(s.get("exclude_title", []))]
        self.include = [re.compile(p) for p in list(f.get("include_title", [])) + list(s.get("include_title", []))]
        self.exclude_cat = [re.compile(p) for p in list(f.get("exclude_category", [])) +
                            list(s.get("exclude_category", []))]

    def keep(self, title, category=""):
        """True when a title (and category) passes the include/exclude filters; include wins over exclude."""
        if any(p.search(title) for p in self.include):
            return True
        if any(p.search(title) for p in self.exclude):
            return False
        if category and any(p.search(category) for p in self.exclude_cat):
            return False
        return True


_STOP = set("""a an and at by for from in of on or the to with village town city annual
january february march april may june july august september october november december
monday tuesday wednesday thursday friday saturday sunday person event""".split())


def tokens(title, ignore=frozenset()):
    """Significant lower-case words of a title (years, ordinals and brackets dropped) for matching;
    ignore: extra words to drop (the calendar's match_ignore_words, e.g. the town's name)."""
    t = re.split(r"\s+\|\s+", title.lower())[0]
    t = re.sub(r"\(.*?\)", " ", t)
    t = re.sub(r"\b(19|20)\d\d\b|\b\d+(st|nd|rd|th)\b", " ", t)
    out = set()
    for w in re.findall(r"[a-z0-9]+", t):
        if w in _STOP or w in ignore or len(w) < 2:
            continue
        if len(w) > 4 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        out.add(w)
    return out


def similarity(a, b, ignore=frozenset()):
    """Title similarity 0..1: the larger of the word-set overlap (Jaccard) and containment of the shorter title; used to merge duplicates."""
    ta, tb = tokens(a, ignore), tokens(b, ignore)
    if not ta or not tb:
        return 0.0
    inter = len(ta & tb)
    jac = inter / len(ta | tb)
    small = min(len(ta), len(tb))
    cont = inter / small if small >= 2 else 0.0
    return max(jac, cont)


def times_compatible(a, b):
    """True when two occurrences (or an occurrence and a stored entry) start within 3 hours of each
    other, or one has no time."""
    if a.start and b.start:
        return abs((a.start - b.start).total_seconds()) <= 3 * 3600
    return True


_LOC_STOP = set("""st street rd road ave avenue blvd boulevard pl place ln lane dr drive ct court hwy
tpke turnpike pkwy parkway way ny usa us suite ste floor fl room rm the of at and n s e w""".split())


def loc_tokens(venue, address, ignore=frozenset()):
    """Significant words of a venue and address: street suffixes, state, ZIP codes and the title stop
    words (town name) dropped, plural s removed, so '12 Example Rd.' and '12 Example Road' match."""
    out = set()
    for w in re.findall(r"[a-z0-9]+", ("%s %s" % (venue, address)).lower()):
        if w in _LOC_STOP or w in _STOP or w in ignore or re.fullmatch(r"\d{5}", w):
            continue
        if len(w) > 4 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        out.add(w)
    return out


def locations_conflict(a, b, ignore=frozenset()):
    """True when both sides name a place and the places share no significant word (other venue):
    same-title sessions at two venues stay two entries. Objects need .venue/.address or .location."""
    ta = loc_tokens(getattr(a, "venue", ""), getattr(a, "address", "") or getattr(a, "location", ""), ignore)
    tb = loc_tokens(getattr(b, "venue", ""), getattr(b, "address", "") or getattr(b, "location", ""), ignore)
    return bool(ta and tb and not (ta & tb))


def attach_rain_dates(occs, pattern, ignore=frozenset()):
    """'Main Street Fair Rain Date' (its own listing) becomes the rain date of the main event."""
    rx = re.compile(pattern)
    out, rains = [], []
    for o in occs:
        (rains if rx.search(o.title) else out).append(o)
    for r in rains:
        base = rx.sub("", r.title).strip(" -:")
        best = None
        for o in out:
            if o.day < r.day and (r.day - o.day).days <= 21 and similarity(o.title, base, ignore) >= 0.6:
                if best is None or o.day > best.day:
                    best = o
        if best:
            for o in out:
                if o.key.split("#")[0] == best.key.split("#")[0] and not o.rain_date:
                    o.rain_date = fmt_day(r.day)
        else:
            out.append(r)
    return out


@dataclasses.dataclass
class Existing:
    uid: str
    href: str
    etag: str
    keys: set
    hash: str
    sequence: int
    created: str
    day: dt.date
    title: str
    managed: bool
    start: dt.datetime = None          # aware start of a timed entry, None for all-day
    location: str = ""
    status: str = ""                   # STATUS value as stored
    text: str = ""                     # the stored iCalendar text (for a status-only change)
    raw: bool = False                  # UID is not uid@event-sync (a kept feed UID)


class Group:
    def __init__(self, uid=None):
        """Start an empty group of occurrences (one calendar entry), optionally with a known UID."""
        self.occs = []
        self.uid = uid

    def sources(self):
        """Set of source ids that contributed to the group."""
        return {o.source for o in self.occs}

    def day(self):
        """Day of the group (that of its first occurrence)."""
        return self.occs[0].day


def group_occs(occs, existing, threshold, ignore=frozenset(), today=None, log=None):
    """Same event from several sources -> one group. Order: known keys keep their entry (identity
    survives title/date changes; a key in the older form is taken over once); then title
    +date similarity against this run's groups and against existing entries that nobody claimed,
    with a time check and a veto for conflicting places. A key that only matches a past entry does
    not claim it for a future day (next year's edition of an event on the same page is new).
    Each similarity merge is logged (info "merge ...") with its score. Returns (groups, merged)."""
    by_key = {}
    for ex in sorted(existing.values(), key=lambda x: (x.day or dt.date.min)):
        if ex.managed:                   # later entries win: next year's entry before last year's
            for k in ex.keys:
                by_key[k] = ex.uid
    say = log or (lambda *a: None)

    def lookup(key):
        """UID of the entry holding a key (with the #0 day-suffix equivalence)."""
        if not key:
            return None
        base = key.split("#")[0]
        return by_key.get(key) or (by_key.get(base) if key.endswith("#0") else by_key.get(base + "#0"))

    groups, by_uid, dups = [], {}, 0
    rest = []
    for o in sorted(occs, key=lambda o: (-o.priority, o.key)):
        uid = lookup(o.key) or lookup(o.legacy_key)
        ex = existing.get(uid) if uid else None
        if ex and today and ex.day and ex.day < today <= o.day:
            uid = None                   # history stays where it is; this is a new occurrence
        if uid:
            g = by_uid.get(uid)
            if g is None:
                g = by_uid[uid] = Group(uid)
                groups.append(g)
            if o.source not in g.sources():
                g.occs.append(o)
                if len(g.occs) > 1:
                    dups += 1
                continue
        rest.append(o)
    claimed = set(by_uid)
    for o in rest:
        best, score = None, threshold
        for g in groups:
            if g.day() != o.day or o.source in g.sources():
                continue
            sc = max(similarity(o.title, x.title, ignore) for x in g.occs)
            if sc >= score and all(times_compatible(o, x) for x in g.occs) and \
                    not any(locations_conflict(o, x, ignore) for x in g.occs):
                best, score = g, sc
        if best:
            say("info", "merge key=%s into=%s score=%.2f title=[%s] (same day, time within 3 h, place "
                "compatible)" % (o.key, best.occs[0].key, score, o.title[:80]))
            best.occs.append(o)
            dups += 1
            continue
        for ex in existing.values():
            if not ex.managed or ex.uid in claimed or ex.day != o.day:
                continue
            sc = similarity(o.title, ex.title, ignore)
            if sc >= threshold and times_compatible(o, ex) and not locations_conflict(o, ex, ignore):
                say("info", "merge key=%s into=uid:%s score=%.2f title=[%s] (stored entry, same day, time "
                    "within 3 h, place compatible)" % (o.key, ex.uid, sc, o.title[:80]))
                best = Group(ex.uid)
                claimed.add(ex.uid)
                break
        g = best or Group()
        g.occs.append(o)
        groups.append(g)
        if g.uid:
            by_uid[g.uid] = g
    for g in groups:
        g.occs.sort(key=lambda o: (-o.priority, o.key))
    return groups, dups


@dataclasses.dataclass
class Entry:
    uid: str
    keys: list
    title: str
    day: dt.date
    start: dt.datetime
    end: dt.datetime
    location: str
    description: str
    url: str
    status: str
    categories: list
    raw_uid: bool = False              # write UID as it is (a feed's own UID, keep_uids)
    alarms: list = dataclasses.field(default_factory=list)


def build_entry(g, cal, existing):
    """Merge one group of occurrences (same event from several sources) into one calendar entry; keeps the old UID when it exists."""
    occs = g.occs
    primary = occs[0]

    def first(attr):
        """First non-empty value of an attribute over the group's occurrences."""
        for o in occs:
            v = getattr(o, attr)
            if v:
                return v
        return ""

    timed = next((o for o in occs if o.start), None)
    start, end = (timed.start, timed.end) if timed else (None, None)
    if start and not end:
        end = start + dt.timedelta(minutes=int(cal.get("default_duration_minutes", 60)))
    venue, address = first("venue"), ""
    for o in occs:                       # the address that belongs with a venue, else any
        if o.address and (not venue or o.venue == venue or not o.venue):
            address = o.address
            break
    address = address or first("address")
    location = ", ".join(x for x in (venue, address) if x and (x not in address or x == address))
    status = primary.status
    notes = []
    for o in occs[1:]:
        if o.status != status and o.status != "CONFIRMED":
            notes.append("%s lists this event as %s." % (o.source_name, o.status.lower()))
    title = primary.title
    if status == "CANCELLED" and "cancel" not in title.lower():
        title = "CANCELLED: " + title
    elif status == "POSTPONED" and "postpone" not in title.lower():
        title = "POSTPONED: " + title

    lines = []
    desc = first("description")
    if desc:
        lines += [desc, ""]
    if status == "CANCELLED":
        lines.append("Status: CANCELLED")
    elif status == "POSTPONED":
        lines.append("Status: POSTPONED (new date not announced in this listing)")
    if start:
        lines.append("When: %s, %s - %s%s" % (fmt_day(start.date()), fmt_time(start), fmt_time(end),
                                              "" if timed.end else " (end time not announced)"))
    else:
        lines.append("When: %s (time not announced)" % fmt_day(primary.day))
    if location:
        lines.append("Where: " + location)
    for label, attr in (("Cost", "cost"), ("Registration", "registration"),
                        ("Registration link", "registration_url"), ("Rain date", "rain_date"),
                        ("Organizer", "organizer"), ("Website", "website")):
        v = first(attr)
        if v:
            lines.append("%s: %s" % (label, v))
    seen_notes = []
    for o in ([timed] if timed else []) + occs:
        for n in o.notes:
            if n not in seen_notes and not (start and "not announced" in n and "Daily" in n):
                if not (n.startswith("Time not announced") and start) and \
                        not (n.startswith("End time not announced") and o is not timed):
                    seen_notes.append(n)
    seen_notes = [n for n in seen_notes if not n.startswith("End time not announced")]
    lines += seen_notes + notes
    lines.append("")
    lines.append("Source%s:" % ("s" if len(occs) > 1 else ""))
    for o in occs:
        lines.append("- %s: %s" % (o.source_name, o.source_url))
    lines.append("")
    lines.append("Imported automatically by towncal; changes made here are overwritten.")
    keys = set(o.key for o in occs)
    ex = existing.get(g.uid) if g.uid else None
    if ex:
        legacy = {o.legacy_key for o in occs if o.legacy_key and o.legacy_key != o.key}
        keys |= ex.keys - legacy         # older-form keys are replaced by the full-URL keys
    uid = g.uid or primary.feed_uid or hashlib.sha1(("%s|%s" % (cal["name"], primary.key)).encode()).hexdigest()[:32]
    raw = ex.raw if ex else bool(primary.feed_uid and uid == primary.feed_uid)
    cats = sorted({o.category for o in occs if o.category})
    return Entry(uid, sorted(keys), title, primary.day, start, end, location, "\n".join(lines).strip(),
                 first("website") or primary.source_url, status, cats, raw, list(primary.alarms))


# ----------------------------------------------------------------------------------------------
# iCalendar text
def _utc_offset(td):
    """iCalendar UTC offset text such as -0500 or +0530 (+HHMMSS when seconds are set)."""
    secs = int(td.total_seconds())
    sign = "-" if secs < 0 else "+"
    secs = abs(secs)
    out = "%s%02d%02d" % (sign, secs // 3600, secs % 3600 // 60)
    return out + ("%02d" % (secs % 60) if secs % 60 else "")


def vtimezone(tzid, first_year, last_year):
    """VTIMEZONE text for an IANA zone, built from zoneinfo: one observance at the start of
    first_year, then one per offset change up to the end of last_year (explicit DTSTARTs, no RRULE,
    so any zone's rules are written correctly)."""
    tz = ZoneInfo(tzid)
    utc = dt.timezone.utc

    def info(t):
        """(utcoffset, dst, name) at an aware UTC instant."""
        loc = t.astimezone(tz)
        return loc.utcoffset(), loc.dst() or dt.timedelta(0), loc.tzname() or ""

    def block(local_start, before, after):
        """One STANDARD/DAYLIGHT observance."""
        kind = "DAYLIGHT" if after[1] else "STANDARD"
        out = ["BEGIN:" + kind, "TZOFFSETFROM:" + _utc_offset(before[0]),
               "TZOFFSETTO:" + _utc_offset(after[0])]
        if after[2]:
            out.append("TZNAME:" + after[2])
        out += ["DTSTART:" + local_start.strftime("%Y%m%dT%H%M%S"), "END:" + kind]
        return out

    t = dt.datetime(first_year, 1, 1, tzinfo=utc)
    stop = dt.datetime(last_year + 1, 1, 1, tzinfo=utc)
    cur = info(t)
    lines = ["BEGIN:VTIMEZONE", "TZID:" + tzid]
    lines += block(dt.datetime(first_year, 1, 1), cur, cur)
    step = dt.timedelta(hours=6)
    while t < stop:
        nxt = info(t + step)
        if nxt != cur:
            lo, hi = t, t + step              # the change is in (lo, hi]: find the second
            while (hi - lo) > dt.timedelta(seconds=1):
                mid = lo + (hi - lo) / 2
                if info(mid) == cur:
                    lo = mid
                else:
                    hi = mid
            hi = hi.replace(microsecond=0)
            lines += block((hi + cur[0]).replace(tzinfo=None), cur, nxt)
            cur = nxt
        t += step
    lines.append("END:VTIMEZONE")
    return "\n".join(lines)


_CTRL = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028\u2029]")


def ical_escape(s):
    """Escape text for an iCalendar value (backslash, semicolon, comma, newline). Every other control
    or line-separator character (bare CR, VT, FF, FS-RS, NEL, U+2028/2029, ...) becomes a space, so
    no source text can start a property of its own."""
    s = _CTRL.sub(" ", s.replace("\r\n", "\n"))
    return s.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def fold(line):
    """Fold a content line at 75 bytes as RFC 5545 requires."""
    b = line.encode("utf-8")
    if len(b) <= 75:
        return line
    out, cur, first = [], b"", True
    for ch in line:
        cb = ch.encode("utf-8")
        if len(cur) + len(cb) > (75 if first else 74):
            out.append(cur.decode("utf-8"))
            cur, first = b"", False
        cur += cb
    out.append(cur.decode("utf-8"))
    return "\r\n ".join(out)


ICAL_STATUS = {"CANCELLED": "CANCELLED", "POSTPONED": "TENTATIVE", "CONFIRMED": "CONFIRMED"}
_URL_OK = re.compile(r"[!#$%&'()*+,\-./0-9:;=?@A-Z\[\]_a-z~]+")


def safe_url(u):
    """u when it is an absolute http(s) URL with a host and only URI characters (no space, quote,
    control character or line break that could end the content line), else ''."""
    u = (u or "").strip()
    if not u or not _URL_OK.fullmatch(u):
        return ""
    p = urllib.parse.urlsplit(u)
    return u if p.scheme in ("http", "https") and p.hostname else ""


def status_patch(ex, e, by, down, stamp=None):
    """The stored entry with only the status changed (title prefix, STATUS, a first description
    line, SEQUENCE, stamps, keys); used while another source of it is down."""
    stamp = (stamp or now_utc()).strftime("%Y%m%dT%H%M%SZ")
    note = "Status: %s (from %s; %s could not be read this run, its details are kept)" % (
        e.status, by, ", ".join(down))
    out, in_ev = [], False
    for ln in re.split(r"\r?\n", re.sub(r"\r?\n[ \t]", "", ex.text).rstrip("\r\n")):
        name = ln.split(":", 1)[0].split(";", 1)[0].upper()
        if ln == "BEGIN:VEVENT":
            in_ev = True
        elif ln == "END:VEVENT":
            in_ev = False
        elif in_ev and ln == "BEGIN:VALARM":
            in_ev = "alarm"              # an alarm's DESCRIPTION is not the event's
        elif in_ev == "alarm":
            if ln == "END:VALARM":
                in_ev = True
        elif in_ev and name == "SUMMARY":
            ln = "SUMMARY:" + ical_escape(e.title)
        elif in_ev and name == "STATUS":
            ln = "STATUS:" + ICAL_STATUS[e.status]
        elif in_ev and name == "DESCRIPTION":
            ln = "DESCRIPTION:" + ical_escape(note) + "\\n\\n" + ln.split(":", 1)[1]
        elif in_ev and name == "SEQUENCE":
            ln = "SEQUENCE:%d" % (ex.sequence + 1)
        elif in_ev and name in ("DTSTAMP", "LAST-MODIFIED"):
            ln = "%s:%s" % (name, stamp)
        elif in_ev and name == KEYS_PROP:
            ln = KEYS_PROP + ":" + ical_escape(" ".join(e.keys))
        elif in_ev and name == HASH_PROP:
            ln = HASH_PROP + ":status-" + content_hash([e.status, ex.text])[:25]
        out.append(ln)
    return "\r\n".join(fold(x) for x in out) + "\r\n"


def event_props(e, tzid):
    """The content lines that describe the event; their hash decides whether a PUT is needed."""
    p = []
    if e.start:
        p.append("DTSTART;TZID=%s:%s" % (tzid, e.start.strftime("%Y%m%dT%H%M%S")))
        p.append("DTEND;TZID=%s:%s" % (tzid, e.end.strftime("%Y%m%dT%H%M%S")))
    else:
        p.append("DTSTART;VALUE=DATE:%s" % e.day.strftime("%Y%m%d"))
        p.append("DTEND;VALUE=DATE:%s" % (e.day + dt.timedelta(days=1)).strftime("%Y%m%d"))
    p.append("SUMMARY:" + ical_escape(e.title))
    if e.location:
        p.append("LOCATION:" + ical_escape(e.location))
    p.append("DESCRIPTION:" + ical_escape(e.description))
    if safe_url(e.url):
        p.append("URL;VALUE=URI:" + safe_url(e.url))
    p.append("STATUS:" + ICAL_STATUS.get(e.status, "CONFIRMED"))
    p.append("TRANSP:TRANSPARENT")
    if e.categories:
        p.append("CATEGORIES:" + ",".join(ical_escape(c) for c in e.categories))
    p.append(KEYS_PROP + ":" + ical_escape(" ".join(e.keys)))
    for trig in e.alarms:                # ics_feed keep_alarms: only checked relative triggers
        if _ICS_TRIGGER.fullmatch(trig):
            p += ["BEGIN:VALARM", "ACTION:DISPLAY", "DESCRIPTION:Reminder", "TRIGGER:" + trig, "END:VALARM"]
    return p


def content_hash(props):
    """Short stable hash of an entry's properties; stored in the entry to detect changes."""
    return hashlib.sha256("\n".join(props).encode()).hexdigest()[:32]


def to_ical(e, tzid, sequence=0, created=None, stamp=None):
    """Render an entry as a full VCALENDAR text with VTIMEZONE, ready to PUT."""
    props = event_props(e, tzid)
    stamp = (stamp or now_utc()).strftime("%Y%m%dT%H%M%SZ")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:" + PRODID, "CALSCALE:GREGORIAN"]
    if e.start:
        lines += vtimezone(tzid, e.start.year - 1, e.end.year + 1).splitlines()
    lines += ["BEGIN:VEVENT", "UID:" + (e.uid if e.raw_uid else "%s@%s" % (e.uid, UID_DOMAIN)), "DTSTAMP:" + stamp,
              "CREATED:" + (created or stamp), "LAST-MODIFIED:" + stamp, "SEQUENCE:%d" % sequence]
    lines += props
    lines += [HASH_PROP + ":" + content_hash(props), "END:VEVENT", "END:VCALENDAR"]
    return "\r\n".join(fold(x) for x in lines) + "\r\n"


def parse_existing(href, etag, text):
    """Fields towncal needs from an item already in the collection."""
    t = re.sub(r"\r?\n[ \t]", "", text)
    props = {}
    in_ev = False
    for ln in re.split(r"\r?\n", t):     # only CR LF ends a line, never U+2028 & co.
        if ln == "BEGIN:VEVENT":
            in_ev = True
            continue
        if ln == "END:VEVENT":
            break
        if ln == "BEGIN:VALARM":
            in_ev = False                # an alarm's lines are not the event's
            continue
        if ln == "END:VALARM":
            in_ev = True
            continue
        if in_ev and ":" in ln:
            name, val = ln.split(":", 1)
            props.setdefault(name.split(";")[0].upper(), (name, val))
    uidv = props.get("UID", ("", ""))[1]
    uid = uidv.split("@")[0] if uidv.endswith("@" + UID_DOMAIN) else uidv
    keys = props.get(KEYS_PROP, ("", ""))[1].replace("\\,", ",").replace("\\;", ";")
    dname, dval = props.get("DTSTART", ("", ""))
    day = None
    m = re.match(r"(\d{8})", dval)
    if m:
        day = dt.datetime.strptime(m.group(1), "%Y%m%d").date()
    title = props.get("SUMMARY", ("", ""))[1].replace("\\,", ",").replace("\\;", ";")
    title = re.sub(r"^(CANCELLED|POSTPONED): ", "", title)
    try:
        seq = int(props.get("SEQUENCE", ("", "0"))[1] or 0)
    except ValueError:
        seq = 0
    raw = not uidv.endswith("@" + UID_DOMAIN)
    # a kept feed UID (ics_feed keep_uids) is ours only with a key that names exactly that UID
    managed = KEYS_PROP in props and (not raw or bool(
        SAFE_FEED_UID.fullmatch(uidv) and any(k.split(":", 1)[-1] == uidv for k in keys.split())))
    start = None
    m = re.fullmatch(r"(\d{8}T\d{6})(Z?)", dval)
    tzm = re.search(r";TZID=([^;:]+)", dname)
    if m:
        try:
            start = dt.datetime.strptime(m.group(1), "%Y%m%dT%H%M%S")
            start = start.replace(tzinfo=dt.timezone.utc if m.group(2) else
                                  ZoneInfo(tzm.group(1)) if tzm else None)
        except (ValueError, KeyError, OSError):
            start = None
        if start is not None and start.tzinfo is None:
            start = None                 # floating time: not comparable, treated as unknown
    location = props.get("LOCATION", ("", ""))[1].replace("\\,", ",").replace("\\;", ";")
    return Existing(uid, href, etag, set(keys.split()), props.get(HASH_PROP, ("", ""))[1],
                    seq, props.get("CREATED", ("", ""))[1], day, title, managed, start, location,
                    props.get("STATUS", ("", ""))[1].strip(), text, raw)


# ----------------------------------------------------------------------------------------------
# CalDAV client (only what towncal needs)
NS = {"d": "DAV:", "c": "urn:ietf:params:xml:ns:caldav", "a": "http://apple.com/ns/ical/",
      "cs": "http://calendarserver.org/ns/"}


def http_transport(method, url, headers, body, timeout):
    """Default CalDAV transport: any method with body; returns (status, lower-case headers, body)."""
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, e.read()
    except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError,
            http.client.HTTPException) as e:
        raise DavError("CalDAV unreachable: %s" % (getattr(e, "reason", None) or repr(e)[:200]))


class CalDAV:
    def __init__(self, base_url, user, password, timeout=30, transport=None, user_agent=DEFAULT_USER_AGENT):
        """Store the CalDAV base URL, basic-auth header and transport."""
        self.base = base_url.rstrip("/")
        self.ua = user_agent
        self._auth = "Basic " + base64.b64encode(("%s:%s" % (user, password)).encode()).decode()
        self.timeout = timeout
        self.transport = transport or http_transport

    def __repr__(self):                      # never show the credentials
        """Short form without the credentials."""
        return "CalDAV(%s)" % self.base

    def req(self, method, path, body=None, headers=None, ok=(200, 201, 204, 207)):
        """One CalDAV request; raises DavAuthError, DavConflict or DavError on a bad status."""
        h = {"Authorization": self._auth, "User-Agent": self.ua}
        h.update(headers or {})
        if body is not None and isinstance(body, str):
            body = body.encode("utf-8")
        status, rh, data = self.transport(method, self.base + path, h, body, self.timeout)
        if status in (401, 403):
            raise DavAuthError("%s %s -> %d" % (method, path, status))
        if status == 412:
            raise DavConflict("%s %s -> 412" % (method, path))
        if status not in ok:
            raise DavError("%s %s -> %d" % (method, path, status))
        return status, rh, data

    def props(self, path):
        """PROPFIND the calendar's name, description and colour; None when the collection does not exist."""
        body = ('<?xml version="1.0" encoding="utf-8"?><d:propfind xmlns:d="DAV:" '
                'xmlns:c="urn:ietf:params:xml:ns:caldav" xmlns:a="http://apple.com/ns/ical/">'
                '<d:prop><d:resourcetype/><d:displayname/><c:calendar-description/>'
                '<a:calendar-color/></d:prop></d:propfind>')
        status, _h, data = self.req("PROPFIND", path, body, {"Depth": "0",
                                                             "Content-Type": "application/xml"},
                                    ok=(207, 404))
        if status == 404:
            return None
        root = ET.fromstring(data)
        res = {}
        for ps in root.iter("{DAV:}propstat"):
            st = ps.findtext("{DAV:}status", "")
            if " 200 " not in st:
                continue
            p = ps.find("{DAV:}prop")
            for child in p:
                if child.tag == "{DAV:}resourcetype":
                    res["calendar"] = child.find("{urn:ietf:params:xml:ns:caldav}calendar") is not None
                else:
                    res[child.tag.split("}")[1]] = (child.text or "").strip()
        return res

    @staticmethod
    def _prop_xml(p):
        """XML fragment for the calendar properties."""
        return ("<d:displayname>%s</d:displayname>"
                "<c:calendar-description>%s</c:calendar-description>"
                "<a:calendar-color>%s</a:calendar-color>") % tuple(
            html.escape(p[k], quote=False) for k in ("displayname", "description", "color"))

    def mkcalendar(self, path, p, tzid="UTC"):
        """Create the calendar collection with its properties and time zone."""
        body = ('<?xml version="1.0" encoding="utf-8"?><c:mkcalendar xmlns:d="DAV:" '
                'xmlns:c="urn:ietf:params:xml:ns:caldav" xmlns:a="http://apple.com/ns/ical/">'
                '<d:set><d:prop>%s<c:supported-calendar-component-set><c:comp name="VEVENT"/>'
                '</c:supported-calendar-component-set><c:calendar-timezone>%s</c:calendar-timezone>'
                '</d:prop></d:set></c:mkcalendar>') % (
            self._prop_xml(p), html.escape("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:%s\r\n%s\r\n"
                                           "END:VCALENDAR\r\n" % (PRODID, vtimezone(tzid, time.gmtime().tm_year, time.gmtime().tm_year + 2).replace("\n", "\r\n")),
                                           quote=False))
        self.req("MKCALENDAR", path, body, {"Content-Type": "application/xml"}, ok=(201,))

    def proppatch(self, path, p):
        """Change the calendar's name, description and colour."""
        body = ('<?xml version="1.0" encoding="utf-8"?><d:propertyupdate xmlns:d="DAV:" '
                'xmlns:c="urn:ietf:params:xml:ns:caldav" xmlns:a="http://apple.com/ns/ical/">'
                '<d:set><d:prop>%s</d:prop></d:set></d:propertyupdate>') % self._prop_xml(p)
        self.req("PROPPATCH", path, body, {"Content-Type": "application/xml"}, ok=(207,))

    def list_items(self, path):
        """REPORT all items of a collection: {href: (etag, ical text)}."""
        body = ('<?xml version="1.0" encoding="utf-8"?><c:calendar-query xmlns:d="DAV:" '
                'xmlns:c="urn:ietf:params:xml:ns:caldav"><d:prop><d:getetag/><c:calendar-data/>'
                '</d:prop><c:filter><c:comp-filter name="VCALENDAR"/></c:filter></c:calendar-query>')
        _s, _h, data = self.req("REPORT", path, body, {"Depth": "1", "Content-Type": "application/xml"},
                                ok=(207,))
        root = ET.fromstring(data)
        items = {}
        for r in root.iter("{DAV:}response"):
            href = urllib.parse.unquote(r.findtext("{DAV:}href", ""))
            if href.rstrip("/") == path.rstrip("/"):
                continue
            etag = r.findtext(".//{DAV:}getetag", "")
            cal = r.findtext(".//{urn:ietf:params:xml:ns:caldav}calendar-data", "")
            if cal:
                items[href] = (etag, cal)
        return items

    def put(self, href, ical, etag=None):
        """Write one item; If-Match with the etag for an update, If-None-Match for a create."""
        h = {"Content-Type": "text/calendar; charset=utf-8"}
        if etag:
            h["If-Match"] = etag
        else:
            h["If-None-Match"] = "*"
        _s, rh, _d = self.req("PUT", href, ical, h, ok=(201, 204))
        return rh.get("etag", "")

    def delete(self, href, etag):
        """Delete one item, only with If-Match on its etag (mirror_delete)."""
        if not etag:
            raise DavError("refusing a DELETE without an etag: %s" % href[:200])
        self.req("DELETE", href, None, {"If-Match": etag}, ok=(200, 204))


# ----------------------------------------------------------------------------------------------
# state
class State:
    def __init__(self, path):
        """Load the state JSON (empty state when missing or unreadable)."""
        self.path = path
        try:
            with open(path) as f:
                self.data = json.load(f)
        except (OSError, ValueError):
            self.data = {}
        self.data.setdefault("version", 1)
        self.data.setdefault("calendars", {})
        self.data.setdefault("hosts", {})

    def cal(self, name):
        """State dict of one calendar, created on first use."""
        c = self.data["calendars"].setdefault(name, {})
        c.setdefault("sources", {})
        return c

    def save(self):
        """Write the state atomically."""
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.data, f, indent=1, sort_keys=True)
        os.replace(tmp, self.path)


# ----------------------------------------------------------------------------------------------
def log_safe(text):
    """text with control and line-separator characters as \\xNN / \\uNNNN (no forged lines, no
    terminal escape sequences from titles or URLs)."""
    return _LOG_CTRL.sub(lambda m: ascii(m.group())[1:-1], str(text))


_LOG_CTRL = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029]")


# the sync of one calendar
LOG_LEVELS = {"ok": logging.INFO, "info": logging.INFO, "warn": logging.WARNING, "crit": logging.CRITICAL}


class Logger:
    """Log lines "level=<ok|info|warn|crit> <text>": always to stderr (unless quiet), and to the extra
    handlers (syslog when configured) unless this is a dry run."""

    def __init__(self, dry_run, quiet=False, handlers=()):
        """Remember the dry-run and quiet flags and the extra logging handlers."""
        self.dry, self.quiet, self.lines = dry_run, quiet, []
        self.handlers = list(handlers)

    def __call__(self, level, text):
        """Log one line. Control and line-separator characters from source text are shown escaped."""
        text = log_safe(text)
        self.lines.append((level, text))
        if not self.quiet:
            print("towncal: level=%s %s" % (level, text), file=sys.stderr)
        if not self.dry:
            rec = logging.LogRecord("towncal", LOG_LEVELS.get(level, logging.INFO), __file__, 0,
                                    "level=%s %s", (level, text), None)
            for h in self.handlers:
                h.handle(rec)


def syslog_handler(tag="towncal", facility="user"):
    """A SysLogHandler on the local syslog socket (Linux /dev/log, BSD /var/run/log, macOS
    /var/run/syslog), else UDP localhost:514."""
    addr = next((p for p in ("/dev/log", "/var/run/log", "/var/run/syslog") if os.path.exists(p)),
                ("localhost", 514))
    h = logging.handlers.SysLogHandler(address=addr,
                                       facility=logging.handlers.SysLogHandler.facility_names[facility])
    h.ident = tag + ": "
    return h


def check_collection_path(path):
    """Accept only a collection path of two or more segments such as /user/name/ (no . or ..
    segments); ValueError otherwise."""
    segs = path.split("/")[1:-1]
    if not re.fullmatch(r"(/[A-Za-z0-9_.@+-]+){2,}/", path) or any(x in (".", "..") for x in segs):
        raise ValueError("collection must look like /user/name/, got %r" % path)
    return path


def item_href(collection, uid, raw=False):
    """Href of an entry from collection and UID; refuses UIDs that are not our 32-hex ones (raw: a
    kept feed UID of the plain SAFE_FEED_UID form, file <uid>.ics)."""
    if not (SAFE_FEED_UID.fullmatch(uid) if raw else re.fullmatch(r"[0-9a-f]{32}", uid)):
        raise ValueError("refusing a write: uid %r is not one of ours" % uid)
    return collection + uid + ".ics"


def guard_href(collection, href, raw_uid=None, any_name=False):
    """Safety check: only our 32-hex .ics files inside the managed collection may be written, and
    for an entry with a kept feed UID (raw_uid) exactly <raw_uid>.ics; with any_name
    (adopt_any_file_name, an existing entry taken over in place) also another plain file name
    directly in the collection."""
    rest = href[len(collection):] if href.startswith(collection) else None
    ok = rest is not None and (re.fullmatch(r"[0-9a-f]{32}\.ics", rest) or bool(
        raw_uid and SAFE_FEED_UID.fullmatch(raw_uid) and (
            rest == raw_uid + ".ics" or (any_name and PLAIN_ITEM_NAME.fullmatch(rest)))))
    if not ok:
        raise ValueError("refusing to write outside the managed collection: %r" % href)
    return href


def calendar_props(cal):
    """Wanted calendar properties (name, description, colour) from the config."""
    return {"displayname": cal["display_name"], "description": cal.get("description", ""),
            "color": cal.get("color", "#2E7D32FF")}


def provision(cal, dav, log, dry_run):
    """Create the calendar collection or fix its name, description and colour; honours dry run."""
    path = check_collection_path(cal["collection"])
    want = calendar_props(cal)
    have = dav.props(path)
    if have is None:
        log("info", "provision calendar=%s action=create collection=%s" % (cal["name"], path))
        if not dry_run:
            dav.mkcalendar(path, want, cal["timezone"])
        return "created"
    if not have.get("calendar"):
        raise DavError("%s exists but is not a calendar collection; not touching it" % path)
    diff = [k for k, hk in (("displayname", "displayname"), ("description", "calendar-description"),
                            ("color", "calendar-color")) if (have.get(hk) or "") != want[k]]
    if diff:
        log("info", "provision calendar=%s action=update props=%s" % (cal["name"], ",".join(diff)))
        if not dry_run:
            dav.proppatch(path, want)
        return "updated"
    return "unchanged"


def delete_line(ex):
    """One line of the delete plan (mirror_delete)."""
    return "DELETE %s %s %s (in no source any more)" % (ex.day, log_safe(ex.title[:80]), ex.uid)


def plan_line(e, ex, patched):
    """One printed plan line: ADD/UPDATE day time title (log-safe)."""
    return log_safe("%s %s %s %s%s" % ("UPDATE" if ex else "ADD", e.day, e.start.strftime("%H:%M") + "-" +
                                      e.end.strftime("%H:%M") if e.start else "all-day", e.title,
                                      " (status only; a source is down)" if patched else ""))


def sync_calendar(cfg, cal, dav, fetcher, state, log, args, clock=time.time, today=None):
    """Run one calendar: read what is there, fetch every source, merge, plan and write the changes; returns (exit code, counts)."""
    g = cfg["global"]
    name = cal["name"]
    tz = ZoneInfo(cal["timezone"])
    path = check_collection_path(cal["collection"])
    cs = state.cal(name)
    t0 = clock()
    cs["last_attempt"] = iso(now_utc())
    counts = dict(discovered=0, added=0, updated=0, unchanged=0, frozen=0, cancelled=0, duplicates=0,
                  missing=0, held=0, parse_errors=0, conflicts=0, write_errors=0, sources_ok=0,
                  sources_failed=0, sources_skipped=0, deleted=0)
    unavailable = set()              # sources not read this run: their entries are held unchanged
    mirror = cal.get("mirror_delete", False) is True
    mirror_hold = []                 # why this run may not delete (mirror_delete)
    if mirror:
        print("WARNING: calendar %s has mirror_delete = true: a special case, it DELETES the entries "
              "that no source lists any more (see the README, \"Mirror calendars\")" % name, file=sys.stderr)
        log("info", "mirror_delete calendar=%s on (special case: entries that leave every source are "
            "deleted after a run in which every source was read fine)" % name)
        if getattr(args, "offline", False):
            mirror_hold.append("offline")

    # 1. what is in the calendar now (the identity map lives in the entries themselves)
    try:
        if dav.props(path) is None:
            if not args.dry_run:
                log("crit", "collection_missing calendar=%s collection=%s (run: towncal provision)"
                    % (name, path))
                return 2, counts
            log("info", "collection_missing calendar=%s collection=%s (dry run: planned as empty; "
                "provision creates it)" % (name, path))
            items = {}
        else:
            items = dav.list_items(path)
    except DavAuthError as e:
        log("crit", "caldav_auth calendar=%s error=[%s]" % (name, e))
        return 2, counts
    except (DavError, ET.ParseError) as e:
        n = cs.get("caldav_failures", 0) + 1
        if not args.dry_run:
            cs["caldav_failures"] = n
        lvl = "warn" if n >= int(g.get("caldav_alert_after", 2)) else "info"
        log(lvl, "caldav_unreachable calendar=%s failures=%d error=[%s]" % (name, n, e))
        return 2, counts
    if cs.get("caldav_failures", 0) >= int(g.get("caldav_alert_after", 2)):
        log("ok", "recovered calendar=%s what=caldav after_failures=%d" % (name, cs["caldav_failures"]))
    if not args.dry_run:
        cs["caldav_failures"] = 0
    # keep only the entries this tool manages (our UID scheme); everything else is counted and left alone
    existing = {}
    unmanaged = 0
    foreign, foreign_twice = {}, set()      # unmanaged items by UID (adopt_feed_uids)
    for href, (etag, text) in items.items():
        ex = parse_existing(href, etag, text)
        if not ex.managed:
            unmanaged += 1
            if ex.raw and ex.uid:
                if ex.uid in foreign:
                    foreign_twice.add(ex.uid)
                foreign[ex.uid] = ex
            continue
        existing[ex.uid] = ex
    for u in foreign_twice:
        foreign.pop(u, None)
    first_import = not existing          # nothing of ours yet: a takeover counts as the first import

    # 2. sources
    today = today or dt.datetime.now(tz).date()
    horizon = today + dt.timedelta(days=int(cal.get("horizon_days", 400)))
    # past_days: the last N days are read and kept current like the future (a
    # score added to a game's title the day after); entries before keep_from are frozen history
    keep_from = today - dt.timedelta(days=int(cal.get("past_days", 0)))
    # per source: skip it while backing off, fetch and parse it, then record success or failure in the
    # state (failures back off exponentially, up to 24 h) and collect its occurrences
    occs = []
    alert_after = int(g.get("source_alert_after", 4))
    for src in cal["source"]:
        sid = src["id"]
        ss = cs["sources"].setdefault(sid, {"failures": 0})
        if src.get("enabled", True) is False:
            if mirror:
                mirror_hold.append("source %s disabled" % sid)
            continue
        if not args.force and ss.get("next_try", 0) > clock():
            counts["sources_skipped"] += 1
            unavailable.add(sid)
            log("info", "source_backoff calendar=%s source=%s failures=%d next_try=%s" % (
                name, sid, ss.get("failures", 0), time.strftime("%H:%M", time.localtime(ss["next_try"]))))
            continue
        filt = Filters(cal.get("filters"), src)
        ctx = Ctx(fetcher, tz, keep_from, horizon, filt.keep, log=log)
        # fetch; an empty or mostly unreadable result counts as a failure of the source
        err = None
        try:
            found = ADAPTERS[src["type"]](src, ctx)
            cap = int(src.get("max_events", 2000))
            if len(found) > cap:
                err = "too many events: %d > max_events %d (nothing taken from this source)" % (len(found), cap)
            elif ctx.items_seen == 0 and not src.get("allow_empty", False):
                err = "empty: no items in the source (layout change or outage?)"
            elif ctx.parse_errors and ctx.parse_errors >= max(3, ctx.items_seen // 2):
                err = "parse: %d of %d items unreadable" % (ctx.parse_errors, ctx.items_seen)
        except (FetchError, SourceError) as e:
            err = str(e)
        except Exception as e:          # a parser bug must not stop the other sources
            err = "bug: %s: %s" % (type(e).__name__, e)
        counts["parse_errors"] += ctx.parse_errors
        if not args.dry_run:
            ss["last_attempt"] = iso(now_utc())
        # failed source: its entries are held as they are; warn only on every 4th failure after the threshold
        if err:
            unavailable.add(sid)
            counts["sources_failed"] += 1
            n = ss.get("failures", 0) + 1
            if not args.dry_run:
                ss.update(failures=n, last_error=err[:300],
                          next_try=clock() + min(2 ** (n - 1), 24) * 3600 - 300)
            lvl = "warn" if n >= alert_after and (n - alert_after) % 4 == 0 else "info"
            log(lvl, "source_failed calendar=%s source=%s failures=%d error=[%s]" % (name, sid, n, err[:300]))
            continue
        # source read fine: sanity-check the item count against the last run, then reset its failure state
        last_seen = ss.get("last_seen", 0)
        if last_seen >= 5 and ctx.items_seen < last_seen * 0.3:
            log("warn", "source_suspicious calendar=%s source=%s items=%d before=%d (big drop; nothing is "
                "deleted, check the source)" % (name, sid, ctx.items_seen, last_seen))
            mirror_hold.append("source %s dropped from %d to %d items" % (sid, last_seen, ctx.items_seen))
        if ctx.items_seen == 0:
            mirror_hold.append("source %s empty" % sid)
        if ctx.parse_errors:
            mirror_hold.append("source %s has %d parse errors" % (sid, ctx.parse_errors))
        if ctx.parse_errors:
            log("warn" if ctx.parse_errors >= 3 else "info", "parse_errors calendar=%s source=%s count=%d of=%d"
                % (name, sid, ctx.parse_errors, ctx.items_seen))
        if ss.get("failures", 0) >= alert_after:
            log("ok", "recovered calendar=%s what=source source=%s after_failures=%d" % (name, sid, ss["failures"]))
        if not args.dry_run:
            ss.update(failures=0, last_error="", next_try=0, last_ok=iso(now_utc()),
                      last_seen=ctx.items_seen, last_kept=len(found))
        counts["sources_ok"] += 1
        for o in found:
            o.priority = int(src.get("priority", 0))
            o.source_name = src.get("name", sid)
        log("info", "source calendar=%s source=%s status=ok items=%d kept=%d" % (
            name, sid, ctx.items_seen, len(found)))
        occs.extend(found)

    # 3. merge and plan
    # a kept feed UID that an item not made by towncal already has: with
    # adopt_feed_uids that item is taken over in place (same href and UID, it gets our keys and is
    # rewritten from the feed; the migration off an older importer); without it the occurrence is
    # skipped, so nothing is written twice and no foreign item is overwritten
    adopt = bool(cal.get("adopt_feed_uids", False))
    any_name = adopt and cal.get("adopt_any_file_name", False) is True   # file not <uid>.ics
    counts["adopted"] = 0
    kept = []
    for o in occs:
        fx = foreign.get(o.feed_uid) if o.feed_uid and o.feed_uid not in existing else None
        if fx is None:
            if o.feed_uid and o.feed_uid in foreign_twice:
                log("info", "feed_uid_ambiguous calendar=%s uid=%s (several items hold it; skipped)" % (
                    name, log_safe(o.feed_uid)))
                continue
            kept.append(o)
            continue
        if not adopt or (fx.href != path + o.feed_uid + ".ics" and not (
                any_name and fx.href.startswith(path) and PLAIN_ITEM_NAME.fullmatch(fx.href[len(path):]))):
            log("info", "feed_uid_taken calendar=%s uid=%s href=%s (an item not made by towncal has this "
                "UID; %s)" % (name, log_safe(o.feed_uid), log_safe(fx.href[:200]),
                              "adopt_feed_uids is off" if not adopt else "its file name is not <uid>.ics"))
            continue
        fx.managed, fx.raw, fx.keys = True, True, {o.key}
        existing[fx.uid] = fx
        del foreign[fx.uid]
        unmanaged -= 1
        counts["adopted"] += 1
        log("info", "adopt calendar=%s uid=%s day=%s title=[%s] (same UID as the feed; taken over in place)" % (
            name, log_safe(fx.uid), fx.day, log_safe(fx.title[:80])))
        kept.append(o)
    occs = kept
    ignore = frozenset(w.lower() for w in cal.get("match_ignore_words", []))
    occs = attach_rain_dates(occs, cal.get("rain_date_pattern", r"(?i)\s*[-:]?\s*\brain date\b.*$"), ignore)
    counts["discovered"] = len(occs)
    groups, counts["duplicates"] = group_occs(occs, existing, float(cal.get("match_threshold", 0.6)), ignore,
                                              today=keep_from, log=log)
    prio = {s["id"]: int(s.get("priority", 0)) for s in cal["source"]}
    # one calendar entry per group; plan only entries that are new or whose content hash changed
    plan, used = [], set()
    tzid = str(tz)
    for grp in groups:
        e = build_entry(grp, cal, existing)
        if e.uid in used:                                   # two groups claimed one entry
            # a really different UID (day and title too; the old formula gave the same one)
            e.uid = hashlib.sha1(("%s|%s|%s|%s" % (name, grp.occs[0].key, e.day, e.title)).encode()).hexdigest()[:32]
            e.raw_uid = False
            if e.uid in used:
                log("warn", "uid_collision calendar=%s key=%s day=%s title=[%s] (skipped)" % (
                    name, grp.occs[0].key, e.day, e.title[:80]))
                continue
        if not grp.uid and e.uid in existing:               # the key's UID is a past entry: new one
            e.uid = hashlib.sha1(("%s|%s|%s" % (name, grp.occs[0].key, e.day)).encode()).hexdigest()[:32]
            e.raw_uid = False
        used.add(e.uid)
        ex = existing.get(e.uid)
        if e.status == "CANCELLED":
            counts["cancelled"] += 1
        if ex and ex.day and ex.day < keep_from:
            counts["frozen"] += 1                           # past entries are history: leave them
            continue
        down = {k.split(":")[0] for k in ex.keys} & unavailable if ex else set()
        if down:
            # a source of it is down: keep it as it is, except that a cancellation or postponement
            # from a healthy source of higher priority than every down source goes through as a
            # status-only change of the stored entry (the down source's fields stay)
            p = grp.occs[0]
            want = ICAL_STATUS.get(e.status, "CONFIRMED")
            if e.status in ("CANCELLED", "POSTPONED") and p.priority > max(prio.get(x, 0) for x in down) \
                    and ex.status != want and ex.text and e.day >= keep_from:
                plan.append((e, ex, status_patch(ex, e, p.source_name, sorted(down))))
                continue
            counts["held"] += 1
            continue
        if e.day < keep_from:
            continue
        h = content_hash(event_props(e, tzid))
        if ex and ex.hash == h:
            counts["unchanged"] += 1
            continue
        plan.append((e, ex, None))
    # entries whose source is healthy but no longer lists them: log only, never delete; with
    # mirror_delete they are deleted when every source was read fine this run
    seen_keys = {o.key for o in occs}
    ok_sources = {s["id"] for s in cal["source"] if cs["sources"].get(s["id"], {}).get("failures", 1) == 0}
    if mirror:
        if counts["sources_failed"] or counts["sources_skipped"]:
            mirror_hold.append("%d sources failed, %d skipped" % (counts["sources_failed"], counts["sources_skipped"]))
        if not cal["source"] or counts["sources_ok"] != len(cal["source"]):
            mirror_hold.append("not every source was read (%d of %d)" % (counts["sources_ok"], len(cal["source"])))
    deletes, held_back = [], 0
    for ex in existing.values():
        if ex.uid in used or not ex.day or ex.day < keep_from:
            continue
        if mirror and not (ex.keys & seen_keys):
            if not mirror_hold:
                deletes.append(ex)
                continue
            held_back += 1
        if any(k.split(":")[0] in ok_sources for k in ex.keys) and not (ex.keys & seen_keys):
            counts["missing"] += 1
            log("info", "missing calendar=%s uid=%s day=%s title=[%s] (kept; disappearing from a source is "
                "not a cancellation)" % (name, ex.uid, ex.day, ex.title[:80]))

    if held_back:
        log("info", "mirror_delete_held calendar=%s entries=%d (no source lists them, but this run may not "
            "delete: %s)" % (name, held_back, "; ".join(mirror_hold)[:300]))

    # 4. safety limit, then write
    limit = int(cal.get("max_initial_import", 200) if first_import else cal.get("max_changes_per_run", 60))
    if len(plan) + len(deletes) > limit and not args.force:
        if args.dry_run:                 # show the plan first: a first dry run is how users start
            for e, ex, patched in plan:
                print("WOULD " + plan_line(e, ex, patched))
            for ex in deletes:
                print("WOULD " + delete_line(ex))
        log("warn", "too_many_changes calendar=%s planned=%d limit=%d (no writes; check the sources, then "
            "run with --force)" % (name, len(plan) + len(deletes), limit))
        cs["last_plan_blocked"] = len(plan) + len(deletes)
        return 1, counts
    # write the plan one entry at a time; a conflict is retried next run, a write error sets rc 1
    rc = 0
    for e, ex, patched in plan:
        try:
            href = guard_href(path, item_href(path, e.uid, e.raw_uid) if not ex else ex.href,
                              e.uid if e.raw_uid else None, any_name=any_name and ex is not None)
        except ValueError:               # made by another client or renamed by the server
            log("warn", "foreign_href calendar=%s href=%s uid=%s (not ours to write; skipped)" % (
                name, ex.href[:200] if ex else "-", e.uid))
            continue
        print(("WOULD " if args.dry_run else "") + plan_line(e, ex, patched))
        if args.dry_run:
            counts["added" if not ex else "updated"] += 1
            continue
        ical = patched or to_ical(e, tzid, sequence=(ex.sequence + 1) if ex else 0,
                                  created=ex.created if ex else None)
        try:
            dav.put(href, ical, etag=ex.etag if ex else None)
            counts["added" if not ex else "updated"] += 1
        except DavConflict:
            counts["conflicts"] += 1
            log("info", "conflict calendar=%s uid=%s (changed meanwhile; retried next run)" % (name, e.uid))
        except DavAuthError as err:
            log("crit", "caldav_auth calendar=%s error=[%s]" % (name, err))
            return 2, counts
        except DavError as err:
            counts["write_errors"] += 1
            rc = 1
            log("warn", "write_failed calendar=%s uid=%s error=[%s]" % (name, e.uid, err))
    # mirror_delete: our entries that no source lists any more (guards checked above), one at a time
    for ex in deletes:
        try:
            href = guard_href(path, ex.href, ex.uid if ex.raw else None, any_name=any_name)
        except ValueError:
            log("warn", "foreign_href calendar=%s href=%s uid=%s (not ours to delete; skipped)" % (
                name, ex.href[:200], ex.uid))
            continue
        print(("WOULD " if args.dry_run else "") + delete_line(ex))
        if args.dry_run:
            counts["deleted"] += 1
            continue
        try:
            dav.delete(href, ex.etag)
            counts["deleted"] += 1
            log("info", "delete calendar=%s uid=%s day=%s title=[%s] (mirror_delete: in no source any more)" % (
                name, log_safe(ex.uid), ex.day, log_safe(ex.title[:80])))
        except DavConflict:
            counts["conflicts"] += 1
            log("info", "conflict calendar=%s uid=%s (changed meanwhile; not deleted, retried next run)" % (
                name, ex.uid))
        except DavAuthError as err:
            log("crit", "caldav_auth calendar=%s error=[%s]" % (name, err))
            return 2, counts
        except DavError as err:
            counts["write_errors"] += 1
            rc = 1
            log("warn", "write_failed calendar=%s uid=%s error=[%s] (delete)" % (name, ex.uid, err))
    if unmanaged:
        log("info", "unmanaged_items calendar=%s count=%d (not ours, never touched)" % (name, unmanaged))
    # summary line for the log and the state file
    counts["duration_s"] = round(clock() - t0, 1)
    level = "ok" if counts["write_errors"] == 0 else "warn"
    summary = " ".join("%s=%s" % (k, counts[k]) for k in (
        "duration_s", "sources_ok", "sources_failed", "sources_skipped", "discovered", "added", "updated",
        "unchanged", "frozen", "held", "cancelled", "duplicates", "missing", "parse_errors", "conflicts", "write_errors")
        + (("adopted",) if counts["adopted"] else ()) + (("deleted",) if mirror else ()))
    log(level, "summary calendar=%s %s" % (name, summary))
    if not args.dry_run:
        cs["last_summary"] = counts
        if rc == 0:
            cs["last_success"] = iso(now_utc())
        cs.pop("last_plan_blocked", None)
    if counts["sources_failed"]:
        rc = rc or 1
    return rc, counts



# ----------------------------------------------------------------------------------------------
# config, password, lock and main
class Busy(Exception):
    """Another towncal run holds the lock."""


class PasswordError(Exception):
    """The CalDAV password could not be read safely."""


def default_config_path(environ=os.environ):
    """$TOWNCAL_CONFIG, else $XDG_CONFIG_HOME/towncal/towncal.toml (~/.config/towncal/towncal.toml)."""
    if environ.get("TOWNCAL_CONFIG"):
        return environ["TOWNCAL_CONFIG"]
    base = environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "towncal", "towncal.toml")


def default_state_dir(environ=os.environ):
    """$XDG_STATE_HOME/towncal (~/.local/state/towncal)."""
    base = environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(base, "towncal")


def load_config(path):
    """Read and validate the TOML config; fills global defaults and checks every calendar."""
    with open(path, "rb") as f:
        cfg = tomllib.load(f)
    g = cfg.setdefault("global", {})
    cals = cfg.get("calendar") or []
    if not cals:
        raise ValueError("config has no [[calendar]]")
    for k in ("caldav_url", "caldav_user"):
        if not g.get(k):
            raise ValueError("config [global] needs %s" % k)
    check_caldav_url(g["caldav_url"], bool(g.get("allow_insecure_caldav", False)))
    g["state_dir"] = os.path.expanduser(g.get("state_dir") or default_state_dir())
    if g.get("password_file"):
        g["password_file"] = os.path.expanduser(g["password_file"])
    g.setdefault("user_agent", DEFAULT_USER_AGENT)
    if g.get("syslog") and g.get("syslog_facility", "user") not in logging.handlers.SysLogHandler.facility_names:
        raise ValueError("config [global] syslog_facility %r unknown" % g["syslog_facility"])
    names = set()
    for c in cals:
        for k in ("name", "collection", "display_name", "timezone"):
            if not c.get(k):
                raise ValueError("calendar needs %s" % k)
        if c["name"] in names or not re.fullmatch(r"[a-z0-9-]+", c["name"]):
            raise ValueError("calendar name %r invalid or used twice" % c["name"])
        names.add(c["name"])
        check_collection_path(c["collection"])
        ZoneInfo(c["timezone"])                       # unknown zone -> error now, not mid-run
        for k in ("mirror_delete", "adopt_any_file_name", "adopt_feed_uids"):
            if k in c and not isinstance(c[k], bool):
                raise ValueError("calendar %r: %s must be true or false" % (c["name"], k))
        if c.get("adopt_any_file_name") and not c.get("adopt_feed_uids"):
            raise ValueError("calendar %r: adopt_any_file_name needs adopt_feed_uids" % c["name"])
        pd = c.get("past_days", 0)
        if not isinstance(pd, int) or isinstance(pd, bool) or not 0 <= pd <= 3660:
            raise ValueError("calendar %r: past_days must be a whole number 0..3660" % c["name"])
        ids = set()
        for s in c.get("source") or []:
            if s.get("type") not in ADAPTERS:
                raise ValueError("source %r: unknown type %r" % (s.get("id"), s.get("type")))
            if not re.fullmatch(r"[a-z0-9-]+", s.get("id", "")) or s["id"] in ids:
                raise ValueError("source id %r invalid or used twice" % s.get("id"))
            ids.add(s["id"])
            if s["type"] == "ics_feed" and not s.get("feed_url"):
                raise ValueError("source %r: ics_feed needs feed_url" % s["id"])
            for k in ("sitemap_url", "feed_url", "base_url", "website", "site_url"):
                if k in s and not safe_url(s[k]):
                    raise ValueError("source %r: %s must be an http(s) URL with a host" % (s["id"], k))
            for k in ("exclude_title", "include_title", "exclude_category"):
                for pat in s.get(k, []):
                    re.compile(pat)
        c.setdefault("source", [])
        for k in ("exclude_title", "include_title", "exclude_category"):
            for pat in (c.get("filters") or {}).get(k, []):
                re.compile(pat)
    return cfg


def read_password(g, environ=os.environ):
    """The CalDAV password: from [global] password_file (must not be readable or writable by group
    or others) or, without a file, from the environment variable named by password_env
    (default TOWNCAL_PASSWORD). Never logged."""
    pf = g.get("password_file")
    if pf:
        try:
            st = os.stat(pf)
            if st.st_mode & 0o077:
                raise PasswordError("%s is accessible by group or others (mode %o); run: chmod 600 %s"
                                    % (pf, st.st_mode & 0o777, pf))
            with open(pf, encoding="utf-8") as f:
                pw = f.read().strip("\r\n")
        except OSError as e:
            raise PasswordError("%s unreadable: %s" % (pf, e.strerror or e))
        if not pw:
            raise PasswordError("%s is empty" % pf)
        return pw
    var = g.get("password_env", "TOWNCAL_PASSWORD")
    pw = environ.get(var, "")
    if not pw:
        raise PasswordError("no password: set password_file in [global] or the environment variable %s" % var)
    return pw


@contextlib.contextmanager
def run_lock(path):
    """Exclusive, non-blocking lock on a file (fcntl.flock); raises Busy when another run holds it."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Busy(path) from None
        yield
    finally:
        os.close(fd)


def cmd_status(cfg, state, args):
    """Print the last run, failures and next retry of every calendar and source (the status command)."""
    for cal in cfg["calendar"]:
        if args.calendar and cal["name"] != args.calendar:
            continue
        cs = state.cal(cal["name"])
        print("calendar %s (%s)" % (cal["name"], cal["collection"]))
        print("  last attempt: %s" % cs.get("last_attempt", "never"))
        print("  last success: %s" % cs.get("last_success", "never"))
        print("  caldav failures in a row: %s" % cs.get("caldav_failures", 0))
        if cs.get("last_plan_blocked"):
            print("  LAST RUN BLOCKED: %s planned changes over the limit" % cs["last_plan_blocked"])
        print("  last counts: %s" % json.dumps(cs.get("last_summary", {}), sort_keys=True))
        for s in cal["source"]:
            ss = cs["sources"].get(s["id"], {})
            print("  source %-14s ok=%s failures=%s items=%s kept=%s%s" % (
                s["id"], ss.get("last_ok", "never"), ss.get("failures", 0), ss.get("last_seen", "-"),
                ss.get("last_kept", "-"), (" error=" + ss["last_error"]) if ss.get("last_error") else ""))
    for host, h in state.data["hosts"].items():
        if h.get("blocked_until", 0) > time.time():
            print("host %s asked us to wait until %s" % (host, time.ctime(h["blocked_until"])))
    return 0


def main(argv=None, transport=None, dav_transport=None, environ=os.environ, log_handlers=None):
    """Command-line entry: parse arguments, load config, take the lock and run the chosen command; returns the exit code."""
    ap = argparse.ArgumentParser(prog="towncal", description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog="Exit codes: 0 ok, 1 warnings, 2 CalDAV trouble, 3 crash.")
    ap.add_argument("--config", default=default_config_path(environ),
                    help="config file (default: %(default)s)")
    ap.add_argument("--version", action="version", version="towncal " + VERSION)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for c, h in (("run", "fetch the sources and write the changes"),
                 ("provision", "create the calendar collection or fix its name, description, colour"),
                 ("status", "print the saved state")):
        p = sub.add_parser(c, help=h)
        p.add_argument("--calendar", help="only this calendar (name from the config)")
        if c != "status":
            p.add_argument("--dry-run", action="store_true", help="plan and print, write nothing")
        if c == "run":
            p.add_argument("--force", action="store_true",
                           help="ignore source back-off and the change-count limit")
            p.add_argument("--offline", action="store_true", help="use only cached source responses")
    args = ap.parse_args(argv)
    for a in ("dry_run", "force", "offline"):
        if not hasattr(args, a):
            setattr(args, a, False)
    cfg = load_config(args.config)
    g = cfg["global"]
    handlers = log_handlers
    if handlers is None:
        handlers = [syslog_handler(g.get("syslog_tag", "towncal"), g.get("syslog_facility", "user"))] \
            if g.get("syslog") and not args.dry_run and args.cmd != "status" else []
    log = Logger(args.dry_run or args.cmd == "status", handlers=handlers)
    os.makedirs(g["state_dir"], mode=0o700, exist_ok=True)
    state = State(os.path.join(g["state_dir"], "state.json"))
    if args.cmd == "status":
        return cmd_status(cfg, state, args)
    try:
        with run_lock(os.path.join(g["state_dir"], LOCK_NAME)):
            try:
                password = read_password(g, environ)
            except PasswordError as e:
                log("crit", "password_unavailable error=[%s]" % e)
                return 2
            dav = CalDAV(g["caldav_url"], g["caldav_user"], password, int(g.get("timeout", 30)), dav_transport,
                         user_agent=g["user_agent"])
            del password
            fetcher = Fetcher(os.path.join(g["state_dir"], "http-cache"), g["user_agent"],
                              timeout=int(g.get("timeout", 30)), min_delay=float(g.get("min_delay", 3)),
                              offline=args.offline, transport=transport, host_state=state.data["hosts"],
                              allow_private=g.get("allow_private_hosts", []),
                              deadline=time.time() + 60 * float(g.get("run_deadline_minutes", 45)))
            rc = 0
            for cal in cfg["calendar"]:
                if args.calendar and cal["name"] != args.calendar:
                    continue
                if cal.get("enabled", True) is False:
                    continue
                if args.cmd == "provision":
                    try:
                        r = provision(cal, dav, log, args.dry_run)
                        print("provision %s: %s" % (cal["name"], r))
                    except DavAuthError as e:
                        log("crit", "caldav_auth calendar=%s error=[%s]" % (cal["name"], e))
                        rc = 2
                    except (DavError, ET.ParseError) as e:
                        log("warn", "provision_failed calendar=%s error=[%s]" % (cal["name"], e))
                        rc = 2
                    continue
                r, _counts = sync_calendar(cfg, cal, dav, fetcher, state, log, args)
                rc = max(rc, r)
            if not args.dry_run:
                state.save()
                if args.cmd == "run" and not args.offline:
                    fetcher.prune(int(g.get("cache_max_age_days", 30)))
            elif args.cmd == "run":
                print("dry run: nothing written, source health not updated; requests=%d not_modified=%d cache=%d"
                      % (fetcher.stats["requests"], fetcher.stats["not_modified"], fetcher.stats["cache_hits"]))
            return rc
    except Busy:
        log("info", "busy: another towncal run holds the lock; this run skipped")
        return 0
    finally:
        for h in handlers:
            h.close()


def cli():
    """Console-script entry point: exit with main()'s code; a crash prints one line (no traceback,
    which could carry request details) and exits 3."""
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as exc:
        print("towncal: level=crit crashed error=[%s: %s]" % (type(exc).__name__, str(exc)[:300]), file=sys.stderr)
        sys.exit(3)


if __name__ == "__main__":
    cli()
def check_caldav_url(url, allow_insecure=False):
    """caldav_url must be http(s) with a host; plain http (the password in clear text) only to a
    loopback host unless allow_insecure_caldav = true."""
    p = urllib.parse.urlsplit(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise ValueError("caldav_url must be an http(s) URL with a host, got %r" % url[:200])
    if p.scheme == "http" and not allow_insecure:
        h = p.hostname.lower()
        try:
            loop = ipaddress.ip_address(h).is_loopback
        except ValueError:
            loop = h == "localhost"
        if not loop:
            raise ValueError("caldav_url %s sends the password unencrypted: use https, or set "
                             "allow_insecure_caldav = true in [global]" % url[:200])


