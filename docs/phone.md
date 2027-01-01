# The calendar on your phone

A calendar file that `towncal run` keeps up to date can be on every phone of the family. This is what one can look
like, with a team, a library and a town in it (made-up names and events, shown in a web page with FullCalendar):

![January 2027 as a month view: games of a hockey team, story times, a film night, a winter market](family-calendar.png)

If you have a CalDAV server (Radicale, Nextcloud and the like), let towncal write to it and add that account on the
phone instead; then you need nothing below.

## Import or subscribe?

- **Import** copies the events of this moment. A game that is moved later stays wrong on the phone, and a second
  import may enter everything twice. Good for a first look only.
- **Subscribe** gives the phone an address. It reads the file there again and again, so changes arrive by
  themselves. This is what you want, and it needs two things: a file that is written regularly and an address that
  stays the same.

## 1. Let towncal run by itself

Run `towncal schedule`, or set up the systemd timer of the README, ["Run it regularly"](../README.md#run-it-regularly).
Without it the phone reads the same old file every time.

## 2. Give the file an address

Any web server that serves plain files will do. Let towncal write into a folder of its own that the server
publishes, under a name that nobody can guess:

```toml
file = "/var/www/calendars/family-CHANGE-THIS-7f3k9q2x.ics"
```

The folder must exist and belong to the user that runs towncal. The address is then something like
`https://www.example.org/calendars/family-CHANGE-THIS-7f3k9q2x.ics`. Do not change the name later: every phone has
to subscribe again. Open the address in the phone's browser first; if it does not load there, subscribing fails too.

Who has to reach it depends on who reads it:

| Read by | The address must work from |
|---|---|
| iPhone, or an Android app such as ICSx⁵ | the phone. Your home network or your VPN is enough, but then it updates only while the phone is in it |
| Google Calendar | the internet, without a login: Google's servers read the file, not your phone |

To try it at home without a web server, for as long as the command runs:

```
mkdir -p ~/calendar-test && cp ~/family.ics ~/calendar-test/
python3 -m http.server 8000 --directory ~/calendar-test     # http://<address of this computer>:8000/family.ics
```

### Privacy

- Whoever knows the address can read the calendar, and it tells where your family is likely to be, and when. Use
  `https`, a name that cannot be guessed, and switch off the listing of the folder. Send the address only to those who
  need it.
- With Google Calendar the events are also stored at Google.
- When the address got around, rename the file in the config, delete the old one and subscribe again.

## 3. Subscribe

**iPhone and iPad** ([Apple's instructions](https://support.apple.com/en-us/102301)): in the Calendar app tap
*Calendars*, *Add Calendar*, *Add Subscription Calendar*. Enter the address and tap *Find* (iOS 18 and older:
*Subscribe*), choose a name and a color, then *Done* (*Add*).

**Android with Google Calendar** ([Google's instructions](https://support.google.com/calendar/answer/37100)): the app
cannot add an address. On a computer open calendar.google.com, at *Other calendars* click *+*, then *From URL*, and
paste the address. The calendar then appears in the app of the same account; if not, switch it on in the app's menu
or settings.

**Android without Google**: the free app [ICSx⁵](https://f-droid.org/packages/at.bitfire.icsdroid/) subscribes to an
address and shows it in the phone's calendar app. The phone itself reads the file, so an address in your home
network works.

## How long a change takes

First towncal has to run (every few hours), then the phone has to read the file again:

- iPhone: as often as its settings for fetching calendars say.
- ICSx⁵: at the interval that you set in the app.
- Google Calendar: when Google likes. Users report 12 to 24 hours, sometimes more, and there is no button for it. A
  game that is called off an hour before may not arrive in time.

So look at the team's own page before you leave for a game on a snowy evening.

## What was tested

The path above was tried from end to end on Linux with made-up events: towncal wrote the file, a web server served it,
and a program that subscribes to an address (vdirsyncer 0.21, shown with khal 0.14) read it. Then one game was moved to
another day and one event was added at the source. After the next `towncal run` and the next read the subscription
showed both, without a new import and without a double entry.

**Not tested:** the iPhone, Google Calendar and ICSx⁵. Their steps are from the makers' instructions, and the times
from what users report. Corrections are welcome.
