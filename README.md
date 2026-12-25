# Parcel Master

Self-hosted parcel tracking. One overview for everything that is on its way,
with one small module per carrier.

- **Carrier modules.** Each carrier is a folder of its own, sorted by country
  (`carriers/de/dhl`). A new carrier is a new folder; nothing else changes.
- **Shipments with parcels.** An order that arrives in two parcels stays one
  entry, with both parcels listed under it.
- **Overview by arrival.** Needs you, today, tomorrow, this week, later. Each
  entry shows when it was last checked.
- **Notifications.** Browser push (installable as an app) and
  [Apprise](https://github.com/caronc/apprise) for Gotify, ntfy, Telegram,
  e-mail and many more. Quiet hours included. A bell on each parcel sends a
  short reminder before its delivery window opens. Each shipment can be
  switched to silent: it is still looked up, but sends nothing.
- **Careful with limits.** A daily lookup budget per carrier, and a saver that
  rests at night, asks rarely while a parcel is only announced or still days
  away, and speeds up on the delivery day.
- **Languages.** English and German. A new language is one JSON file; anything
  missing falls back to English.
- **Demo mode.** Optional, with made-up parcels and a private sandbox per
  visitor.

## Carriers

| Country | Carrier | How | Needs |
| --- | --- | --- | --- |
| DE | DHL | Reads the public tracking of dhl.de; with an app's key and secret, the official "Parcel DE Tracking" API | Nothing. Optionally a free app at [developer.dhl.com](https://developer.dhl.com) with "Parcel DE Tracking" enabled; no business account needed |
| DE | Hermes | Reads the public tracking of myhermes.de | Nothing |
| DE | GLS | Reads the open status GLS gives for a parcel number: stage and delivery window. The history, the live window and the stops left stand only on GLS' own tracking page; the companion script passes them on while you have that page open, and in between Parcel Master notes each new stage itself | Nothing |
| DE | DPD | DPD tells about a parcel only in a browser, after a captcha, so nothing is looked up from the server. The companion script passes on what DPD's parcel page (my.dpd.de) shows while you have it open: the steps with their days (the scans with time and place once you open the history there), the state, the time of delivery and, on the delivery day, the live view (window, stops left, the van on the map), which the page renews by itself. Off by default: the script can load the page of a followed parcel again every few minutes in your browser session (never past a captcha). The link on the card opens DPD's captcha page for the parcel | Nothing |
| DE | Amazon | Reads the order history of your account with [amazon-orders](https://github.com/alexdlaird/amazon-orders) | Account e-mail and password; the two-step secret key if two-step verification is on |

A demo carrier (`DEMO` followed by digits) exists for the demo mode and for
development.

### Companion script

Optional: one userscript for your browser (Tampermonkey or Violentmonkey),
installed from Settings → Carriers. On the pages of DHL, Hermes, GLS, DPD and Amazon it
passes on to your Parcel Master what the page shows you, such as the live
delivery window and the stops left, and adds buttons to take a shipment. It
asks the carriers nothing itself, sends only to your server, and only what
Parcel Master reads: a parcel's state, history and window, not the names and
addresses a carrier's page may hold besides. While the live
view of DHL, GLS or DPD is open, the van's position is passed on too and shown
on a small map on the card (tiles from OpenStreetMap, loaded by your browser);
this can be switched off in that carrier's settings. The script
manager updates it from your server whenever a new version is there; if your
server sits behind a login the update check cannot pass, install it again
from the settings after an update.

### Amazon

Amazon offers customers no tracking API. The Amazon module therefore signs in
to amazon.de like a browser and reads the orders of the last 30 days, every
three hours. Each order with something on its way becomes a shipment. As soon
as Amazon names carrier and tracking number and that carrier's module is set
up, the parcel is handed over to it ("Amazon via DHL"). Until that carrier
itself tells of the parcel, the card goes on showing what Amazon reports, put
into the language you chose where the module knows the sentence. For a carrier
nobody can ask, such as DPD, Amazon's word also counts later, whenever Amazon
knows the parcel further along.

An order that is missing from Amazon's list, because it is older than 30 days
or the list came up short, is asked for by its number and simply goes on. Only
one Amazon no longer knows at all, most likely cancelled, is shown as a
problem ("No longer listed, perhaps cancelled") once it has been missing for a
day.

Things to know:

- Amazon sometimes answers the sign-in with a JavaScript check. The image
  ships a headless Chromium that the amazon-orders library uses to pass it.
  This works on a best-effort basis.
- Amazon may ask for a captcha or an approval that only a person can give.
  The module then stops and says so; it does not keep trying, so the account
  is not locked. Sign in once in a browser and sync again.
- With two-step verification the module needs the secret key of an
  authenticator app, because nobody can type a code for the server.
- You connect the account under Settings → Carriers. The sign-in is checked
  first; only credentials that work are kept, and "Log out" removes them
  again together with the stored session.
- The password is stored unencrypted in the data directory, like the API keys.
- Amazon changes its pages from time to time. If orders stop showing up,
  update the image; the parsing lives in the amazon-orders library.

## Run it

```bash
docker run -d --name parcelmaster -p 8000:8000 -v parcelmaster-data:/data ghcr.io/jake-double-one/parcel-master:main
```

Or use the [docker-compose.yml](docker-compose.yml) in this repository. Then
open <http://localhost:8000>, go to **Settings → Carriers** and enter your
keys.

Backup: Settings → Data exports every shipment as it stands, with its history,
archive and bin, and reads such a file back in. The settings are not in it,
for the passwords and keys they hold; a copy of the data folder holds those too.

The app runs as user id 10001. A folder of your own mounted at `/data`, instead
of the named volume, must be writable for that user.

Image tags: `main` follows the main branch and is the one to use for now.
The last ten builds of it are also kept as `sha-<commit>`, to go back to if a
new one misbehaves. A release will carry its version and `latest`; none has
been tagged yet.
Which build runs is in the first line of the log and under Settings → Status,
e.g. `Parcel Master 0.1.0, build 65c4e1f, companion script 1.11`.

### Configuration

Everything you change while the app runs (keys, polling, notifications,
language) lives in the settings dialog and is stored in `/data`. The
environment only holds what belongs to the deployment:

| Variable | Default | Meaning |
| --- | --- | --- |
| `PM_PASSWORD` | empty | Password for the built-in login. Empty means no login: put the app behind a reverse proxy that authenticates (Authentik, Authelia, ...). |
| `PM_DEMO` | `false` | Offer the demo mode. |
| `PM_PUSH_CONTACT` | `mailto:parcelmaster@localhost` | Contact address sent to browser push services. Use a real `mailto:` or `https:` address of yours. |
| `PM_DATA_DIR` | `/data` | Where the database and extra language files live. |
| `PM_SCHEDULER` | `true` | Run the background checks. |
| `PM_LOG_LEVEL` | `info` | How much goes into the log (`debug`, `info`, `warning`). The newest lines are also shown under Settings → Status → Log. Postal codes are masked as `***`. |
| `FORWARDED_ALLOW_IPS` | `*` | Addresses whose `X-Forwarded-For`/`-Proto` headers are believed (read by uvicorn). Set it to your reverse proxy's address, e.g. `172.18.0.5`, so nobody else can pose as another client. |

Without `PM_PASSWORD` anyone who can reach the port can read and change
everything, including stored API keys. Do not expose it directly.

The app turns away changes that a page on another site asks the browser
for (it checks `Sec-Fetch-Site` and `Origin`), so a neighbouring site on the
same domain cannot use your session. Failed logins slow down every attempt
once there are many of them, whatever address they claim to come from. A
logout ends its session for good, and a new `PM_PASSWORD` ends all sessions.

Push notifications need HTTPS and a server that can reach the internet. On
iPhone, add the app to the home screen first.

## How often it asks

All times below follow from one setting, the **interval** under Settings →
General (default 120 minutes, never below 15). The background loop looks every
30 seconds for what is due.

A parcel that a carrier module tracks by its number:

| State of the parcel | Asked again after | With the default |
| --- | --- | --- |
| On its way | the interval | 2 h |
| No news for more than 3 days | twice the interval | 4 h |
| The day before it is expected | 1 h, or the interval if shorter | 1 h |
| On the day it is expected, not yet out for delivery | 30 min, or the interval if shorter | 30 min |
| Out for delivery | a quarter of the interval, at least 15 min | 30 min |
| Ready for pickup | three times the interval | 6 h |
| Only announced (saver on) | 6 h, or the interval if that is longer | 6 h |
| Delivery more than 1.5 days away (saver on) | 12 h, or the interval if longer | 12 h |
| Delivered, returned | never | |
| After a failed lookup | 5, 15, 30, 60 min, then the interval (at least 60 min) | |

The **night rest** (on by default, 22:00 to 06:00) is a setting of its own:
nothing is asked on its own then, and what became due waits for the morning.
With its "last call" everything is asked once more as the rest begins.

DHL on the day of delivery, while the parcel is out for delivery:

| Source | Situation | Asked again after |
| --- | --- | --- |
| Parcel DE Tracking API (key and secret) | no window yet, or it starts in more than 30 min | 10 min |
| | window starts within 30 min or is running | 5 min |
| | window of 30 min or less, starting within 15 min | 1 min |
| | more than 2 h past the window | 10 min |
| dhl.de without the API | | as in the table above (30 min) |
| Companion script, tab with the live tracking open | more than 5 stops left | 5 min |
| | 5 stops or fewer | 1 min |

The companion's live news stand for 10 minutes against an ordinary answer.
While DHL's page counts fewer than 10 stops and the script passes them on, the DHL API
is not asked at all: one lookup follows an hour after the script's last word,
unless that word was "delivered".

Amazon, which is read as a whole account and not parcel by parcel:

| What | How often |
| --- | --- |
| Sync of the orders | every 3 h; you can choose 30 min to 24 h under Settings → Carriers |
| While Amazon itself has a parcel out for delivery | every 30 min at most |
| An order whose delivery window is near (30 min before until 2 h after) | that one order every 10 min |
| …while the shop names the stops left | every 5 min |
| …with fewer than 5 stops left | every 2 min |
| "Sync now" by hand | at most once a minute |
| Companion script on Amazon's tracking page | reads the page every 15 s while it is open |

A parcel that Amazon handed to a carrier ("Amazon via DHL") is asked about at
that carrier like any other parcel.

Under Settings → Carriers each carrier can be switched off: then nothing is
asked, suggested or handed over to it, and its shipments stay as they are.
"Ask now" there asks a carrier about all of its open parcels at once, at most
once a minute.

Limits that keep a mistake from asking without end: a parcel is not asked
about twice within 10 seconds, a carrier gets at most 100 tries in any hour,
and DHL gives at most 250 answers a day with an API key alone, 1000 otherwise
(change it per carrier under Settings → Carriers).

Housekeeping: delivered shipments move to the archive after 3 days (Settings →
General), the bin is emptied after 14 days, and a parcel without news for 4
days is reported as stuck.

## Develop

Backend (Python 3.13+, [uv](https://docs.astral.sh/uv/)):

```bash
cd backend
uv sync
PM_DEMO=1 PM_DEMO_CARRIER=1 uv run uvicorn parcelmaster.asgi:app --reload
```

Frontend (Node 22+), in a second terminal:

```bash
cd frontend
npm install
npm run dev
```

Checks:

```bash
cd backend && uv run ruff check . && uv run pytest
```

```bash
cd frontend && npm run check && npm test && npm run build
```

## Add a carrier

Create `backend/parcelmaster/carriers/<country>/<name>/__init__.py` and expose
a `MODULE`:

```python
import re

from parcelmaster.carriers.base import (
    CarrierError, CarrierModule, Field, TrackingEvent, TrackingResult, TrackRequest,
)
from parcelmaster.status import Status


class Example(CarrierModule):
    id = "de.example"            # "<country>.<name>"
    country = "de"
    name = "Example Post"
    patterns = (re.compile(r"EX\d{10}"),)          # shapes of its tracking numbers
    settings_fields = (Field("api_key", type="secret", required=True),)
    parcel_fields = ()                              # per-parcel extras, e.g. postal code
    default_daily_budget = 500                      # or None for no limit

    def tracking_url(self, tracking_number, extra, language):
        return f"https://example.org/track/{tracking_number}"

    async def track(self, request: TrackRequest, http) -> TrackingResult:
        response = await http.get(
            "https://api.example.org/track",
            params={"id": request.tracking_number},
            headers={"Authorization": request.settings["api_key"]},
        )
        if response.status_code == 404:
            raise CarrierError("not_found")
        data = response.json()
        return TrackingResult(status=Status.IN_TRANSIT, description=data["text"])


MODULE = Example()
```

A service that knows the shipments itself, like a shop account, subclasses
`ImporterModule` instead and implements `sync()`; see `carriers/de/amazon`.

The module is picked up on the next start. The settings dialog builds its
fields from `settings_fields`. Labels go into `locales/en.json` next to the
module:

```json
{ "settings": { "api_key": { "label": "API key", "help": "Where to get it." } } }
```

Map whatever the carrier reports onto the shared statuses in
[`status.py`](backend/parcelmaster/status.py), and add a test with a recorded
answer like the one for DHL in `backend/tests`.

## Add a language

Copy `backend/parcelmaster/locales/en.json` to `<code>.json`, set `meta.name`
and translate what you like. Keys you leave out are shown in English.

To add or override texts without rebuilding the image, put the file into
`/data/locales/`.

## License

[PolyForm Noncommercial 1.0.0](LICENSE.md): use, change and share it for any
noncommercial purpose. Commercial use is not permitted.
