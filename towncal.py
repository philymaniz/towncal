#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 philymaniz
"""towncal - keep local events and sports schedules in your own calendar, on a CalDAV server or in a file.

Reads public event sources (town, library, community and university calendars, public meetings,
sports schedules, plain iCalendar feeds; docs/sources.md lists the source types), keeps the events that
pass the configured filters, merges the same event published by several sources into one entry and
writes it to a dedicated calendar over CalDAV (PUT with If-Match / If-None-Match) or into an .ics
file. One config can hold several calendars (towns), each with its own collection or file, sources,
filters and state.

Usage:    towncal [--config FILE] run [--dry-run] [--calendar NAME] [--force] [--offline] [--verbose]
          towncal [--config FILE] provision [--dry-run] [--calendar NAME] [--verbose]
          towncal [--config FILE] status [--calendar NAME] [--json]
          towncal discover URL [--timezone ZONE]
          towncal [--config FILE] setup
          towncal [--config FILE] schedule [--remove]
Commands: run          fetch the sources and write the changes. It only adds and updates events. It deletes
                       only in a calendar with mirror_delete = true (docs/configuration.md, "Mirror calendars")
          provision    create the calendar on the CalDAV server, or correct its name, description, and colour.
                       It never deletes anything. A calendar in a file does not need it
          status       show the last runs and how each source is doing. Times are in the time zone of this
                       computer. It asks no website and changes nothing. With --json it is for a program
          discover     look at a website and print the source blocks that fit it. Paste the blocks you want
                       into your config. It needs no config and writes nothing
          setup        ask a few questions and write a config for a first calendar. It asks for a name, a time
                       zone, websites, and a place for the calendar. An existing file is never changed
          schedule     run towncal four times a day by cron, after a "yes". It shows the line for your crontab
                       before it adds it. Other lines are never changed
Options:  --dry-run    fetch and plan, print what would change; no calendar writes, no source-health
                       update, no syslog lines (the HTTP cache is still used and refreshed)
          --offline    use only cached source responses (no network requests to the sources, no
                       source-health update)
          --force      ignore the back-off of a source and of its pages, and the change-count safety limit, and
                       believe a source with far fewer events than before (after checking why: docs/how-it-works.md,
                       "Over the limit")
          --verbose    on a terminal, print the log lines level=info and level=ok as well. Without it a
                       terminal gets the changes, the result, and the lines level=warn and level=crit.
                       When stderr is a file or a pipe (cron), and in syslog, all lines are always there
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
- a calendar with file = "/path/town.ics" goes through the same rules; the file is replaced in one
  step and only when its content changes, and a file that towncal did not write is left alone;
- past events are frozen (not rewritten); past_days = N keeps the last N days current as well
  (scores added to a game's title after it was played);
- a source that suddenly returns nothing, or fails, changes nothing in the calendar;
- more planned writes than max_changes_per_run (or max_initial_import on an empty calendar) -> no
  writes at all and a warning (raise the limit for one run after a look at --dry-run; --force lifts it too);
- the CalDAV password and API keys are read from a 0600 file or an environment variable and never
  logged.
Standard library only (Python 3.11+: tomllib, zoneinfo). POSIX only (fcntl lock).
"""
import argparse
import base64
import collections
import contextlib
import dataclasses
import datetime as dt
import difflib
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
import math
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import xml.parsers.expat
import zlib
from zoneinfo import ZoneInfo, available_timezones

VERSION = "0.10.0"
PROJECT_URL = "https://github.com/philymaniz/towncal"  # goes into the User-Agent
DEFAULT_USER_AGENT = "towncal/%s" % VERSION + (" (+%s)" % PROJECT_URL if PROJECT_URL else "")
# Kept from the tool towncal grew out of, so that calendars written by it stay recognised:
DROP_HOLD_S = 3 * 86400          # a big drop of a source is held this long before it is believed
BACKOFF_MAX_H = 24               # the longest wait after failures of a source
UID_DOMAIN = "event-sync"            # UIDs are <32 hex>@event-sync
KEYS_PROP = "X-EVENT-SYNC-KEYS"      # marker property: only items carrying it are ever rewritten
HASH_PROP = "X-EVENT-SYNC-HASH"
PRODID = "-//towncal//towncal %s//EN" % VERSION
LOCK_NAME = "towncal.lock"


# ----------------------------------------------------------------------------------------------
# errors
class FetchError(Exception):
    """A source request failed (network, HTTP status, robots.txt, back-off); status = the HTTP status
    when the server answered with one; size: of an answer that is too long to be read (at least);
    headers: of that answer; told: the log has said so about this answer in the last days."""

    def __init__(self, msg, status=None, size=0, headers=None):
        super().__init__(msg)
        self.status, self.size, self.headers, self.told = status, size, headers or {}, False


class DamagedAnswer(FetchError):
    """A packed answer that ends too early or whose check sum is wrong."""


class SourceError(Exception):
    """A source could not be read or parsed as a whole."""


class DavError(Exception):
    """CalDAV server unreachable or returned an unexpected status."""


class DavUnreachable(DavError):
    """No answer from the CalDAV server."""


class DavAuthError(DavError):
    """CalDAV server refused our credentials or rights (401/403)."""


class DavConflict(DavError):
    """If-Match / If-None-Match precondition failed (412)."""


# ----------------------------------------------------------------------------------------------
# small helpers
BAD_JSON = (ValueError, RecursionError)         # not JSON, or nested deeper than the parser goes
# The character set an XML declaration names; only the one-byte sets that old feeds really use.
_XML_CHARSET = re.compile(rb"""\s*<\?xml\s[^>]{0,200}?\sencoding\s*=\s*["'](iso-8859-\d\d?|windows-125\d|koi8-[ru])["']""",
                          re.IGNORECASE)
_HEADER_CHARSET = re.compile(r"""charset\s*=\s*["']?(iso-8859-\d\d?|windows-125\d|koi8-[ru])\b""", re.IGNORECASE)


def decode_body(body):
    """The text of an answer. What reads as UTF-8 is UTF-8, whatever it declares; else a byte-order
    mark of UTF-16 or the character set of the XML declaration counts (iso-8859-1 read as
    windows-1252, as browsers do); without either, UTF-8 with its bad bytes replaced."""
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError:
        pass
    m = _XML_CHARSET.match(body)
    name = "utf-16" if body[:2] in (b"\xff\xfe", b"\xfe\xff") else m.group(1).decode().lower() if m else "utf-8"
    try:
        return body.decode("windows-1252" if name == "iso-8859-1" else name, "replace")
    except LookupError:                     # a number without a character set, such as iso-8859-12
        return body.decode("utf-8", "replace")


def to_utf8(body, content_type):
    """The body in UTF-8 when only the Content-Type header says which older character set it has (an iCal
    or JSON feed cannot say it itself); else the body as it is, for decode_body. A body with more good
    UTF-8 letters than bad bytes is a damaged UTF-8 text behind a header that is a server's default."""
    m = _HEADER_CHARSET.search(content_type or "")
    if not m or body[:2] in (b"\xff\xfe", b"\xfe\xff") or _XML_CHARSET.match(body):
        return body
    text = body.decode("utf-8", "replace")
    bad = text.count("\ufffd")
    if not bad or bad <= sum(c > "\x7f" for c in text) - bad:
        return body
    name = m.group(1).lower()
    try:
        return body.decode("windows-1252" if name == "iso-8859-1" else name, "replace").encode()
    except LookupError:
        return body


_TEXT_START = re.compile(rb"(?:\xef\xbb\xbf)?[ \t\r\n]*[\t\r\n -~]{8}")
_CONTROL = re.compile(rb"[\x00-\x08\x0b\x0e-\x1a\x1c-\x1f]")


def is_noise(body):
    """Bytes that are no text in any character set: packed, and no header says so."""
    return not is_text(body) and bool(_CONTROL.search(body, 0, 1024))


def is_text(body):
    """Is this plain text, in whatever character set, and not packed data? It is UTF-8, has the mark of
    UTF-16, or begins with eight ASCII characters (each format that towncal reads does) and has no control
    characters near its start."""
    with contextlib.suppress(UnicodeDecodeError):
        body.decode("utf-8")
        return True
    return body[:2] in (b"\xff\xfe", b"\xfe\xff") or bool(_TEXT_START.match(body)) and not _CONTROL.search(body, 0, 1024)


def unpack(body, coding, status=200):
    """The body of an answer that the site packed (gzip, deflate) although towncal asks for plain text; coding:
    its Content-Encoding header, which is not believed when the body is plain text all the same."""
    if body[:2] == b"\x1f\x8b":                  # no text begins like this: also a file.ics.gz
        try:
            return inflate(body, 31, status)
        except zlib.error as e:
            raise DamagedAnswer("network: the packed answer is damaged (%s)" % e) from None
    m = re.search(r"(?i)\b(deflate|br|zstd|compress)\b", coding or "")
    if not m or is_text(body):
        return body
    if m.group(1).lower() == "deflate":
        for wbits in (15, -15):                  # with the zlib header, and without it as some servers send it
            with contextlib.suppress(zlib.error):
                return inflate(body, wbits, status)
    raise FetchError("the answer is packed (%s), which was not asked for" % m.group(1).lower(), status)


def inflate(body, wbits, status):
    """Unpack zlib data (several gzip parts in a row are one text), at most ANSWER_MAX_BYTES of it and at most
    GZIP_PARTS_MAX parts. It goes in by pieces: zlib copies all that is left behind the end of a part."""
    out, size, pos, view = [], 0, 0, memoryview(body)
    for _part in range(GZIP_PARTS_MAX):
        d = zlib.decompressobj(wbits)
        while not d.eof and pos < len(body):
            piece = view[pos:pos + 65536]
            out.append(d.decompress(piece, ANSWER_MAX_BYTES + 1 - size))
            size += len(out[-1])
            if size > ANSWER_MAX_BYTES:
                raise answer_too_long(status, size)
            pos += len(piece) - len(d.unused_data)
        if not d.eof:
            raise DamagedAnswer("network: the packed answer ended too early")
        if wbits != 31 or body[pos:pos + 2] != b"\x1f\x8b":
            return b"".join(out)
    raise FetchError("the answer is packed in more than %d parts" % GZIP_PARTS_MAX, status)


_HTML_START = re.compile(rb"(?i)<!doctype\s+html|<html[\s>]")


def html_cut(headers, body):
    """True when an HTML page lacks its </html> and the answer had neither a length nor chunks: then nothing
    else tells a page whose connection broke off from a whole one. Some sites never write that tag."""
    return not (headers.get("content-length") or "").strip().isdecimal() \
        and "chunked" not in (headers.get("transfer-encoding") or "").lower() \
        and bool(_HTML_START.search(body, 0, 2000)) and b"</html" not in body.lower()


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


def _sub_closed(pattern, repl, s, closer):
    """re.sub on the part of s up to its last closer. There every opener has a closer after it, so the
    time stays linear; on the whole text many "<" or "<script" without an end took quadratic time."""
    end = 0
    for m in re.finditer(closer, s):
        end = m.end()
    return re.sub(pattern, repl, s[:end]) + s[end:]


# What a browser would run or render: the usual elements, and any tag with an attribute value.
# "<The Tempest>", "<a@b.org>" and "<https://...>" are none and stay.
_MARKUP = re.compile(r"(?i)</?(?:a|abbr|audio|b|base|blockquote|body|br|button|center|code|details|div|em|embed|"
                     r"figure|font|form|h[1-6]|head|hr|html|i|iframe|img|input|li|link|marquee|math|meta|object|ol|"
                     r"option|p|pre|s|script|select|small|source|span|strong|style|sub|sup|svg|table|tbody|td|"
                     r"template|textarea|th|thead|tr|u|ul|video)(?=[\s/>])[^<>]*>"
                     r"|<[a-z][a-z0-9-]*[\s/][^<>=]*=[^<>]*>")


def _drop_scripts(s):
    """s without its script and style blocks."""
    s = _sub_closed(r"(?is)<script\b.*?</script>", " ", s, r"(?i)</script>")
    return _sub_closed(r"(?is)<style\b.*?</style>", " ", s, r"(?i)</style>")


def strip_markup(s):
    """Text that was unescaped, without the tags that only now show (a site that escaped its markup
    twice). Removing one tag can join a new one; after three rounds every "<" goes."""
    for _round in range(3):
        if not _MARKUP.search(s):
            return s
        s = _sub_closed(_TAG_BLOCK, "\n", _drop_scripts(s), ">")
        s = _sub_closed(_MARKUP, "", s, ">")
    return s.replace("<", "") if _MARKUP.search(s) else s


def html_to_text(s):
    """HTML fragment -> readable plain text (paragraphs kept as blank-line separated blocks)."""
    if not s:
        return ""
    s = _drop_scripts(s)
    s = _sub_closed(r"(?i)<li\b[^>]*>", "\n- ", s, ">")
    s = _sub_closed(_TAG_BLOCK, "\n", s, ">")
    s = _sub_closed(_TAG, "", s, ">")
    s = strip_markup(html.unescape(s)).replace("\xa0", " ").replace("\u2009", " ")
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
    s = strip_markup(html.unescape(s or "")).replace("\xa0", " ")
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
    ages: str = ""                     # these three are for the filters only: whom the event is for, what the
    price: str = ""                    # source says about its price beside cost, and that the page which names
    page_failed: bool = False          # the place could not be read
    place_assumed: bool = False        # the place is the one of the config, for an event without one in the feed
    usual_minutes: int = 0             # how long such an event lasts, for a start without an end (0: 60 minutes)
    source_website: str = ""           # the key website of the source; website is only what the event itself names
    page_first: bool = True            # source_url goes before source_website as the link of the entry; not when it
    #                                    is a page for many events (see entry_link)

    @property
    def website_line(self):
        """What stands after "Website:" in the text of the entry."""
        return self.website or self.source_website


MAX_SPAN_DAYS = 31
MAX_HTML_BYTES = 2 * 1024 * 1024          # per HTML page (max_page_bytes per source)


class TooLong(ValueError):
    """An event over MAX_SPAN_DAYS: read well, but left out. key: the event's key without a day number."""

    def __init__(self, days, key):
        super().__init__("event spans %d days (more than %d): skipped" % (days, MAX_SPAN_DAYS))
        self.key = key


def span_days(d1, d2, key):
    """Number of days from d1 to d2 inclusive (1 when d2 is before d1); TooLong over MAX_SPAN_DAYS,
    so a feed cannot make the run expand years of days."""
    n = max((d2 - d1).days, 0) + 1
    if n > MAX_SPAN_DAYS:
        raise TooLong(n, key)
    return n


def event_key(key):
    """The key of an event from the key of one of its days ("s:42#3" -> "s:42")."""
    return re.sub(r"#\d+$", "", key)


def series_key(key):
    """The key of all dates of an event ("s:42@2026-12-12#3" -> "s:42"): what stays when one date becomes several."""
    return re.sub(r"@\d{4}-\d\d-\d\d$", "", event_key(key))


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
    days = span_days(start.date(), end.date(), key)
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


ROBOTS_MAX_CHARS = 512 * 1024             # RFC 9309 asks for at least 500 KiB
_ROBOTS_TOKEN = re.compile(r"[a-z_-]*")


class Robots:
    """The rules of one robots.txt for one crawler, read as RFC 9309 says: the groups that name our
    product token, else the '*' groups; the longest path pattern that matches decides, Allow wins a
    tie; '*' and a final '$' work inside patterns. Crawl-delay is honoured as part of its group.
    (The standard library's parser takes the first match in file order, knows no wildcards and
    loses the first group after a byte-order mark, so it allowed pages that sites forbid.)"""

    def __init__(self, text, user_agent):
        """text: the robots.txt body ('' = no rules); user_agent: our User-Agent header."""
        groups, current, naming = {}, [], False
        self.sitemaps = []
        self.old = ""                    # said beside a refusal when these are the rules of an old copy
        for line in text[:ROBOTS_MAX_CHARS].lstrip("\ufeff").splitlines():
            key, sep, value = line.split("#", 1)[0].partition(":")
            if not sep:
                continue
            key, value = key.strip().lower(), value.strip()
            if key == "user-agent":
                if not naming:
                    current, naming = [], True
                name = "*" if value.startswith("*") else _ROBOTS_TOKEN.match(value.lower()).group()
                current.append(groups.setdefault(name, {"rules": [], "delay": 0.0}))
            elif key in ("allow", "disallow"):
                naming = False
                if value:                # an empty Disallow forbids nothing
                    for g in current:
                        g["rules"].append(self._rule(key == "allow", value))
            elif key == "crawl-delay":
                naming = False
                if re.fullmatch(r"\d{1,6}(\.\d{1,3})?", value):
                    for g in current:
                        g["delay"] = max(g["delay"], float(value))
            elif key == "sitemap" and value:
                self.sitemaps.append(value)
        token = _ROBOTS_TOKEN.match(user_agent.strip().lower()).group()
        mine = (groups.get(token) if token else None) or groups.get("*") or {"rules": [], "delay": 0.0}
        self.rules, self.delay = mine["rules"], mine["delay"]

    @staticmethod
    def _rule(allow, pattern):
        """(allow, length, literal parts between the wildcards, anchored at the end)."""
        end = pattern.endswith("$")
        parts = (pattern[:-1] if end else pattern).split("*")
        return allow, len(pattern), [urllib.parse.unquote_to_bytes(x) for x in parts], end

    @staticmethod
    def _matches(parts, end, path):
        """True when the pattern matches the start of path (all of it when end); linear in path."""
        if not path.startswith(parts[0]):
            return False
        pos = len(parts[0])
        for i, part in enumerate(parts[1:], 2):
            if end and i == len(parts):
                return len(path) - len(part) >= pos and path.endswith(part)
            j = path.find(part, pos)
            if j < 0:
                return False
            pos = j + len(part)
        return pos == len(path) if end else True

    def allowed(self, url):
        """True when the rules let us fetch url (path and query are matched, percent-decoded)."""
        p = urllib.parse.urlsplit(url)
        path = urllib.parse.unquote_to_bytes((p.path or "/") + ("?" + p.query if p.query else ""))
        best, ok = -1, True
        for allow, length, parts, end in self.rules:
            if (length > best or length == best and allow and not ok) and self._matches(parts, end, path):
                best, ok = length, allow
        return ok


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


API_KEY_HEADER = "X-Api-Key"              # sent to the asked host only, never to a redirect target
ANSWER_MAX_BYTES = 16 * 1024 * 1024
GZIP_PARTS_MAX = 1000                     # 16 MiB of text by the tool that makes the smallest parts (bgzip) are 260
KNOWN_CUT_S = 7 * 86400                   # a feed that never has its end is read in full once in this time
ANSWER_MAX_S = 300                        # the timeout is per read: a site that drips would hold the run
OTHER_PAGE_S = 12 * 3600                  # a page that came in place of the wanted one is asked for again after this


def page_wait(fails, max_age):
    """Seconds until a page of many that could not be read in so many runs in a row is asked for again: 1, 2, 4
    ... 24 hours as for a source, and up to max_age for a page that is read less often than that. So it never
    waits much longer than the fault has lasted. Five minutes less, for a run that starts on the hour."""
    return min(2 ** min(fails - 1, 20) * 3600, max(max_age, BACKOFF_MAX_H * 3600)) - 300


def answer_too_long(status, size, headers=None, url="", limit=0):
    """The FetchError for an answer over ANSWER_MAX_BYTES (size: what is known of it) or over a limit of
    the source."""
    if size > ANSWER_MAX_BYTES or not limit:
        return FetchError("answer over %d MiB" % (ANSWER_MAX_BYTES >> 20), status, size, headers)
    return FetchError("page too large: %d bytes > %d (max_page_bytes, of a feed max_feed_bytes) for %s" % (
        size, limit, url[:200]), status, size, headers)


def read_answer(r):
    """The whole body of an open HTTP answer. FetchError when the connection ends before the length that
    the server named (http.client says nothing then, and half a calendar looks like one with fewer
    events; html_cut is for a page without a length), when it is over ANSWER_MAX_BYTES or takes longer than ANSWER_MAX_S."""
    parts, size, end = [], 0, time.monotonic() + ANSWER_MAX_S
    named = "" if r.chunked else r.headers.get("Content-Length") or ""
    headers = {k.lower(): v for k, v in r.headers.items()}
    if named.isdecimal() and int(named) > ANSWER_MAX_BYTES:        # not one byte of it is needed
        raise answer_too_long(r.status, int(named), headers)
    while part := r.read1(65536):
        parts.append(part)
        size += len(part)
        if size > ANSWER_MAX_BYTES:      # with a status: asking again would give the same
            raise answer_too_long(r.status, size, headers)
        if time.monotonic() > end:
            raise FetchError("answer not finished after %d s" % ANSWER_MAX_S, r.status)
    if named.isdecimal() and size < int(named) and r.status != 204:
        raise FetchError("network: the answer ended after %d of %s bytes" % (size, named))
    return b"".join(parts)


def urllib_transport(url, headers, timeout, opener=None, data=None):
    """Default HTTP transport, GET or (with data) POST: returns (status, lower-case headers, body)."""
    req = urllib.request.Request(url, data=data,
                                 headers={k: v for k, v in headers.items() if k != API_KEY_HEADER})
    if API_KEY_HEADER in headers:
        req.add_unredirected_header(API_KEY_HEADER, headers[API_KEY_HEADER])
    try:
        with (opener or urllib.request.build_opener()).open(req, timeout=timeout) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, read_answer(r)
    except urllib.error.HTTPError as e:
        body = b""
        with contextlib.suppress(Exception), e:
            body = e.read(65536)
        return e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, body
    except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError,
            http.client.HTTPException) as e:
        raise FetchError("network: %s" % getattr(e, "reason", e))


class Fetcher:
    def __init__(self, cache_dir, user_agent, timeout=30, min_delay=2.0, offline=False,
                 transport=None, sleep=time.sleep, clock=time.time, host_state=None, resolver=None,
                 allow_private=(), deadline=None, force=False):
        """Set up the cache directory, politeness delay, robots cache and clock/transport hooks.
        Only http/https URLs are fetched; with a resolver (the default with the real transport) a
        host that resolves to a non-public address is refused unless it is in allow_private, and
        so is every redirect target; the real transport also checks the address it actually
        connected to (DNS rebinding). deadline: epoch seconds after which no request starts. force: a page
        that waits since an earlier run (back_off in get) is asked for all the same, once."""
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
            transport = lambda url, headers, timeout, data=None: \
                urllib_transport(url, headers, timeout, opener, data)
        self.transport = transport
        self.sleep = sleep
        self.clock = clock
        self.forced_at = clock() if force else 0
        self.hosts = host_state if host_state is not None else {}   # persisted: blocked_until
        self.robots = {}
        self.last = {}
        self.robots_unavailable_ok = False   # the source's option of that name, set before each source
        self.cut_hosts = set()               # hosts that sent a page twice without its </html> in this run
        self.min_age = 0                     # a copy up to this many seconds old is always good enough
        self.used = []                       # (cache key, True: received in full, False: "not modified") (forget)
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
                body = f.read()
        except (OSError, *BAD_JSON):
            return None, None
        if not isinstance(meta, dict) or not all(isinstance(meta.get(k, 0), (int, float)) for k in ("fetched", "again", "size", "said", "cut", "fails")):
            return None, None                # damaged: as if it were not there
        return meta, body

    def _save(self, url, meta, body):
        """Write a cached response atomically (tmp file, then rename)."""
        mp, bp = self._paths(url)
        for p, data, mode in ((bp, body, "wb"), (mp, json.dumps(meta).encode(), "wb")):
            tmp = p + ".tmp"
            with open(tmp, mode) as f:
                f.write(data)
            os.replace(tmp, p)

    def _drop(self, ck):
        """Remove the notes beside a copy in the cache (_refuse), not the copy."""
        for p in self._paths(ck + "\nbig") + self._paths(ck + "\nfail"):
            with contextlib.suppress(OSError):
                os.remove(p)

    def _wait(self, host, delay):
        """Sleep so that requests to one host are at least delay seconds apart."""
        last = self.last.get(host)
        if last is not None:
            gap = delay - (self.clock() - last)
            if self.deadline and self.clock() + gap > self.deadline:
                raise FetchError("run deadline reached (run_deadline_minutes): %s asks for %d s between "
                                 "requests" % (host, delay))
            if gap > 0:
                self.sleep(gap)
        self.last[host] = self.clock()

    def _robots(self, url, unavailable_ok=False):
        """The Robots rules of the host (fetched once, cached); a 4xx (not 429) allows everything, any
        other failure stops the fetch, unless unavailable_ok (5xx, no answer, or one that is no text or far too
        long: the rules of the last copy in the cache count, without one there are none). Rules that cannot be
        read are never taken for "no rules" without that option."""
        p = urllib.parse.urlsplit(url)
        host = p.netloc.lower()
        ck = (host, bool(unavailable_ok))
        if ck in self.robots:
            return self.robots[ck]
        rurl, old = "%s://%s/robots.txt" % (p.scheme, p.netloc), ""
        try:
            seen = len(self.used)
            body = self._get(rurl, max_age=86400, host=host, delay=self.min_delay, soft=unavailable_ok)
            del self.used[seen:]             # it is no answer of the source
            if is_noise(body):               # a copy from before _get refused it
                raise FetchError("the answer is no text", 200)
            text = body.decode("utf-8", "replace")
        except FetchError as e:
            # RFC 9309: a 4xx answer means no rules; 429 and 5xx or no answer stop the fetch
            if e.status and 400 <= e.status < 500 and e.status != 429:
                text = ""
            elif unavailable_ok and (e.status is None or e.status >= 500 or e.status < 300):
                text = self.last_copy(rurl) or ""        # source option robots_unavailable_ok
                read = (self._load(rurl)[0] or {}).get("fetched", 0)
                old = " (the rules of its copy%s: it cannot be read now)" % (
                    time.strftime(" from %Y-%m-%d", time.localtime(read)) if read else "")
            else:
                raise FetchError("robots.txt of %s unavailable (%s): not fetching%s" % (
                    host, e, "" if e.status is None or e.status >= 300 else
                    " (robots_unavailable_ok = true in the source reads it without those rules)"))
        self.robots[ck] = Robots(text, self.ua)
        self.robots[ck].old = old
        return self.robots[ck]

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

    def get(self, url, max_age=0, stale_before=None, max_bytes=None, data=None, api_key="",
            robots_disallow_ok=False, wanted=None, back_off=False, gone_waits=False):
        """Body of URL as text. max_age: seconds a cached copy is used without asking the server;
        stale_before: epoch seconds, a cached copy fetched before it is not fresh (sitemap lastmod);
        max_bytes: FetchError for a longer body, which is not kept either;
        data: a JSON text or form fields to POST (some calendars answer only a POST; cached by URL and data);
        api_key: sent as X-Api-Key header, never logged and never part of the cache;
        robots_disallow_ok: a Disallow for this one address is not applied (the user wrote the address
        and asked for it); robots.txt is read all the same and its Crawl-delay kept;
        wanted(text): False for an answer that is another page than the wanted one (a maintenance page with
        status 200): FetchError, and the copy in the cache stays;
        back_off: for one page of many, whose failure does not make the source back off: it does so itself;
        gone_waits: with back_off, also when the page is gone (404, 410), for a page on which no delete hangs."""
        if self.deadline and self.clock() > self.deadline:
            raise FetchError("run deadline reached (run_deadline_minutes): %s not fetched" % url[:200])
        self.check_url(url, resolve=not self.offline)
        host = urllib.parse.urlsplit(url).netloc.lower()
        delay = self.min_delay
        if not self.offline:             # offline nothing is asked of the site, there is only our own copy
            rp = self._robots(url, self.robots_unavailable_ok)
            if not robots_disallow_ok and not rp.allowed(url):
                raise FetchError("robots.txt disallows %s%s" % (url, rp.old))
            delay = max(delay, rp.delay)
        body = self._get(url, max_age, host, delay, stale_before=stale_before, data=data, api_key=api_key,
                         max_bytes=max_bytes, wanted=wanted, is_page=True, back_off=back_off, gone_waits=gone_waits)
        if max_bytes and len(body) > max_bytes:      # a copy from the cache: the limit may be a new one
            if self.offline:             # nothing was asked, nothing is noted
                raise answer_too_long(None, len(body), url=url, limit=max_bytes)
            ck = url if data is None else url + "\n" + data
            old, copy = self._load(ck + "\nbig")[0], self._load(ck)[0] or {}
            self._refuse(ck, answer_too_long(None, len(body), url=url, limit=max_bytes),
                         old if old and old.get("size") == len(body) else None,
                         fetched=copy.get("fetched", 0), size=len(body))      # as old as the copy: it changes no request
        return decode_body(body)

    def last_copy(self, url, max_bytes=None):
        """The text of the last good answer of a URL, however old, or None (also when it is over
        max_bytes). For one page of many that cannot be read now, so that its events do not lose what it
        says."""
        _meta, body = self._load(url)
        return None if body is None or max_bytes and len(body) > max_bytes else decode_body(body)

    def forget(self, but_known=False):
        """The answers received since self.used was cleared could not be used: the next request for them
        asks for the whole page again, not whether it has changed (a copy that was cut off keeps the ETag
        of the whole one, and the server would say "not modified" for ever). A page that has not changed was
        good before, so it is left alone, unless nothing else was received: then the bad copy is one of those.
        but_known: not an answer that came again just the same after it was forgotten (_get notes that as
        "again"): it was not cut off by accident, the site has it so. After KNOWN_CUT_S it is asked for in
        full once more, for a site that cut it in the same place twice."""
        received = [ck for ck, whole in self.used if whole] or [ck for ck, _whole in self.used]
        for ck in received:
            meta, body = self._load(ck)
            if but_known and meta and 0 <= self.clock() - meta.get("again", 0) < KNOWN_CUT_S:
                return                       # still in self.used: the source may turn out to be of no use
            if meta is not None:             # with min_age nothing is asked for twice, whatever it is
                self._save(ck, dict(meta, fetched=meta.get("fetched", 0) if self.min_age else 0, etag="", last_modified="",
                                    forgotten=hashlib.sha1(body).hexdigest()), body)
                self._drop(ck)               # older than this answer: beside a copy without a date they would count again
        self.used.clear()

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

    def _refuse(self, ck, error, old, beside="\nbig", **about):
        """Note beside the copy in the cache that the answer of a page could not be taken, then raise error.
        about: when it came (fetched) and one reason: size (too long; with its etag), other (another page), cut
        (how many times in a row it came without its </html>) or why (a text); none: as in old, the note from
        before when that was so already. The log says it once, and again after KNOWN_CUT_S while it lasts
        (error.told). beside: which note, "\\nfail" is the one of a page that did not come at all (why, and
        fails: in how many runs in a row)."""
        now, said = self.clock(), (old or {}).get("said", 0)
        error.told = bool(old) and 0 <= now - said < KNOWN_CUT_S
        note = dict(about or old, said=said if error.told else now)
        if note != old:
            self._save(ck + beside, note, b"")
        raise error

    def _get(self, url, max_age, host, delay, stale_before=None, soft=False, data=None, api_key="",
             max_bytes=None, wanted=None, is_page=False, back_off=False, gone_waits=False):
        """Polite GET (POST with data): cache, conditional request, per-host delay, Retry-After; offline
        only the cache. A failed request is retried (up to 3 tries); there is no fallback to a stale
        copy. soft: one try, and a 429/503 does not block the host (an optional robots.txt). An answer over
        max_bytes or ANSWER_MAX_BYTES, or one that is not the wanted page, is an error and does not take the
        place of the copy in the cache; its size and ETag are kept beside it, so that it is not asked for
        more often, or in full, while it stays that long. is_page: an answer of a source, not a robots.txt:
        what makes it unreadable is noted in the same way, and an HTML page that seems to be cut off (html_cut)
        is asked for a second time once. While the copy had its </html> in the last KNOWN_CUT_S the cut page is
        refused, noted, and asked for no more often than a good one. After that, or without such a copy, it is
        taken when it came like that twice in this run, or three times in a row before it. back_off: a page that
        could not be had in this run is noted too, and asked for once, not three times, after page_wait. Not one that
        is gone (404, 410), which can end in a delete, so its return must be seen at once (gone_waits: it cannot, so it waits
        too, and still counts as gone while it does); nor a request to wait.
        A forced run asks before that time is over, once: a failure does not make the wait longer then, and
        "gone" is not believed before the time at which it would have been seen without force."""
        ck = url if data is None else url + "\n" + data         # cache key: a POST answer per body
        meta, body = self._load(ck)
        now = self.clock()
        max_age = max(max_age, self.min_age)

        def fresh(entry, age):
            """The entry is younger than age (one from the future is not: the clock was wrong)."""
            t = entry.get("fetched", 0)
            return 0 <= now - t < age and not (stale_before and t < stale_before)

        if meta and body is not None and fresh(meta, max_age):
            self.stats["cache_hits"] += 1
            return body
        if self.offline:
            if body is not None:
                self.stats["cache_hits"] += 1
                return body
            raise FetchError("offline and not cached: %s" % url)
        limit = min(max_bytes or ANSWER_MAX_BYTES, ANSWER_MAX_BYTES)
        too_long = functools.partial(answer_too_long, 200, url=url, limit=limit)
        # the last answer that could not be taken, when that still holds and nothing better came since
        big = self._load(ck + "\nbig")[0]
        failed = self._load(ck + "\nfail")[0] if back_off else None
        if failed and failed.get("fetched", 0) <= max((e or {}).get("fetched", 0) for e in (meta, big)):
            failed = None                    # an answer came since
        # ">=": the note of get about a copy over the limit is as old as the copy
        if big and not ((big.get("size", 0) > limit or big.get("other") and wanted or big.get("why") or
                         big.get("cut") and not self.min_age) and
                        big.get("fetched", 0) >= (meta or {}).get("fetched", 0)):
            big = None
        if big and fresh(big, min(max_age, OTHER_PAGE_S) if big.get("other") else max_age):
            self.stats["cache_hits"] += 1
            self._refuse(ck, FetchError(NOT_WANTED % url[:200], 200) if big.get("other") else
                         FetchError(CUT_OFF % url[:200]) if big.get("cut") else
                         FetchError(str(big["why"]), 200) if big.get("why") else too_long(big["size"]), big)
        wait = page_wait(failed.get("fails", 1), max_age) if failed else 0
        early = bool(failed) and fresh(failed, wait)             # it still waits: only a forced run asks
        if early and failed.get("fetched", 0) >= self.forced_at:
            self.stats["cache_hits"] += 1
            self._refuse(ck, FetchError("not asked again before %s: %s" % (
                time.strftime("%Y-%m-%d %H:%M", time.localtime(failed["fetched"] + wait)), failed.get("why")),
                failed.get("gone") if gone_waits else None),
                failed, beside="\nfail")
        blocked = self.hosts.get(host, {}).get("blocked_until", 0)
        if now < blocked <= now + RETRY_AFTER_MAX_S:             # a later one was noted by a clock that was wrong
            raise FetchError("%s asked us to wait (Retry-After) until %s" % (
                host, time.strftime("%Y-%m-%d %H:%M", time.localtime(blocked))))
        headers = {"User-Agent": self.ua, "Accept-Encoding": "identity"}
        extra = ()
        if api_key:
            headers[API_KEY_HEADER] = api_key
        if data is not None:
            headers["Content-Type"] = "application/json; charset=utf-8" if data[:1] in "{[" else "application/x-www-form-urlencoded"
            extra = (data.encode(),)
        # which answer "not modified" would mean: the long one, when it has an ETag, else the copy
        by_big = bool(big and (big.get("etag") or big.get("last_modified")))
        known = big if by_big else meta
        if data is None and known:
            if known.get("etag"):
                headers["If-None-Match"] = known["etag"]
            if known.get("last_modified"):
                headers["If-Modified-Since"] = known["last_modified"]
        err, cuts, cut_before, tries = None, 0, (big or {}).get("cut", 0), 1 if soft else 3
        for attempt in range(tries):
            self._wait(host, delay)
            self.stats["requests"] += 1
            try:
                status, rh, answer = self.transport(url, headers, self.timeout, *extra)
                if 200 <= status < 300:
                    answer = to_utf8(unpack(answer, rh.get("content-encoding"), status), rh.get("content-type"))
            except FetchError as e:
                if e.size:
                    rh = e.headers
                    self._refuse(ck, e, big, fetched=self.clock(), size=e.size, etag=rh.get("etag", ""),
                                 last_modified=rh.get("last-modified", ""))
                # it answered, and would again: too slow, packed; or damaged each time
                if e.status or isinstance(e, DamagedAnswer) and (attempt == tries - 1 or big and big.get("why")):
                    if is_page:
                        self._refuse(ck, e, big, fetched=self.clock(), why=str(e))
                    raise
                err = e
                if failed:
                    break
                if attempt < tries - 1:
                    self.sleep(5 * 2 ** attempt)
                continue
            if status == 304 and by_big and data is None:
                self.stats["not_modified"] += 1
                self._refuse(ck, too_long(big["size"]), big, **dict(big, fetched=self.clock()))
            if status == 304 and body is not None:
                self.stats["not_modified"] += 1
                meta["fetched"] = self.clock()
                self._save(ck, meta, body)
                self.used.append((ck, False))
                return body
            if 200 <= status < 300:
                if not is_page and is_noise(answer):         # a robots.txt: the last rules stay in the cache
                    raise FetchError("the answer is no text", status)
                new = {"url": url, "fetched": self.clock(), "etag": rh.get("etag", ""),
                       "last_modified": rh.get("last-modified", "")}
                if len(answer) > limit:
                    self._refuse(ck, too_long(len(answer)), big, **new, size=len(answer))
                if is_page and not self.min_age and html_cut(rh, answer) and (body is None or b"</html" in body.lower()):
                    cuts += 1
                    err = FetchError(CUT_OFF % url[:200])
                    if cuts == 2:
                        self.cut_hosts.add(host)
                    if body is not None and 0 <= now - meta.get("fetched", 0) < KNOWN_CUT_S:
                        if cuts == 2 or cut_before or host in self.cut_hosts or attempt == tries - 1:
                            self._refuse(ck, err, big, fetched=new["fetched"], cut=cut_before + cuts)
                    if cuts == 1 and cut_before < 3:
                        if attempt < tries - 1:
                            self.sleep(5 * 2 ** attempt)
                        continue
                if wanted and not wanted(decode_body(answer)):
                    self._refuse(ck, FetchError(NOT_WANTED % url[:200], status), big, fetched=new["fetched"], other=True)
                if meta and meta.get("forgotten") == hashlib.sha1(answer).hexdigest():
                    new["again"] = self.clock()          # forget
                self._save(ck, new, answer)
                self.used.append((ck, True))
                return answer
            if status in (429, 503) and not soft:
                ra = retry_after(rh.get("retry-after"), self.clock())
                self.hosts.setdefault(host, {})["blocked_until"] = self.clock() + max(ra, 600)
                raise FetchError("status %d from %s, Retry-After %ds" % (status, host, ra), status)
            if status >= 500:
                err = FetchError("status %d for %s" % (status, url), status)
                if failed:
                    break
                if attempt < tries - 1:
                    self.sleep(5 * 2 ** attempt)
                continue
            err = FetchError("status %d for %s" % (status, url), status)
            if status in (404, 410) and not (back_off and gone_waits):
                if early:
                    err.status = None        # not "gone" yet: no event leaves the calendar sooner than without force
                raise err
            break
        if back_off:
            gone = {"gone": err.status} if err.status in (404, 410) else {}
            self._refuse(ck, err, failed, beside="\nfail", fetched=self.clock(), why=str(err),
                         fails=(failed or {}).get("fails", 0) + (not early), **gone)
        raise err


CUT_OFF = "network: the page ended before its </html>: %s"
NOT_WANTED = "another page came in its place (maintenance?): %s"
RETRY_AFTER_MAX_S = 7 * 86400


def retry_after(value, now):
    """Seconds to wait from a Retry-After header (seconds or HTTP date, relative to now); 3600 when absent or unreadable, capped at 7 days."""
    if not value:
        return 3600
    value = value.strip()
    if value.isdecimal():
        return min(int(value), RETRY_AFTER_MAX_S)
    try:
        t = email.utils.parsedate_to_datetime(value).timestamp()
        return int(max(0, min(t - now, RETRY_AFTER_MAX_S)))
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
    too_long: int = 0                    # events over MAX_SPAN_DAYS that were left out (no parse error)
    long_keys: set = dataclasses.field(default_factory=set)      # their keys: the source still lists them
    no_end: bool = False                 # the unread "page" is an iCalendar feed without its END:VCALENDAR
    unread: int = 0                      # pages that could not be read, so what they list may still be on
    gone: int = 0                        # listed event pages that answer 404 or 410: seen, but no items any more
    recent: bool = False                 # only what was changed lately was asked for: a missing event may still be on
    capped: bool = False                 # stopped at max_pages or max_events_per_page: a partial read

    def bad(self, error):
        """Count an event that cannot be taken: too long, or not understood."""
        if isinstance(error, TooLong):
            self.too_long += 1
            self.long_keys.add(error.key)
        else:
            self.parse_errors += 1


def page_or_copy(src, ctx, url, counts=True, **kw):
    """(text, error) of one page of many: when the site cannot give it now (5xx, 429, no answer, the run's
    deadline) the text of the last good copy, so that a passing fault does not take details or events away.
    The text is None when there is no copy, or when the page is gone (404, 410). counts: False for a page
    that only adds text to an event of a list: what is on is known without it, so when it is gone it waits like
    one that fails, and its last copy is used."""
    try:
        return ctx.fetcher.get(url, back_off=True, gone_waits=not counts, **kw), None
    except FetchError as e:
        text = None if counts and e.status in (404, 410) else ctx.fetcher.last_copy(url, kw.get("max_bytes"))
        if counts and text is None and e.status not in (404, 410):
            ctx.unread += 1
        if ctx.log and not e.told:
            ctx.log("info", "page_unavailable source=%s url=%s error=[%s]%s" % (
                src["id"], url, e, " (its last copy is used)" if text is not None else ""))
        return text, e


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
        page_failed = False
        if src.get("detail_pages", True):
            dpage, _err = page_or_copy(src, ctx, detail_url, counts=False, max_age=detail_age,
                                       wanted=functools.partial(_is_event_page, title),
                                       max_bytes=int(src.get("max_page_bytes", MAX_HTML_BYTES)))
            page_failed = dpage is None
            if dpage is not None:
                dv, da, dd = civicplus_detail(dpage)
                venue, address, desc = dv or venue, da, dd or desc
        if venue.lower() in ("event location", "tbd", ""):
            venue = ""
        if not address and venue and loc:
            address = loc
        fields = dict(venue=venue, address=address, description=desc, source_url=detail_url,
                      source_website=src.get("website", ""), organizer=src.get("organizer", ""),
                      category=category, status=status_from_text(title) or "CONFIRMED", page_failed=page_failed)
        try:
            if all_day:
                d1, d2 = s, (e or s)
                n = span_days(d1, d2, key)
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
        except (ValueError, OverflowError) as ex:
            ctx.bad(ex)
    return out


def _is_event_page(title, page):
    """Is this the detail page of the event? It has marked fields, or at least the title."""
    return "itemprop=" in page or title.casefold() in re.sub(r"\s+", " ", html_to_text(page)).casefold()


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


def jsonld_events(obj, depth=0, nested=("@graph",)):
    """Every schema.org Event (or subtype: MusicEvent, Festival, ...) in a JSON-LD value, also inside
    the nested keys; other nested values (performer, location, ...) are not searched."""
    out = []
    if depth > (3 if len(nested) == 1 else 7):
        return out
    if isinstance(obj, list):
        for x in obj:
            out += jsonld_events(x, depth + 1, nested)
    elif isinstance(obj, dict):
        types = obj.get("@type")
        types = types if isinstance(types, list) else [types]
        if any(isinstance(t, str) and t.rsplit("/", 1)[-1].endswith("Event") for t in types) \
                and obj.get("startDate"):
            out.append(obj)
        for k in nested:
            if k in obj:
                out += jsonld_events(obj[k], depth + 1, nested)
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


def parse_xml(text, what):
    """The root element of an XML answer. SourceError when it is no XML, or when it declares entities
    of its own, wherever the DOCTYPE stands: the parser itself is asked, not the text. The text is
    decoded already (decode_body), so the character set it declares no longer counts."""
    data = text.encode()

    def declared(*_args):
        raise SourceError("%s defines its own entities" % what)

    first = xml.parsers.expat.ParserCreate("utf-8")
    first.EntityDeclHandler = declared
    try:
        first.Parse(data, True)
        return ET.fromstring(data, ET.XMLParser(encoding="utf-8"))
    except (xml.parsers.expat.ExpatError, ET.ParseError) as e:
        raise SourceError("%s is not XML: %s" % (what, e)) from None


def fetch_jsonld_sitemap(src, ctx):
    """Adapter for sites that list event pages in a sitemap and carry JSON-LD Event data -> Occ list.
    Only pages on the sitemap's own host (or allowed_hosts) are read, at most max_pages per run."""
    sm = ctx.fetcher.get(src["sitemap_url"])
    root = parse_xml(sm, "sitemap")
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
            page_cap(src, ctx, max_pages)
            break
        pages += 1
        ctx.items_seen += 1
        page, err = page_or_copy(src, ctx, loc, max_age=page_age, stale_before=lm.timestamp() if lm else None,
                                 max_bytes=max_bytes)
        if err:                          # one dead page is normal in a sitemap
            if "run deadline" in str(err):
                raise err
            dead, last_err = dead + 1, err
            ctx.gone += err.status in (404, 410)
        if page is None:
            continue
        evs = page_jsonld(page)
        if not evs:
            ctx.parse_errors += 1
            if ctx.log:
                ctx.log("info", "no_event_data source=%s url=%s" % (src["id"], loc))
            continue
        out += _page_occs(src, ctx, loc, evs, seen, max_per_page)
    if pages and dead == pages:
        raise SourceError("none of the %d pages could be read (last: %s)" % (pages, last_err))
    return out


# where a listing page keeps its events: an ItemList, or the event list of a venue or organizer
LISTING_KEYS = ("@graph", "itemListElement", "item", "event", "events")


def page_jsonld(page, nested=("@graph",)):
    """Every JSON-LD Event of a page; a block that is not JSON is skipped."""
    evs = []
    for block in jsonld_blocks(page):
        try:
            evs += jsonld_events(json.loads(block), 0, nested)
        except BAD_JSON:
            continue
    return evs


def _page_occs(src, ctx, loc, evs, seen, max_per_page):
    """Occ entries of one page's events; seen: (key, day) marks of the events taken so far."""
    if len(evs) > max_per_page:
        ctx.capped = True
        if ctx.log:
            ctx.log("info", "event_cap source=%s url=%s events=%d max_events_per_page=%d"
                    % (src["id"], loc, len(evs), max_per_page))
        evs = evs[:max_per_page]
    out = []
    for ev, tag in zip(evs, _page_event_tags(evs, loc)):
        try:
            occs = _jsonld_event(src, ctx, loc, ev, tag)
        except (KeyError, ValueError, TypeError, AttributeError, OverflowError) as e:
            ctx.bad(e)
            continue
        mark = (occs[0].key, occs[0].day) if occs else None
        if mark in seen:                 # the same event twice (repeated block, other page)
            continue
        seen.add(mark)
        out.extend(occs)
    return out


def fetch_jsonld_page(src, ctx):
    """Adapter for one listing page that carries the JSON-LD data of all its events -> Occ list."""
    url = src["page_url"]
    evs = page_jsonld(ctx.fetcher.get(url, max_age=int(src.get("page_max_age_hours", 3)) * 3600,
                                      max_bytes=int(src.get("max_page_bytes", MAX_HTML_BYTES))), LISTING_KEYS)
    ctx.items_seen += len(evs)
    if not evs and ctx.log:
        ctx.log("info", "no_event_data source=%s url=%s" % (src["id"], url))
    return _page_occs(src, ctx, url, evs, set(), int(src.get("max_events_per_page", 200)))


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
    offers = ev.get("offers") if isinstance(ev.get("offers"), list) else [ev.get("offers")]
    price = "Free" if str(ev.get("isAccessibleForFree")).lower() in ("true", "http://schema.org/true", "https://schema.org/true") \
        else " - ".join("$%s" % o[k] for o in offers if isinstance(o, dict) for k in ("price", "lowPrice", "highPrice")
                        if isinstance(o.get(k), (str, int, float)) and str(o[k]).strip())
    own = ev.get("url") if isinstance(ev.get("url"), str) and ev.get("url").strip() else None
    ident = own or (ev.get("@id") if isinstance(ev.get("@id"), str) and ev.get("@id").strip() else None) or url
    tag = "" if ident != url else tag    # several events on a page without url/@id
    website = safe_url(urllib.parse.urljoin(url, own)) if own else url
    fields = dict(venue=(loc.get("name") or "").strip(), address=address,
                  description=desc_raw if src.get("use_description", True) else "",
                  cost=cost, price=price, ages=ev["typicalAgeRange"] if isinstance(ev.get("typicalAgeRange"), str) else "",
                  website=website or url, organizer=src.get("organizer", ""), source_url=url,
                  status=status if status != "CONFIRMED" else (status_from_text(title) or "CONFIRMED"),
                  notes=notes)
    key = "%s:%s" % (src["id"], norm_ident(ident, url)) + ("~" + tag if tag else "")
    legacy = "%s:%s" % (src["id"], url.rstrip("/").rsplit("/", 1)[-1])     # older key form
    if tag:                              # such events never had a key of their own to migrate
        legacy = ""
    if date_only:
        d1 = s.date()
        d2 = e.date() if e and e.date() >= d1 else d1
        n = span_days(d1, d2, key)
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
    pages = int(src.get("max_pages", 5))
    for _page in range(pages):
        try:
            data = json.loads(ctx.fetcher.get(url))
        except BAD_JSON as e:
            raise SourceError("API answer is not JSON: %s" % e)
        if not isinstance(data, dict) or "events" not in data:
            raise SourceError("API answer has no 'events' list")
        for ev in data["events"]:
            ctx.items_seen += 1
            try:
                out.extend(_tribe_event(src, ctx, ev, local))
            except (KeyError, ValueError, TypeError, AttributeError, OverflowError) as e:
                ctx.bad(e)
        url = data.get("next_rest_url")
        if not url:
            break
        if host_of(url) != host_of(base) or urllib.parse.urlsplit(url).scheme not in ("http", "https"):
            raise SourceError("next page on another host: %s" % url[:200])
    else:
        page_cap(src, ctx, pages)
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
        n = span_days(d1, d2, key)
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
    except BAD_JSON as e:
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
        except (KeyError, ValueError, TypeError, AttributeError, OverflowError) as e:
            ctx.bad(e)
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
                  source_url=ev.get("url", ""), category=", ".join(sorted(types)), notes=notes, ages=ages,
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
    """Parse iCalendar text into (list of VEVENT dicts, whole): {"NAME": [(params, value), ...],
    "_alarms": [trigger, ...]}. Lines are unfolded (CRLF or LF plus a space or tab); one linear pass;
    other components (VTIMEZONE, VTODO, ...) are skipped. whole: False when only the last line
    END:VCALENDAR is missing. Raises SourceError when it is no VCALENDAR or ends inside a component."""
    text = text.lstrip("\ufeff")
    if not re.match(r"\s*BEGIN:VCALENDAR\b", text, re.I):
        raise SourceError("not an iCalendar file (no BEGIN:VCALENDAR)")
    events, stack, ev, alarm, whole, name = [], [], None, None, False, ""
    for line in re.sub(r"\r?\n[ \t]", "", text).splitlines():
        if not line.strip():
            continue
        if ":" not in line:
            name = ""
            continue
        head, value = line.split(":", 1)
        parts = head.split(";")
        name = parts[0].strip().upper()
        if name == "BEGIN":
            comp = value.strip().upper()
            whole = whole and comp != "VCALENDAR"
            stack.append(comp)
            if comp == "VEVENT" and stack[:-1] == ["VCALENDAR"]:
                ev = {"_alarms": []}
            elif comp == "VALARM" and ev is not None:
                alarm = {}
            continue
        if name == "END":
            comp = value.strip().upper()
            whole = whole or comp == "VCALENDAR"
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
    if not whole and (name != "END" or stack != ["VCALENDAR"]):
        # half a feed must not pass for one with fewer events
        raise SourceError("the iCalendar file is cut off (no END:VCALENDAR)")
    return events, whole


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
    (ignored), BYSETPOS (MONTHLY and YEARLY: "the last weekday of the month"). Anything else (BYHOUR,
    BYWEEKNO, BYYEARDAY, HOURLY, ...) raises ValueError: the series is counted as a parse error
    instead of being guessed. UNTIL is taken by its day; its time is up to the caller."""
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
    setpos = [int(x) for x in parts.pop("BYSETPOS", "").split(",") if x]
    if setpos and (freq not in ("MONTHLY", "YEARLY") or 0 in setpos):
        raise ValueError("RRULE BYSETPOS only with FREQ=MONTHLY or YEARLY")
    if parts:
        raise ValueError("RRULE parts not supported: %s" % ",".join(sorted(parts))[:60])
    if freq in ("DAILY", "WEEKLY") and any(n for n, _ in byday):
        raise ValueError("RRULE %s with an ordinal BYDAY" % freq)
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
            days = {md if md > 0 else last + 1 + md for md in bymonthday}
            if byday:
                for n, w in byday:
                    out += [d for d in _nth_weekdays(y, mo, w, n) if not bymonthday or d.day in days]
            elif bymonthday:
                out += [dt.date(y, mo, d) for d in days if 1 <= d <= last]
            elif start_day.day <= last:   # Feb 30 & co. do not exist: skipped, as RFC 5545 says
                out.append(dt.date(y, mo, start_day.day))
        out = sorted(set(out))
        if setpos:
            out = sorted({out[p - 1 if p > 0 else p] for p in setpos if abs(p) <= len(out)})
        return out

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
            if freq == "DAILY" and byday and d.weekday() not in {w for _n, w in byday}:
                continue
            n += 1
            if count is not None and n > count:
                return out
            if d >= window_from:
                out.append(d)
                if len(out) > ICS_MAX_INSTANCES:
                    raise ValueError("more than %d occurrences in the window" % ICS_MAX_INSTANCES)
    raise ValueError("RRULE needs more than %d periods" % ICS_MAX_STEPS)


def rrule_until(rule, tz):
    """The moment of an UNTIL with a time (UTC with a Z, else in tz); None without one."""
    m = re.search(r"(?i)(?:^|;)UNTIL=(\d{8}T\d{6})(Z?)", rule)
    if not m:
        return None
    return dt.datetime.strptime(m.group(1).upper(), "%Y%m%dT%H%M%S").replace(tzinfo=dt.timezone.utc if m.group(2) else tz)


# Google's "secret address" of a calendar; an error may show an address cut off inside it
_PRIVATE_ADDRESS = re.compile(r"(/private-)[0-9a-f]+(?![\w-])")


# "?token=abc", "&api_key=abc" and "https://user:password@host" in an address
_SECRET_PARAM = re.compile(r"""(?i)([?&][\w.-]*(?:key|token|secret|sig|signature|pass|passwd|password|pwd|auth|hash)=)[^&#\s"'<>\])]+""")
_USERINFO = re.compile(r"(?i)(https?://)[^/?#\s@]+@")


def hide_private(text):
    """A text without the secrets that an address in it may carry: the secret part of a private calendar
    (.../private-0123abcd/basic.ics), a key or token among its parameters, a user name and password."""
    return _USERINFO.sub(r"\1...@", _SECRET_PARAM.sub(r"\1...", _PRIVATE_ADDRESS.sub(r"\1...", text)))


def _clock_times(ev):
    """times_are_local: every date-time of a VEVENT without its Z or TZID, so it is a clock time in the
    calendar's zone. The dates of a series (EXDATE, RECURRENCE-ID, UNTIL ...) change with its start, or
    they would no longer meet its days."""
    for name in ("DTSTART", "DTEND", "RECURRENCE-ID", "EXDATE", "RDATE", "RRULE"):
        if name in ev:
            ev[name] = [({k: v for k, v in params.items() if k != "TZID"}, re.sub(r"(?i)(\dT\d{4,6})Z", r"\1", value))
                        for params, value in ev[name]]


def fetch_ics_feed(src, ctx):
    """Adapter for a plain iCalendar feed (an .ics URL) -> Occ list. VEVENTs are
    keyed by UID (a recurring series' occurrences by UID plus original day); RRULEs are expanded
    inside today..horizon (rrule_dates), EXDATE and RDATE honoured, RECURRENCE-ID overrides replace
    their occurrence. STATUS:CANCELLED -> cancelled. times_are_local reads the clock times as they stand
    (for a site that writes local times as UTC)."""
    body = ctx.fetcher.get(src["feed_url"], max_bytes=int(src.get("max_feed_bytes", ICS_MAX_BYTES)),
                           robots_disallow_ok=src.get("robots_disallow_ok", False) is True)
    if src.get("robots_disallow_ok") and ctx.log:
        ctx.log("info", "robots_disallow_ok source=%s (its feed_url is read whatever robots.txt says)" % src["id"])
    events, whole = ics_components(body)
    if not whole:                        # some feeds never have it; or the site cut the feed between two events
        ctx.unread += 1
        ctx.no_end = True
        ctx.fetcher.forget(but_known=True)       # if so, "not modified" must not keep it that way
        if ctx.log:
            ctx.log("info", "no_calendar_end source=%s events=%d (the feed has no END:VCALENDAR; its events are taken, "
                    "none is deleted)" % (src["id"], len(events)))
    if src.get("times_are_local", False):
        for ev in events:
            _clock_times(ev)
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
            ctx.bad(e)
            if ctx.log and not isinstance(e, TooLong):
                ctx.log("info", "parse_error source=%s uid=%s error=[%s]" % (src["id"], log_safe(uid[:60]), e))
    for (uid, rid), ev in overrides.items():     # an override of a series the feed does not carry
        if uid not in masters:
            try:
                s, all_day = ics_value_dt(*ev["DTSTART"][0], ctx.tz)
                out.extend(_ics_occ(src, ctx, uid, ev, s, all_day, _ics_length(ev, s, all_day, ctx.tz),
                                    "%s/%s" % (_ics_key(src, uid), rid.strftime("%Y%m%d")), single=False))
            except (KeyError, ValueError, TypeError, IndexError, OverflowError) as e:
                ctx.bad(e)
    return out


def _feed_link(src):
    """The feed's address as the link of an entry; '' for a private one, whoever has it can read it all."""
    return "" if _PRIVATE_ADDRESS.search(src["feed_url"]) else src["feed_url"]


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
            until = None if all_day else rrule_until(rule, tz0)
            if until:                    # UNTIL=20261217T045959Z is still the 16th in New York
                days = {d for d in days if dt.datetime.combine(d, start.time(), tz0) <= until}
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
        try:
            out.extend(_ics_occ(src, ctx, uid, e_ev, s, all_day, ln, key, single=not recurring))
        except TooLong as e:             # the other dates of the series are still good
            ctx.bad(e)
    return out


def _ics_text(ev, name):
    """Unescaped TEXT value of the first property NAME of an event ('' when missing)."""
    v = ev.get(name)
    return ics_unescape(v[0][1]).strip() if v else ""


def config_place(src):
    """(venue, address) that the config of an ics_feed names for events without a place; blanks only are not one."""
    return src.get("venue", "").strip(), src.get("address", "").strip()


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
    venue, address = _ics_text(ev, "LOCATION")[:300], ""
    assumed = not venue
    if not venue:                        # the place that the config names for events without one
        venue, address = config_place(src)
    fields = dict(venue=venue, address=address, place_assumed=assumed, description=desc, website=url,
                  organizer=src.get("organizer", ""), source_url=url or src.get("site_url") or _feed_link(src),
                  page_first=bool(url or src.get("site_url")),
                  category=cats, status=status)
    feed_uid = uid if (single and src.get("keep_uids") and SAFE_FEED_UID.fullmatch(uid)) else ""
    if all_day:
        n = span_days(first_day, last_day, key)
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


# ----------------------------------------------------------------------------------------------
# shared by the source types below: JSON answers, clock times, a parsed event -> Occ list
BAD_ITEM = (KeyError, ValueError, TypeError, AttributeError, IndexError, OverflowError)   # one bad item
MEETING = "Public meeting"               # category of every entry of the meeting types


def fetch_json(src, ctx, url, **kw):
    """The JSON answer of a URL (at most max_feed_bytes); SourceError when it is not JSON."""
    try:
        return json.loads(ctx.fetcher.get(url, max_bytes=int(src.get("max_feed_bytes", ICS_MAX_BYTES)), **kw))
    except BAD_JSON as e:
        raise SourceError("answer is not JSON: %s" % e)


def clock_time(text):
    """The first 12-hour clock time in a text ("2:00 PM", "9 a.m."), else None."""
    m = re.search(r"(?i)\b(\d{1,2})(?::(\d\d))?\s*([ap])\.?m\b", text or "")
    try:
        return _hm(int(m.group(1)), int(m.group(2) or 0), m.group(3)) if m else None
    except ValueError:
        return None


def local_dt(text):
    """The clock time of an ISO text without its zone: some platforms write the town's own time and
    put a Z behind it. ValueError when it is no date-time."""
    return dt.datetime.fromisoformat(text).replace(tzinfo=None)


def join_place(*parts):
    """Address parts -> one line: blanks squeezed, empty and repeated parts left out."""
    out = []
    for p in parts:
        p = re.sub(r"\s+", " ", html.unescape(str(p or ""))).strip(" ,")
        if p and p not in out:
            out.append(p)
    return ", ".join(out)


def status_of(title, *texts):
    """Status of an event from its title and from short remarks. A text over 80 characters is not
    looked at: a description that names some other cancelled thing says nothing about the event."""
    return next((s for s in (status_from_text(x) for x in (title,) + texts if x and len(x) <= 80 or x is title)
                 if s), "CONFIRMED")


def event_occs(src, ctx, ident, title, start, end=None, match="", status="", description="", **fields):
    """Occ entries of one parsed event. ident: the event's own id at the source. start and end: dates
    (all-day, the end day included) or date-times (without a zone: the calendar's zone).
    match: more text for the category filters; description: plain text; other fields: as in Occ (website: only
    one that the event names, the key of the source is added here)."""
    title = clean_title(title)
    if not title:
        raise ValueError("event without a title")
    category = fields.get("category", "")
    if not ctx.keep(title, ", ".join(x for x in (category, match) if x)):
        return []
    all_day = not isinstance(start, dt.datetime)
    if not all_day:
        start = start if start.tzinfo else start.replace(tzinfo=ctx.tz)
        if end is not None and not isinstance(end, dt.datetime):
            end = None
        end = end if end is None or end.tzinfo else end.replace(tzinfo=ctx.tz)
        first, last = start.astimezone(ctx.tz).date(), (end or start).astimezone(ctx.tz).date()
    else:
        first, last = start, end or start
    last = max(first, last)
    if last < ctx.today or first > ctx.horizon:
        return []
    key = _ics_key(src, str(ident))
    try:
        n = span_days(first, last, key)
    except TooLong as e:                 # an exhibition, a season: not an event of a day
        ctx.bad(e)
        return []
    for k in ("website", "source_url", "registration_url"):
        fields[k] = safe_url(fields.get(k) or "")
    fields["source_website"] = src.get("website", "")
    fields["page_first"] = bool(fields["source_url"]) and fields.get("page_first", True)
    fields["source_url"] = fields["source_url"] or fields["website"] or fields["source_website"]
    fields["organizer"] = fields.get("organizer") or src.get("organizer", "")
    fields["venue"] = join_place(fields.get("venue"))[:300]
    fields["address"] = join_place(fields.get("address"))[:300]
    fields.update(status=status or status_of(title),
                  description=description.strip()[:4000] if src.get("use_description", True) else "")
    if not all_day:
        return split_days(src["id"], key, title, start, end, ctx.tz, description, **fields)
    notes = list(fields.pop("notes", None) or [])
    return [Occ(src["id"], key + ("#%d" % k if n > 1 else ""), title, first + dt.timedelta(days=k),
                notes=notes + (["Daily hours not announced."] if n > 1 else []), **fields) for k in range(n)]


def each_item(src, ctx, items, parse):
    """Occ entries of a list of items: parse(item) -> Occ list; a bad item is one parse error."""
    out = []
    for item in items:
        ctx.items_seen += 1
        try:
            out.extend(parse(item))
        except BAD_ITEM as e:
            ctx.bad(e)
            if ctx.log and not isinstance(e, TooLong):
                ctx.log("info", "parse_error source=%s error=[%s]" % (src["id"], log_safe(str(e)[:200])))
    return out


def same_host(url, base):
    """url when it is http(s) on the host of base, else SourceError (a next-page link)."""
    if host_of(url) != host_of(base) or urllib.parse.urlsplit(url).scheme not in ("http", "https"):
        raise SourceError("next page on another host: %s" % url[:200])
    return url


def last_day(src, ctx, default=None):
    """The last day to ask a source for: the horizon, or days_ahead from today when that is sooner."""
    days = src.get("days_ahead", default)
    return min(ctx.horizon, ctx.today + dt.timedelta(days=int(days))) if days else ctx.horizon


def page_cap(src, ctx, pages):
    """Note that a source has more pages than max_pages: the read is partial."""
    ctx.capped = True
    if ctx.log:
        ctx.log("warn", "page_cap source=%s max_pages=%d (later pages not read this run)" % (src["id"], pages))


# ----------------------------------------------------------------------------------------------
# public meetings: Legistar, CivicClerk, eSCRIBE, IQM2
def fetch_legistar(src, ctx):
    """Adapter for the Legistar web API (council and committee meetings) -> Occ list."""
    size, pages, out = 500, int(src.get("max_pages", 5)), []
    cond = "EventDate ge datetime'%s' and EventDate le datetime'%s'" % (ctx.today, last_day(src, ctx))
    for page in range(pages):
        url = "https://webapi.legistar.com/v1/%s/events?$filter=%s&$orderby=EventDate,EventId&$top=%d&$skip=%d" % (
            src["client"], urllib.parse.quote(cond, safe="'"), size, page * size)
        data = fetch_json(src, ctx, url)
        if not isinstance(data, list):
            raise SourceError("API answer is not a list of meetings")
        out += each_item(src, ctx, data, lambda ev: _legistar_event(src, ctx, ev))
        if len(data) < size:
            break
    else:
        page_cap(src, ctx, pages)
    return out


def _legistar_event(src, ctx, ev):
    """One Legistar meeting: EventDate is the day, EventTime a clock time in words (or null)."""
    day = local_dt(ev["EventDate"]).date()
    at = clock_time(ev.get("EventTime"))
    place = [x for x in (ev.get("EventLocation") or "").splitlines() if x.strip()]
    comment = html_to_text(ev.get("EventComment") or "")
    title = (ev["EventBodyName"] or "").strip().lstrip("*").strip()
    return event_occs(src, ctx, ev["EventId"], title, dt.datetime.combine(day, at) if at else day,
                      status=status_of(title, ev.get("EventAgendaStatusName"), ev.get("EventTime"), comment),
                      description=comment, category=MEETING, venue=place[0] if place else "",
                      address=join_place(*place[1:]), source_url=ev.get("EventInSiteURL"))


def fetch_civicclerk(src, ctx):
    """Adapter for the CivicClerk public API (council and committee meetings), paged -> Occ list."""
    base = "https://%s.api.civicclerk.com/v1/Events" % src["client"]
    cond = "startDateTime ge %sT00:00:00Z and startDateTime le %sT23:59:59Z" % (ctx.today, last_day(src, ctx))
    url = "%s?$filter=%s&$orderby=%s" % (base, urllib.parse.quote(cond), urllib.parse.quote("startDateTime asc"))
    pages, out = int(src.get("max_pages", 20)), []           # the API gives 15 meetings per page
    for _page in range(pages):
        data = fetch_json(src, ctx, url)
        if not isinstance(data, dict) or not isinstance(data.get("value"), list):
            raise SourceError("API answer has no 'value' list")
        out += each_item(src, ctx, data["value"], lambda ev: _civicclerk_event(src, ctx, ev))
        url = data.get("@odata.nextLink")
        if not url:
            break
        same_host(url, base)
    else:
        page_cap(src, ctx, pages)
    return out


def _civicclerk_event(src, ctx, ev):
    """One CivicClerk meeting. Its times are the town's clock times although they end in Z; an end
    time of the year 1900 means none."""
    if ev.get("isPublished") not in (None, "Published"):
        return []
    end = local_dt(ev["meetingEndTime"]) if ev.get("meetingEndTime") else None
    loc = ev.get("eventLocation") or {}
    where = join_place(loc.get("address1"), loc.get("address2"), loc.get("city"),
                       " ".join(x for x in (loc.get("state"), loc.get("zipCode")) if x))
    return event_occs(src, ctx, ev["id"], ev["eventName"], local_dt(ev["startDateTime"]),
                      end if end and end.year > 1900 else None, match=ev.get("categoryName") or "",
                      description=html_to_text(ev.get("eventDescription") or ""), category=MEETING, address=where,
                      source_url="https://%s.portal.civicclerk.com/" % src["client"], page_first=False)


def fetch_escribe(src, ctx):
    """Adapter for eSCRIBE meeting calendars: one POST answers the whole period -> Occ list."""
    base = "https://pub-%s.escribemeetings.com" % src["client"]

    def day(d):
        """Midnight of a day in the calendar's zone, as the site's own calendar page sends it."""
        return dt.datetime.combine(d, dt.time(), ctx.tz).isoformat()

    ask = json.dumps({"calendarStartDate": day(ctx.today),
                      "calendarEndDate": day(last_day(src, ctx) + dt.timedelta(days=1))})
    data = fetch_json(src, ctx, base + "/MeetingsCalendarView.aspx/GetCalendarMeetings", data=ask)
    if not isinstance(data, dict) or not isinstance(data.get("d"), list):
        raise SourceError("answer has no list of meetings")
    return each_item(src, ctx, data["d"], lambda ev: _escribe_event(src, ctx, base, ev))


# A document title that says that the meeting is off and nothing else. "Public Notice - Cancellation of the
# Tax Sale" or "Minutes of the Meeting - Postponed Items" say nothing about the meeting they belong to.
_MEETING_OFF = re.compile(
    r"(?i)\W*(?:(?:public\s+)?notice\s+of\s+)?(?:the\s+)?(?:"
    r"meeting\s+(?:cancel+ation|cancel+ed|postponed|postponement)|"
    r"(?:cancel+ation|postponement)\s+of\s+(?:the\s+)?meeting|"
    r"(?:cancel+ed|postponed)\s+meeting)(?:\s+notice)?\W*")


def _escribe_event(src, ctx, base, ev):
    """One eSCRIBE meeting. Location holds the room, or the word CANCELLED; Description the lines of
    the place. A town may also only add a document, "Notice of Meeting Cancellation". An end of 23:55 on
    the day of the start is what the system fills in when nobody set one."""
    start, end = (dt.datetime.strptime(ev[k], "%Y/%m/%d %H:%M:%S") if ev.get(k) else None
                  for k in ("StartDate", "EndDate"))
    room = html_to_text(ev.get("Location") or "")
    papers = [str(x.get("Title") or "") for x in ev.get("MeetingDocumentLink") or [] if isinstance(x, dict)]
    status = status_of(ev["MeetingName"], room)
    off = next((x for x in papers if _MEETING_OFF.fullmatch(x)), None)
    if off and status == "CONFIRMED":
        status = "POSTPONED" if "postpone" in off.lower() else "CANCELLED"
    if end and end.date() == start.date() and end.time() == dt.time(23, 55):
        end = None
    lines = [x for x in html_to_text(ev.get("Description") or "").splitlines() if x and not status_from_text(x)]
    if status_from_text(room):
        room = ""
    room = room or (lines[0] if lines else "")
    override = html_to_text(ev.get("TimeOverride") or "")
    ident = str(ev["ID"])
    return event_occs(src, ctx, ident, ev["MeetingName"], start, end, status=status, category=MEETING, venue=room,
                      address=join_place(*[x for x in lines if x != room]),
                      notes=["Time as published: %s." % override.rstrip(".")] if override else [],
                      source_url="%s/Meeting.aspx?Id=%s&lang=English" % (base, urllib.parse.quote(ident, safe="")))


_IQM2_LINK = re.compile(r'''<a\s[^<>"]*"[^<>"]*Detail_Meeting\.aspx\?ID=(\d+)[^<>"]*"\s+title="([^"]*)"''')


def fetch_iqm2(src, ctx):
    """Adapter for IQM2 (Accela Meeting Portal) calendars: the list view of the whole period is one
    page (the sites ask for 60 seconds between requests) -> Occ list."""
    base = "https://%s.iqm2.com/Citizens" % src["client"]
    a, b = ctx.today, last_day(src, ctx)
    url = "%s/Calendar.aspx?From=%d/%d/%d&To=%d/%d/%d&View=List" % (base, a.month, a.day, a.year,
                                                                  b.month, b.day, b.year)
    page = ctx.fetcher.get(url, max_bytes=int(src.get("max_feed_bytes", ICS_MAX_BYTES)))
    if "pnlMeetings" not in page:
        raise SourceError("meeting list layout not recognised (no pnlMeetings) in %s" % url)
    found = dict(_IQM2_LINK.findall(page))               # one id is linked more than once
    return each_item(src, ctx, found.items(), lambda it: _iqm2_event(src, ctx, base, *it))


def _iqm2_event(src, ctx, base, ident, tip):
    """One IQM2 meeting from the tooltip of its link: the date line, "Board:", "Type:", "Status:",
    then the room and the address."""
    lines = [re.sub(r"\s+", " ", x).strip() for x in re.split(r"[\r\n]+", html.unescape(tip))]
    lines = [x for x in lines if x]
    named = dict(m.groups() for m in (re.match(r"(Board|Type|Status): ?(.*)", x) for x in lines[1:]) if m)
    place = [x for x in lines[1:] if not re.match(r"(Board|Type|Status):", x)]
    m = re.search(r"([A-Za-z]+ \d{1,2}, \d{4})", lines[0])
    if not m:
        raise ValueError("meeting without a date: %r" % lines[0][:60])
    day = dt.datetime.strptime(m.group(1).title(), "%B %d, %Y").date()
    at = clock_time(lines[0][m.end():])
    title = named.get("Board") or named.get("Type", "")
    return event_occs(src, ctx, ident, title, dt.datetime.combine(day, at) if at else day,
                      status=status_of(title, named.get("Status"), named.get("Type")), category=MEETING,
                      match=named.get("Type", ""), description=named.get("Type", ""),
                      venue=place[0] if place else "", address=join_place(*place[1:]),
                      source_url="%s/Detail_Meeting.aspx?ID=%s" % (base, ident))


# ----------------------------------------------------------------------------------------------
# libraries, universities, towns: Communico, Localist, BiblioCommons, Revize
def web_link(text, base=""):
    """A link as people type it ("www.example.org/x", "/x") as an http(s) URL; '' when it is none."""
    text = (text or "").strip()
    if base and text.startswith("/"):
        text = urllib.parse.urljoin(base, text)
    elif re.match(r"(?i)[a-z0-9-]+(\.[a-z0-9-]+)*\.[a-z]{2,}(/|$)", text):
        text = "https://" + text
    return safe_url(text)


def day_or_time(text):
    """A date for "2027-01-10", a local date and time for "2027-01-10T14:30", None for nothing."""
    if not text:
        return None
    return dt.date.fromisoformat(text) if len(text) == 10 else local_dt(text)


def names_of(items):
    """The "name" texts of a list of {"name": ...} (anything else is skipped), joined."""
    return ", ".join(str(x["name"]) for x in items or [] if isinstance(x, dict) and x.get("name"))


def fetch_communico(src, ctx):
    """Adapter for Communico library calendars (NAME.libnet.info): one JSON list -> Occ list."""
    base = src["base_url"].rstrip("/")
    days = (last_day(src, ctx, 60) - ctx.today).days + 1
    ask = json.dumps({"private": False, "date": ctx.today.isoformat(), "days": days, "locations": [],
                      "ages": [], "types": []}, separators=(",", ":"))
    data = fetch_json(src, ctx, "%s/eeventcaldata?event_type=0&req=%s" % (base, urllib.parse.quote(ask)))
    if not isinstance(data, list):
        raise SourceError("answer is not a list of events")
    return each_item(src, ctx, data, lambda ev: _communico_event(src, ctx, base, ev))


def _communico_event(src, ctx, base, ev):
    """One Communico event. Seat and waiting-list numbers change all day, so they stay out."""
    if str(ev.get("private_event") or "0") != "0":
        return []
    start, end = (local_dt(ev[k]) if ev.get(k) else None for k in ("event_start", "event_end"))
    if start.time() == dt.time() and (end is None or end.time() >= dt.time(23, 59)):
        start, end = start.date(), end.date() if end else None       # 00:00 to 23:59 = all day
    changed, reason = (html_to_text(str(ev.get(k) or "")) for k in ("changed", "changed_reason"))
    texts = [html_to_text(ev.get(k) or "") for k in ("sub_title", "description", "long_description")]
    ages = ", ".join(x for x in ev.get("agesArray") or [] if x)
    page = ev.get("url") or "%s/event/%s" % (base, ev["id"])
    reg = "1" in (str(ev.get("allow_reg")), str(ev.get("third_party_reg")))
    room = html.unescape(ev.get("venues") or "")
    return event_occs(src, ctx, ev["id"], ev["title"], start, end, match=ages,
                      status=status_of(ev["title"], changed, reason),
                      description="\n\n".join(dict.fromkeys(x for x in texts if x)),
                      category=", ".join(x for x in ev.get("tagsArray") or [] if x),
                      venue=" - ".join(x for x in (html.unescape(ev.get("location") or ""), room) if x),
                      address=src.get("address", ""), source_url=page, ages=ages,
                      registration="See the event page" if reg else "",
                      registration_url=(web_link(ev.get("reg_url"), base) or page) if reg else "",
                      notes=(["Ages: %s." % ages] if ages else []) + (["Changed: %s" % reason] if reason else []))


def fetch_localist(src, ctx):
    """Adapter for the Localist API (universities, city guides), paged -> Occ list."""
    base = src["base_url"].rstrip("/")
    pages, out, total = int(src.get("max_pages", 20)), [], 1
    for page in range(1, pages + 1):
        data = fetch_json(src, ctx, "%s/api/2/events?start=%s&end=%s&pp=100&page=%d" % (
            base, ctx.today, last_day(src, ctx, 60), page))
        if not isinstance(data, dict) or not isinstance(data.get("events"), list):
            raise SourceError("API answer has no 'events' list")
        out += each_item(src, ctx, data["events"], lambda x: _localist_event(src, ctx, x["event"]))
        total = int((data.get("page") or {}).get("total") or 1)
        if page >= total:
            break
    else:
        page_cap(src, ctx, pages)
    return out


def _localist_event(src, ctx, ev):
    """One Localist event with its instances: every day of an event is an instance with its own id."""
    if ev.get("private"):
        return []
    kinds = {k: names_of(v) for k, v in (ev.get("filters") or {}).items() if isinstance(v, list)}
    venue = " - ".join(html.unescape(x) for x in (ev.get("location_name") or ev.get("location"),
                                                  ev.get("room_number")) if x)
    if not venue and ev.get("experience") == "virtual":
        venue = "Online"
    tickets = web_link(ev.get("ticket_url"))
    ages = ", ".join(v for k, v in kinds.items() if "audience" in k)

    def instance(inst):
        """The entry of one day of the event."""
        inst = inst["event_instance"]
        start, end = (dt.datetime.fromisoformat(inst[k]) if inst.get(k) else None for k in ("start", "end"))
        if inst.get("all_day"):
            start, end = start.date(), None
        return event_occs(src, ctx, inst["id"], ev["title"], start, end, match=", ".join(kinds.values()),
                          status=status_of(ev["title"], ev.get("status")), category=kinds.get("event_types", ""),
                          description=html_to_text(ev.get("description") or ""), venue=venue,
                          address=ev.get("address") or "", cost=html_to_text(ev.get("ticket_cost") or "") or
                          ("Free" if ev.get("free") else ""), registration="See the link" if tickets else "",
                          registration_url=tickets, website=web_link(ev.get("url")),
                          source_url=ev.get("localist_url"), ages=ages)

    out = []
    for inst in ev["event_instances"]:
        try:
            out += instance(inst)
        except BAD_ITEM as e:            # the other days of the event are still good
            ctx.items_seen += 1          # the bad day counts as an item of its own
            ctx.parse_errors += 1
            if ctx.log:
                ctx.log("info", "parse_error source=%s error=[%s]" % (src["id"], log_safe(str(e)[:200])))
    return out


def fetch_nps_events(src, ctx):
    """Adapter for the events of the US National Park Service, paged, with the user's own free API key
    -> Occ list."""
    size, pages, last = 50, int(src.get("max_pages", 20)), last_day(src, ctx, 30)      # 50: more is not sent
    key, out, seen, got = read_api_key(src), [], set(), 0
    for page in range(1, pages + 1):
        data = fetch_json(src, ctx, "https://developer.nps.gov/api/v1/events?parkCode=%s&dateStart=%s&dateEnd=%s"
                          "&pageSize=%d&pageNumber=%d" % (",".join(src["park_codes"]), ctx.today, last, size, page),
                          api_key=key)
        items = data.get("data") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise SourceError("API answer has no 'data' list")
        out += each_item(src, ctx, items, lambda ev: _nps_event(src, ctx, last, ev, seen))
        got += len(items)                # counted, not page * size: a page can be smaller than asked for
        try:
            if got >= int(data["total"]) or not items:
                return out
        except BAD_ITEM:
            raise SourceError("API answer has no number of events to page by") from None
    page_cap(src, ctx, pages)
    return out


def _nps_event(src, ctx, last, ev, seen):
    """One park event: an entry for each of its days, and for each time of a day (a tour at 10 and at 2).
    The contact person is not copied."""
    if not re.fullmatch(r"[A-Za-z0-9-]{1,60}", ev["id"]):
        raise ValueError("event id %r" % ev["id"][:60])
    if ev["id"] in seen:                 # the list moved while its pages were read
        return []
    seen.add(ev["id"])

    def yes(name):
        """True for a "true" of the answer, which has its booleans as text."""
        return str(ev.get(name)).lower() == "true"

    def text(name, size=300):
        """A field without its markup, on one line."""
        return re.sub(r"\s+", " ", html_to_text(ev.get(name) or "")).strip()[:size]

    times, sun = {}, ""                  # start -> end; the longer one of two that start together
    for t in [] if yes("isallday") else ev.get("times") or []:
        start, end = clock_time(t.get("timestart")), clock_time(t.get("timeend"))
        if not start and str(t.get("sunrisestart")).lower() == "true":
            sun = "From sunrise" + (" to sunset." if str(t.get("sunsetend")).lower() == "true" else ".")
        if start:
            times[start] = max(filter(None, (times.get(start), end)), key=lambda x: (x < start, x), default=None)
    off = {dt.datetime.strptime(x, "%m/%d/%Y").date() for x in ev.get("cancelleddatelist") or []}
    single = not yes("isrecurring") and ev.get("datestart") == ev.get("dateend")
    page = "https://www.nps.gov/planyourvisit/event-details.htm?id=" + ev["id"]
    park, place, about = text("parkfullname"), text("location"), text("timeinfo")
    book = web_link(ev.get("regresurl")) if yes("isregresrequired") else ""
    notes = [x for x in ("Times: " + about if about else "", sun) if x]
    if not times and not notes and not yes("isallday"):
        notes = ["Time not announced."]
    out = []
    for day in sorted({dt.date.fromisoformat(x) for x in ev["dates"]}):
        if not ctx.today <= day <= last:
            continue
        ident = ev["id"] if single else "%s@%s" % (ev["id"], day.strftime("%Y%m%d"))
        for n, (start, end) in enumerate(sorted(times.items()) or [(None, None)]):
            begin, finish = day, None
            if start:
                begin = dt.datetime.combine(day, start)
                finish = dt.datetime.combine(day, end) if end and end != start else None
                if finish and finish < begin:                      # 9 PM to 12:30 AM
                    finish += dt.timedelta(days=1)
            out += event_occs(
                src, ctx, ident + (start.strftime("-%H%M") if n else ""), ev["title"], begin, finish,
                match=", ".join(ev.get("tags") or []), status="CANCELLED" if day in off else "",
                description=html_to_text(ev.get("description") or ""), category=", ".join(ev.get("types") or []),
                venue=place or park, address=park if place else "", organizer=src.get("organizer") or park,
                cost="Free" if yes("isfree") else text("feeinfo"),
                registration=(text("regresinfo") or "Required") if yes("isregresrequired") else "",
                registration_url=book, website=web_link(ev.get("infourl")), source_url=page,
                notes=list(notes))
    return out


def fetch_bibliocommons(src, ctx):
    """Adapter for BiblioCommons library calendars, paged -> Occ list."""
    url = "https://gateway.bibliocommons.com/v2/libraries/%s/events?page=%%d&limit=50&startDate=%s&endDate=%s" % (
        src["client"], ctx.today, last_day(src, ctx, 30))
    pages, out = int(src.get("max_pages", 20)), []
    for page in range(1, pages + 1):
        data = fetch_json(src, ctx, url % page)
        try:
            ids, known = data["events"]["items"], data["entities"]
            count = int(data["events"]["pagination"]["pages"])
            events = known.get("events") or {}
        except BAD_ITEM:
            raise SourceError("API answer has no list of events") from None
        out += each_item(src, ctx, ids, lambda i: _bibliocommons_event(src, ctx, events[i], known))
        if page >= count:
            break
    else:
        page_cap(src, ctx, pages)
    return out


def _bibliocommons_event(src, ctx, ev, known):
    """One BiblioCommons event; branches, types and audiences are ids that "entities" explains. The
    contact person and the number of free seats are not copied."""
    d = ev["definition"]

    def names(kind, ids):
        """The names behind a list of ids."""
        table = known.get(kind) or {}
        return names_of(table.get(i) for i in ids or [])

    branch = (known.get("locations") or {}).get(d.get("branchLocationId")) or \
        (known.get("places") or {}).get(d.get("nonBranchLocationId")) or {}
    a = branch.get("address") if isinstance(branch.get("address"), dict) else {}
    ages = names("eventAudiences", d.get("audienceIds"))
    page = "https://%s.bibliocommons.com/events/%s" % (src["client"], urllib.parse.quote(ev["id"], safe=""))
    reg = bool((d.get("registrationInfo") or {}).get("provider"))
    return event_occs(src, ctx, ev["id"], d["title"], day_or_time(d["start"]), day_or_time(d.get("end")),
                      match=", ".join(x for x in (ages, names("eventLanguages", d.get("languageIds")),
                                                  names("eventPrograms", [d.get("programId")])) if x),
                      status="CANCELLED" if d.get("isCancelled") else "", category=names("eventTypes", d.get("typeIds")),
                      description=html_to_text(d.get("description") or ""),
                      venue=" - ".join(x for x in (branch.get("name"), d.get("locationDetails")) if x),
                      address=join_place("%s %s" % (a.get("number") or "", a.get("street") or ""), a.get("city"),
                                         "%s %s" % (a.get("state") or "", a.get("zip") or "")),
                      registration="See the event page" if reg else "", registration_url=page if reg else "",
                      source_url=page, ages=ages, notes=["Ages: %s." % ages] if ages else [])


def fetch_revize(src, ctx):
    """Adapter for the calendar of Revize town websites: one JSON list with every event, past ones and
    repeating ones included -> Occ list."""
    base = src["base_url"].rstrip("/")
    data = fetch_json(src, ctx, "%s/_assets_/plugins/revizeCalendar/calendar_data_handler.php?webspace=%s"
                      "&relative_revize_url=//%s&protocol=https:" % (base, src["webspace"],
                                                                     src.get("cms_host", "cms6.revize.com")))
    if not isinstance(data, list):
        raise SourceError("answer is not a list of events")
    return each_item(src, ctx, data, lambda ev: _revize_event(src, ctx, base, ev))


def _revize_event(src, ctx, base, ev):
    """One Revize event; a repeating one goes through the same expansion as an iCalendar series."""
    start, end = (local_dt(ev[k]) if ev.get(k) else None for k in ("start", "end"))
    if ev.get("allDay"):
        start, end = start.date(), end.date() if end else None
    desc = html_to_text(urllib.parse.unquote(ev.get("desc") or ""))
    category, place = ev.get("primary_calendar_name") or "", html_to_text(ev.get("location") or "")
    link, page = web_link(ev.get("url"), base), src.get("website") or base + "/"
    if not ev.get("rrule"):
        return event_occs(src, ctx, ev["id"], ev["title"], start, end, description=desc, category=category,
                          venue=place, website=link, source_url=link or page, page_first=bool(link))

    def value(d):
        """A DTSTART or DTEND value."""
        return [({}, d.strftime("%Y%m%dT%H%M%S" if isinstance(d, dt.datetime) else "%Y%m%d"))]

    vev = {k: [({}, ical_escape(v))] for k, v in (("SUMMARY", ev["title"]), ("DESCRIPTION", desc),
                                                  ("LOCATION", place)) if v}
    vev.update({"DTSTART": value(start), "CATEGORIES": [({}, category)], "URL": [({}, link)]})
    if end and isinstance(end, dt.datetime):
        vev["DTEND"] = value(end)
    for line in ev["rrule"].splitlines():
        name, _, val = line.partition(":")
        if name.strip().upper() in ("RRULE", "RDATE", "EXDATE") and val.strip():
            vev.setdefault(name.strip().upper(), []).append(({}, val.strip()))
    out = _ics_series(dict(src, site_url=page, keep_uids=False, venue="", address=""), ctx, str(ev["id"]), vev, {})
    for o in out:
        o.page_first = bool(link)
    return out


def fetch_recdesk(src, ctx):
    """Adapter for the calendar of RecDesk (town recreation departments) -> Occ list. Taken are the
    programs; the bookings of halls and fields, which can name private people, only when event_types
    asks for their letter, and nothing that is private or belongs to a member."""
    base, last = "https://%s.recdesk.com" % src["client"], last_day(src, ctx, 60)
    ask = {"facilityId": -1, "startDate": "%d/%d/%d" % (ctx.today.month, ctx.today.day, ctx.today.year),
           "endDate": "%d/%d/%d" % (last.month, last.day, last.year), "getChildren": "false",
           "SelectedView": "month", "SelectedMonth": str(ctx.today.month), "SelectedYear": str(ctx.today.year)}
    data = fetch_json(src, ctx, base + "/Community/Calendar/GetCalendarItems", data=json.dumps(ask))
    items = data.get("Events") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise SourceError("answer has no list of events")
    kinds, other = src.get("event_types", ["P"]), {}

    def parse(ev):
        """One item, or nothing for a kind that is not wanted."""
        kind = str(ev["EventType"])
        if kind not in kinds or ev.get("IsPrivate") or ev.get("MemberId") or ev.get("MemberName"):
            other[kind] = other.get(kind, 0) + 1
            return []
        return _recdesk_event(src, ctx, base, ev)

    out = each_item(src, ctx, items, parse)
    if other and ctx.log:
        ctx.log("info", "recdesk_skipped source=%s types=[%s] (event_types; private ones never)" % (
            src["id"], " ".join("%s:%d" % x for x in sorted(other.items()))))
    return out


def _recdesk_event(src, ctx, base, ev):
    """One RecDesk item: the town's own clock time with a Z behind it, the facility also in the title."""
    place = str(ev.get("FacilityName") or "")
    title = str(ev["EventName"]).removesuffix("(%s)" % place).strip()
    start, end = local_dt(ev["StartTimeISO8601"]), local_dt(ev["EndTimeISO8601"]) if ev.get("EndTimeISO8601") else None
    if ev.get("AllDay"):
        start, end = start.date(), end.date() if end else None
    elif end and end <= start:
        end = None
    page = base + "/Community/" + ("Program/Detail?programId=%d" % int(ev["EventId"]) if ev["EventType"] == "P" else "Calendar")
    return event_occs(src, ctx, "%s-%s-%s" % (ev["EventType"], ev["EventId"], ev["EventScheduleId"]), title, start, end,
                      description=html_to_text(ev.get("Description") or ""), category="Recreation",
                      venue="" if place.startswith("-None") else place, source_url=page,
                      page_first=ev["EventType"] == "P")


def fetch_libcal(src, ctx):
    """Adapter for LibCal (Springshare) library calendars: the list of coming events that the calendar
    page itself loads, paged and in the order of time -> Occ list."""
    size, pages, last, out = 48, int(src.get("max_pages", 20)), last_day(src, ctx, 60), []
    for page in range(1, pages + 1):
        data = fetch_json(src, ctx, "%s/ajax/calendar/list?c=%d&date=0000-00-00&perpage=%d&page=%d" % (
            src["base_url"].rstrip("/"), src.get("calendar_id", -1), size, page))
        items = data.get("results") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise SourceError("answer has no list of events")
        out += each_item(src, ctx, items, lambda ev: _libcal_event(src, ctx, last, ev))
        try:
            if page * size >= int(data["total_results"]) or not items or local_dt(items[-1]["startdt"]).date() > last:
                return out
        except BAD_ITEM:
            raise SourceError("answer has no number or date to page by") from None
    page_cap(src, ctx, pages)
    return out


def _libcal_event(src, ctx, last, ev):
    """One LibCal event. The staff member in charge and the number of free seats are not copied."""
    start, end = local_dt(ev["startdt"]), local_dt(ev["enddt"]) if ev.get("enddt") else None
    if start.date() > last:
        return []
    if ev.get("all_day"):                # the end is 23:59:59 of the last day
        start, end = start.date(), end.date() if end else None
    elif end and end <= start:
        end = None
    ages = names_of(ev.get("audiences"))
    campus, room = str(ev.get("campus") or ""), str(ev.get("location") or "")
    place = room if room.startswith(campus) else " - ".join(x for x in (campus, room) if x)
    return event_occs(src, ctx, ev["id"], ev["title"], start, end, match=", ".join(x for x in (ages, ev.get("calendar")) if x),
                      description=html_to_text(ev.get("description") or ""), category=ev.get("categories") or "",
                      venue=place or ("Online" if ev.get("online_event") else ""), source_url=web_link(ev.get("url"), src["base_url"]),
                      ages=ages, notes=["For: " + ages] if ages else [])


_MONTH_PATHS = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november",
                "december")


def fetch_assabet(src, ctx):
    """Adapter for library calendars by Assabet Interactive: one page per month with schema.org data;
    the clock time stands in doorTime and duration -> Occ list."""
    out, seen, last = [], set(), last_day(src, ctx, 60)
    y, m = ctx.today.year, ctx.today.month
    while (y, m) <= (last.year, last.month):
        url = "https://%s.assabetinteractive.com/calendar/%d-%s/" % (src["client"], y, _MONTH_PATHS[m - 1])
        page = ctx.fetcher.get(url, max_age=3 * 3600, max_bytes=int(src.get("max_feed_bytes", ICS_MAX_BYTES)))
        evs = page_jsonld(page, LISTING_KEYS)
        ctx.items_seen += len(evs)
        if not evs:
            # the page of this month that lists nothing but closing days: no events yet; else who knows
            if not re.search(r"""<body\b[^<>]*\bmonth-%s\b[^<>]*\byear-%d\b""" % (_MONTH_PATHS[m - 1], y), page) or \
                    re.search(r"\blisting-event event (?!branch-closed)", page):
                ctx.unread += 1
            if ctx.log:
                ctx.log("info", "no_event_data source=%s url=%s" % (src["id"], url))
        out += _page_occs(src, ctx, url, [_assabet_times(ev) for ev in evs], seen, 2000)
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return [o for o in out if o.day <= last]


def _assabet_times(ev):
    """The event with its times in startDate and endDate; unchanged when it has none."""
    ev = dict(ev, name=html.unescape(str(ev.get("name") or "")), description=html.unescape(str(ev.get("description") or "")))
    door = re.fullmatch(r"(\d\d:\d\d)(:\d\d)?", str(ev.get("doorTime") or ""))
    if door and re.fullmatch(r"\d{4}-\d\d-\d\d", str(ev.get("startDate"))):
        ev["startDate"] = "%sT%s:00" % (ev["startDate"], door[1])
        length = re.fullmatch(r"PT(\d{1,6})S", str(ev.get("duration")))
        end = local_dt(ev["startDate"]) + dt.timedelta(seconds=int(length[1])) if length and int(length[1]) else None
        ev["endDate"] = end.isoformat() if end else None
    return ev


APPTEGY_API = "https://thrillshare-cmsv2.services.thrillshare.com/api/v4/o/%d/cms/events?page_no=%d"


def fetch_apptegy(src, ctx):
    """Adapter for school websites by Apptegy: the coming events, paged and in the order of time; each
    date of a repeating event is an item of its own -> Occ list."""
    pages, last, out = int(src.get("max_pages", 20)), last_day(src, ctx, 120), []
    for page in range(1, pages + 1):
        data = fetch_json(src, ctx, APPTEGY_API % (src["organization"], page))
        try:
            items, more = data["events"], (data["meta"]["links"] or {}).get("next")
            out += each_item(src, ctx, items, lambda ev: _apptegy_event(src, ctx, last, ev))
            if not (more and items) or local_dt(items[-1]["start_at"]).date() > last:
                return out
        except BAD_ITEM:
            raise SourceError("API answer has no list of events") from None
    page_cap(src, ctx, pages)
    return out


def _apptegy_event(src, ctx, last, ev):
    """One Apptegy event. The times carry the school's own offset, so a school in another zone than the
    calendar's is converted; times_are_local takes the clock time as it stands."""
    read = local_dt if src.get("times_are_local", False) else dt.datetime.fromisoformat
    start, end = read(ev["start_at"]), read(ev["end_at"]) if ev.get("end_at") else None
    if start.date() > last:
        return []
    if ev.get("all_day"):
        start, end = start.date(), end.date() if end else None
    elif end and end <= start:
        end = None
    venue, address = ev.get("venue") or "", join_place(ev.get("address"), ev.get("city_state"), ev.get("zip"))
    schools = ", ".join(x for x in ev.get("filter_name") or [] if isinstance(x, str))
    return event_occs(src, ctx, ev["id"], ev["title"], start, end, match=schools, category="School",
                      description=html_to_text(ev.get("description") or ""), venue="" if venue == address else venue,
                      address=address)


# ----------------------------------------------------------------------------------------------
# professional sports: the leagues' own schedule services
def game_title(src, away, home, final=False):
    """"Away at Home", with the score of a finished game when show_scores is set; a side is
    (name, score or None)."""
    title = "%s at %s" % (away[0], home[0])
    if final and src.get("show_scores", False) and None not in (away[1], home[1]):
        title += " (%s-%s)" % (away[1], home[1])
    return title


def fetch_mlb_schedule(src, ctx):
    """Adapter for one team's games from the MLB schedule service, one request -> Occ list. A
    postponed game is listed on its old and on its new day with one id: the new day counts."""
    data = fetch_json(src, ctx, "https://statsapi.mlb.com/api/v1/schedule?sportId=1&teamId=%d&startDate=%s"
                      "&endDate=%s" % (src["team"], ctx.today, last_day(src, ctx)))
    if not isinstance(data, dict) or not isinstance(data.get("dates"), list):
        raise SourceError("answer has no list of dates")
    games = {}
    for n, g in enumerate(g for day in data["dates"] for g in day.get("games") or []):
        ident = g.get("gamePk") or "no id, item %d" % n
        if ident not in games or (games[ident].get("status") or {}).get("detailedState") == "Postponed":
            games[ident] = g
    return each_item(src, ctx, games.values(), lambda g: _mlb_game(src, ctx, g))


def _mlb_game(src, ctx, g):
    """One MLB game; without a set time it is an all-day entry on its official day."""
    state = g["status"]
    away, home = ((g["teams"][k]["team"]["name"], g["teams"][k].get("score")) for k in ("away", "home"))
    if state.get("startTimeTBD"):
        start = dt.date.fromisoformat(g["officialDate"])
    else:
        start = dt.datetime.fromisoformat(g["gameDate"])
    notes = ["Time not announced."] if state.get("startTimeTBD") else []
    if g.get("doubleHeader", "N") != "N":
        notes.append("Doubleheader, game %s." % g.get("gameNumber"))
    if g.get("ifNecessary") == "Y":
        notes.append("Only if necessary.")
    return event_occs(src, ctx, g["gamePk"], game_title(src, away, home, state.get("abstractGameState") == "Final"),
                      start, status=status_of("", state.get("detailedState")),
                      category=join_place("Baseball", g.get("seriesDescription")), notes=notes,
                      description=g.get("description") or "", venue=(g.get("venue") or {}).get("name") or "",
                      source_url="https://www.mlb.com/gameday/%d" % g["gamePk"])


NHL_KINDS = {1: "Preseason", 2: "Regular Season", 3: "Playoffs"}
NHL_STATES = {"PPD": "POSTPONED", "CNCL": "CANCELLED"}
NHL_GAME_MINUTES = 150                    # the league gives no end time; about a game without overtime, breaks included


def fetch_nhl_schedule(src, ctx):
    """Adapter for one team's season from the NHL schedule service, one request -> Occ list."""
    data = fetch_json(src, ctx, "https://api-web.nhle.com/v1/club-schedule-season/%s/now" % src["team"].upper())
    if not isinstance(data, dict) or not isinstance(data.get("games"), list):
        raise SourceError("answer has no list of games")
    return each_item(src, ctx, data["games"], lambda g: _nhl_game(src, ctx, g))


def _nhl_game(src, ctx, g):
    """One NHL game; without a set time it is an all-day entry."""
    def side(team):
        """(full name, score) of a team."""
        return "%s %s" % (team["placeName"]["default"], team["commonName"]["default"]), team.get("score")

    state = g.get("gameScheduleState") or "OK"
    tv = join_place(*(x.get("network") for x in g.get("tvBroadcasts") or []))
    start = dt.date.fromisoformat(g["gameDate"]) if state == "TBD" else dt.datetime.fromisoformat(g["startTimeUTC"])
    page = "https://www.nhl.com%s" % g["gameCenterLink"] if str(g.get("gameCenterLink")).startswith("/") else ""
    return event_occs(src, ctx, g["id"], game_title(src, side(g["awayTeam"]), side(g["homeTeam"]),
                                                    g.get("gameState") in ("OFF", "FINAL")),
                      start, status=NHL_STATES.get(state, "CONFIRMED"), usual_minutes=NHL_GAME_MINUTES,
                      category=join_place("Ice hockey", NHL_KINDS.get(g.get("gameType"))),
                      notes=(["Time not announced."] if state == "TBD" else []) + (["TV: %s" % tv] if tv else []),
                      venue=(g.get("venue") or {}).get("default") or "", page_first=bool(page),
                      source_url=page or "https://www.nhl.com/schedule")


# ----------------------------------------------------------------------------------------------
# general types: any JSON list (field names in the config), RSS and Atom feeds of events
_MONTHS = {m: i + 1 for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split())}
_TEXT_DATE = re.compile(r"""(?ix)\b(?:
    (?P<mon>jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]{0,6}\.?\s+(?P<d1>\d{1,2})(?:st|nd|rd|th)?,?\s+(?P<y1>\d{4})
  | (?P<d2>\d{1,2})(?:st|nd|rd|th)?\s+(?P<mon2>jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]{0,6}\.?,?\s+(?P<y2>\d{4})
  | (?P<y3>\d{4})[-/](?P<m3>\d\d)[-/](?P<d3>\d\d)
  | (?P<m4>\d{1,2})/(?P<d4>\d{1,2})/(?P<y4>\d{4}) )\b""")
# A date of mail and RSS (RFC 822 and 850, asctime): 24-hour clock. The reader of such dates takes
# many other texts too and drops their AM or PM, so it only gets texts of exactly these forms.
_MAIL_DATE = re.compile(r"""(?ix)
    (?:[a-z]{3,9},?\s*)?\d{1,2}[\ -](?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]{0,6}[\ -]\d{2,4}
      \s+\d{1,2}:\d\d(?::\d\d)?(?:\s*(?:[+-]\d\d:?\d\d|(?![ap]\.?m\b)[a-z]{1,5}(?:[+-]\d{4})?))?(?:\s*\([^()]*\))?
  | [a-z]{3}\s+[a-z]{3}\s+\d{1,2}\s+\d\d:\d\d(?::\d\d)?\s+\d{4}""")
_TEXT_TIME = re.compile(r"(?i)(?<![\d:/$.])(\d{1,2})(?::(\d\d))?(?::\d\d)?\s*(?:([ap])\.?m\b\.?)?(?![\d:/%])")
_TO = r"(?:-|\u2013|\u2014|to|thru|through|until)"
_TEXT_RANGE = re.compile(r"(?i)[\s,]*%s\s*(?:(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*,?\s*)?" % _TO)


def _found_date(m, day_first):
    """The date of a _TEXT_DATE match (ValueError when there is no such day)."""
    if m["y1"] or m["y2"]:
        return dt.date(int(m["y1"] or m["y2"]), _MONTHS[(m["mon"] or m["mon2"]).lower()], int(m["d1"] or m["d2"]))
    if m["y3"]:
        return dt.date(int(m["y3"]), int(m["m3"]), int(m["d3"]))
    a, b = int(m["m4"]), int(m["d4"])
    return dt.date(int(m["y4"]), b if day_first else a, a if day_first else b)


def text_times(text):
    """(start, end), dt.time or None: the first clock time or range of a text ("10 am - 5 pm",
    "1 - 2 pm", "19:30"). A bare number counts only as the start of a range that ends with am or pm."""
    def at(m, half):
        """The time of a match; half: 'a', 'p' or None (24 hours)."""
        h = int(m[1])
        return _hm(h, int(m[2] or 0), half) if half else dt.time(h, int(m[2] or 0))

    text = re.sub(r"(?i)\bnoon\b", "12 pm", re.sub(r"(?i)\bmidnight\b", "12 am", text))
    for a in _TEXT_TIME.finditer(text):
        to = _TEXT_RANGE.match(text, a.end())
        b = _TEXT_TIME.match(text, to.end()) if to else None
        if a[3] or a[2] or (b and b[3]):
            break
    else:
        return None, None
    half = (a[3] or (b[3] if b else None) or "").lower()
    start = at(a, half)
    if not b or not (b[3] or b[2]):
        return start, None
    end = at(b, (b[3] or "").lower())
    if b[3] and not a[3] and start > end and half == "p":      # "11 - 1 pm" starts in the morning
        start = at(a, "a")
    return start, end


def text_when(text, day_first=False):
    """(start, end) of a text such as "Thursday, December 24, 2026, 10 am - 5 pm" or "Jan 5, 2027 -
    Jan 7, 2027". Dates without a time are dates. The year must be there: it is never guessed.
    (None, None) for "ongoing through <date>", ValueError without a date."""
    text = re.sub(r"\s+", " ", html.unescape(text or "")).strip()[:300]
    a = _TEXT_DATE.search(text)
    if not a:
        raise ValueError("no date with a year in the text")
    if re.search(r"(?i)\b(?:through|until|thru)\s+(?:[a-z]+,?\s+)?$", text[:a.start()]):
        return None, None
    day, rest, last = _found_date(a, day_first), text[a.end():], None
    b = _TEXT_DATE.search(rest)
    if b:
        gap, after = rest[:b.start()], rest[b.end():]
        if re.search(r"(?i)%s\s*(?:[a-z]{3,9},?\s*)?$" % _TO, gap) and len(gap) <= 40:
            last, rest = _found_date(b, day_first), after
            start, end = text_times(gap)[0], text_times(after)[0]
            return (dt.datetime.combine(day, start), dt.datetime.combine(last, end) if end else None) \
                if start else (day, last)
        rest = gap
    start, end = text_times(rest[:60])                    # further on is the text of the event
    if not start:
        return day, None
    end = dt.datetime.combine(day, end) if end else None
    start = dt.datetime.combine(day, start)
    return start, end + dt.timedelta(days=1) if end and end < start else end


def any_when(value, src):
    """(start, end) of a value from a feed: ISO text, seconds or milliseconds since 1970, the date
    form of mail and RSS, or a readable text. times_are_local drops a time zone that is wrong."""
    end = None
    text = str(value or "").strip()
    if re.fullmatch(r"(?:\d{10}|\d{13})(?:\.\d+)?", text):      # any day since 2001; 202701051900 is neither
        start = dt.datetime.fromtimestamp(float(text) / (1000 if float(text) >= 1e11 else 1), dt.timezone.utc)
    else:
        try:
            start = dt.date.fromisoformat(text) if len(text) in (8, 10) else dt.datetime.fromisoformat(text)
        except ValueError:
            try:
                if not _MAIL_DATE.fullmatch(text):
                    raise ValueError
                start = email.utils.parsedate_to_datetime(text)
            except (ValueError, TypeError, IndexError):
                start, end = text_when(text, src.get("day_first", False))
    if src.get("times_are_local", False) and isinstance(start, dt.datetime):
        start = start.replace(tzinfo=None)
    return start, end


def whole_days(start, end, tz):
    """A start at midnight without an end or with an end at midnight or 23:59 means "all day": the
    dates instead. An end at midnight is the end of the day before."""
    if not isinstance(start, dt.datetime):
        return start, end.date() if isinstance(end, dt.datetime) else end
    if end is not None and not isinstance(end, dt.datetime):
        return start, None
    a, b = (x.astimezone(tz) if x and x.tzinfo else x for x in (start, end))
    if a.time() != dt.time() or b and b.time() != dt.time() and b.time() < dt.time(23, 59):
        return start, end
    if b and b.time() == dt.time() and b.date() > a.date():
        b -= dt.timedelta(days=1)
    return a.date(), b.date() if b else None


def unique_keys(src, ctx, occs):
    """The entries without those that repeat a key; the log says so, because the ids are not unique."""
    out, seen = [], set()
    for o in occs:
        if o.key not in seen:
            seen.add(o.key)
            out.append(o)
    if len(out) < len(occs) and ctx.log:
        ctx.log("warn", "duplicate_ids source=%s left_out=%d (several events with one id)"
                % (src["id"], len(occs) - len(out)))
    return out


JSON_FIELDS = ("id", "title", "start", "end", "all_day", "venue", "address", "description", "category", "url",
               "status", "cancelled", "cost", "organizer", "registration_url", "ages")


def json_path(value, path):
    """The value at a dotted path ("attributes.NAME", "places.0.name"; "" = the value itself), None
    when it is not there."""
    for part in path.split(".") if path else []:
        if isinstance(value, dict):
            value = value.get(part)
        elif isinstance(value, list) and part.isdigit() and int(part) < len(value):
            value = value[int(part)]
        else:
            return None
    return value


def json_text(value):
    """A JSON value as text: lists joined, objects by their name or title."""
    if isinstance(value, list):
        return ", ".join(x for x in map(json_text, value) if x)
    if isinstance(value, dict):
        return json_text(value.get("name") or value.get("title") or value.get("label"))
    return "" if value is None or isinstance(value, bool) else str(value)


def is_yes(value):
    """Whether a JSON value says yes; the texts "false", "no", "n", "0" do not."""
    return bool(value) and str(value).strip().lower() not in ("", "false", "no", "n", "0", "none", "null")


def fill_dates(url, today="2000-01-01", horizon="2000-01-01"):
    """The URL of a json_feed with {today} and {horizon} replaced."""
    return url.replace("{today}", str(today)).replace("{horizon}", str(horizon))


def fetch_json_feed(src, ctx):
    """Adapter for any JSON answer that holds a list of events: the config names the fields. {today}
    and {horizon} in the URL become dates (YYYY-MM-DD) -> Occ list."""
    url = fill_dates(src["feed_url"], ctx.today, last_day(src, ctx))
    items = json_path(fetch_json(src, ctx, url), src.get("items", ""))
    if isinstance(items, dict) and src.get("items"):
        items = list(items.values())
    if not isinstance(items, list):
        raise SourceError("no list of events at items = %r" % src.get("items", ""))
    return unique_keys(src, ctx, each_item(src, ctx, items, lambda it: _json_event(src, ctx, url, it)))


def _json_event(src, ctx, url, item):
    """One event of a json_feed. A field is one path or a list of paths: texts are joined, for start
    and end the second one is the clock time."""
    def raw(name):
        """The values of a field, one per path."""
        paths = src["fields"].get(name) or []
        return [json_path(item, p) for p in ([paths] if isinstance(paths, str) else paths)]

    def text(name, sep=", "):
        """The joined plain text of a field."""
        return sep.join(dict.fromkeys(x for x in (html_to_text(json_text(v)) for v in raw(name)) if x))

    def when(name):
        """(start, end) of a date field."""
        vals = raw(name)
        if not vals or vals[0] in (None, ""):
            return None, None
        first, last = any_when(vals[0], src)
        if len(vals) > 1:
            clock = text_times(json_text(vals[1]))[0]
            day = first.date() if isinstance(first, dt.datetime) else first
            return (dt.datetime.combine(day, clock) if clock else day), None
        return first, last

    (start, end), (stop, _none) = when("start"), when("end")
    if start is None:
        if raw("start")[0] in (None, ""):
            raise ValueError("event without a start")
        return []                                       # "ongoing through ..."
    start, end = whole_days(start, stop or end, ctx.tz)
    if any(map(is_yes, raw("all_day"))) and isinstance(start, dt.datetime):
        start, end = start.date(), end.date() if end else None
    title, link = text("title"), urllib.parse.urljoin(url, json_text((raw("url") or [""])[0]).strip())
    ident = "/".join(json_text(v) for v in raw("id")) or "%s@%s" % (_slug(title), start.isoformat())
    if not ident.strip("/"):
        raise ValueError("event without an id")
    book = web_link(json_text((raw("registration_url") or [""])[0]), url)
    return event_occs(src, ctx, ident, title, start, end, description=text("description", "\n\n"),
                      status="CANCELLED" if any(map(is_yes, raw("cancelled"))) else status_of(title, text("status")),
                      category=text("category"), venue=text("venue"), address=text("address"), cost=text("cost"),
                      organizer=text("organizer"), registration="See the link" if book else "", registration_url=book,
                      ages=text("ages"), notes=["Ages: %s." % text("ages")] if text("ages") else [],
                      source_url=(link if link != url else "") or src.get("site_url", ""))


_RSS_START = ("startdate", "dtstart", "start", "start_date", "eventdate", "eventdates", "event_date", "when")
_RSS_END = ("enddate", "dtend", "end", "end_date")
_RSS_PLACE = ("location", "venue", "where", "event_location", "place")


def _rss_fields(item):
    """The texts of a feed item by lower-case name without its name space, the first of each; a link
    in an attribute (Atom) counts as the text."""
    out, cats = {}, []
    for el in item:
        name = el.tag.rsplit("}", 1)[-1].lower() if isinstance(el.tag, str) else ""
        text = "".join(el.itertext()).strip() or (el.get("href") or el.get("startTime") or el.get("term") or "").strip()
        if name == "category" and text:
            cats.append(text)
        elif name == "link" and el.get("rel", "alternate") != "alternate":
            continue
        elif text:
            out.setdefault(name, text)
    out["category"] = ", ".join(c for c in dict.fromkeys(cats) if not _TEXT_DATE.search(c))
    return out


def rss_items(text):
    """The items of an RSS or Atom feed as field tables; SourceError when it is no feed."""
    root = parse_xml(text.lstrip("\ufeff \r\n\t"), "feed")
    if root.tag.rsplit("}", 1)[-1].lower() not in ("rss", "feed", "rdf"):
        raise SourceError("answer is no RSS or Atom feed")
    return [_rss_fields(x) for x in root.iter() if isinstance(x.tag, str) and x.tag.rsplit("}", 1)[-1] in ("item", "entry")]


def fetch_rss_feed(src, ctx):
    """Adapter for RSS and Atom feeds whose items are events. The day of the event comes from a field
    of its own; date_from names another place, because the publishing date of a feed item is normally
    not the day of the event -> Occ list."""
    items = rss_items(ctx.fetcher.get(src["feed_url"], max_bytes=int(src.get("max_feed_bytes", ICS_MAX_BYTES))))
    if items and not src.get("date_from") and not any(k in it for it in items for k in _RSS_START):
        raise SourceError("no item has a field with the day of the event; set date_from "
                          "(docs/sources.md, \"Feeds and open data\")")
    counts = collections.Counter(_rss_ident(it) for it in items)
    shared = {i for i, n in counts.items() if n > 1}
    return unique_keys(src, ctx, each_item(src, ctx, items, lambda it: _rss_event(src, ctx, it, shared)))


def _rss_ident(it):
    """The guid of a feed item, else its link; '' when it has neither."""
    link, guid = it.get("link", ""), it.get("guid") or it.get("id") or ""
    if link and guid.startswith(link + "/"):                         # CivicPlus: link + time of the last edit
        guid = ""
    return guid or link


def _rss_event(src, ctx, it, shared):
    """One event of an RSS or Atom feed."""
    def first_of(names):
        """The first of these fields the item has; ValueError without one."""
        for k in names:
            if k in it:
                return it[k]
        raise ValueError("item without a date field")

    where, title = src.get("date_from", ""), html_to_text(it.get("title", ""))
    body = html_to_text(it.get("description") or it.get("summary") or it.get("encoded") or it.get("content") or "")
    end = None
    if where in ("title", "description"):
        start, end = text_when(title if where == "title" else body, src.get("day_first", False))
    elif where == "published":
        start, end = any_when(first_of(("date", "pubdate", "published", "updated")), src)
    else:
        start, end = any_when(first_of([where.lower()] if where else _RSS_START), src)
        # a day and its times as separate fields (CivicPlus: EventDates, EventTimes)
        clock = text_times(it.get("eventtimes") or " - ".join(it[k] for k in ("starttime", "endtime") if k in it))
        if clock[0] and start and not isinstance(start, dt.datetime) and end is None:
            start, end = (dt.datetime.combine(start, c) if c else None for c in clock)
    if start is None:
        return []                                                    # "ongoing through ..."
    if not where:
        stop = next((it[k] for k in _RSS_END if k in it), None)
        end = any_when(stop, src)[0] if stop else end
    start, end = whole_days(start, end, ctx.tz)
    lead = _TEXT_DATE.match(title)                                   # "Dec 24, 2026: Concert"
    if lead and re.match(r"\s*[:|\u2013-]\s*\S", title[lead.end():]):
        title = title[lead.end():].lstrip(" :|\u2013-")
    place = html_to_text(next((it[k] for k in _RSS_PLACE if k in it), ""))
    if body.startswith("Event date:"):                               # CivicPlus: date, time, place, text in one field
        head, _sep, body = body.partition("Description:")
        place = join_place(*head.partition("Location:")[2].splitlines()) or place
    link, ident = it.get("link", ""), _rss_ident(it)
    if not ident or ident in shared:                                 # many feeds link every item to one page
        ident = "%s@%s" % (_slug(title), start.isoformat())
    return event_occs(src, ctx, ident, title, start, end,
                      description=body.strip(), category=it["category"], venue=place,
                      source_url=safe_url(link) or src.get("site_url", ""))


def check_general(s):
    """ValueError when the own keys of a json_feed or rss_feed source are wrong."""
    where = "source %r: " % s["id"]
    if s["type"] == "rss_feed" and not isinstance(s.get("date_from", ""), str):
        raise ValueError(where + "date_from must be a text")
    if s["type"] != "json_feed":
        return
    f = s["fields"]
    if not isinstance(f, dict) or not {"title", "start"} <= set(f):
        raise ValueError(where + "fields must be a table with at least title and start")
    if set(f) - set(JSON_FIELDS):
        raise ValueError(where + "unknown field %s (known: %s)" % (", ".join(sorted(set(f) - set(JSON_FIELDS))),
                                                                   ", ".join(JSON_FIELDS)))
    if not all(isinstance(v, str) and v or isinstance(v, list) and v and all(isinstance(x, str) and x for x in v)
               for v in f.values()):
        raise ValueError(where + "a field is a path or a list of paths")
    if not isinstance(s.get("items", ""), str):
        raise ValueError(where + "items must be a path")


# ----------------------------------------------------------------------------------------------
# OParl (councils in Germany), BoardBook (school boards), MyRec (town recreation), Mobilize
_SITZUNG = re.compile(r"(?i)(?:\d+\. *)?(?:(?:\u00f6ffentliche|nicht\u00f6ffentliche|ordentliche|au\u00dferordentliche|gemeinsame) +)*"
                      r"\w*sitzung(?= *$| *[|(,:]| - | wurde\b| entf| f\u00e4llt\b)")


def _oparl_url(url, base):
    """A link of an OParl answer, to be asked in turn: on the same host, https when the first address was,
    and with the "+" of a time zone escaped (else a server reads a blank and forgets the filter)."""
    p = urllib.parse.urlsplit(same_host(str(url), base))
    return urllib.parse.urlunsplit((urllib.parse.urlsplit(base).scheme, p.netloc, p.path, p.query.replace("+", "%2B"), ""))


def fetch_oparl(src, ctx):
    """Adapter for OParl 1.0 and 1.1, the open standard of council information systems in Germany: system ->
    body (a town) -> its meetings that were changed in the last changed_months, paged -> Occ list."""
    base, day = src["system_url"], 86400
    system = fetch_json(src, ctx, base, max_age=day)
    if not isinstance(system, dict) or not system.get("body"):
        raise SourceError("answer is no OParl system (no 'body')")
    found = fetch_json(src, ctx, _oparl_url(system["body"], base), max_age=day)
    bodies = [b for b in (found.get("data") if isinstance(found, dict) else None) or [] if isinstance(b, dict) and b.get("meeting")]
    want = str(src.get("body", "")).casefold()
    take = [b for b in bodies if not want or want in (str(b.get(k, "")).casefold() for k in ("name", "shortName", "id"))]
    if len(take) != 1:
        raise SourceError("set body to one of the towns of this server: %s" % log_safe(
            ", ".join(str(b.get("name")) for b in bodies)[:600]))
    ctx.recent = True
    back = ctx.today.year * 12 + ctx.today.month - 1 - int(src.get("changed_months", 12))
    url = _oparl_url(take[0]["meeting"], base)
    url += "%smodified_since=%04d-%02d-01T00:00:00%%2B00:00" % ("&" if "?" in url else "?", back // 12, back % 12 + 1)
    pages, items, names = int(src.get("max_pages", 200)), {}, {}
    for _n in range(pages):
        data = fetch_json(src, ctx, url, max_age=int(src.get("page_max_age_hours", 12)) * 3600)
        if not isinstance(data, dict) or not isinstance(data.get("data"), list):
            raise SourceError("answer has no list of meetings")
        items.update((str(m.get("id") if isinstance(m, dict) else m), m) for m in data["data"])
        after = (data.get("links") or {}).get("next")
        if not after or _oparl_url(after, base) == url:
            break
        url = _oparl_url(after, base)
    else:
        page_cap(src, ctx, pages)

    def committee(link):
        """The name of the committee behind a link ('' when it cannot be read)."""
        if link not in names:
            text, _err = page_or_copy(src, ctx, _oparl_url(link, base), counts=False, max_age=14 * day)      # well before prune
            try:
                names[link] = clean_title(json.loads(text or "{}").get("name"))
            except BAD_ITEM:
                names[link] = ""
        return names[link]

    site = take[0].get("website") or system.get("website") or ""
    return each_item(src, ctx, items.values(), lambda m: _oparl_meeting(src, ctx, clean_title(take[0].get("name")), site, committee, m))


def _oparl_meeting(src, ctx, town, site, committee, m):
    """One OParl meeting. Some towns call every meeting "Sitzung": those get the name of the committee."""
    if m.get("deleted") or not m.get("start"):
        return []
    start, end = (dt.datetime.fromisoformat(m[k]) if m.get(k) else None for k in ("start", "end"))
    if start.time() == dt.time():
        start, end = start.date(), None
    elif end and end <= start:           # "until 00:00" = not known
        end = None
    day = start.astimezone(ctx.tz).date() if isinstance(start, dt.datetime) and start.tzinfo else start
    if not ctx.today <= (day.date() if isinstance(day, dt.datetime) else day) <= ctx.horizon:
        return []                        # before a committee is asked for
    name = clean_title(m.get("name")).split(" | ")[0].strip()
    title = name
    if not name or _SITZUNG.match(name):
        who = ", ".join(x for x in map(committee, [x for x in m.get("organization") or [] if isinstance(x, str)][:5]) if x) or \
            "%s: Sitzung" % town         # a committee that is not public
        title = who + (" (%s)" % name if name.lower() not in ("", "sitzung") else "")
    said = "%s %s" % (m.get("name") or "", m.get("meetingState") or "")
    status = "CANCELLED" if m.get("cancelled") is True or re.search(r"(?i)\babgesagt\b|\bentf\u00e4llt\b|\bf\u00e4llt aus\b", said) else \
        "POSTPONED" if re.search(r"(?i)\bverschoben\b", said) else ""
    loc = m.get("location") if isinstance(m.get("location"), dict) else {}
    return event_occs(src, ctx, m["id"], title, start, end, status=status, category=MEETING,
                      venue=loc.get("room") or loc.get("description") or "",
                      address=join_place(loc.get("streetAddress"), "%s %s" % (loc.get("postalCode") or "", loc.get("locality") or "")),
                      source_url=safe_url(str(site)) or m["id"], page_first=False)


_BOARD_WHEN = re.compile(r"([A-Z][a-z]+ \d{1,2}, \d{4})(?: (?:at )?(\d{1,2}:\d\d [AP]M))?(?: [^-]{1,100})? - (.+)")


def fetch_boardbook(src, ctx):
    """Adapter for BoardBook Premier (school boards): the public page of an organization, one table with
    all its meetings -> Occ list."""
    url = "https://meetings.boardbook.org/Public/Organization/%d" % src["organization"]
    page = ctx.fetcher.get(url, max_bytes=int(src.get("max_feed_bytes", ICS_MAX_BYTES)))
    title = re.search(r"<title>([^<]{1,300})", page)
    name = re.fullmatch(r"(.+?)(?: Public View)? ?- ?BoardBook.*", clean_title(title[1]) if title else "")
    if "Meeting Location" not in page or not name:
        raise SourceError("meeting list layout not recognised in %s (is the number of the organization right?)" % url)
    who = clean_title(name[1])

    def parse(row):
        """One row: the date and the title, the kind, the place, the link of the agenda."""
        cells = [html_to_text(x) for x in _between(row, "<div", "</div>")]
        m = next((m for m in (_BOARD_WHEN.search(re.sub(r"\s+", " ", x)) for x in cells) if m), None)
        ident = re.search(r"[?&;]meeting=(\d+)", row) or re.search(r"location\d+-(\d+)-", row)
        if not m or not ident:
            raise ValueError("meeting without a date or number")
        day = dt.datetime.strptime(m[1], "%B %d, %Y").date()
        place = [html_to_text(x[1]) for x in re.finditer(r"id='location[\d-]+(?:description|line\d|csz)'>([^<]{0,300})<", row)]
        kind = re.search(r"Meeting Type:\s*</b>\s*([^<]{1,80})", row)
        return event_occs(src, ctx, ident[1], "%s: %s" % (who, m[3]), dt.datetime.combine(day, clock_time(m[2])) if m[2] else day,
                          status=status_from_text(html_to_text(row)), category=MEETING, match=kind[1].strip() if kind else "",
                          venue=place[0] if place else "", address=join_place(*place[1:]),
                          source_url="https://meetings.boardbook.org/Public/Agenda/%d?meeting=%s" % (src["organization"], ident[1])
                          if "meeting=" in row else url, page_first="meeting=" in row)

    return unique_keys(src, ctx, each_item(src, ctx, [x.split("</tr>")[0] for x in page.split("row-for-board")[1:]], parse))


def fetch_myrec(src, ctx):
    """Adapter for MyRec (town recreation departments): the call of the calendar page -> Occ list. Taken are
    the programs; the bookings of halls and fields have no link and can name private people."""
    base = "https://%s.myrec.com/info" % src["client"]
    ask = {"SearchBy": 1, "FacilityID": 0, "AreaID": 0, "FacilityTypeID": 0, "AllowViewAll": "false", "ShowFacilities": "false",
           "EventType": "", "Debug": "false", "start": ctx.today, "end": last_day(src, ctx, 60) + dt.timedelta(days=1)}
    items = fetch_json(src, ctx, base + "/calendar/CalWebService.asmx/GetCalendarPublic", data=urllib.parse.urlencode(ask))
    if not isinstance(items, list):
        raise SourceError("answer has no list of events")
    skipped = []

    def number(ev):
        """The match of the program number in the link of a row, or None."""
        return re.search(r"/program_details\.aspx\?ProgramID=(\d+)", str(ev.get("url") or "")) if isinstance(ev, dict) else None

    def parse(ev):
        """One date of a program. The "id" is only the number of the row: the program and the start
        name it (a program can be there more than once on a day)."""
        program = number(ev)
        if not program:
            skipped.append(ev)
            return []
        start, end = (dt.datetime.strptime(ev[k], "%m/%d/%Y %I:%M:%S %p") if ev.get(k) else None for k in ("start", "end"))
        ident = "%s-%s" % (program[1], start.strftime("%Y%m%d-%H%M"))
        if str(ev.get("allDay")).lower() == "true":
            start, end = start.date(), None
        return event_occs(src, ctx, ident, str(ev["title"]).replace("\\'", "'").replace('\\"', '"'), start,
                          end if end and not isinstance(start, dt.datetime) or end and end > start else None, category="Recreation",
                          source_url="%s/activities/program_details.aspx?ProgramID=%s" % (base, program[1]))

    out = unique_keys(src, ctx, each_item(src, ctx, items, parse))
    if skipped and ctx.log:
        ctx.log("info", "myrec_skipped source=%s bookings=%d (halls and fields, never taken)" % (src["id"], len(skipped)))
    return out


def fetch_mobilize(src, ctx):
    """Adapter for the public API of Mobilize (volunteer and civic events), one organization, paged -> Occ list."""
    first, last = (int(dt.datetime.combine(d, dt.time(), ctx.tz).timestamp()) for d in (
        ctx.today, last_day(src, ctx, 60) + dt.timedelta(days=1)))
    url = "https://api.mobilize.us/v1/organizations/%d/events?timeslot_start=gte_%d&timeslot_start=lt_%d&per_page=100" % (
        src["organization"], first, last)
    pages, out = int(src.get("max_pages", 10)), []

    def parse(ev):
        """One event with its time slots; no contact, and of a private address the town only."""
        if ev.get("visibility", "PUBLIC") != "PUBLIC":
            return []
        loc = ev.get("location") or {}
        open_ = ev.get("address_visibility", "PUBLIC") == "PUBLIC"
        got = []
        for slot in ev.get("timeslots") or []:
            start, end = (dt.datetime.fromtimestamp(slot[k], ctx.tz) if slot.get(k) else None for k in ("start_date", "end_date"))
            if first <= slot["start_date"] < last:
                got += event_occs(
                    src, ctx, "%s-%s" % (ev["id"], slot["id"]), ev["title"], start, end, description=html_to_text(ev.get("description") or ""),
                    category=str(ev.get("event_type") or "").replace("_", " ").capitalize(), match=names_of(ev.get("tags")),
                    venue="Online" if ev.get("is_virtual") else (loc.get("venue") or "") if open_ else "",
                    address=join_place(*(loc.get("address_lines") or [] if open_ else []), loc.get("locality"),
                                       "%s %s" % (loc.get("region") or "", (loc.get("postal_code") or "") if open_ else "")),
                    organizer=src.get("organizer") or (ev.get("sponsor") or {}).get("name") or "", registration="See the event page",
                    registration_url=ev.get("browser_url"), source_url=ev.get("browser_url"))
        return got

    for _n in range(pages):
        data = fetch_json(src, ctx, url)
        if not isinstance(data, dict) or not isinstance(data.get("data"), list):
            raise SourceError("answer has no list of events")
        out += each_item(src, ctx, data["data"], parse)
        if not data.get("next"):
            break
        url = same_host(data["next"], url)
    else:
        page_cap(src, ctx, pages)
    return unique_keys(src, ctx, out)


ADAPTERS = {
    "civicplus_calendar": fetch_civicplus,
    "jsonld_sitemap": fetch_jsonld_sitemap,
    "tribe_events": fetch_tribe_events,
    "librarycalendar_json": fetch_librarycalendar,
    "ics_feed": fetch_ics_feed,
    "legistar": fetch_legistar,
    "civicclerk": fetch_civicclerk,
    "escribe": fetch_escribe,
    "iqm2": fetch_iqm2,
    "communico": fetch_communico,
    "localist": fetch_localist,
    "nps_events": fetch_nps_events,
    "bibliocommons": fetch_bibliocommons,
    "revize_calendar": fetch_revize,
    "libcal": fetch_libcal,
    "assabet": fetch_assabet,
    "recdesk": fetch_recdesk,
    "myrec": fetch_myrec,
    "mobilize": fetch_mobilize,
    "oparl": fetch_oparl,
    "boardbook": fetch_boardbook,
    "apptegy": fetch_apptegy,
    "mlb_schedule": fetch_mlb_schedule,
    "nhl_schedule": fetch_nhl_schedule,
    "json_feed": fetch_json_feed,
    "rss_feed": fetch_rss_feed,
    "jsonld_page": fetch_jsonld_page,
}
# the keys a source of each type cannot do without
REQUIRED_KEYS = {
    "civicplus_calendar": ("base_url", "categories"),
    "jsonld_sitemap": ("sitemap_url",),
    "tribe_events": ("base_url",),
    "librarycalendar_json": ("feed_url",),
    "ics_feed": ("feed_url",),
    "legistar": ("client",),
    "civicclerk": ("client",),
    "escribe": ("client",),
    "iqm2": ("client",),
    "communico": ("base_url",),
    "localist": ("base_url",),
    "nps_events": ("park_codes",),
    "bibliocommons": ("client",),
    "revize_calendar": ("base_url", "webspace"),
    "libcal": ("base_url",),
    "assabet": ("client",),
    "recdesk": ("client",),
    "myrec": ("client",),
    "mobilize": ("organization",),
    "oparl": ("system_url",),
    "boardbook": ("organization",),
    "apptegy": ("organization",),
    "mlb_schedule": ("team",),
    "nhl_schedule": ("team",),
    "json_feed": ("feed_url", "fields"),
    "rss_feed": ("feed_url",),
    "jsonld_page": ("page_url",),
}
# all keys that a source of each type reads beside SOURCE_COMMON and the filters; tests/test_config_keys.py
# compares this with what the adapters read
SOURCE_KEYS = {typ: frozenset(keys.split()) for typ, keys in {
    "civicplus_calendar": "base_url categories detail_max_age_hours detail_pages max_page_bytes months_ahead website",
    "jsonld_sitemap": "allowed_hosts max_events_per_page max_page_bytes max_pages page_max_age_hours sitemap_url "
                      "skip_lastmod_older_than_days use_description use_offers",
    "tribe_events": "base_url max_pages times_are_local",
    "librarycalendar_json": "address feed_url include_program_types venue",
    "ics_feed": "address feed_url keep_alarms keep_uids max_feed_bytes robots_disallow_ok site_url times_are_local use_description "
                "venue",
    "legistar": "client days_ahead max_feed_bytes max_pages use_description website",
    "civicclerk": "client days_ahead max_feed_bytes max_pages use_description website",
    "escribe": "client days_ahead max_feed_bytes website",
    "iqm2": "client days_ahead max_feed_bytes use_description website",
    "communico": "address base_url days_ahead max_feed_bytes use_description website",
    "localist": "base_url days_ahead max_feed_bytes max_pages use_description website",
    "nps_events": "api_key_env api_key_file days_ahead max_feed_bytes max_pages park_codes use_description website",
    "bibliocommons": "client days_ahead max_feed_bytes max_pages use_description website",
    "revize_calendar": "base_url cms_host max_feed_bytes use_description website webspace",
    "libcal": "base_url calendar_id days_ahead max_feed_bytes max_pages use_description website",
    "assabet": "client days_ahead max_feed_bytes use_description use_offers",
    "recdesk": "client days_ahead event_types max_feed_bytes use_description website",
    "myrec": "client days_ahead max_feed_bytes website",
    "mobilize": "days_ahead max_feed_bytes max_pages organization use_description website",
    "oparl": "body changed_months max_feed_bytes max_pages page_max_age_hours system_url website",
    "boardbook": "max_feed_bytes organization website",
    "apptegy": "days_ahead max_feed_bytes max_pages organization times_are_local use_description website",
    "mlb_schedule": "days_ahead max_feed_bytes show_scores team use_description website",
    "nhl_schedule": "max_feed_bytes show_scores team website",
    "json_feed": "day_first days_ahead feed_url fields items max_feed_bytes site_url times_are_local use_description "
                 "website",
    "rss_feed": "date_from day_first feed_url max_feed_bytes site_url times_are_local use_description website",
    "jsonld_page": "max_events_per_page max_page_bytes page_max_age_hours page_url use_description use_offers",
}.items()}
# the old names of keys, by source type: each loads as the new one, in every 1.x release
OLD_KEYS = {"json_feed": {"url": "feed_url"}}
SOURCE_COMMON = frozenset("id name type priority organizer enabled allow_empty max_events robots_unavailable_ok".split())
GLOBAL_KEYS = frozenset("""caldav_url caldav_user password_file password_env state_dir user_agent timeout min_delay
    source_alert_after caldav_alert_after allow_insecure_caldav run_deadline_minutes cache_max_age_days allow_private_hosts
    syslog syslog_tag syslog_facility""".split())
CALENDAR_KEYS = frozenset("""name collection file display_name description color timezone horizon_days match_threshold
    match_ignore_words max_changes_per_run max_initial_import default_duration_minutes rain_date_pattern past_days
    mirror_delete adopt_feed_uids adopt_any_file_name enabled filters source""".split())
# config values that become a part of a host name or address
CLIENT_NAMES = {"client": re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*"), "webspace": re.compile(r"[A-Za-z0-9][\w-]*", re.A),
                "cms_host": re.compile(r"[a-z0-9-]+\.revize\.com")}
FILTER_KEYS = ("exclude_title", "include_title", "exclude_category", "only_title", "only_category", "only_venue",
               "only_age", "exclude_age")
ALL_FILTER_KEYS = frozenset(FILTER_KEYS + ("only_times", "only_free", "exclude_paid"))
_WEEK = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_TIMES_RULE = re.compile(r"(%s)(?:-(%s))?(?: +(\d\d?):(\d\d)-(\d\d?):(\d\d))?" % (("|".join(_WEEK),) * 2))
_NUMBER = r"(?<![\d.,])\d+(?:[.,]\d{3})*(?:[.,]\d\d?)?(?!\d)"
_MONEY = re.compile(r"(?i)(?:[$\u20ac\u00a3]|\b(?:usd|cad|aud|eur|gbp)\b) *(%s)|(%s)(?:,-{1,2})? *(?:[$\u20ac\u00a3]|(?:usd|cad|aud|eur|gbp|dollars?|euros?)\b)"
                    % (_NUMBER, _NUMBER))
_FREE = re.compile(r"(?i)(?<!not )(?<!-)\bfree\b(?! +(?:with|for +(?!all\b|every)|to +members|parking))|\bno (?:charge|cost|fee)\b")


def times_rule(text):
    """One entry of only_times -> (weekdays, first minute, end minute): "sat-sun" or "mon-fri 17:00-24:00".
    ValueError when it is not one."""
    m = _TIMES_RULE.fullmatch(text.strip().lower()) if isinstance(text, str) else None
    if m:
        a = _WEEK.index(m.group(1))
        n = (_WEEK.index(m.group(2) or m.group(1)) - a) % 7
        h1, m1, h2, m2 = (int(x) for x in m.groups("0")[2:])
        start, end = (h1 * 60 + m1, h2 * 60 + m2) if m.group(3) else (0, 1440)
        if max(m1, m2) < 60 and start < end <= 1440:
            return {(a + i) % 7 for i in range(n + 1)}, start, end
    raise ValueError("%r is not a time like \"sat-sun\" or \"mon-fri 17:00-24:00\" (days: %s; the end after the start, "
                     "24:00 at the latest)" % (text, " ".join(_WEEK)))


def price_kind(text):
    """What a text about the price says: "free", "paid", or None when it does not say or it depends ("free for
    members", "$0 - $20", a donation)."""
    text = (text or "").strip()[:300]
    found = re.findall(_NUMBER, text) if re.fullmatch(r"%s(?: *- *%s)?" % (_NUMBER, _NUMBER), text) else \
        [a or b for a, b in _MONEY.findall(text)]
    money = [any(c in "123456789" for c in x) for x in found]
    if any(money):
        return None if not all(money) or re.search(r"(?i)\bfree\b|donat|suggest|optional|pay what", text) else "paid"
    return "free" if money or _FREE.search(text) else None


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
        # only_*: one list per level (calendar, source); each list that is there must match
        self.only = {k: [[re.compile(p) for p in x[k]] for x in (f, s) if x.get(k)]
                     for k in ("only_title", "only_category", "only_venue", "only_age")}
        self.exclude_age = [re.compile(p) for x in (f, s) for p in x.get("exclude_age", [])]
        self.times = [[times_rule(t) for t in x["only_times"]] for x in (f, s) if x.get("only_times")]
        self.only_free = bool(f.get("only_free") or s.get("only_free"))
        self.exclude_paid = bool(f.get("exclude_paid") or s.get("exclude_paid"))

    def _only(self, key, text):
        """True when every given only_ list of a kind has a pattern that matches the text."""
        return all(any(p.search(text or "") for p in pats) for pats in self.only[key])

    def keep_place(self, venue, address=""):
        """True when the place (venue and address) passes only_venue."""
        return self._only("only_venue", ", ".join(x for x in (venue, address) if x))

    def keep_time(self, day, start):
        """True when the start is in one of the only_times of each level; without a time the day decides."""
        now = None if start is None else start.hour * 60 + start.minute
        return all(any(day.weekday() in days and (now is None or a <= now < b) for days, a, b in rules)
                   for rules in self.times)

    def keep_entry(self, o, has_entry=False):
        """True when an Occ passes the filters on place, time, price and ages. has_entry: it is in the
        calendar, so it passed before: a place that cannot be read now takes nothing away."""
        if not (self.keep_place(o.venue, o.address) or has_entry and o.page_failed) or not self.keep_time(o.day, o.start) or \
                not self._only("only_age", o.ages) or any(p.search(o.ages) for p in self.exclude_age):
            return False
        kind = price_kind(o.price or o.cost) if self.only_free or self.exclude_paid else None
        return (kind == "free" or not self.only_free) and (kind != "paid" or not self.exclude_paid)

    def keep(self, title, category=""):
        """True when a title (and category) passes the filters; include_title wins over all others."""
        if any(p.search(title) for p in self.include):
            return True
        if not self._only("only_title", title) or not self._only("only_category", category):
            return False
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
    same-title sessions at two venues stay two entries. Objects need .venue/.address or .location.
    A place that the config assumes for an event without one (place_assumed) never contradicts a named one. Two
    assumed places are compared like any two: sources of two venues keep their events apart."""
    if getattr(a, "place_assumed", False) != getattr(b, "place_assumed", False):
        return False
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
    place_assumed: bool = False        # its location is the place that the config has now (see assumed_locations)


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


def entry_link(occs):
    """The link of an entry, from its occurrences in the order of priority: the first website, else the page of the
    first source. When that website is only the key of a source, the first link that belongs to an event itself goes
    before it: the website that the event names, or its page."""
    chosen = next((o for o in occs if o.website_line), None)
    if chosen is None:
        return occs[0].source_url
    own = (o.website or (o.source_url if o.page_first else "") for o in occs)
    return chosen.website or next(filter(None, own), "") or chosen.source_website


def entry_location(venue, address):
    """The one line of an entry for its place; a venue that the address names already is not said twice."""
    return ", ".join(x for x in (venue, address) if x and (x not in address or x == address))


def assumed_locations(cal):
    """The locations that entries have from the keys venue and address of the calendar's ics_feed sources, as
    parse_existing reads them. An entry that has one of them counts as one whose place no feed named. An entry with
    any other place is never taken for one. When a feed did name this very place, it is safe too: an entry whose event
    is read in the same run is compared by what its sources say now, not by this. Only while that source is down, a game
    that another feed lists at another place waits for it, and when the event is gone, a new one takes its entry."""
    places = (entry_location(*config_place(s)) for s in cal["source"] if s["type"] == "ics_feed")
    return {ical_escape(x).replace("\\,", ",").replace("\\;", ";") for x in places if x}


def build_entry(g, cal, existing):
    """Merge one group of occurrences (same event from several sources) into one calendar entry; keeps the old UID when it exists."""
    occs = g.occs
    primary = occs[0]
    placed = [o for o in occs if o.venue or o.address]
    best = next((o for o in placed if not o.place_assumed), placed[0] if placed else None)
    for o in placed:                     # a place of the config never beats a named one, and two are not mixed
        if o.place_assumed and o is not best:
            o.venue = o.address = ""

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
        end = start + dt.timedelta(minutes=int(cal.get("default_duration_minutes", timed.usual_minutes or 60)))
    venue, address = first("venue"), ""
    for o in occs:                       # the address that belongs with a venue, else any
        if o.address and (not venue or o.venue == venue or not o.venue):
            address = o.address
            break
    address = address or first("address")
    location = entry_location(venue, address)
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
                        ("Organizer", "organizer"), ("Website", "website_line")):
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
                 entry_link(occs), status, cats, raw, list(primary.alarms))


# ----------------------------------------------------------------------------------------------
# iCalendar text
def _utc_offset(td):
    """iCalendar UTC offset text such as -0500 or +0530 (+HHMMSS when seconds are set)."""
    secs = int(td.total_seconds())
    sign = "-" if secs < 0 else "+"
    secs = abs(secs)
    out = "%s%02d%02d" % (sign, secs // 3600, secs % 3600 // 60)
    return out + ("%02d" % (secs % 60) if secs % 60 else "")


@functools.lru_cache(maxsize=64)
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
        try:
            day = dt.datetime.strptime(m.group(1), "%Y%m%d").date()
        except ValueError:          # an impossible date in one item must not end the run
            day = None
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
        data = b""
        with contextlib.suppress(OSError, http.client.HTTPException), e:
            data = e.read()                  # when it breaks off the status says enough
        return e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, data
    except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError,
            http.client.HTTPException) as e:
        p = urllib.parse.urlsplit(url)      # not the whole URL: it could hold a password
        raise DavUnreachable("CalDAV server %s://%s unreachable (caldav_url): %s" % (
            p.scheme, p.netloc.rpartition("@")[2], getattr(e, "reason", None) or repr(e)[:200]))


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
            asks = rh.get("www-authenticate", "").lower()
            raise DavAuthError("%s %s -> %d: %s" % (method, path, status, (
                "the server wants a Digest login, which towncal does not know: set the server to Basic (Ba\u00efkal: "
                "\"WebDAV authentication type\")" if status == 401 and "digest" in asks and "basic" not in asks else
                "the server refused the login, check caldav_user and the password" if status == 401 else
                "the user may not use this address, check collection in the config and the user's rights on the server")))
        if status == 412:
            raise DavConflict("%s %s -> 412" % (method, path))
        if status not in ok:
            raise DavError("%s %s -> %d%s" % (method, path, status, " (is caldav_url a CalDAV server?)"
                                              if method == "PROPFIND" and status in (400, 405, 501) else ""))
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
        if any(" 404 " in r.findtext("{DAV:}status", "") + " " for r in root.iter("{DAV:}response")):
            return None                      # Xandikos says it inside of a 207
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

    def _below(self, path, href):
        """The href of an item as a path below caldav_url, like path (the collection). A server names it from
        its root, so with the part that caldav_url may have (Nextcloud's /remote.php/dav), or as a whole URL."""
        if re.match(r"(?i)https?://", href.strip()):
            href = urllib.parse.urlsplit(href.strip()).path
        href, root = urllib.parse.unquote(href), urllib.parse.unquote(urllib.parse.urlsplit(self.base).path)
        return href[len(root):] if not href.startswith(path) and href.startswith(root + path) else href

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
            href = self._below(path, r.findtext("{DAV:}href", ""))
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
# a calendar file (`file` in the config) in place of a collection on a CalDAV server
class IcsFile:
    """One .ics file behind the methods of the CalDAV client that sync_calendar uses, so a calendar in a
    file goes through the same sync. list_items reads the file, put and delete change the entries in
    memory, commit writes the file once and only when its content changes. The file must be towncal's
    own; an event that something else added to it stays as it is."""

    def __init__(self, path, props, tzid):
        """path: the .ics file; props: calendar_props of the calendar; tzid: its time zone."""
        self.path = os.path.realpath(path)   # a symbolic link stays one, its target is written
        self.head = props
        self.tzid = tzid
        self.old, self.items, self.zones, self.rest = b"", {}, {}, []

    def _read(self):
        """The bytes of the file, b"" when there is none yet; DavError when it cannot be read."""
        try:
            with open(self.path, "rb") as f:
                return f.read()
        except FileNotFoundError:
            folder = os.path.dirname(self.path)
            if os.path.isdir(folder):
                return b""
            raise DavError("the folder %s does not exist: create it, or correct file in the config" % folder) from None
        except OSError as e:
            raise DavError("%s unreadable: %s" % (self.path, e.strerror or e)) from None

    def props(self, _path):
        """A file needs no provision: it is always there, as an empty calendar before the first run."""
        return {"calendar": True}

    def list_items(self, path):
        """All events of the file: {href: (etag, iCalendar text)}, with the hrefs that they would have in
        the collection path. DavError for a file that is damaged or not towncal's."""
        self.old, self.items, self.zones, self.rest = self._read(), {}, {}, []
        foreign = DavError("%s is damaged or was not written by towncal, so it is left alone: move it away, or choose "
                           "another name for file in the config" % self.path)
        try:
            lines = re.split(r"\r?\n", self.old.decode().strip())
        except UnicodeDecodeError:
            raise foreign from None
        if lines == [""]:
            return {}
        part, ours = None, False
        for ln in lines[1:-1]:
            if part is None:
                ours = ours or ln.startswith("PRODID:-//towncal//")
                if ln.startswith("BEGIN:"):
                    part = [ln]
                continue
            part.append(ln)
            if ln != "END:" + part[0][6:]:
                continue
            text = "\r\n".join(part)
            if part[0] == "BEGIN:VEVENT":
                ex = parse_existing("", "", text)
                href = path + ex.uid + ".ics"
                if href in self.items or not (ex.managed or SAFE_FEED_UID.fullmatch(ex.uid)):
                    href = "%sother-%d" % (path, len(self.items))
                self.items[href] = (self._etag(text), text)
            elif part[0] == "BEGIN:VTIMEZONE":
                self.zones.update((x[5:], text) for x in part if x.startswith("TZID:"))
            else:
                self.rest.append(text)
            part = None
        if not ours or part or b"\0" in self.old or [lines[0], lines[-1]] != ["BEGIN:VCALENDAR", "END:VCALENDAR"]:
            raise foreign
        return dict(self.items)

    @staticmethod
    def _etag(text):
        """Etag of an event: a hash of its text."""
        return '"%s"' % hashlib.sha256(text.encode()).hexdigest()[:32]

    def _expect(self, href, etag):
        """DavConflict unless the event at href has this etag (none: there is no event)."""
        if self.items.get(href, ("",))[0] != (etag or ""):
            raise DavConflict("%s in %s is not what it was" % (href, self.path))

    def put(self, href, ical, etag=None):
        """Take over one event (the VEVENT of ical), new without an etag."""
        self._expect(href, etag)
        # source text cannot end the event early: in a content line a new line is escaped or folded
        start = ical.index("BEGIN:VEVENT\r\n")
        text = ical[start:ical.index("\r\nEND:VEVENT", start)] + "\r\nEND:VEVENT"
        self.items[href] = (self._etag(text), text)
        return self.items[href][0]

    def delete(self, href, etag):
        """Take out one event (mirror_delete)."""
        if not etag:
            raise DavError("refusing a delete without an etag: %s" % href[:200])
        self._expect(href, etag)
        del self.items[href]

    def render(self):
        """The whole file: its name and colour, the time zones in use, then the events by date and UID."""
        name = ical_escape(self.head["displayname"])
        lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:" + PRODID, "CALSCALE:GREGORIAN", "NAME:" + name,
                 "X-WR-CALNAME:" + name, "X-WR-TIMEZONE:" + self.tzid]
        if self.head["description"]:
            lines.append("X-WR-CALDESC:" + ical_escape(self.head["description"]))
        lines.append("X-APPLE-CALENDAR-COLOR:" + ical_escape(self.head["color"]))
        years, events = {}, []
        for href, (_etag, text) in self.items.items():
            flat = re.sub(r"\r\n[ \t]", "", text)
            for tzid, year in re.findall(r'(?m)^[A-Z-]+;(?:[^:\r\n]*;)?TZID="?([^";:\r\n]+)[^:\r\n]*:(\d{4})', flat):
                years.setdefault(tzid, []).append(int(year))
            day = re.search(r"(?m)^DTSTART[^:\r\n]*:(\S+)", flat)
            events.append((day[1] if day else "", href, text))
        out = [fold(x) for x in lines]
        for tzid, seen in sorted(years.items()):
            try:
                out += vtimezone(tzid, min(seen) - 1, max(seen) + 1).split("\n")
            except (KeyError, ValueError, OSError):  # not an IANA name: an event that something else added
                out += [self.zones[tzid]] if tzid in self.zones else []
        out += self.rest + [text for _day, _href, text in sorted(events)]
        return ("\r\n".join(out + ["END:VCALENDAR"]) + "\r\n").encode()

    def commit(self, write=True):
        """Write the file when its content changes; True when it does (write=False: only say so). The new
        content replaces the old in one step, a reader never sees half a file. DavConflict when the file
        was changed since list_items, DavError when it cannot be written."""
        new = self.render()
        if new == self.old or not (self.old or self.items):
            return False
        if not write:
            return True
        if self._read() != self.old:
            raise DavConflict("%s was changed by something else during the run" % self.path)
        tmp = ""
        try:
            try:
                st = os.stat(self.path)
                mode, group = st.st_mode & 0o777, st.st_gid
            except FileNotFoundError:
                mask = os.umask(0o022)
                os.umask(mask)
                mode, group = 0o666 & ~mask, -1
            fd, tmp = tempfile.mkstemp(prefix=".towncal-", dir=os.path.dirname(self.path))
            with os.fdopen(fd, "wb") as f:
                f.write(new)
                f.flush()
                with contextlib.suppress(PermissionError):   # a group this user is not in cannot be kept
                    os.fchown(f.fileno(), -1, group)
                os.fchmod(f.fileno(), mode)
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
            tmp = ""
        except OSError as e:
            raise DavError("cannot write %s: %s" % (self.path, e.strerror or e)) from None
        finally:
            if tmp:
                os.unlink(tmp)
        self.old = new
        return True


# ----------------------------------------------------------------------------------------------
# state
class State:
    def __init__(self, path):
        """Load the state JSON. Missing: an empty state. Damaged: what can be used of it, and damaged says
        so (no run may fail for good because of a file that only holds counters)."""
        self.path, self.damaged = path, False
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            data = {}
        except (OSError, *BAD_JSON):
            data = None
        self.data = self._table(data)
        self.data["version"] = 1
        for key in ("calendars", "hosts"):
            table = self._table(self.data.get(key, {}))
            self.data[key] = {k: self._table(v) for k, v in table.items()}
        for c in self.data["calendars"].values():
            c["sources"] = {k: self._table(v) for k, v in self._table(c.get("sources", {})).items()}
            for table in [c, *c["sources"].values()]:
                self._numbers(table)
        for h in self.data["hosts"].values():
            self._numbers(h)

    def _table(self, value):
        """value when it is a table, else an empty one."""
        if isinstance(value, dict):
            return value
        self.damaged = True
        return {}

    def _numbers(self, table):
        """Take out what should be a number and is none."""
        for k in ("failures", "next_try", "last_seen", "drop_since", "drop_runs", "caldav_failures", "blocked_until", "deletes_waited", "last_unreached"):
            if k in table and not (type(table[k]) in (int, float) and math.isfinite(table[k])):
                self.damaged = True
                del table[k]

    def cal(self, name):
        """State dict of one calendar, created on first use."""
        c = self.data["calendars"].setdefault(name, {})
        c.setdefault("sources", {})
        return c

    def save(self):
        """Write the state atomically. The temporary file is made new: never written through a link
        that somebody who owns the folder left there."""
        tmp = self.path + ".tmp"
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o666)
        with os.fdopen(fd, "w") as f:
            json.dump(self.data, f, indent=1, sort_keys=True)
        if self.damaged:                         # for whoever wants to know what happened to it
            with contextlib.suppress(OSError):
                os.replace(self.path, self.path + ".damaged")
            self.damaged = False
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
    """Log lines "level=<ok|info|warn|crit> <text>": to stderr (unless quiet; on a terminal only warn and crit,
    unless verbose), and to the extra handlers (syslog when configured) unless this is a dry run."""

    def __init__(self, dry_run, quiet=False, handlers=(), terminal=False, verbose=False):
        """Remember the flags and the extra logging handlers. terminal: whether somebody reads stderr as it comes;
        brief: whether the lines ok and info are left out there."""
        self.dry, self.quiet, self.lines = dry_run, quiet, []
        self.terminal, self.brief = terminal, terminal and not verbose
        self.handlers = list(handlers)

    def __call__(self, level, text):
        """Log one line, without secrets of an address in it. Control and line-separator characters from
        source text are shown escaped."""
        text = log_safe(hide_private(text))
        self.lines.append((level, text))
        if not self.quiet and not (self.brief and level in ("ok", "info")):
            print("towncal: level=%s %s" % (level, text), file=sys.stderr)
        if not self.dry:
            rec = logging.LogRecord("towncal", LOG_LEVELS.get(level, logging.INFO), __file__, 0,
                                    "level=%s %s", (level, text), None)
            for h in self.handlers:
                h.handle(rec)

    def tell(self, text):
        """One plain line on stderr for the person at a terminal that does not get the lines ok and info."""
        if self.brief and not self.quiet:
            print("towncal: " + log_safe(text), file=sys.stderr)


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


def collection_path(cal):
    """The collection of a calendar; for a calendar in a file a made-up one, which only names its entries."""
    return "/file/%s/" % cal["name"] if cal.get("file") else check_collection_path(cal["collection"])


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


def sync_calendar(cfg, cal, dav, fetcher, state, log, args, clock=time.time, today=None, report=None):
    """Run one calendar: read what is there, fetch every source, merge, plan and write the changes; returns (exit code, counts).
    report: a dict that gets what result_text needs beside the counts (what failed, why and until when)."""
    report = {} if report is None else report
    report.update(failed=[], waiting=[], read=[], held=(0, []), hint="", trouble="", planned=0, limit=0,
                  limit_key="", write_error="", unreached=0)
    g = cfg["global"]
    name = cal["name"]
    tz = ZoneInfo(cal["timezone"])
    path = collection_path(cal)
    cs = state.cal(name)
    t0 = clock()
    cs["last_attempt"] = iso(now_utc())
    counts = dict(discovered=0, added=0, updated=0, unchanged=0, frozen=0, cancelled=0, duplicates=0,
                  missing=0, held=0, parse_errors=0, conflicts=0, write_errors=0, sources_ok=0,
                  sources_failed=0, sources_skipped=0, deleted=0)
    unavailable = set()              # sources not read this run: their entries are held unchanged
    mirror = cal.get("mirror_delete", False) is True
    mirror_hold = []                 # why this run may not delete (mirror_delete): (for the log, for people)
    if mirror:
        print("WARNING: calendar %s has mirror_delete = true: a special case, it DELETES the entries "
              "that no source lists any more (see docs/configuration.md, \"Mirror calendars\")" % name, file=sys.stderr)
        log("info", "mirror_delete calendar=%s on (special case: entries that leave every source are "
            "deleted after a run in which every source was read fine)" % name)
        if getattr(args, "offline", False):
            mirror_hold.append(("offline", "--offline reads only old copies"))

    # 1. what is in the calendar now (the identity map lives in the entries themselves)
    try:
        if dav.props(path) is None:
            if not args.dry_run:
                log("crit", "collection_missing calendar=%s collection=%s (run: towncal provision)"
                    % (name, path))
                report["trouble"] = "there is no calendar %s on the server yet; \"towncal provision\" creates it" % path
                return 2, counts
            log("info", "collection_missing calendar=%s collection=%s (dry run: planned as empty; "
                "provision creates it)" % (name, path))
            report["hint"] = "This calendar is not on the server yet, \"towncal provision\" creates it."
            items = {}
        else:
            items = dav.list_items(path)
    except DavAuthError as e:
        log("crit", "caldav_auth calendar=%s error=[%s]" % (name, e))
        report["trouble"] = str(e)
        return 2, counts
    except (DavError, ET.ParseError) as e:
        report["trouble"] = str(e)
        if cal.get("file"):
            log("crit", "calendar_file calendar=%s error=[%s]" % (name, e))
            return 2, counts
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
    # an event that has an entry already is kept current when it moves out of the filters (a new time, a price),
    # since nothing deletes the entry; a mirror calendar deletes it
    entry_keys = {k for ex in existing.values() if not ex.day or ex.day >= keep_from for k in ex.keys}

    def has_entry(o):
        """Whether group_occs will find the entry of an Occ: not a past one, "s:1" and "s:1#0" are the same."""
        return any(k in entry_keys or (k[:-2] if k.endswith("#0") else k + "#0") in entry_keys
                   for k in (o.key, o.legacy_key) if k)

    occs, long_keys = [], set()          # long_keys: events that are listed but too long to be taken
    unplaced = set()                     # events left out only because the page that names their place could not be read
    alert_after = int(g.get("source_alert_after", 4))
    if not cal["source"]:
        log("info", "no_sources calendar=%s (there is no [[calendar.source]] below it in the config, so nothing is read)" % name)
        report["hint"] = "The config has no [[calendar.source]] below this calendar, so nothing is read."
    told = getattr(args, "offline", False)      # whether the line about the reading is out (or nothing is fetched)
    for src in cal["source"]:
        sid = src["id"]
        ss = cs["sources"].setdefault(sid, {"failures": 0})
        if src.get("enabled", True) is False:
            if mirror:
                mirror_hold.append(("source %s disabled" % sid, "source %s is disabled" % sid))
            continue
        if not args.force and clock() < ss.get("next_try", 0) <= clock() + BACKOFF_MAX_H * 3600:      # later: the clock was wrong
            counts["sources_skipped"] += 1
            unavailable.add(sid)
            log("info", "source_backoff calendar=%s source=%s failures=%d next_try=%s" % (
                name, sid, ss.get("failures", 0), time.strftime("%H:%M", time.localtime(ss["next_try"]))))
            report["waiting"].append((src.get("name", sid), ss.get("last_error", ""), ss["next_try"]))
            continue
        if not told:
            log.tell("reading the sources of %s. This can take minutes when a site asks for pauses" % cal["display_name"])
            told = True
        filt = Filters(cal.get("filters"), src)
        ctx = Ctx(fetcher, tz, keep_from, horizon, filt.keep, log=log)
        # fetch; an empty or mostly unreadable result counts as a failure of the source
        err, usable = None, True             # usable: the answers were what they should be
        fetcher.used.clear()
        fetcher.robots_unavailable_ok = bool(src.get("robots_unavailable_ok", False))
        try:
            found = []
            for o in ADAPTERS[src["type"]](src, ctx):
                if has_entry(o) and not mirror or filt.keep_entry(o, has_entry(o)):
                    found.append(o)
                elif o.page_failed and filt.keep_entry(o, True):
                    unplaced.add(series_key(o.key))
            cap = int(src.get("max_events", 2000))
            if len(found) > cap:
                err = "too many events: %d > max_events %d (nothing taken from this source)" % (len(found), cap)
            elif ctx.items_seen == 0 and not src.get("allow_empty", False):
                err, usable = "empty: no items in the source (layout change or outage?)", False
            elif ctx.parse_errors and ctx.parse_errors >= max(3, ctx.items_seen // 2):
                err, usable = "parse: %d of %d items unreadable" % (ctx.parse_errors, ctx.items_seen), False
        except (FetchError, SourceError) as e:
            err, usable = str(e), isinstance(e, FetchError)
        except Exception as e:          # a parser bug must not stop the other sources
            err, usable = "bug: %s: %s" % (type(e).__name__, e), False
        counts["parse_errors"] += ctx.parse_errors
        if not args.dry_run:
            ss["last_attempt"] = iso(now_utc())
        # failed source: its entries are held as they are; warn only on every 4th failure after the threshold
        if err:
            if not usable:
                fetcher.forget()
            err = hide_private(err)
            unavailable.add(sid)
            counts["sources_failed"] += 1
            n = ss.get("failures", 0) + 1
            if not args.dry_run:
                ss.pop("drop_since", None)      # a drop counts as lasting only across good reads
                ss.pop("drop_runs", None)
                ss.update(failures=n, last_error=err[:300],
                          next_try=clock() + min(2 ** min(n - 1, 10), BACKOFF_MAX_H) * 3600 - 300)
            lvl = "warn" if n >= alert_after and (n - alert_after) % 4 == 0 else "info"
            log(lvl, "source_failed calendar=%s source=%s failures=%d error=[%s]" % (name, sid, n, err[:300]))
            report["failed"].append((src.get("name", sid), err[:300], 0 if args.dry_run else ss["next_try"]))
            continue
        # source read fine: sanity-check the item count against the last run, then reset its failure state
        items = ctx.items_seen - ctx.gone
        last_seen = ss.get("last_seen", 0)
        # the count the next run compares with: after a big drop it stays the old one until the drop
        # has lasted DROP_HOLD_S or --force says it is real
        accepted, drop = items, None
        if mirror and "last_seen" not in ss:
            # the state is new or was lost: the events read now against those the calendar has of the source
            items = len({event_key(o.key) for o in found if o.day >= keep_from} | ctx.long_keys)
            last_seen = len({min(own) for own in ({event_key(k) for k in ex.keys if k.split(":")[0] == sid}
                                                  for ex in existing.values() if ex.day and ex.day >= keep_from) if own})
        many_gone = ctx.gone >= 3 and ctx.gone > ctx.items_seen * 0.3 and items < last_seen * 0.7
        if last_seen >= 5 and items < last_seen * 0.3 or many_gone:
            since = min(ss.get("drop_since", clock()), clock())      # not in the future: the hold would not end
            if args.force or clock() - since >= DROP_HOLD_S:
                log("warn" if mirror else "info", "source_drop_accepted calendar=%s source=%s items=%d before=%d "
                    "(%s; the new number counts from now on)" % (
                        name, sid, items, last_seen,
                        "--force" if args.force else "it lasted %d days" % ((clock() - since) // 86400)))
            else:
                accepted, drop = ss.get("last_seen"), (since, ss.get("drop_runs", 0) + 1)
                log("warn" if drop[1] == 1 else "info", "source_suspicious calendar=%s source=%s items=%d "
                    "before=%d run=%d (big drop%s; nothing is deleted while it is new, check the source)" % (
                        name, sid, items, last_seen, drop[1],
                        ", %d event pages are gone" % ctx.gone if ctx.gone else ""))
                mirror_hold.append(("source %s dropped from %d to %d items" % (sid, last_seen, items),
                                    "source %s lists far fewer events than before" % sid))
        if "last_seen" not in ss and any(k.split(":")[0] == sid for ex in existing.values() for k in ex.keys):
            # the state is new or was lost: a big drop could not be seen in this run
            mirror_hold.append(("source %s: its usual number of items is not known yet" % sid,
                                "the usual number of events of source %s is not known yet" % sid))
        if ctx.items_seen == 0:
            mirror_hold.append(("source %s empty" % sid, "source %s came back empty" % sid))
        if ctx.unread:
            mirror_hold.append(("source %s: %s" % (sid, "its feed has no END:VCALENDAR" if ctx.no_end else
                                                   "%d pages could not be read" % ctx.unread),
                                "the feed of source %s may have been cut off" % sid if ctx.no_end else
                                "not every page of source %s could be read" % sid))
        if ctx.recent:
            mirror_hold.append(("source %s lists only what was changed lately" % sid,) * 2)
        if ctx.capped:
            mirror_hold.append(("source %s stopped at its page or event limit" % sid,) * 2)
        if ctx.parse_errors:
            mirror_hold.append(("source %s has %d parse errors" % (sid, ctx.parse_errors),
                                "not every event of source %s could be read" % sid))
        if ctx.parse_errors:
            log("warn" if ctx.parse_errors >= 3 else "info", "parse_errors calendar=%s source=%s count=%d of=%d"
                % (name, sid, ctx.parse_errors, ctx.items_seen))
        if ss.get("failures", 0) >= alert_after:
            log("ok", "recovered calendar=%s what=source source=%s after_failures=%d" % (name, sid, ss["failures"]))
        if not args.dry_run:
            ss.update(failures=0, last_error="", next_try=0, last_ok=iso(now_utc()),
                      last_kept=len(found))
            if accepted is not None:         # None: the usual number is not known, and this is not it
                ss["last_seen"] = accepted
            if drop:
                ss.update(drop_since=drop[0], drop_runs=drop[1])
            else:
                ss.pop("drop_since", None)
                ss.pop("drop_runs", None)
        counts["sources_ok"] += 1
        if ctx.too_long:
            log("info", "too_long calendar=%s source=%s count=%d (events over %d days are left out)" % (
                name, sid, ctx.too_long, MAX_SPAN_DAYS))
            long_keys |= ctx.long_keys
        for o in found:
            o.priority = int(src.get("priority", 0))
            o.source_name = src.get("name", sid)
        log("info", "source calendar=%s source=%s status=ok items=%d kept=%d" % (
            name, sid, ctx.items_seen, len(found)))
        report["read"].append((sid, ctx.items_seen - ctx.gone, len(found)))     # as the state has it: last_seen, last_kept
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
    assumed = assumed_locations(cal)
    for ex in existing.values():
        ex.place_assumed = ex.location in assumed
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
    # mirror_delete they are deleted when every source was read fine this run. The days of an event that
    # has become too long stay as they are: its source still lists it
    seen_keys = {o.key for o in occs}
    ok_sources = {s["id"] for s in cal["source"] if cs["sources"].get(s["id"], {}).get("failures", 1) == 0}
    if mirror:
        if counts["sources_failed"] or counts["sources_skipped"]:
            mirror_hold.append(("%d sources failed, %d skipped" % (counts["sources_failed"], counts["sources_skipped"]),
                                "not every source was read"))
        if not cal["source"] or counts["sources_ok"] != len(cal["source"]):
            mirror_hold.append(("not every source was read (%d of %d)" % (counts["sources_ok"], len(cal["source"])),
                                "" if cal["source"] else "the calendar has no source"))     # else one above says it
    deletes, held_back, held_gone, long_kept, place_kept = [], 0, 0, 0, 0
    unreached = counts["held"]           # entries that stay because a source of theirs was not reached
    for ex in existing.values():
        if ex.uid in used or not ex.day or ex.day < keep_from:
            continue
        unreached += any(k.split(":")[0] in unavailable for k in ex.keys)
        if any(event_key(k) in long_keys for k in ex.keys):
            long_kept += 1
            continue
        if mirror and not (ex.keys & seen_keys) and any(series_key(k) in unplaced for k in ex.keys):
            place_kept += 1              # its key is another one now (more, fewer or other dates), and its place is not known
            continue
        if mirror and not (ex.keys & seen_keys):
            if not mirror_hold:
                deletes.append(ex)
                continue
            held_back += 1
            held_gone += not {k.split(":")[0] for k in ex.keys} & unavailable     # else the result speaks of its source
        if any(k.split(":")[0] in ok_sources for k in ex.keys) and not (ex.keys & seen_keys):
            counts["missing"] += 1
            log("info", "missing calendar=%s uid=%s day=%s title=[%s] (kept; disappearing from a source is "
                "not a cancellation)" % (name, ex.uid, ex.day, ex.title[:80]))

    if long_kept:
        log("info", "too_long_kept calendar=%s entries=%d (their event now lasts over %d days; they stay as they "
            "are)" % (name, long_kept, MAX_SPAN_DAYS))
    if place_kept:
        log("info", "place_unknown_kept calendar=%s entries=%d (the page that names the place of their event could not "
            "be read; they stay as they are)" % (name, place_kept))
    if held_back:
        log("info", "mirror_delete_held calendar=%s entries=%d (no source that was read lists them, but this run may "
            "not delete: %s)" % (name, held_back, "; ".join(why for why, _plain in mirror_hold)[:300]))
        report["held"] = held_gone, [plain for _why, plain in mirror_hold if plain]
    report["unreached"] = unreached

    # 4. safety limit, then write
    limit_key, usual_limit = ("max_initial_import", 200) if first_import else ("max_changes_per_run", 60)
    limit = int(cal.get(limit_key, usual_limit))
    if len(plan) + len(deletes) > limit and not args.force:
        if args.dry_run:                 # show the plan first: a first dry run is how users start
            for e, ex, patched in plan:
                print("WOULD " + plan_line(e, ex, patched))
            for ex in deletes:
                print("WOULD " + delete_line(ex))
        log("warn", "too_many_changes calendar=%s planned=%d limit=%d (no writes; look at run --dry-run, then "
            "raise %s for one run)" % (name, len(plan) + len(deletes), limit, limit_key))
        cs["last_plan_blocked"] = len(plan) + len(deletes)
        report.update(planned=len(plan) + len(deletes), limit=limit, limit_key=limit_key)
        return 1, counts
    # write the plan one entry at a time; a conflict is retried next run, a write error sets rc 1
    rc, gone = 0, 0                      # gone: writes in a row without an answer of the server
    for n, (e, ex, patched) in enumerate(plan):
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
            gone = 0
        except DavConflict:
            counts["conflicts"] += 1
            gone = 0                     # it answered
            log("info", "conflict calendar=%s uid=%s (changed meanwhile; retried next run)" % (name, e.uid))
        except DavAuthError as err:
            log("crit", "caldav_auth calendar=%s error=[%s]" % (name, err))
            report["trouble"] = str(err)
            return 2, counts
        except DavError as err:
            counts["write_errors"] += 1
            report["write_error"] = str(err)
            rc = 1
            log("warn", "write_failed calendar=%s uid=%s error=[%s]" % (name, e.uid, err))
            gone = gone + 1 if isinstance(err, DavUnreachable) else 0
            if gone == 3:                # not a timeout for each of 200 entries
                log("warn", "caldav_gone calendar=%s left=%d (no answer to three writes in a row; the rest is written "
                    "next run)" % (name, len(plan) - n - 1))
                break
    waited = 0                           # runs in a row in which a failed write held the deletes
    if deletes and (counts["write_errors"] or counts["conflicts"]):
        # what is deleted here may be what one of the failed writes should have put in its place
        waited = cs.get("deletes_waited", 0) + 1
        log("info" if waited % 4 else "warn", "mirror_delete_held calendar=%s entries=%d runs=%d (not every write went "
            "through; deleted in the first run in which all do)" % (name, len(deletes), waited))
        report["held"] = len(deletes), ["not every write went through"]
        deletes = []
    if not args.dry_run:
        cs.pop("deletes_waited", None)
        if waited:
            cs["deletes_waited"] = waited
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
            report["trouble"] = str(err)
            return 2, counts
        except DavError as err:
            counts["write_errors"] += 1
            report["write_error"] = str(err)
            rc = 1
            log("warn", "write_failed calendar=%s uid=%s error=[%s] (delete)" % (name, ex.uid, err))
    # a calendar file is written now, once, with all changes; a CalDAV server has them already
    if cal.get("file"):
        changes = counts["added"] + counts["updated"] + counts["deleted"]
        try:
            if dav.commit(write=not args.dry_run) or (args.dry_run and changes):
                print("%sWRITE %s (%d events)" % ("WOULD " if args.dry_run else "", log_safe(cal["file"]), len(dav.items) +
                                                  (counts["added"] - counts["deleted"] if args.dry_run else 0)))
        except DavError as err:              # nothing of this run is in the file
            counts.update(added=0, updated=0, deleted=0)
            if isinstance(err, DavConflict):
                counts["conflicts"] += changes
                log("info", "conflict calendar=%s error=[%s] (not written; retried next run)" % (name, err))
            else:
                counts["write_errors"] += 1
                report["write_error"] = str(err)
                rc = 1
                log("warn", "write_failed calendar=%s error=[%s]" % (name, err))
    if unmanaged:
        log("info", "unmanaged_items calendar=%s count=%d (not ours, never touched)" % (name, unmanaged))
    # summary line for the log and the state file
    counts["duration_s"] = round(clock() - t0, 1)
    # "ok" only when every source was read and every write went through. Nothing read at all is a warning; one
    # source of several is not yet (source_failed warns after source_alert_after runs), but it is not "ok" either
    level = "warn" if counts["write_errors"] or counts["sources_failed"] and not counts["sources_ok"] else \
        "info" if counts["sources_failed"] or counts["sources_skipped"] else "ok"
    summary = " ".join("%s=%s" % (k, counts[k]) for k in (
        "duration_s", "sources_ok", "sources_failed", "sources_skipped", "discovered", "added", "updated",
        "unchanged", "frozen", "held", "cancelled", "duplicates", "missing", "parse_errors", "conflicts", "write_errors")
        + (("adopted",) if counts["adopted"] else ()) + (("deleted",) if mirror else ()))
    log(level, "summary calendar=%s %s" % (name, summary))
    if not args.dry_run:
        cs["last_summary"] = counts
        cs["last_unreached"] = unreached         # beside the counts: those are names of status --json
        if rc == 0:
            cs["last_success"] = iso(now_utc())
        cs.pop("last_plan_blocked", None)
    if counts["sources_failed"]:
        rc = rc or 1
    return rc, counts


def plain_error(error):
    """The reason of a failure for people: no address but its host, and what the usual ones mean."""
    text = re.sub(r"https?://[^\s'\"<>\])]+", lambda m: host_of(m[0]) or "the site", hide_private(str(error)))
    m = re.match(r"status (\d+)\b", text)
    if text.startswith("robots.txt disallows"):
        text = "the site's robots.txt does not let programs read this address"
    elif m:
        why = {"401": "it wants a login", "403": "it refuses programs", "404": "there is no such page, check the address",
               "410": "the page is gone, check the address", "429": "too many requests"}.get(
                   m[1], "a fault of the site" if m[1] >= "500" else "")
        text = "the site answered %s%s" % (m[1], why and ": " + why)
    elif text.startswith("network: "):
        text = "no good connection: " + text[9:]
    return log_safe(text)[:200].rstrip(". ")


def events_text(n):
    """"1 event", "2 events"."""
    return "%d event%s" % (n, "" if n == 1 else "s")


def changes_text(counts, unread, dry=False, unreached=0):
    """What a run did to a calendar, for its end and for the status command. unread: whether a source failed or
    was not asked. unreached: the entries that stay because their source was not reached. "as before" is only what
    was read and found unchanged."""
    if unread and not counts["sources_ok"]:
        return "no source could be read, the calendar stays as it is"
    parts = ["%s %s%s" % (events_text(counts["added"]), "would be " if dry else "", "added"), "%d changed" % counts["updated"]]
    parts += ["%d deleted" % counts["deleted"]] if counts["deleted"] else []
    parts += ["%d as before" % (counts["unchanged"] + counts["frozen"])]
    parts += ["%d kept, source not reached" % unreached] if unreached else []
    return ("dry run, nothing written: " if dry else "") + ", ".join(parts)


def listed_text(listed, taken):
    """How many events a source lists and how many of them are taken, for a dry run and for the status command."""
    return "%s listed, %d taken%s" % (events_text(listed), taken,
                                      " (every date of a series counts)" if taken > listed else "")


def held_text(n, reasons):
    """Why a mirror calendar keeps n entries that no source listed in this run. Without a reason it says only that."""
    if len(reasons) > 3:
        reasons = reasons[:2] + ["%d more reasons" % (len(reasons) - 2)]
    why = " and ".join(reasons) if len(reasons) < 3 else ", ".join(reasons[:-1]) + ", and " + reasons[-1]
    return "Listed by no source in this run: %s. %s for now%s." % (
        "%d entr%s" % (n, "y" if n == 1 else "ies"), "It stays" if n == 1 else "They stay", why and ", because " + why)


def result_text(cal, rc, counts, report, args, command="towncal", terminal=False):
    """What a run did to one calendar, in plain words: what changed, where it is, what failed and how to try
    again. The lines level=... on stderr stay the ones for programs. command: how towncal was called.
    terminal: say also what a terminal is not told by a line level=info."""
    def clock_text(t):
        """The time of the next try, with the day when it is not today."""
        at = time.localtime(t)
        return time.strftime("%H:%M" if at[:3] == time.localtime()[:3] else "%H:%M on %Y-%m-%d", at)

    run = "%s run --calendar %s" % (command, cal["name"])
    dry, target = args.dry_run, cal.get("file") or "%s on the CalDAV server" % cal["collection"]
    name = cal["display_name"]
    changed = counts["added"] + counts["updated"] + counts["deleted"]
    if report["trouble"]:
        done = "; %s went in before that" % events_text(changed) if changed and not cal.get("file") else ", nothing was changed"
        return log_safe("%s: the calendar cannot be read or written%s." % (name, done)) + "\n  Why: %s.\n  Then run again: %s" % (
            plain_error(report["trouble"]), run)
    lines, failed, waiting = [], report["failed"], report["waiting"]
    if report["planned"]:
        lines += ["%s: nothing was written, %d changes at once are more than the limit of %d." % (
                      name, report["planned"], report["limit"]),
                  "  Look at them: %s --dry-run" % run,
                  "  When they are right: raise %s of this calendar in the config to %d or more for one run, and then "
                  "set it back" % (report["limit_key"], report["planned"])]
    else:
        lines.append("%s: %s." % (name, changes_text(counts, failed or waiting, dry, report["unreached"])))
    lines.append("  Calendar: %s" % target)
    if terminal:
        lines += ["  " + report["hint"]] if report["hint"] else []
        lines += ["  source %s: %s" % (sid, listed_text(listed, taken)) for sid, listed, taken in report["read"] if dry]
        lines += ["  " + held_text(*report["held"])] if report["held"][0] else []
    if report["write_error"]:
        lines.append("  Not written: %s. The next run tries again: %s" % (plain_error(report["write_error"]), run))
    elif counts["conflicts"]:
        lines.append("  Something else changed the calendar during the run; the next run writes the rest: %s" % run)
    for source, error, _next in failed:
        lines.append("  Not read: %s (%s)." % (source, plain_error(error)))
    for source, error, at in waiting:
        lines.append("  Not asked: %s failed before%s and has a pause until %s." % (
            source, " (%s)" % plain_error(error) if error else "", clock_text(at)))
    if failed or waiting:
        later = max([at for _s, _e, at in failed + waiting])
        lines.append("  The events of %s that are in the calendar stay as they are." % (
            "this source" if len(failed + waiting) == 1 else "these sources"))
        if getattr(args, "offline", False):
            lines.append("  To try again: %s (without --offline)" % run)
        elif later:
            lines.append("  To try again: %s after %s" % (run, clock_text(later)))
        else:
            lines.append("  To try again: %s%s" % (run, " --dry-run" if dry else ""))
    return "\n".join(map(log_safe, lines))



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


def check_filters(table, where):
    """ValueError unless every filter key of a config table is a list of valid regexes."""
    for k in FILTER_KEYS:
        v = table.get(k, [])
        if not isinstance(v, list) or not all(isinstance(p, str) for p in v):
            raise ValueError("%s: %s must be a list of regexes, e.g. %s = ['(?i)\\bfair\\b']" % (where, k, k))
        for pat in v:
            try:
                re.compile(pat)
            except re.error as e:
                raise ValueError("%s: %s has a bad regex %r: %s" % (where, k, pat, e))
    if not isinstance(table.get("only_times", []), list):
        raise ValueError("%s: only_times must be a list, e.g. only_times = ['sat-sun', 'mon-fri 17:00-24:00']" % where)
    for text in table.get("only_times", []):
        try:
            times_rule(text)
        except ValueError as e:
            raise ValueError("%s: only_times: %s" % (where, e)) from None
    for k in ("only_free", "exclude_paid"):
        if not isinstance(table.get(k, False), bool):
            raise ValueError("%s: %s must be true or false" % (where, k))


def check_calendar_file(c, files):
    """Fill in the full path of a calendar's file; ValueError when it cannot be one. files: the ones that
    other calendars of the config have."""
    if not isinstance(c["file"], str) or not c["file"].endswith(".ics"):
        raise ValueError("calendar %r: file must be the name of an .ics file, got %r" % (c["name"], c["file"]))
    c["file"] = os.path.expanduser(c["file"])
    if not os.path.isabs(c["file"]):
        raise ValueError("calendar %r: file must be a full path (or start with ~/), got %r" % (c["name"], c["file"]))
    if os.path.realpath(c["file"]) in files:
        raise ValueError("calendar %r: another calendar has the same file" % c["name"])
    files.add(os.path.realpath(c["file"]))
    if c.get("adopt_feed_uids") or c.get("adopt_any_file_name"):
        raise ValueError("calendar %r: adopt_feed_uids and adopt_any_file_name are for a collection, not for a file" % c["name"])


def check_source_name(cal, n, s, ids):
    """ValueError unless a source has a known type and an id of its own; says which source it is. n: its place
    in the calendar, from 1; ids: those of the sources before it."""
    typ, sid = s.get("type"), s.get("id")
    where = "calendar %r: source %s" % (cal["name"], repr(sid)[:60] if sid else "number %d%s" % (
        n, " (%s)" % str(s["name"])[:60] if s.get("name") else ""))
    if not typ:
        raise ValueError("%s needs a type, such as type = \"ics_feed\"" % where)
    if not isinstance(typ, str) or typ not in ADAPTERS:
        word = str(typ).lower()
        near = [t for t in sorted(ADAPTERS) if len(word) > 2 and word in t][:3] or difflib.get_close_matches(word, sorted(ADAPTERS), 1)
        raise ValueError("%s has the unknown type %s. %s" % (where, repr(typ)[:60], "Did you mean %s?" % " or ".join(near) if near else
                                                            "There is: %s" % ", ".join(sorted(ADAPTERS))))
    if not sid:
        raise ValueError("%s needs an id, a short name of your choice such as id = \"library\"" % where)
    if not isinstance(sid, str) or not re.fullmatch(r"[a-z0-9-]+", sid):
        raise ValueError("%s: an id is a text of small letters, digits, and '-', such as id = \"library\"" % where)
    if sid in ids:
        raise ValueError("%s: another source of this calendar has the same id, each needs its own" % where)
    ids.add(sid)


def rename_old_keys(s, old):
    """Give the old names of keys in a source their new names; ValueError when it has both. old: gets a tuple
    (old name, type, new name) for each, once."""
    for key, new in OLD_KEYS.get(s["type"], {}).items():
        if key not in s:
            continue
        if new in s:
            raise ValueError("source %r: it has both %s and %s. %s is the old name of %s, so keep only %s"
                             % (s["id"], key, new, key, new, new))
        s[new] = s.pop(key)
        if (key, s["type"], new) not in old:
            old.append((key, s["type"], new))


def load_config(path, old=None):
    """Read and validate the TOML config; fills global defaults and checks every calendar. old: a list that gets
    the old names of keys in it (see rename_old_keys)."""
    old = [] if old is None else old
    with open(path, "rb") as f:
        cfg = tomllib.load(f)
    g = cfg.setdefault("global", {})
    cals = cfg.get("calendar") or []
    if not cals:
        raise ValueError("config has no [[calendar]]")
    if any("collection" in c for c in cals):          # calendars in files need no server
        for k in ("caldav_url", "caldav_user"):
            if not g.get(k):
                raise ValueError("config [global] needs %s (or give the calendar a file instead of a collection)" % k)
        check_caldav_url(g["caldav_url"], bool(g.get("allow_insecure_caldav", False)))
    g["state_dir"] = os.path.expanduser(g.get("state_dir") or default_state_dir())
    if g.get("password_file"):
        g["password_file"] = os.path.expanduser(g["password_file"])
    g.setdefault("user_agent", DEFAULT_USER_AGENT)
    if g.get("syslog") and g.get("syslog_facility", "user") not in logging.handlers.SysLogHandler.facility_names:
        raise ValueError("config [global] syslog_facility %r unknown" % g["syslog_facility"])
    names, files = set(), set()
    for c in cals:
        for k in ("name", "timezone"):
            if not c.get(k):
                raise ValueError("calendar %r needs %s" % (c.get("name", ""), k))
        if not isinstance(c["name"], str) or not re.fullmatch(r"[a-z0-9-]+", c["name"]):
            raise ValueError("calendar %r: a name is a text of small letters, digits, and '-', such as name = \"family\" "
                             "(display_name can be any text)" % c["name"])
        if c["name"] in names:
            raise ValueError("calendar %r: another calendar has the same name, each needs its own" % c["name"])
        names.add(c["name"])
        c["display_name"] = c.get("display_name") or c["name"]
        if bool(c.get("collection")) == bool(c.get("file")):
            raise ValueError("calendar %r needs either collection (a calendar on the CalDAV server, \"/user/name/\") or "
                             "file (a calendar file on this computer, \"~/name.ics\"), %s" % (
                                 c["name"], "not both" if c.get("file") else "and has neither"))
        if c.get("file"):
            check_calendar_file(c, files)
        else:
            check_collection_path(c["collection"])
        try:                                          # unknown zone -> error now, not mid-run
            ZoneInfo(c["timezone"])
        except (KeyError, ValueError, TypeError, OSError):
            raise ValueError("calendar %r: unknown time zone %r; write a name like America/Chicago or Europe/Berlin (if "
                             "that is what it is, this system has no time zone data: install its tzdata package)"
                             % (c["name"], c["timezone"])) from None
        for k in ("mirror_delete", "adopt_any_file_name", "adopt_feed_uids"):
            if k in c and not isinstance(c[k], bool):
                raise ValueError("calendar %r: %s must be true or false" % (c["name"], k))
        if c.get("adopt_any_file_name") and not c.get("adopt_feed_uids"):
            raise ValueError("calendar %r: adopt_any_file_name needs adopt_feed_uids" % c["name"])
        pd = c.get("past_days", 0)
        if not isinstance(pd, int) or isinstance(pd, bool) or not 0 <= pd <= 3660:
            raise ValueError("calendar %r: past_days must be a whole number 0..3660" % c["name"])
        ids = set()
        for n, s in enumerate(c.get("source") or [], 1):
            check_source_name(c, n, s, ids)
            rename_old_keys(s, old)
            for k in REQUIRED_KEYS[s["type"]]:
                if not s.get(k):
                    raise ValueError("source %r: %s needs %s" % (s["id"], s["type"], k))
            check_general(s)
            if s["type"] == "mlb_schedule" and type(s["team"]) is not int:
                raise ValueError("source %r: team must be the number of the team, without quotes" % s["id"])
            if s["type"] == "nhl_schedule" and not re.fullmatch(r"[A-Za-z]{3}", str(s["team"])):
                raise ValueError("source %r: team must be the three letters of the team (\"BOS\")" % s["id"])
            for k, pat in CLIENT_NAMES.items():
                if k in s and not (isinstance(s[k], str) and pat.fullmatch(s[k])):
                    raise ValueError("source %r: %s must be the plain name from the site's address "
                                     "(letters, digits, '-')" % (s["id"], k))
            for k in ("sitemap_url", "feed_url", "base_url", "page_url", "website", "site_url", "system_url"):
                dated = (s["type"], k) == ("json_feed", "feed_url")      # may hold {today} and {horizon}
                if k in s and not (isinstance(s[k], str) and safe_url(fill_dates(s[k]) if dated else s[k])):
                    raise ValueError("source %r: %s must be an http(s) URL with a host" % (s["id"], k))
            if s["type"] == "libcal" and type(s.get("calendar_id", 1)) is not int:
                raise ValueError("source %r: calendar_id must be the calendar's number" % s["id"])
            if "organization" in REQUIRED_KEYS[s["type"]] and (type(s["organization"]) is not int or s["organization"] < 1):
                raise ValueError("source %r: organization must be its number, without quotes" % s["id"])
            if "robots_disallow_ok" in s and (s["type"] != "ics_feed" or not isinstance(s["robots_disallow_ok"], bool)):
                raise ValueError("source %r: robots_disallow_ok is for ics_feed only, true or false" % s["id"])
            if s["type"] == "ics_feed" and not isinstance(s.get("times_are_local", False), bool):
                raise ValueError("source %r: times_are_local must be true or false" % s["id"])
            for k in ("venue", "address"):
                if s["type"] == "ics_feed" and not isinstance(s.get(k, ""), str):
                    raise ValueError("source %r: %s must be a text" % (s["id"], k))
            if "api_key" in s:
                raise ValueError("source %r: write the API key into a file that only you can read (chmod 600) and "
                                 "set api_key_file to its path" % s["id"])
            for k in ("api_key_file", "api_key_env"):
                if k in s and not (isinstance(s[k], str) and s[k]):
                    raise ValueError("source %r: %s must be a text" % (s["id"], k))
            if s.get("api_key_file"):        # neither error shows the value: it may be the key itself
                s["api_key_file"] = os.path.expanduser(s["api_key_file"])
                if not os.path.isabs(s["api_key_file"]):
                    raise ValueError("source %r: api_key_file must be the full path of a file (or start with ~/)" % s["id"])
            if not re.fullmatch(r"[A-Za-z_]\w*", s.get("api_key_env", "x"), re.A):
                raise ValueError("source %r: api_key_env must be the name of an environment variable" % s["id"])
            if s["type"] == "nps_events":
                if not (isinstance(s["park_codes"], list) and
                        all(isinstance(x, str) and re.fullmatch(r"[a-z]{4}", x) for x in s["park_codes"])):
                    raise ValueError("source %r: park_codes must be a list of the parks' four letters, like ['bost']" % s["id"])
                if not (s.get("api_key_file") or s.get("api_key_env")):
                    raise ValueError("source %r: nps_events needs api_key_file (or api_key_env)" % s["id"])
            if not (isinstance(s.get("event_types", []), list) and all(isinstance(x, str) for x in s.get("event_types", []))):
                raise ValueError("source %r: event_types must be a list of letters, like ['P']" % s["id"])
            check_filters(s, "source %r" % s["id"])
        c.setdefault("source", [])
        check_filters(c.get("filters") or {}, "calendar %r filters" % c["name"])
    return cfg


def unknown_keys(cfg):
    """What a loaded config holds that towncal does not read: a text for each key, with its table and a hint. A
    typing error in a filter lets everything in, so it must be said. Never the value: it may be a password."""
    any_source = frozenset().union(*SOURCE_KEYS.values(), *OLD_KEYS.values()) | SOURCE_COMMON
    homes = (("[global]", GLOBAL_KEYS), ("[[calendar]]", CALENDAR_KEYS), ("[calendar.filters]", ALL_FILTER_KEYS),
             ("[[calendar.source]]", any_source))
    out = []

    def check(table, known, title, here, where=""):
        """Add a text for each key of a table that is not known. title: the table as the config writes it;
        here: its place in homes; where: which calendar and source."""
        for key in table if isinstance(table, dict) else ():
            if key in known:
                continue
            near = difflib.get_close_matches(key.lower(), sorted(known), 1)
            other = [t for t, keys in homes if key in keys and t != here]
            if here == "[[calendar.source]]" and key in any_source:
                hint = "a source of type %s does not have it" % table["type"] + (
                    ", and entries in the calendar keep their UIDs"
                    if (key, table["type"]) == ("keep_uids", "revize_calendar") else "")
            elif other:
                hint = "it belongs in %s" % " or ".join(other)
            else:
                hint = "did you mean %s?" % near[0] if near else "no key has a name like it"
            out.append("key=%s table=%s%s (it does nothing: %s)" % (log_safe(key)[:60], title, where, hint))

    check(cfg, {"global", "calendar"}, "top-level", "")
    check(cfg["global"], GLOBAL_KEYS, "[global]", "[global]")
    for c in cfg["calendar"]:
        where = " calendar=%s" % c["name"]
        check(c, CALENDAR_KEYS, "[[calendar]]", "[[calendar]]", where)
        check(c.get("filters"), ALL_FILTER_KEYS, "[calendar.filters]", "[calendar.filters]", where)
        for s in c["source"]:
            check(s, SOURCE_KEYS[s["type"]] | SOURCE_COMMON | ALL_FILTER_KEYS, "[[calendar.source]]", "[[calendar.source]]",
                  "%s source=%s" % (where, s["id"]))
    return out


def read_secret(path, var, environ, need):
    """A password or key: from a file (must not be readable or writable by group or others) or, without
    a path, from the environment variable var. need: what to say when there is neither. Never logged."""
    if not path:
        if not environ.get(var or "", ""):
            raise PasswordError(need)
        return environ[var]
    try:
        st = os.stat(path)
        if st.st_mode & 0o077:
            raise PasswordError("%s is accessible by group or others (mode %o); run: chmod 600 %s"
                                % (path, st.st_mode & 0o777, path))
        with open(path, encoding="utf-8") as f:
            secret = f.read().strip("\r\n")
    except FileNotFoundError:
        raise PasswordError("%s unreadable: there is no such file; write the password or key into it and run: "
                            "chmod 600 %s" % (path, path)) from None
    except OSError as e:
        raise PasswordError("%s unreadable: %s" % (path, e.strerror or e))
    if not secret:
        raise PasswordError("%s is empty" % path)
    return secret


def read_password(g, environ=os.environ):
    """The CalDAV password: from [global] password_file or the environment variable named by
    password_env (default TOWNCAL_PASSWORD)."""
    var = g.get("password_env", "TOWNCAL_PASSWORD")
    secret = read_secret(g.get("password_file"), var, environ,
                         "no password: set password_file in [global] or the environment variable %s" % var)
    return secret.split("\n", 1)[0].rstrip("\r")     # further lines of the file are notes


def read_api_key(src, environ=os.environ):
    """The user's own API key of a source: from its api_key_file or the environment variable named by its
    api_key_env. SourceError without one: only this source fails."""
    try:
        key = read_secret(src.get("api_key_file"), src.get("api_key_env"), environ,
                          "no API key: the environment variable named by api_key_env is not set").strip()
    except (PasswordError, UnicodeDecodeError) as e:
        raise SourceError(str(e) if isinstance(e, PasswordError) else "%s is not a text file" % src["api_key_file"]) from None
    if not re.fullmatch(r"[!-~]{1,500}", key):       # it goes into a header; the error must not show it
        raise SourceError("the API key must be one word of plain characters")
    return key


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


# ----------------------------------------------------------------------------------------------
# discover: which source types fit a site
DISCOVER_DAYS = 60                       # how far a test read looks ahead
SETUP_CATEGORIES = 40             # with more of them setup does not ask
DISCOVER_PAGES = 4                       # pages of the site that are looked at
DISCOVER_TRIES = 8                       # possible sources of one page that are read
# (type, pattern of an address, config key, value made of the address' name)
_KNOWN_HOSTS = (
    ("legistar", r"([\w-]+)\.legistar\.com", "client", "%s"),
    ("civicclerk", r"([\w-]+)\.(?:portal|api)\.civicclerk\.com", "client", "%s"),
    ("escribe", r"pub-([\w-]+)\.escribemeetings\.com", "client", "%s"),
    ("iqm2", r"([\w-]+)\.iqm2\.com", "client", "%s"),
    ("communico", r"([\w-]+)\.libnet\.info", "base_url", "https://%s.libnet.info"),
    ("bibliocommons", r"([\w-]+)\.bibliocommons\.com", "client", "%s"),
    ("libcal", r"([\w-]+)\.libcal\.com", "base_url", "https://%s.libcal.com"),
    ("assabet", r"([\w-]+)\.assabetinteractive\.com", "client", "%s"),
    ("recdesk", r"([\w-]+)\.recdesk\.com", "client", "%s"),
    ("myrec", r"([\w-]+)\.myrec\.com", "client", "%s"),
    ("ics_feed", r"([\w-]+)\.municodemeetings\.com", "feed_url",
     "https://%s.municodemeetings.com/calendar/ical/%%2A/calendar.ics"),
    ("librarycalendar_json", r"([\w-]+)\.librarycalendar\.com", "feed_url",
     "https://%s.librarycalendar.com/events/feed/json"))
_NO_CLIENTS = {"www", "gateway", "cdn", "webapi", "api", "api2", "static", "assets", "support", "help"}
_MEETING_TYPES = ("legistar", "civicclerk", "escribe", "iqm2", "oparl", "boardbook")
_FIELD_NAMES = {                         # what the fields of a JSON event are often called
    "id": ("event_id", "eventid", "id", "objectid", "uid"),
    "title": ("title", "event_name", "eventname", "name", "summary", "event_title"),
    "start": ("start", "start_date_time", "startdatetime", "start_date", "startdate", "event_start", "event_date",
              "eventdate", "start_time", "date"),
    "end": ("end", "end_date_time", "enddatetime", "end_date", "enddate", "event_end", "end_time"),
    "venue": ("venue", "location", "event_location", "place", "location_name", "facility"),
    "address": ("address", "street_address", "location_address"),
    "description": ("description", "details", "event_description"),
    "category": ("category", "event_type", "categories", "type"),
    "url": ("url", "link", "website", "event_url")}


def page_links(page, url):
    """(absolute address, link text) of the links and feed references of a page, without repeats."""
    out = {}
    for m in re.finditer(r"""(?is)<(?:a|link|iframe|script)\b[^<>]{0,2000}?\b(?:href|src)\s*=\s*["']([^"'<>]{1,1000})["']"""
                         r"""[^<>]{0,2000}>([^<]{0,200})""", page):
        try:
            link = urllib.parse.urljoin(url, html.unescape(m[1]).strip())
        except ValueError:
            continue
        out.setdefault(re.sub(r"(?i)^webcal:", "https:", link), html_to_text(m[2]))
    return list(out.items())


def json_lists(data):
    """(path, list) of the lists of objects in a JSON value, the shallowest first: at the top, or up to four
    keys down. A list is looked into only when it holds a single thing, else every event with a list of its
    own would be one."""
    level = [("", data)]
    for _depth in range(5):
        below = []
        for path, value in level:
            if isinstance(value, list) and value and isinstance(value[0], dict):
                yield path, value
            parts = value.items() if isinstance(value, dict) else \
                [("0", value[0])] if isinstance(value, list) and len(value) == 1 else []
            below += [((path + "." if path else "") + key, x) for key, x in parts if isinstance(x, (dict, list)) and
                      key and "." not in key and key.isprintable()]     # "items" is split at dots; no control characters
        level = below


def guess_json(url, data):
    """The json_feeds for an answer that holds lists of objects with a title and a date (one list for each part
    of a country, say)."""
    out = []
    for path, items in json_lists(data):
        prefix = next((k + "." for k in ("attributes", "properties") if isinstance(items[0].get(k), dict)), "")
        names = {k.lower(): k for k in json_path(items[0], prefix.rstrip("."))}
        found = {f: prefix + next(names[n] for n in known if n in names)
                 for f, known in _FIELD_NAMES.items() if any(n in names for n in known)}
        if {"title", "start"} <= set(found):
            out.append(("json_feed", {"feed_url": url, **({"items": path} if path else {}), "fields": found}))
    return out[:DISCOVER_TRIES]


def guess_rss(url, items, today):
    """An rss_feed whose items are events, else None. A feed of news has publishing dates in the past."""
    def share(test):
        """The share of the items that pass a test."""
        def ok(it):
            """The test, False on an error."""
            try:
                return bool(test(it))
            except BAD_ITEM:
                return False
        return sum(map(ok, items)) / len(items)

    if not items:
        return None
    if share(lambda it: any(k in it for k in _RSS_START)) >= 0.5:
        return "rss_feed", {"feed_url": url}
    if share(lambda it: any_when(it.get("date") or it.get("pubdate") or it["published"], {})[0].date() > today) >= 0.5:
        return "rss_feed", {"feed_url": url, "date_from": "published"}
    for where in ("title", "description"):
        if share(lambda it: _TEXT_DATE.search(html_to_text(it[where])[:60]) and text_when(html_to_text(it[where]))) >= 0.5:
            return "rss_feed", {"feed_url": url, "date_from": where}
    return None


def find_sources(url, page, get, today):
    """The sources that a page points to: [(type, keys)]. get: text of another address, or None."""
    text = page.lstrip("\ufeff \r\n\t")
    if text.startswith("BEGIN:VCALENDAR"):
        return [("ics_feed", {"feed_url": url})]
    if text.startswith(("[", "{")):
        try:
            data = json.loads(text)
            if isinstance(data, dict) and re.match(r"https?://schema\.oparl\.org/.*/System$", str(data.get("type"))):
                return [("oparl", {"system_url": url})]
            return guess_json(url, data)
        except BAD_JSON:
            return []
    if re.match(r"(?s)(?:<\?xml.{0,3000}?)?<(?:rss|feed|rdf:RDF)\b", text):
        return [x for x in [guess_rss(url, rss_items(text), today)] if x]
    root = "%s://%s" % urllib.parse.urlsplit(url)[:2]
    links, out = page_links(page, url), []
    for link, _text in [(url, "")] + links:
        for typ, pat, key, value in _KNOWN_HOSTS:
            m = re.fullmatch(pat, host_of(link))
            if m and m[1] not in _NO_CLIENTS and not re.search(r"cdn|static", m[1]):
                out.append((typ, {key: value % m[1]}))
    out += [("boardbook", {"organization": int(n)}) for n in dict.fromkeys(
        m[1] for x, _t in [(url, "")] + links for m in [re.match(
            r"(?i)https?://meetings\.boardbook\.org/Public/(?:Organization|Agenda)/(\d{1,9})(?:[/?#]|$)", x)] if m)][:2]
    low = page.lower()
    ics = [re.sub(r"(?i)^webcal:", "https:", html.unescape(x)) for x in
           re.findall(r"""(?i)["'](webcal:[^"'<>\s]{5,900})["']""", page)]
    ics += [x for x, _t in links if urllib.parse.urlsplit(x).path.lower().endswith(".ics")]
    ics += ["https://www.trumba.com/calendars/%s.ics" % x for x in
            re.findall(r"""(?i)trumba\.addspud\(\{[^{}]{0,300}?webname\s*:\s*["']([\w-]+)["']""", page)]
    ics += ["https://www.meetup.com/%s/events/ical/" % m[1] for x, _t in [(url, "")] + links
            for m in [re.match(r"https?://(?:www\.)?meetup\.com/([\w-]{3,})/(?:events/?)?(?:[?#]|$)", x)]
            if m and m[1].lower() not in ("find", "topics", "cities", "help", "login", "register", "about", "apps", "pro", "blog", "meetup-pro")]
    ics += ["https://%s/engage/events.ics" % m[1].lower() for x, _t in [(url, "")] + links
            for m in [re.match(r"(?i)https?://([\w-]+\.campuslabs\.com)/engage(?:[/?#]|$)", x)] if m]
    agenda = re.search(r"(?:\b|_)agendas\\?/(\d{1,12})\b" if host_of(url) == "openagenda.com" else
                       r"\bopenagenda\.com/(?:[a-z]{2}/)?agendas/(\d{1,12})\b", page)
    if agenda:
        ics.append("https://openagenda.com/agendas/%s/events.v2.ics" % agenda[1])
    plugin = re.search(r"""(?i)["'](https?://[^"'<>\s]{1,500})?/wp-content/plugins/events-manager/""", page)
    if plugin or re.search(r"""["']events-manager-js\b|\bem-event-meta-datetime\b|\bid=["']em-view-\d""", page):
        base = plugin[1] if plugin and plugin[1] and host_of(plugin[1]) == host_of(url) else root
        ics.insert(0, base + "/events.ics")     # the feed of all events, before the links to single ones
    if "livewhale" in low:
        ics.append(root + "/live/ical/events")
    if "sidearm" in low:
        ics.append(root + "/calendar.ashx/calendar.ics")
    out += [("ics_feed", {"feed_url": x}) for x in dict.fromkeys(ics) if safe_url(x)][:3]
    if any(host_of(x) == host_of(url) and urllib.parse.urlsplit(x).path.lower() == "/calendar.aspx"
           for x, _t in [(url, "")] + links):
        cal = page if "calendar.aspx" in url.lower() else get(root + "/Calendar.aspx") or ""
        cids = {m[1]: re.sub(r"\s*\(\d+\)$", "", html_to_text(m[2])) for m in re.finditer(
            r"""<option[^<>]*value="\?CID=(\d+)"[^<>]*>([^<]{1,200})""", cal)}
        if cids:
            out.append(("civicplus_calendar", {"base_url": root, "categories": cids}))
    webspace = re.search(r"""RZ\.webspace\s*=\s*["']([\w-]+)["']""", page)
    if webspace:
        cms = re.search(r"cms\d+\.revize\.com", page)
        out.append(("revize_calendar", {"base_url": root, "webspace": webspace[1], **({"cms_host": cms[0]} if cms else {})}))
    school = re.search(r"services\.thrillshare\.com/api/v4/o/(\d{1,12})/", page.replace("\\/", "/").replace("\\u002F", "/"))
    if school:
        out.append(("apptegy", {"organization": int(school[1]), "website": root + "/events"}))
    if "/wp-json/tribe/" in low or "tribe-events" in low or "the-events-calendar" in low:
        out.append(("tribe_events", {"base_url": root}))
    if "ajax/calendar/list" in low or "static-assets-us.libcal.com" in low and "libcal.com" not in host_of(url):
        out.append(("libcal", {"base_url": root}))
    if "localist" in low:
        out.append(("localist", {"base_url": root}))
    events = page_jsonld(page, LISTING_KEYS)
    if len(events) > 1:
        out.append(("jsonld_page", {"page_url": url}))
    if "wixstatic.com" in low:
        out.append(("jsonld_sitemap", {"sitemap_url": root + "/event-pages-sitemap.xml"}))
    elif len(events) == 1:
        found = re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", get(root + "/sitemap.xml") or "")
        maps = [x for x in map(html.unescape, found) if x.lower().endswith(".xml") and host_of(x) == host_of(url)]
        best = [x for x in maps if "event" in x.lower()][:1] or ([] if maps or not found else [root + "/sitemap.xml"])
        out += [("jsonld_sitemap", {"sitemap_url": x}) for x in best]
    feeds = [x for x, _t in links if re.search(r"(?i)rss|\.rdf$|/feed/?$|atom\.xml$", x) and
             re.search(r"(?i)event|calendar", x) and safe_url(x)][:2]
    for feed in feeds:
        try:
            out.append(guess_rss(feed, rss_items(get(feed) or ""), today))
        except SourceError:
            continue
    return [x for n, x in enumerate(out) if x and x not in out[:n]][:DISCOVER_TRIES]


def toml_source(typ, keys, used=()):
    """A [[calendar.source]] block to paste; its id is none of the used ones."""
    def value(x):
        """A TOML value: a JSON text or number is one too, only DEL has to be escaped as well."""
        return json.dumps(x, ensure_ascii=False).replace("\x7f", "\\u007f")

    name = keys.get("client") or (typ == "boardbook" and "%s %s" % (typ, keys["organization"])) or host_of(keys.get("base_url") or keys.get("feed_url") or
                                         keys.get("page_url") or keys.get("sitemap_url") or keys.get("system_url") or keys.get("website") or "")
    group = re.match(r"https://www\.meetup\.com/([\w-]+)/", keys.get("feed_url", ""))
    name = group[1] if group else name
    part = keys.get("items", "").split(".")[:-1]        # "scotland.events": which of several lists
    name = " ".join([name] + part)
    first = ident = _slug("%s %s" % (re.sub(r"^www\.", "", name), typ.split("_")[0]))
    while ident in used:
        ident = "%s-%d" % (first, int(ident[len(first) + 1:] or 1) + 1)
    lines = ["[[calendar.source]]", "id = %s" % value(ident),
             "name = %s" % value(name), "type = %s" % value(typ)]
    lines += ["%s = %s" % (k, value(v)) for k, v in keys.items() if not isinstance(v, dict)]
    for k, v in keys.items():
        if isinstance(v, dict):
            lines += ["[calendar.source.%s]" % k] + ["%s = %s" % (x, value(log_safe(y))) for x, y in v.items()]
    return "\n".join(lines)


def try_source(typ, keys, fetcher, tz, today):
    """Read a found source once: (number of events, up to three samples, parse errors, True when there
    are more pages than the short read takes, {category: a title in it}); FetchError or SourceError when it
    cannot be read."""
    more, cats = [], {}

    def keep(title, category=""):
        """Take every event, and note its categories as the filter only_category will see them."""
        for c in str(category).split(","):
            if c.strip():
                cats.setdefault(c.strip(), title)
        return True

    src = {"id": "x", "name": "x", "type": typ, "max_pages": 3, "days_ahead": DISCOVER_DAYS, "months_ahead": 1,
           "detail_pages": False, "use_description": False, **keys}
    ctx = Ctx(fetcher, tz, today, today + dt.timedelta(days=DISCOVER_DAYS), keep,
              log=lambda level, msg: more.append(msg) if msg.startswith("page_cap") else None)
    occs = sorted((o for o in ADAPTERS[typ](src, ctx) if o.day >= today), key=lambda o: (o.day, o.title))
    return len(occs), ["%s  %s" % (o.day, log_safe(o.title)[:80]) for o in occs[:3]], ctx.parse_errors, bool(more), cats


def _patient_sleep(seconds):
    """Wait between two requests; a long wait (robots.txt asks for it) is said on stderr."""
    if seconds > 10:
        print("towncal: this site asks for a pause between requests, waiting %d seconds" % seconds, file=sys.stderr)
    time.sleep(seconds)


def site_address(text):
    """What somebody typed as the address of a website, as an http(s) URL; None when it cannot be one."""
    text = re.sub(r"(?i)^webcal:", "https:", text.strip())
    url = text if "://" in text else "https://" + text
    return url if safe_url(url) else None


def discover_site(url, cache, args, transport, say, stats):
    """Look at a page (and at the calendar pages it links to) and try the source types that fit: yields (type, keys,
    number of events, samples, parse errors, more, categories) for each that works. say: gets a comment line for each that does
    not; stats["read"]: how many pages were read. args: user_agent and timezone."""
    tz = ZoneInfo(args.timezone)
    today = dt.datetime.now(tz).date()
    fetcher = Fetcher(cache, args.user_agent, min_delay=2, transport=transport, deadline=time.time() + 600,
                      sleep=_patient_sleep)
    fetcher.min_age = 3600           # one look at the site: no address is asked twice

    def get(address):
        """The text of an address or None; what was wrong goes into the output."""
        try:
            return fetcher.get(address, max_age=3600, max_bytes=ICS_MAX_BYTES)
        except FetchError as e:
            say("# not read: %s" % log_safe(e).replace("allow_private_hosts in [global] permits it", "discover reads "
                                                       "public addresses only")[:300])
            return None

    # the address alone can say enough: then the page itself is not asked for
    todo, seen, tried, works = [url], set(), [], 0
    stats["read"] = 0
    by_name = any(re.fullmatch(pat, host_of(url)) for _t, pat, _k, _v in _KNOWN_HOSTS)
    while (todo or by_name) and len(seen) < DISCOVER_PAGES and not works:
        if by_name:
            address, page, by_name = url, "", False
        else:
            address = todo.pop(0)
            seen.add(address)
            page = get(address)
            if page is None:
                continue
            stats["read"] += 1
        try:
            found = find_sources(address, page, get, today)
        except SourceError as e:
            say("# %s: %s" % (log_safe(address)[:200], log_safe(e)[:300]))
            found = []
        for typ, keys in found:
            if (typ, keys) in tried:
                continue
            tried.append((typ, keys))
            try:
                n, samples, errors, more, cats = try_source(typ, keys, fetcher, tz, today)
            except (FetchError, SourceError) as e:
                say("# %s looked possible, but: %s" % (typ, log_safe(e)[:300]))
                if typ == "librarycalendar_json" and str(e).startswith("robots.txt disallows"):
                    say("# LibraryCalendar lets in only the search engines and link previews that its robots.txt names, "
                        "so towncal cannot read this library.")
                continue
            except Exception as e:  # noqa: BLE001  one hostile answer must not end the command
                say("# %s looked possible, but: bug: %s" % (typ, log_safe("%s: %s" % (type(e).__name__, e))[:300]))
                continue
            works += 1
            yield typ, keys, n, samples, errors, more, cats
        if stats["read"] == 1 and page:       # a home page: its calendar pages are looked at as well
            todo += list(dict.fromkeys(
                x.split("#")[0] for x, text in page_links(page, address) if host_of(x) == host_of(url) and safe_url(x) and
                re.search(r"(?i)calendar|event", urllib.parse.urlsplit(x).path + " " + text) and x.split("#")[0] != address and
                not re.search(r"(?i)\.(?:css|js|png|jpe?g|gif|svg|pdf|xml|json|ics|woff2?)$", urllib.parse.urlsplit(x).path)))


def cmd_discover(args, transport, say=functools.partial(print, flush=True)):
    """Look at a website, try the source types that fit and print a config block for each that works. The whole
    output is valid TOML. 0 = found, 1 = nothing."""
    url = site_address(args.url)
    if not url:
        raise SystemExit("towncal discover: not an http(s) address: %s" % log_safe(args.url))
    if args.timezone is None:
        args.timezone = system_timezone()
        say("# time zone: %s (another one: --timezone ZONE)" % (
            args.timezone + ", as on this computer" if args.timezone else "UTC, because this computer does not name its own"))
        args.timezone = args.timezone or "UTC"
    try:
        ZoneInfo(args.timezone)
    except (KeyError, ValueError, OSError):
        raise SystemExit("towncal discover: unknown time zone %s" % log_safe(args.timezone)) from None
    works, stats, used = 0, {}, []
    with tempfile.TemporaryDirectory(prefix="towncal-") as cache:
        for typ, keys, n, samples, errors, more, _cats in discover_site(url, cache, args, transport, say, stats):
            works += 1
            say("\n# %s: %s%d entries in the next %d days%s" % (typ, "at least " if more else "", n, DISCOVER_DAYS,
                                                             ", %d not understood" % errors if errors else ""))
            if not n:
                say("# it answers, but has nothing coming up: does the site itself show any events?")
            for line in samples:
                say("#   " + line)
            if typ in _MEETING_TYPES or ".municodemeetings.com/" in keys.get("feed_url", ""):
                say("# public meetings: best in a calendar of their own (docs/sources.md, \"Public meetings\")")
            if typ in ("json_feed", "civicplus_calendar"):
                say("# check the %s below: remove what you do not want" % ("fields" if typ == "json_feed" else "calendars"))
            block = toml_source(typ, keys, used)
            used.append(source_id(block))
            say(block)
    if works > 1:
        say("\n# %d sources found: when two show the same events take one, normally the first." % works)
    if not works and not stats["read"]:
        say("# %s could not be read, so nothing can be said about it." % log_safe(host_of(url)))
    elif not works:
        say("# nothing found on %d page(s) of %s. The address of the events page itself, or of its iCal, RSS or"
            % (stats["read"], log_safe(host_of(url))))
        say("# JSON feed, gives a better chance. docs/sources.md, \"Supported sources\", says what to look for.")
    return 0 if works else 1


def source_id(block):
    """The id of a [[calendar.source]] block."""
    return tomllib.loads("[[calendar]]\n" + block)["calendar"][0]["source"][0]["id"]


# ----------------------------------------------------------------------------------------------
# setup: ask a few questions and write a config
def system_timezone():
    """The IANA name of this computer's time zone, "" when it cannot be told."""
    name = os.path.realpath("/etc/localtime").partition("/zoneinfo/")[2]
    try:
        return name if name and ZoneInfo(name) else ""
    except (KeyError, ValueError, OSError):
        return ""


class Questions:
    """The questions of setup on the terminal."""

    def __init__(self, say):
        """say: prints a line."""
        self.say = say

    def ask(self, text, default="", check=lambda answer: answer):
        """The answer to one question, asked again until check(answer) raises no ValueError; returns what check
        returns. An empty answer is the default."""
        while True:
            answer = input("%s%s: " % (text, " [%s]" % default if default else "")).strip() or default
            try:
                return check(answer)
            except ValueError as e:
                self.say("  %s" % log_safe(e))

    def yes(self, text):
        """True for yes, False for no; Enter alone is neither."""
        def check(answer):
            """One of the two."""
            if answer.lower() not in ("y", "yes", "n", "no"):
                raise ValueError("Write yes or no.")
            return answer.lower()[0] == "y"
        return self.ask(text, check=check)

    def timezone(self, answer):
        """A time zone that exists."""
        try:
            if answer and ZoneInfo(answer):
                return answer
        except (KeyError, ValueError, OSError):
            pass
        near = difflib.get_close_matches(answer.replace(" ", "_"), sorted(available_timezones()), 3)
        raise ValueError("There is no time zone %r. %s" % (answer[:60], "Did you mean %s?" % " or ".join(near) if near else
                                                           "Write a name like America/New_York or Europe/Berlin."))

    def new_file(self, answer, ending=""):
        """The full path of a file that is not there yet, in a folder that is and can be written."""
        path = os.path.abspath(os.path.expanduser(answer)) if answer else ""
        if not path or os.path.isdir(path) or not path.endswith(ending):
            raise ValueError("That is not the name of %s file." % ("an " + ending if ending else "a"))
        if os.path.lexists(path):
            raise ValueError("%s exists already and stays as it is. Choose another name." % path)
        folder = os.path.dirname(path)
        if ending and not os.path.isdir(folder):
            raise ValueError("The folder %s does not exist. Create it first, or choose another one." % folder)
        if ending and not os.access(folder, os.W_OK | os.X_OK):
            raise ValueError("You may not write into the folder %s. Choose another one." % folder)
        return path

    def pick(self, answer, count, none=True):
        """"1,3" as a list of indexes below count; "all" too, and with none=True "none"."""
        if answer.lower() in (("all", "none") if none else ("all",)):
            return list(range(count)) if answer.lower() == "all" else []
        parts = re.split(r"[\s,]+", answer)
        if not all(re.fullmatch(r"[1-9]\d{0,3}", x) and int(x) <= count for x in parts):
            raise ValueError("Write numbers from 1 to %d, such as \"1\" or \"1,2\", or \"all\"%s." % (count, " or \"none\"" if none else ""))
        return sorted({int(x) - 1 for x in parts})


def category_pattern(name):
    """A regex for only_category that finds one category in the list "A, B, C" of an event."""
    return r"(^|,)\s*%s\s*(,|$)" % re.sub(r"\\([ &'/-])", r"\1", re.escape(name))


def setup_categories(q, typ, keys, cats):
    """Ask which categories of a source are wanted; returns its keys, with fewer categories or only_category.
    cats: {category: a title in it} of the events that were read."""
    ids = list(keys["categories"].items()) if typ == "civicplus_calendar" else []
    names = [name for _id, name in ids] or sorted(cats, key=str.casefold)
    if len(names) < 2:
        return keys
    if len(names) > SETUP_CATEGORIES:
        q.say("  It has %d categories, too many to choose from here: all are taken. only_category in the config takes "
              "fewer (docs/configuration.md, \"Configuration\")." % len(names))
        return keys
    q.say("  Its categories:")
    for i, name in enumerate(names, 1):
        q.say("  %3d. %s%s" % (i, log_safe(name)[:60], "   (such as: %s)" % log_safe(cats[name])[:60] if name in cats else ""))

    picked = q.ask("  Which ones", "all", lambda x: q.pick(x, len(names), none=False))
    if len(picked) == len(names):
        return keys
    if ids:
        return {**keys, "categories": dict(ids[n] for n in picked)}
    q.say("  Events without one of these are left out, also those of a category that is new on the site.")
    return {**keys, "only_category": [category_pattern(names[n]) for n in picked]}


def setup_sources(q, args, transport, cache):
    """Ask for websites and look at each: the [[calendar.source]] blocks of what was chosen."""
    blocks, chosen = [], []
    while True:
        answer = q.ask("Website %d%s" % (len(blocks) + 1, " (empty: no more)" if blocks else ""))
        if not answer:
            if blocks:
                return blocks
            q.say("  At least one is needed: the events page of a town, a library or a club, or the calendar link of a team.")
            continue
        url = site_address(answer)
        if not url:
            q.say("  That is not the address of a website. Copy it from your browser: https://www.example.org/events")
            continue
        q.say("  Looking at %s, this can take a minute ..." % host_of(url))
        found, kinds, stats = [], [], {}
        for typ, keys, n, samples, _errors, more, cats in discover_site(
                url, cache, args, transport, lambda text: q.say("  " + hide_private(text).lstrip("\n# ")), stats):
            found.append((typ, keys))
            kinds.append(cats)
            q.say("  %d. %s: %s%d events in the next %d days" % (len(found), typ, "at least " if more else "", n, DISCOVER_DAYS))
            for line in samples:
                q.say("       " + line)
        if not found:
            q.say("  This site cannot be used: %s" % (
                "it has no calendar that towncal can read. Look there for a link \"iCal\", \"Subscribe\" or \"RSS\" and try "
                "its address." if stats["read"] else "towncal could not read it, see above. Check the address."))
            continue
        take = [0] if len(found) == 1 else q.ask("  Which ones? Two may show the same events, then take one", "1",
                                                 lambda x: q.pick(x, len(found)))
        for n in take:
            if found[n] in chosen:
                q.say("  This one is in the calendar already.")
                continue
            chosen.append(found[n])
            typ, keys = found[n]
            blocks.append(toml_source(typ, setup_categories(q, typ, keys, kinds[n]), [source_id(b) for b in blocks]))
            q.say("  Added.")


def setup_server(q, name):
    """Ask for a calendar on a CalDAV server: (lines of [global], the line of [[calendar]], path of the password file)."""
    def address(answer):
        """A caldav_url."""
        check_caldav_url(answer)
        return answer

    def user_name(answer):
        """Any text."""
        if not answer:
            raise ValueError("A user name is needed.")
        return answer

    url = q.ask("Address of the server (https://...)", check=address)
    user = q.ask("User name there", check=user_name)
    path = q.ask("Path of the new calendar", "/%s/%s/" % (user, name), check_collection_path)
    q.say("  The password goes into a file that only you can read. It is not asked for here.")
    secret = q.ask("Password file", "~/.config/towncal/caldav.pass", lambda x: os.path.abspath(os.path.expanduser(x)))
    return [("caldav_url", url), ("caldav_user", user), ("password_file", secret)], ("collection", path), secret


def cmd_setup(args, transport, environ=os.environ, say=functools.partial(print, flush=True)):
    """Ask for a calendar's name, time zone, websites and place, and write a config for it. An existing file is
    never changed. 0 = written, 1 = given up, 130 = Ctrl-C; then nothing was written."""
    q = Questions(say)
    try:
        say("This makes the config of one calendar. Nothing is written before the last question; Ctrl-C stops it.\n")
        config = args.config
        if os.path.lexists(config):
            say("There is a config already, it stays as it is: %s" % log_safe(config))
            config = q.ask("Another file for the new config", check=q.new_file)
        config = os.path.abspath(os.path.expanduser(config))
        title = q.ask("Name of the calendar", "Family")
        name = re.sub(r"[^a-z0-9-]+", "", _slug(title)).strip("-")[:40] or "family"
        args.timezone = q.ask("Time zone", system_timezone(), q.timezone)
        say("\nWebsites with events: a town, a library, a school, a club, or the calendar link of a team.")
        with tempfile.TemporaryDirectory(prefix="towncal-") as cache:
            blocks = setup_sources(q, args, transport, cache)
        say("\nWhere the calendar goes:\n  1. a calendar file (.ics) on this computer, nothing else is needed\n"
            "  2. a CalDAV server that you have (Radicale, Nextcloud ...)")
        top, secret = [], ""
        if q.ask("Your choice", "1", lambda x: q.pick(x, 2)[:1]) == [1]:
            top, place, secret = setup_server(q, name)
        else:
            place = ("file", q.ask("Calendar file", "~/%s.ics" % name, lambda x: q.new_file(x, ".ics")))
        if config != os.path.abspath(default_config_path(environ)):
            # two configs that name a calendar alike must not share what is remembered about it
            top.append(("state_dir", os.path.join(default_state_dir(environ) + "-setup", hashlib.sha1(config.encode()).hexdigest()[:12])))

        def lines(pairs):
            """key = value lines."""
            return ["%s = %s" % (k, json.dumps(v, ensure_ascii=False).replace("\x7f", "\\u007f")) for k, v in pairs]

        text = "\n".join(
            ["# made by towncal setup; every setting is in docs/configuration.md", "[global]"] + lines(top) +
            ["", "[[calendar]]"] + lines([("name", name), ("display_name", title), ("timezone", args.timezone), place]) +
            ["max_initial_import = 1000   # the first run may write this many events", ""]) + "\n" + "\n\n".join(blocks) + "\n"
        with tempfile.TemporaryDirectory(prefix="towncal-") as folder:      # what is written must load
            trial = os.path.join(folder, "towncal.toml")
            with open(trial, "w", encoding="utf-8") as f:
                f.write(text)
            wrong = unknown_keys(load_config(trial))
            if wrong:
                raise ValueError(wrong[0])
        say("\n%s: %d source%s, into %s" % (log_safe(title), len(blocks), "" if len(blocks) == 1 else "s", log_safe(place[1])))
        if q.ask("Write the config %s? (yes or no)" % log_safe(config), "yes").lower() not in ("y", "yes"):
            say("Nothing was written.")
            return 1
        os.makedirs(os.path.dirname(config), mode=0o700, exist_ok=True)
        with os.fdopen(os.open(config, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
            f.write(text)
    except (EOFError, KeyboardInterrupt) as e:
        say("\nStopped, nothing was written.")
        return 130 if isinstance(e, KeyboardInterrupt) else 1
    except (OSError, ValueError) as e:
        say("Nothing was written: %s" % log_safe(e))
        return 1
    command = towncal_command(config, environ)
    say("Written.")
    scheduled = False
    if not secret:                       # on a server the password and the calendar have to be there first
        say("\nThe calendar stays up to date only when towncal runs regularly.")
        try:
            scheduled = add_schedule(q, config, environ) == 0
        except (EOFError, KeyboardInterrupt):
            say("\nNo schedule was added. The config is written.")
    say("\nNext:")
    if secret:
        if not os.path.exists(secret):
            say("  (umask 077; cat > %s)   # type the password, Enter, Ctrl-D" % shlex.quote(secret))
        say("  %s provision       # creates the calendar on the server" % command)
    say("  %s run --dry-run   # shows what it would write\n  %s run             # writes the calendar" % (command, command))
    if not scheduled:
        say("  %s schedule        # runs it four times a day by itself" % command)
    return 0


# ----------------------------------------------------------------------------------------------
# schedule: a line in the user's crontab
class ScheduleError(Exception):
    """The crontab cannot be read or written; it is as it was."""


class CrontabUnknown(ScheduleError):
    """A write was tried, and the crontab is not (or not surely) as it was."""


def crontab(*args, text=None):
    """Call the crontab program: (exit code, stdout, stderr). Every byte survives the way there and back, also a
    carriage return and what is no UTF-8 (so no text mode, which translates line ends)."""
    try:
        p = subprocess.run(["crontab", *args], input=None if text is None else text.encode("utf-8", "surrogateescape"), capture_output=True,
                           env={**os.environ, "LC_ALL": "C"}, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError) as e:
        raise ScheduleError("the program crontab does not work here (%s)" % (getattr(e, "strerror", None) or type(e).__name__)) from None
    return p.returncode, p.stdout.decode("utf-8", "surrogateescape"), p.stderr.decode("utf-8", "replace")


# some crontab programs print these lines above the user's own, and write them anew each time
_CRONTAB_HEADER = re.compile(r"# DO NOT EDIT THIS FILE - edit the master and reinstall\.\n(?:# \([^\n]*\n){0,2}")


def read_crontab():
    """The user's crontab, "" when there is none. Every other failure is an error: what cannot be read must not be replaced."""
    rc, out, err = crontab("-l")
    if rc == 0:
        head = _CRONTAB_HEADER.match(out)
        return out[head.end():] if head else out
    if re.search(r"(?i)\bno crontab for\b", err):
        return ""
    raise ScheduleError("your crontab cannot be read: %s" % (log_safe(err.strip())[:200] or "exit code %d" % rc))


def write_crontab(old, new):
    """Replace the crontab, and look what is there afterwards: that counts, not what the program said or whether it
    was interrupted. ScheduleError: it is as it was; CrontabUnknown: it is something else."""
    if read_crontab() != old:
        raise ScheduleError("your crontab was changed by something else just now; try again")
    try:
        rc, _out, err = crontab("-", text=new)
        said = "crontab did not take it: %s" % (log_safe(err.strip())[:200] or "exit code %d" % rc)
    except ScheduleError as e:
        said = str(e)
    except KeyboardInterrupt:
        said = "it was interrupted"
    try:
        now = read_crontab()
    except (ScheduleError, KeyboardInterrupt) as e:
        raise CrontabUnknown("it was to be written, but it cannot be read now (%s)" % (e or "interrupted")) from None
    if now == old != new:
        raise ScheduleError(said)
    if now != new:
        raise CrontabUnknown("it is not what was written")


def crontab_rows(text):
    """The lines of a crontab with their ends. Only a newline ends one (str.splitlines knows many more)."""
    return re.findall(r"[^\n]*\n|[^\n]+", text)


def towncal_program():
    """How a program that knows no PATH starts this towncal: the installed command, or Python with this file."""
    called = os.path.abspath(sys.argv[0])
    if os.path.basename(called) == "towncal" and os.access(called, os.X_OK):
        return [called]
    return [sys.executable, os.path.abspath(__file__)]


def schedule_mark(config):
    """The end of our line: a comment for the shell, by which the line of this config is found again."""
    return "# towncal schedule %s" % hashlib.sha1(config.encode("utf-8", "surrogateescape")).hexdigest()[:12]


def schedule_line(config, state_dir, environ=os.environ):
    """(the crontab line for a config, the file with the output of the last run). The minute differs from one
    computer to the next, so that not everybody asks a site at the same moment."""
    minute = int(hashlib.sha1(("%s %s" % (socket.gethostname(), config)).encode("utf-8", "surrogateescape")).hexdigest(), 16) % 50 + 5
    output = os.path.join(state_dir, "last-run.txt")
    command = towncal_program() + ["--config", config, "run"]
    if environ.get("XDG_STATE_HOME"):    # cron does not know it, and the state must be the same one
        command = ["env", "XDG_STATE_HOME=" + environ["XDG_STATE_HOME"]] + command
    text = "%s > %s 2>&1 " % (" ".join(map(shlex.quote, command)), shlex.quote(output))
    if not text.isprintable():
        raise ScheduleError("a path has a character that a crontab line cannot hold")
    return "%d 6,11,16,21 * * * %s%s" % (minute, text.replace("%", "\\%"), schedule_mark(config)), output


def needs_environment(cfg):
    """The settings of a config that take a secret from an environment variable, which cron does not have."""
    g = cfg["global"]
    out = ["password_file in [global]"] if not g.get("password_file") and any(not c.get("file") for c in cfg["calendar"]) else []
    return out + ["api_key_file in the source %s" % s["id"] for c in cfg["calendar"] for s in c["source"]
                  if s.get("api_key_env") and not s.get("api_key_file")]


def add_schedule(q, config, environ=os.environ):
    """Show the crontab line for a config and add it after a "yes". 0 = it is there, 1 = it is not."""
    line, cfg = "", load_config(config)
    try:
        missing = needs_environment(cfg)
        if missing:
            raise ScheduleError("cron does not know your environment variables. Set %s first" % " and ".join(missing))
        if not os.path.isabs(cfg["global"]["state_dir"]):
            raise ScheduleError("state_dir in [global] must be a full path, cron starts in another folder")
        line, output = schedule_line(config, cfg["global"]["state_dir"], environ)
        old = read_crontab()
        rows = crontab_rows(old)
        ours = [x for x in rows if x.rstrip().endswith(schedule_mark(config))]
        if [x.rstrip("\n") for x in ours] == [line]:
            q.say("It is in your crontab already:\n  %s" % line)
            return 0
        q.say("This line in your crontab runs towncal at 6, 11, 16 and 21 o'clock%s:\n  %s" % (
            " (it replaces the one that is there)" if ours else "", line))
        if not q.yes("Add it? (yes or no)"):
            q.say("Your crontab stays as it is.")
            return 1
        os.makedirs(os.path.dirname(output), mode=0o700, exist_ok=True)
        kept = "".join(x for x in rows if x not in ours)
        write_crontab(old, kept + ("\n" if kept and not kept.endswith("\n") else "") + line + "\n")
    except CrontabUnknown as e:
        q.say("Look at your crontab with crontab -l: %s." % log_safe(e))
        return 1
    except (ScheduleError, OSError) as e:
        q.say("No schedule was added: %s." % log_safe(e))
        if line:
            q.say("  To do it by hand (crontab -e), this is the line:\n  %s\n  With a systemd timer instead: README, \"Run it regularly\"." % line)
        return 1
    q.say("Added. What the last run said: %s\n  To take it out again: %s schedule --remove" % (output, towncal_command(config, environ)))
    return 0


def cmd_schedule(args, environ=os.environ, say=functools.partial(print, flush=True)):
    """Add the crontab line of a config, or take it out. 0 = done, 1 = not done, 3 = invalid config."""
    config = os.path.abspath(args.config)
    try:
        if not args.remove:
            return add_schedule(Questions(say), config, environ)
        old = read_crontab()
        kept = [x for x in crontab_rows(old) if not x.rstrip().endswith(schedule_mark(config))]
        if "".join(kept) == old:
            say("There is no line of \"towncal schedule\" for %s in your crontab." % log_safe(config))
            return 0
        write_crontab(old, "".join(kept))
        say("Taken out. Nothing runs by itself for %s any more; the calendar stays." % log_safe(config))
        return 0
    except CrontabUnknown as e:
        say("Look at your crontab with crontab -l: %s." % log_safe(e))
        return 1
    except ScheduleError as e:
        say("Nothing was changed: %s." % log_safe(e))
        return 1
    except (EOFError, KeyboardInterrupt) as e:
        say("\nStopped, your crontab stays as it is.")
        return 130 if isinstance(e, KeyboardInterrupt) else 1
    except FileNotFoundError:
        return config_error(args.config, "there is no such file: make one with towncal setup, or name yours with --config FILE")
    except ValueError as e:
        return config_error(args.config, e)


def towncal_command(config, environ=os.environ):
    """How to call towncal for a config, to be typed: the name alone when the shell finds this towncal by it (else
    its path, as after an installation into a virtual environment), and the config unless it is the default one."""
    called, name = os.path.abspath(sys.argv[0]), "towncal"
    if os.path.basename(called) == name and os.access(called, os.X_OK) and shutil.which(name) != called:
        name = shlex.quote(called)
    elif os.path.basename(called) == os.path.basename(__file__) and not shutil.which(name):      # python3 towncal.py
        name = shlex.join(towncal_program())
    return name if config == default_config_path(environ) else "%s --config %s" % (name, shlex.quote(config))


def local_time(t):
    """An aware datetime, or the text the state file has for one, in this computer's time zone and with its name."""
    try:
        at = parse_iso(t) if isinstance(t, str) else t
        return at.astimezone().strftime("%Y-%m-%d %H:%M %Z") if at else log_safe(t or "never")
    except (AttributeError, ValueError, OverflowError, OSError):      # a damaged state file
        return log_safe(t)


def last_run_lines(last, unreached=None):
    """What the last run that came to its end did, in plain words and then as numbers. last: its counts in the
    state file, {} when there was none. unreached: how many entries it kept because their source was not reached,
    None in the state of an older version, which has only "held"."""
    counts = collections.defaultdict(int, {k: v for k, v in last.items() if type(v) in (int, float) and math.isfinite(v)}
                                     if isinstance(last, dict) else {})
    if not counts:
        return ["last finished run: none"]
    unread = counts["sources_failed"] + counts["sources_skipped"]
    text = changes_text(counts, unread, unreached=counts["held"] if unreached is None else unreached)
    if unread and counts["sources_ok"]:
        text += "; %d source%s not read" % (unread, " was" if unread == 1 else "s were")
    if counts["write_errors"] or counts["conflicts"]:
        text += "; not everything could be written, the next run tries again"
    return ["last finished run: %s" % text,
            "  in numbers: %s (the others are 0)" % " ".join("%s=%s" % (k, v) for k, v in sorted(counts.items()) if v)]


def source_state_text(ss):
    """How a source is doing, in plain words. ss: what the state file has about it."""
    listed, taken, failures = (ss.get(k) if type(ss.get(k)) is int else None for k in ("last_seen", "last_kept", "failures"))
    text = "last read %s" % local_time(ss["last_ok"]) if ss.get("last_ok") else "not read yet"
    if ss.get("last_ok") and taken is not None:
        if ss.get("drop_since"):         # last_seen is the usual number then, not the one of the last run
            text += ", far fewer events listed than %s, %d taken" % ("usual" if listed is None else "the usual %d" % listed, taken)
        else:
            text += ", " + ("%s taken" % events_text(taken) if listed is None else listed_text(listed, taken))
    if failures:
        text += ", %d failed %s%s" % (failures, "try" if failures == 1 else "tries", " since then" if ss.get("last_ok") else "")
    if ss.get("last_error"):
        text += " (%s)" % plain_error(ss["last_error"])
    return text


def status_json(cfg, state, only=None):
    """What towncal status --json prints. The names are a promise (docs/configuration.md, "Status for programs"): a new
    one may come, none goes or changes its meaning. Times are UTC. A value that is not known is null."""
    def number(table, key, default=None):
        """A number of the state file; a damaged one counts as not known."""
        v = table.get(key)
        return v if type(v) in (int, float) and math.isfinite(v) else default

    def text(table, key):
        """A text of the state file."""
        return table[key] if isinstance(table.get(key), str) and table[key] else None

    def coming(table, key):
        """A time of the state file (epoch seconds) that is not over yet."""
        try:
            at = number(table, key, 0)
            return iso(dt.datetime.fromtimestamp(at, dt.timezone.utc)) if at > time.time() else None
        except (ValueError, OverflowError, OSError):
            return None

    calendars = []
    for cal in cfg["calendar"]:
        if only and cal["name"] != only:
            continue
        cs = state.cal(cal["name"])
        last = cs.get("last_summary") if isinstance(cs.get("last_summary"), dict) else {}
        states = [(s["id"], cs["sources"].get(s["id"], {})) for s in cal["source"]]
        calendars.append({
            "name": cal["name"], "target": cal.get("file") or cal["collection"],
            "last_attempt": text(cs, "last_attempt"), "last_success": text(cs, "last_success"),
            "caldav_failures": None if cal.get("file") else number(cs, "caldav_failures", 0),
            "blocked_changes": number(cs, "last_plan_blocked", 0),
            "last_counts": {k: number(last, k) for k in sorted(last) if number(last, k) is not None},
            "sources": [{"id": sid, "last_ok": text(ss, "last_ok"), "failures": number(ss, "failures", 0),
                         "items": number(ss, "last_seen"), "kept": number(ss, "last_kept"),
                         "error": text(ss, "last_error"), "next_try": coming(ss, "next_try")} for sid, ss in states]})
    waits = ((host, coming(h, "blocked_until")) for host, h in sorted(state.data["hosts"].items()))
    return {"format": 1, "calendars": calendars,
            "hosts": [{"host": host, "blocked_until": t} for host, t in waits if t]}


def cmd_status(cfg, state, args):
    """Print the last run, failures and next retry of every calendar and source (the status command)."""
    if args.json:
        print(json.dumps(status_json(cfg, state, args.calendar), indent=2))
        return 0
    for cal in cfg["calendar"]:
        if args.calendar and cal["name"] != args.calendar:
            continue
        cs = state.cal(cal["name"])
        print("calendar %s (%s)" % (cal["name"], log_safe(cal.get("file") or cal["collection"])))
        print("  last attempt: %s" % local_time(cs.get("last_attempt")))
        print("  last success: %s" % local_time(cs.get("last_success")))
        if not cal.get("file"):
            print("  caldav failures in a row: %s" % cs.get("caldav_failures", 0))
        if cs.get("last_plan_blocked"):
            print("  LAST RUN BLOCKED: %s planned changes over the limit" % cs["last_plan_blocked"])
        for line in last_run_lines(cs.get("last_summary", {}), cs.get("last_unreached")):
            print("  " + log_safe(line))
        for s in cal["source"]:
            print("  source %s: %s" % (s["id"], source_state_text(cs["sources"].get(s["id"], {}))))
    for host, h in state.data["hosts"].items():
        if h.get("blocked_until", 0) > time.time():
            print("host %s asked us to wait until %s" % (log_safe(host), local_time(dt.datetime.fromtimestamp(h["blocked_until"], dt.timezone.utc))))
    return 0


def command_help():
    """{command: what it does}, as the "Commands:" part of this file's first text says it."""
    out, name = {}, ""
    for line in __doc__.split("\nCommands: ")[1].split("\nOptions: ")[0].split("\n"):
        m = re.match(r"(?: {10})?([a-z]+) {2,}(.*)", line)
        if m:
            name, line = m[1], m[2]
        out[name] = (out.get(name, "") + " " + line.strip()).strip()
    return out


class CommandLine(argparse.ArgumentParser):
    """The command line. What it does not understand ends with 3, since 2 stands for CalDAV trouble."""

    def error(self, message):
        """Say how the command is used and what is wrong, and exit."""
        self.print_usage(sys.stderr)
        self.exit(3, "%s: error: %s\n" % (self.prog, log_safe(message)))


def main(argv=None, transport=None, dav_transport=None, environ=os.environ, log_handlers=None):
    """Command-line entry: parse arguments, load config, take the lock and run the chosen command; returns the exit code."""
    texts = command_help()
    ap = CommandLine(prog="towncal", description=__doc__.split("\n\n")[0],
                     formatter_class=argparse.RawDescriptionHelpFormatter,
                     epilog="New here: towncal setup. More on a command: towncal COMMAND --help\n\n"
                            "Exit codes: 0 ok, 1 a source failed or a safety limit held the writes back, 2 password or\n"
                            "CalDAV trouble, 3 no command or a wrong one, invalid config, or crash.")
    ap.add_argument("--config", default=default_config_path(environ),
                    help="config file (default: %(default)s)")
    ap.add_argument("--version", action="version", version="towncal " + VERSION)
    sub = ap.add_subparsers(dest="cmd", title="commands", metavar="COMMAND")

    def add_command(name):
        """The parser of a command: its first sentence is for the list, all of it for its own --help."""
        text = texts[name]
        return sub.add_parser(name, help=text.split(". ")[0], description=text[0].upper() + text[1:] + ".")

    for c in ("run", "provision", "status"):
        p = add_command(c)
        p.add_argument("--calendar", help="only this calendar (name from the config)")
        if c != "status":
            p.add_argument("--dry-run", action="store_true", help="plan and print, write nothing")
            p.add_argument("--verbose", action="store_true",
                           help="print the log lines level=info and level=ok on a terminal too (a file or a pipe always gets them)")
        if c == "status":
            p.add_argument("--json", action="store_true", help="print it as JSON with fixed names, for a program")
        if c == "run":
            p.add_argument("--force", action="store_true",
                           help="ignore the back-off of sources and pages and the change-count limit, and believe a "
                                "source with far fewer events (a mirror calendar then deletes). See "
                                "docs/how-it-works.md, \"Over the limit\"")
            p.add_argument("--offline", action="store_true", help="use only cached source responses")
    p = add_command("discover")
    p.add_argument("url", help="the site's events page (or its home page, or a feed)")
    p.add_argument("--timezone", metavar="ZONE", help="time zone of the site, such as Europe/Berlin (default: the one of this computer)")
    p.add_argument("--user-agent", default=DEFAULT_USER_AGENT, help="how towncal introduces itself (default: %(default)s)")
    p = add_command("setup")
    p.add_argument("--user-agent", default=DEFAULT_USER_AGENT, help="how towncal introduces itself (default: %(default)s)")
    p = add_command("schedule")
    p.add_argument("--remove", action="store_true", help="take the line out of the crontab again")
    args = ap.parse_args(argv)
    if not args.cmd:
        print("towncal needs a command:\n%s\n\nNew here: %s setup" % (
            "\n".join("  %-10s %s" % (c, text.split(". ")[0]) for c, text in texts.items()),
            towncal_command(args.config, environ)), file=sys.stderr)
        return 3
    if args.cmd == "discover":           # needs no config, no state and no CalDAV server
        return cmd_discover(args, transport)
    if args.cmd == "setup":
        return cmd_setup(args, transport, environ)
    if args.cmd == "schedule":
        return cmd_schedule(args, environ)
    for a in ("dry_run", "force", "offline", "verbose"):
        if not hasattr(args, a):
            setattr(args, a, False)
    try:
        old = []
        cfg = load_config(args.config, old)
        if args.calendar and args.calendar not in [c["name"] for c in cfg["calendar"]]:
            raise ValueError("no calendar is named %r; there is: %s" % (
                args.calendar, ", ".join(c["name"] for c in cfg["calendar"])))
    except FileNotFoundError:
        return config_error(args.config, "there is no such file: make one with towncal setup, or copy towncal.example.toml "
                                         "there and edit it, or name yours with --config FILE")
    except (OSError, ValueError) as e:   # also a TOML error, which names the line
        return config_error(args.config, getattr(e, "strerror", None) or e)
    command = towncal_command(args.config, environ)
    g = cfg["global"]
    handlers = log_handlers
    if handlers is None:
        handlers = [syslog_handler(g.get("syslog_tag", "towncal"), g.get("syslog_facility", "user"))] \
            if g.get("syslog") and not args.dry_run and args.cmd != "status" else []
    log = Logger(args.dry_run or args.cmd == "status", handlers=handlers,
                 terminal=bool(sys.stderr and sys.stderr.isatty()), verbose=args.verbose)
    for key, typ, new in old:
        log("info", "config_old_key key=%s table=[[calendar.source]] use=%s" % (key, new))
        log.tell("the config has %s in a source of type %s. That is the old name of %s, and it still works"
                 % (key, typ, new))
    for text in unknown_keys(cfg):
        log("warn", "config_unknown_key " + text)
    state_file = os.path.join(g["state_dir"], "state.json")
    if args.cmd == "status":             # it changes nothing, so it makes no state folder either
        return cmd_status(cfg, State(state_file), args)
    os.makedirs(g["state_dir"], mode=0o700, exist_ok=True)
    try:
        with run_lock(os.path.join(g["state_dir"], LOCK_NAME)):
            state = State(state_file)        # read under the lock: another run may have written it just now
            if state.damaged:
                log("warn", "state_damaged file=%s (what could not be read starts empty: failures, waiting times and "
                    "the usual size of the sources; the calendars are not affected)" % state_file)
            cals = [c for c in cfg["calendar"] if args.calendar in (None, c["name"]) and c.get("enabled", True) is not False]
            rc, dav = 0, None
            if not all(c.get("file") for c in cals):
                try:
                    dav = CalDAV(g["caldav_url"], g["caldav_user"], read_password(g, environ), float(g.get("timeout", 30)),
                                 dav_transport, user_agent=g["user_agent"])
                except PasswordError as e:   # the calendars in files do not need it
                    log("crit", "password_unavailable error=[%s]" % e)
                    rc, cals = 2, [c for c in cals if c.get("file")]
                    if not cals:
                        return rc
            fetcher = Fetcher(os.path.join(g["state_dir"], "http-cache"), g["user_agent"],
                              timeout=float(g.get("timeout", 30)), min_delay=float(g.get("min_delay", 3)),
                              offline=args.offline, transport=transport, host_state=state.data["hosts"],
                              allow_private=g.get("allow_private_hosts", []),
                              deadline=time.time() + 60 * float(g.get("run_deadline_minutes", 45)), force=args.force)
            for cal in cals:
                if args.cmd == "provision" and cal.get("file"):
                    print("provision %s: nothing to do, towncal run writes %s" % (cal["name"], log_safe(cal["file"])))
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
                target = IcsFile(cal["file"], calendar_props(cal), cal["timezone"]) if cal.get("file") else dav
                report = {}
                r, counts = sync_calendar(cfg, cal, target, fetcher, state, log, args, report=report)
                print(result_text(cal, r, counts, report, args, command, terminal=log.terminal))
                rc = max(rc, r)
            if not args.dry_run and not args.offline:      # old copies say nothing about the health of a source
                state.save()
                if args.cmd == "run":
                    fetcher.prune(int(g.get("cache_max_age_days", 30)))
            elif args.dry_run and args.cmd == "run" and log.brief:      # the result says already that nothing was written
                print("This was a dry run. It does not change what towncal status shows.")
            elif args.dry_run and args.cmd == "run":
                print("dry run: nothing written, source health not updated; requests=%d not_modified=%d cache=%d"
                      % (fetcher.stats["requests"], fetcher.stats["not_modified"], fetcher.stats["cache_hits"]))
            return rc
    except Busy:
        log("info", "busy: another towncal run holds the lock; this run skipped")
        log.tell("another run is not finished yet, so this one did nothing. Try again later")
        return 0
    finally:
        for h in handlers:
            h.close()


def config_error(path, error):
    """Say on stderr what is wrong with the config; returns the exit code."""
    print("towncal: level=crit config_invalid file=%s error=[%s]" % (log_safe(path), log_safe(error)[:500]), file=sys.stderr)
    return 3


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
