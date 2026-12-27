"""OParl, BoardBook, MyRec and Mobilize: made-up answers in the shape of the real ones."""
import datetime as dt
import json
import time
import unittest
import urllib.parse

from test_meetings import fetch, load_source
from test_towncal import es

SYSTEM = "https://ratsinfo.example.org/oparl/system"
ROOT = "https://ratsinfo.example.org/oparl/"


def meeting(n, day="2026-12-10", name="Rat (3. Sitzung)", **more):
    """One OParl meeting."""
    return {"id": ROOT + "meeting/%d" % n, "type": "https://schema.oparl.org/1.1/Meeting", "name": name,
            "start": day + "T17:00:00+01:00", "end": day + "T00:00:00+01:00", "organization": [ROOT + "organization/7"],
            "location": {"room": "Rathaus, Saal 1", "streetAddress": "Markt 1", "postalCode": "00000", "locality": "Musterstadt"}, **more}


def oparl_pages(meetings, bodies=("Musterstadt",), **links):
    """The pages of a small OParl server."""
    return [("oparl/system", {"type": "https://schema.oparl.org/1.1/System", "body": ROOT + "bodies"}),
            ("organization/7", {"name": "Bauausschuss"}),
            ("oparl/bodies", {"data": [{"id": ROOT + "body/%d" % n, "name": b, "website": "https://www.example.org/rat",
                                        "meeting": ROOT + "body/%d/meeting" % n} for n, b in enumerate(bodies)]}),
            ("/meeting?", {"data": meetings, "links": links})]


def myrec(**more):
    """One row of a MyRec calendar."""
    return {"id": 2, "title": "Yoga", "start": "12/10/2026 7:30:00 PM", "end": "12/10/2026 9:30:00 PM", "allDay": "False",
            "url": 'JavaScript:OpenUrl("/info/activities/program_details.aspx?ProgramID=31")', **more}


def mobilize(n, day="2026-12-10", **more):
    """One Mobilize event with one time slot at 7 PM New York time."""
    at = int(dt.datetime.fromisoformat(day + "T19:00:00-05:00").timestamp())
    return {"id": n, "title": "Phone bank %d" % n, "timeslots": [{"id": n * 10, "start_date": at, "end_date": at + 3600}], "event_type": "PHONE_BANK",
            "location": {"venue": "A Home", "address_lines": ["1 Main St", ""], "locality": "Exampleton", "region": "ST", "postal_code": "00000"},
            "browser_url": "https://www.mobilize.us/x/event/%d/" % n, "address_visibility": "PUBLIC", "visibility": "PUBLIC",
            "contact": {"name": "A Person"}, "sponsor": {"name": "Exampleton Volunteers"}, **more}


def board_row(n, when="December 14, 2026 at 7:00 PM", mark="", agenda=True):
    """One row of a BoardBook table."""
    return ("""<tr class="
 row-for-board"> <td> %s<div>
 %s -
 Regular Meeting </div> <div class="margin-top-10"> <b class="important-page-text">Meeting Type:</b>
 Working </div> </td> <td> <div><span id='location9-%d-description'>High School </span><br /><span id='location9-%d-line1'>1 Main St.</span><br />
 <span id='location9-%d-csz'>Exampleton, ST 00000</span>&nbsp;[<a href='https://maps.example.org/'>map it</a>]</div></td><td>%s</td></tr>"""
            % (mark, when, n, n, n, "<a href=\"/Public/Agenda/40?meeting=%d\">Agenda</a>" % n if agenda else ""))


def board_page(*rows):
    """The page of a school board."""
    return "<html><title>EXAMPLETON PUBLIC SCHOOLS Public View - BoardBook Premier</title><table><th>Meeting Location</th>%s</table></html>" % "".join(rows)


class TestOparl(unittest.TestCase):
    SRC = {"type": "oparl", "system_url": SYSTEM}

    def run_it(self, *meetings, bodies=("Musterstadt",), src=None, **links):
        return fetch({**self.SRC, **(src or {})}, oparl_pages(list(meetings), bodies, **links))

    def test_a_meeting(self):
        (o,), ctx, calls = self.run_it(meeting(1), meeting(2, "2026-11-01"), meeting(3, deleted=True), dict(meeting(4), start=None))
        self.assertEqual((o.title, o.venue, o.address, o.start.isoformat(), o.end, o.category, o.source_url, ctx.parse_errors),
                         ("Rat (3. Sitzung)", "Rathaus, Saal 1", "Markt 1, 00000 Musterstadt", "2026-12-10T11:00:00-05:00", None,
                          "Public meeting", "https://www.example.org/rat", 0))
        self.assertEqual(calls[-1][0], ROOT + "body/0/meeting?modified_since=2025-12-01T00:00:00%2B00:00")
        self.assertFalse([c for c in calls if "organization" in c[0]])         # its name says enough
        self.assertTrue(ctx.recent)

    def test_the_name_of_the_committee(self):
        for name, want in (("Sitzung", "Bauausschuss"), ("Sondersitzung", "Bauausschuss (Sondersitzung)"), ("6. Sitzung", "Bauausschuss (6. Sitzung)"),
                           ("", "Bauausschuss"), ("Sitzung des Rates", "Sitzung des Rates"), ("Ratssitzung der Stadt", "Ratssitzung der Stadt"),
                           ("Sitzung wurde abgesagt | Mail vom 1.12.", "Bauausschuss (Sitzung wurde abgesagt)")):
            (o,), _ctx, calls = self.run_it(meeting(1, name=name), meeting(2, "2026-11-01", name="Sitzung"))
            self.assertEqual(o.title, want)
            self.assertLessEqual(sum("organization" in c[0] for c in calls), 1)
        past = meeting(2, "2026-11-01", name="Sitzung", organization=[ROOT + "organization/8"])
        self.assertFalse([c for c in self.run_it(meeting(1), past)[2] if "organization" in c[0]])        # nobody needs its name
        pages = [p for p in oparl_pages([meeting(1, name="Sitzung")]) if p[0] != "organization/7"]
        self.assertEqual(fetch(self.SRC, pages)[0][0].title, "Musterstadt: Sitzung")         # it cannot be read

    def test_status(self):
        for more, want in (({}, "CONFIRMED"), ({"cancelled": True}, "CANCELLED"), ({"name": "Rat (abgesagt)"}, "CANCELLED"), ({"name": "Rat entf\u00e4llt"}, "CANCELLED"),
                           ({"meetingState": "verschoben"}, "POSTPONED"), ({"meetingState": "terminiert", "cancelled": False}, "CONFIRMED")):
            self.assertEqual(self.run_it(meeting(1, **more))[0][0].status, want, more)

    def test_the_next_page(self):
        """On http, and with a bare "+" that would lose the filter."""
        nxt = "http://ratsinfo.example.org/oparl/p2?modified_since=2025-12-01T00:00:00+00:00&page=2"
        pages = [("page=2", {"data": [meeting(2, "2026-12-11"), meeting(1)], "links": {}})] + oparl_pages([meeting(1)], next=nxt)
        occs, _ctx, calls = fetch(self.SRC, pages)
        self.assertEqual(len(occs), 2)
        self.assertEqual(calls[-1][0], "https://ratsinfo.example.org/oparl/p2?modified_since=2025-12-01T00:00:00%2B00:00&page=2")
        with self.assertRaisesRegex(es.SourceError, "another host"):
            self.run_it(meeting(1), next="https://other.example.org/x")
        occs, ctx, calls = self.run_it(meeting(1), next=ROOT + "body/0/meeting?modified_since=2025-12-01T00:00:00+00:00")      # itself
        self.assertEqual((len(occs), len(calls), ctx.capped), (1, 3, False))

    def test_several_towns(self):
        with self.assertRaisesRegex(es.SourceError, "set body to one of the towns of this server: Astadt, Bstadt"):
            self.run_it(meeting(1), bodies=("Astadt", "Bstadt"))
        _o, _ctx, calls = self.run_it(meeting(1), bodies=("Astadt", "Bstadt"), src={"body": "bstadt"})
        self.assertIn("/body/1/meeting", calls[-1][0])
        with self.assertRaisesRegex(es.SourceError, "set body"):
            self.run_it(meeting(1), src={"body": "Cstadt"})

    def test_a_mirror_calendar_keeps_what_was_not_changed_lately(self):
        """A meeting that was planned long ago leaves the answer, not the town's calendar."""
        import test_faults as faults
        e = faults.world("oparl", {"system_url": SYSTEM}, oparl_pages([meeting(1), meeting(2, "2026-12-11")]))
        before = dict(e.dav.items)
        e.web.pages[-1][1] = json.dumps({"data": [meeting(1)]})
        rc, c = faults.run(e, advance_h=30)
        self.assertEqual((rc, c["missing"], c["deleted"], e.dav.items), (0, 1, 0, before), e.lines)
        self.assertIn("lists only what was changed lately", str(e.lines))

    def test_no_oparl(self):
        for pages in ([("system", [])], [("system", {"x": 1})], oparl_pages("x")):
            with self.assertRaises(es.SourceError):
                fetch(self.SRC, pages)


class TestBoardBook(unittest.TestCase):
    SRC = {"type": "boardbook", "organization": 40}

    def test_rows(self):
        page = board_page(board_row(1), board_row(2, "December 15, 2026", mark="<div>Cancelled</div>", agenda=False), board_row(3, "January 3, 2020 at 7:00 PM"),
                          "<tr class='row-for-board'><td><div>To be announced</div></td></tr>")
        (a, b), ctx, _c = fetch(self.SRC, [("Organization/40", page)])
        (o,), _ctx, _c = fetch(self.SRC, [("Organization/40", board_page(board_row(1, "December 14, 2026 4:45 PM or right after the other meeting")))])
        self.assertEqual((o.title, o.start.strftime("%H:%M")), ("Exampleton Public Schools: Regular Meeting", "16:45"))
        self.assertEqual((a.title, a.venue, a.address, a.start.strftime("%d %H:%M"), a.status, a.source_url),
                         ("Exampleton Public Schools: Regular Meeting", "High School", "1 Main St., Exampleton, ST 00000", "14 19:00", "CONFIRMED",
                          "https://meetings.boardbook.org/Public/Agenda/40?meeting=1"))
        self.assertEqual((b.status, b.start, b.day.day, b.source_url), ("CANCELLED", None, 15, "https://meetings.boardbook.org/Public/Organization/40"))
        self.assertEqual((ctx.items_seen, ctx.parse_errors), (4, 1))

    def test_a_title_of_blanks(self):
        """No backtracking over them."""
        start = time.perf_counter()
        with self.assertRaises(es.SourceError):
            fetch(self.SRC, [("Organization/40", "Meeting Location <title>x" + " " * 20000 + "</title>")])
        self.assertLess(time.perf_counter() - start, 1)

    def test_no_such_board(self):
        with self.assertRaisesRegex(es.SourceError, "number of the organization"):
            fetch(self.SRC, [("Organization/40", "<title>Public Organizations List - BoardBook Premier</title>")])


class TestMyRec(unittest.TestCase):
    SRC = {"type": "myrec", "client": "exampleton"}

    def run_it(self, *rows):
        return fetch(self.SRC, [("GetCalendarPublic", list(rows))])

    def test_programs_only(self):
        occs, ctx, calls = self.run_it(myrec(title="Men\\'s League"), myrec(start="12/10/2026 8:00:00 AM", end="12/10/2026 8:00:00 AM"),
                                       myrec(start="12/11/2026 12:00:00 AM", allDay="True"), myrec(title="A Person", url=""))
        self.assertEqual([(o.title, o.key.split(":")[1], o.start and o.start.strftime("%H:%M"), o.end and o.end.strftime("%H:%M")) for o in occs],
                         [("Men's League", "31-20261210-1930", "19:30", "21:30"), ("Yoga", "31-20261210-0800", "08:00", None), ("Yoga", "31-20261211-0000", None, None)])
        self.assertEqual(occs[0].source_url, "https://exampleton.myrec.com/info/activities/program_details.aspx?ProgramID=31")
        self.assertEqual(ctx.logs[-1][1], "myrec_skipped source=src bookings=1 (halls and fields, never taken)")
        self.assertNotIn("Person", str(ctx.logs))
        asked = urllib.parse.parse_qs(calls[0][2].decode() if isinstance(calls[0][2], bytes) else calls[0][2])
        self.assertEqual((asked["start"], asked["end"], calls[0][1]["Content-Type"]), (["2026-12-08"], ["2027-02-07"], "application/x-www-form-urlencoded"))


    def test_keys_do_not_depend_on_the_order(self):
        a, b = myrec(), myrec(start="12/10/2026 8:00:00 AM", end="12/10/2026 9:00:00 AM")
        keys = [{o.start.hour: o.key for o in self.run_it(*rows)[0]} for rows in ((a, b), (b, a))]
        self.assertEqual(keys[0], keys[1])


class TestMobilize(unittest.TestCase):
    SRC = {"type": "mobilize", "organization": 5}

    def test_slots(self):
        two = mobilize(1)
        two["timeslots"].append(dict(two["timeslots"][0], id=11, start_date=two["timeslots"][0]["start_date"] + 86400, end_date=None))
        two["timeslots"].append(dict(two["timeslots"][0], id=12, start_date=1))
        nxt = "https://api.mobilize.us/v1/organizations/5/events?cursor=c&page=2"
        occs, ctx, _c = fetch(self.SRC, [("page=2", {"data": [mobilize(2, address_visibility="PRIVATE"), mobilize(3, visibility="PRIVATE"),
                                                              mobilize(4, is_virtual=True, location=None)], "next": None}),
                                         ("/events", {"data": [two], "next": nxt})])
        self.assertEqual([(o.key.split(":")[1], o.start.strftime("%d %H:%M"), o.venue, o.address) for o in occs], [
            ("1-10", "10 19:00", "A Home", "1 Main St, Exampleton, ST 00000"), ("1-11", "11 19:00", "A Home", "1 Main St, Exampleton, ST 00000"),
            ("2-20", "10 19:00", "", "Exampleton, ST"), ("4-40", "10 19:00", "Online", "")])
        self.assertEqual((occs[0].category, occs[0].organizer, ctx.parse_errors), ("Phone bank", "Exampleton Volunteers", 0))
        self.assertNotIn("A Person", str(occs))


class TestConfigAndDiscover(unittest.TestCase):
    def test_config(self):
        load_source({"type": "oparl", "system_url": SYSTEM, "body": "x"})
        for bad, msg in (({"type": "boardbook", "organization": "40"}, "must be its number"), ({"type": "mobilize", "organization": 0}, "needs organization"),
                         ({"type": "oparl", "system_url": "ftp://x"}, "system_url must be an http")):
            with self.assertRaisesRegex(ValueError, msg):
                load_source(bad)

    def test_discover(self):
        def found(url, page):
            return es.find_sources(url, page, lambda u: None, dt.date(2026, 12, 8))
        self.assertEqual(found(SYSTEM, json.dumps({"type": "https://schema.oparl.org/1.1/System", "body": "x"})), [("oparl", {"system_url": SYSTEM})])
        self.assertIn(("boardbook", {"organization": 40}), found("https://school.example.org/", '<a href="https://meetings.boardbook.org/Public/Organization/40">Board</a>'))
        self.assertIn('name = "boardbook 40"', es.toml_source("boardbook", {"organization": 40}))
        self.assertIn(("myrec", {"client": "exampleton"}), found("https://town.example.org/", '<a href="https://exampleton.myrec.com/info/calendar/default.aspx">Rec</a>'))


if __name__ == "__main__":
    unittest.main()
