"""DPD (Germany).

DPD tells about a parcel only to a person in a browser: who enters the number
on its website and solves a captcha. So nothing is asked from here. (Where the
user wants it, the companion script loads the page of a followed parcel again
by itself, in the user's browser session and never past a captcha.) The
companion script passes on what DPD's parcel page (my.dpd.de) shows the user:
the steps with their days or, once the user opens it, the scans with time and
place, the state, the time of delivery and, on the
delivery day, the live view: the window, the stops left and where the van is.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from parcelmaster.carriers.base import (
    CarrierModule,
    Field,
    Found,
    TrackingEvent,
    TrackingResult,
)
from parcelmaster.status import Status

log = logging.getLogger(__name__)

#: The way in to a parcel's page. DPD wants a captcha solved there first, so
#: no server can ask for a parcel.
PAGE_URL = "https://my.dpd.de/redirect.aspx?action=1&pno={number}"
#: The length kept of each text.
MAX_TEXT = 300

#: Words that, between "wurde" and the verb, make a sentence about something else
#: than the arrival: what is about to happen, the hand-over to DPD, the sender's door.
_NOT_THE_END = r"\bwird\b|\ban dpd\b|\b(beim|vom|bei dem|von dem) (versender|absender)\b|\bkann\b"

# The sentences DPD uses, German and English. "Delivered" ends the tracking,
# so it is asked last and never for what is about to happen or did not happen.
_STEPS = (
    (
        re.compile(
            r"zurück an den (absender|versender)|rücksendung|retour"
            r"|return(ed)? to (the )?(sender|consignor)|being returned",
            re.I,
        ),
        Status.RETURNED,
    ),
    (
        re.compile(
            r"nicht (zugestellt|zustellen|angetroffen|zustellbar|möglich)|konnten? nicht"
            r"|zustellversuch"
            r"|zustellhindernis|annahme verweigert|beschädigt|verzöger|fehlgeleitet"
            r"|\b(sie|dich|euch) verpasst\b|komme noch ?(ein)?mal"
            r"|could not|not (be )?delivered|unsuccessful|refused|damaged|delay|misrouted"
            r"|missed you|sorry we missed|try again",
            re.I,
        ),
        Status.PROBLEM,
    ),
    (
        re.compile(
            r"(paketshop|pickup|abholstation)[^.]{0,200}?(abgegeben|hinterlegt|bereit|zugestellt"
            r"|noch nicht abgeholt)|zur abholung|abholbereit|kann abgeholt werden"
            r"|ready for (pick-?up|collection)"
            r"|(delivered|handed) to (a |the )?(pickup|parcel ?shop)",
            re.I,
        ),
        Status.READY_FOR_PICKUP,
    ),
    (
        re.compile(
            r"in zustellung|zustellfahrzeug|wird heute zugestellt|out for delivery"
            r"|on the delivery vehicle|will be delivered today",
            re.I,
        ),
        Status.OUT_FOR_DELIVERY,
    ),
    (
        re.compile(
            r"auftragsdaten|paketdaten|noch nicht (an dpd|bei dpd)"
            r"|order (information|data)|parcel data|not yet (been )?(handed|received)",
            re.I,
        ),
        Status.REGISTERED,
    ),
    (
        re.compile(
            # Handed over to DPD, or collected at the sender, is the start, not the end.
            rf"\b(wurde|ist)\b(?:(?!{_NOT_THE_END})[^.]){{0,80}}?\b(zugestellt|abgeholt|übergeben)\b"
            r"|\bwurde (hinterlegt in|abgestellt)\b"
            r"|^(paket )?zugestellt\b|erfolgreich zugestellt"
            r"|\b(has|was) been (delivered|collected)\b(?! (by|from) )"
            r"|^delivered\b",
            re.I,
        ),
        Status.DELIVERED,
    ),
)


def step_status(text: str) -> Status:
    """The status one sentence of DPD stands for."""
    for words, status in _STEPS:
        if words.search(text):
            return status
    return Status.IN_TRANSIT


def _words(value: Any) -> str:
    """The text of a ``{"content": [...]}`` entry, or of a plain string."""
    if isinstance(value, dict):
        value = value.get("content")
    if isinstance(value, list):
        value = " ".join(str(part).strip() for part in value[:10] if isinstance(part, str))
    return value.strip()[:MAX_TEXT] if isinstance(value, str) else ""


def _opening(text: str) -> str:
    """The first two sentences of a message: the news, without the advice after it."""
    return " ".join(re.split(r"(?<=[.!?])\s+", text)[:2])


def _time(value: Any) -> datetime | None:
    """A time as the script notes it: "2026-11-26T13:49", local."""
    try:
        return datetime.fromisoformat(value.strip()) if isinstance(value, str) else None
    except ValueError:
        return None


#: The five steps DPD's page lists, by the names the page itself gives them.
_PAGE_STEPS = {
    "Start": Status.REGISTERED,
    "OnTheRoad": Status.IN_TRANSIT,
    "DeliveryDepot": Status.IN_TRANSIT,
    "CarLoad": Status.OUT_FOR_DELIVERY,
    "Delivered": Status.DELIVERED,
}


def _page_day(value: Any, today: date) -> date | None:
    """A day as the page writes it, "24.11.": the latest such day that is not ahead."""
    found = (
        re.fullmatch(r"(\d{1,2})\.(\d{1,2})\.", value.strip()) if isinstance(value, str) else None
    )
    if not found:
        return None
    for year in (today.year, today.year - 1):
        try:
            day = date(year, int(found.group(2)), int(found.group(1)))
        except ValueError:
            continue
        if day <= today + timedelta(days=1):
            return day
    return None


def page_steps(value: Any, today: date) -> list[TrackingEvent]:
    """The steps DPD's page lists with their days, newest first.

    The page names no time of day: the steps of one day keep their order by seconds.
    """
    events = []
    for index, step in enumerate(value[:10] if isinstance(value, list) else []):
        if not isinstance(step, dict) or step.get("step") not in _PAGE_STEPS:
            continue
        text, day = _words(step.get("text")), _page_day(step.get("day"), today)
        if text and day:
            when = datetime(day.year, day.month, day.day, 0, 0, index)
            events.append(TrackingEvent(when, _PAGE_STEPS[step["step"]], text))
    events.reverse()
    return events


def page_history(value: Any) -> list[TrackingEvent]:
    """The scans DPD's page lists once its history is opened, newest first."""
    events: list[TrackingEvent] = []
    scans = value[:60] if isinstance(value, list) else []
    for scan in scans:
        if not isinstance(scan, dict):
            continue
        text, when = _words(scan.get("text")).rstrip(". "), _time(scan.get("when"))
        if not text or when is None or when.tzinfo:
            continue
        status = step_status(text)
        # Why it went wrong is worth keeping; who signed for a parcel is not ours to keep.
        more = _words(scan.get("more")).rstrip(". ")
        if more and Status.PROBLEM in (status, step_status(more)):
            status, text = Status.PROBLEM, f"{text}. {more}"[:MAX_TEXT]
        place = _words(scan.get("place"))[:80] or None
        events.append(TrackingEvent(when, status, text, place))
    # The page names the minute and lists the newest first: scans of one minute
    # keep that order by seconds.
    for index, event in enumerate(events):
        after = sum(1 for other in events[index + 1 :] if other.timestamp == event.timestamp)
        event.timestamp = event.timestamp.replace(second=min(59, after))
    events.sort(key=lambda event: event.timestamp, reverse=True)
    return events


def _left_at(events: list[TrackingEvent]) -> tuple[str | None, str]:
    """Where DPD says it left the parcel, and the scan that says so: "Briefkasten"."""
    for event in events[:6]:
        found = re.search(
            r"\b(?:hinterlegt|abgestellt) in:?\s*(\S.{0,60})", event.description, re.I
        )
        if found:
            return found.group(1).strip(), event.description
    return None, ""


#: States that outrank a history read earlier: the page may still hold the old list.
_SETTLING = (Status.DELIVERED, Status.RETURNED, Status.READY_FOR_PICKUP, Status.PROBLEM)
#: Where a parcel's way ends.
_OVER = (Status.DELIVERED, Status.RETURNED)


def _spot(value: Any) -> tuple[float, float] | None:
    """A place as the page names it: latitude and longitude."""
    if not isinstance(value, list) or len(value) != 2:
        return None
    if not all(isinstance(part, int | float) and not isinstance(part, bool) for part in value):
        return None
    return float(value[0]), float(value[1])


def _window(value: Any, now: datetime) -> tuple[datetime | None, datetime | None]:
    """The delivery window of the page's live view: two local times not far from now."""
    if not isinstance(value, dict):
        return None, None
    start, end = _time(value.get("from")), _time(value.get("to"))
    if start is None or end is None or start.tzinfo or end.tzinfo:
        return None, None
    if not timedelta(0) <= end - start <= timedelta(hours=12):
        return None, None
    if not now - timedelta(days=2) <= start <= now + timedelta(days=8):
        return None, None
    return start, end


def _stops(value: Any) -> int | None:
    """The stops the van still makes before this parcel, as the page counts them."""
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value < 1000:
        return None
    return value


class DpdDe(CarrierModule):
    id = "de.dpd"
    country = "de"
    name = "DPD"
    colour = "#dc0032"
    patterns = (re.compile(r"\d{14}"),)
    settings_fields = (
        Field("live_map", type="choice", options=("on", "off")),
        # Whether the companion script loads a followed parcel's page again by itself.
        Field("follow", type="choice", options=("off", "on")),
    )
    asks = False
    pickup_hold_days = 7

    def companion_script(self) -> str | None:
        return (Path(__file__).parent / "companion.user.js").read_text(encoding="utf-8")

    def _shown(self, payload: Any) -> list[tuple[str, dict[str, Any], TrackingResult]]:
        """Number, entry and state for each parcel DPD's page handed on."""
        parcels = payload.get("parcels") if isinstance(payload, dict) else None
        shown = []
        for parcel in (parcels if isinstance(parcels, list) else [])[:10]:
            if not isinstance(parcel, dict) or not isinstance(parcel.get("number"), str):
                continue
            number = self.normalize(parcel["number"][:40])
            if not self.matches(number):
                continue
            # The driver's note says most; the label below the bar is the fallback.
            told = [_words(parcel.get(key)) for key in ("note", "status")]
            told = [words for words in told if words]
            # What the driver says on the way counts where it changes things, such
            # as nobody met; "is out for delivery" the label says already.
            message = _opening(_words(parcel.get("message")))
            over = any(step_status(words) in _OVER for words in told)
            if message and step_status(message) in _SETTLING and not over:
                told.insert(0, message)
            now = datetime.now()
            steps = page_steps(parcel.get("steps"), now.date())
            eta_from, eta_to = _window(parcel.get("window"), now)
            stops = _stops(parcel.get("stops"))
            history = page_history(parcel.get("history"))
            # The scans as DPD lists them are the real history, with time and place;
            # else the five steps with their days, as far as they tell.
            listed = history or steps
            if listed:
                events, newest = listed, listed[0]
                later = next(
                    (
                        (state, words)
                        for state, words in zip(map(step_status, told), told, strict=True)
                        if state in _SETTLING
                        and state is not newest.status
                        # Nothing but its own end follows a parcel that arrived. Only
                        # the last of the five steps may mean "arrived at the shop".
                        and (
                            newest.status not in _OVER
                            or state in _OVER
                            or (not history and state is Status.READY_FOR_PICKUP)
                        )
                    ),
                    None,
                )
                if later:
                    # The list was read before this happened; what the page says now leads.
                    since = _time(parcel.get("when")) or datetime.now(UTC)
                    newest = TrackingEvent(since, later[0], later[1])
                    events = [newest, *listed]
                going = newest.status not in (Status.DELIVERED, Status.RETURNED)
                van = _spot(parcel.get("van")) if going else None
                place, scan = _left_at(events) if newest.status is Status.DELIVERED else (None, "")
                words = newest.description
                if place and scan != words:
                    words = f"{words}. {scan}"[:MAX_TEXT]  # delivered, and where to
                result = TrackingResult(
                    status=newest.status,
                    description=words,
                    left_at=place,
                    location=newest.location,
                    events=events,
                    eta_from=eta_from if going else None,
                    eta_to=eta_to if going else None,
                    keep_window=not going or eta_from is None,
                    stops_left=stops if going else None,
                    van=van,
                    home=_spot(parcel.get("home")) if van else None,
                )
                shown.append((number, parcel, result))
                continue
            if not told:
                if eta_from is None:
                    continue
                # The live view alone, with no word on the state: only the window is news.
                result = TrackingResult(
                    status=Status.OUT_FOR_DELIVERY,
                    eta_from=eta_from,
                    eta_to=eta_to,
                    stops_left=stops,
                    live_only=True,
                )
                shown.append((number, parcel, result))
                continue
            status = next(
                (s for s in map(step_status, told) if s is not Status.IN_TRANSIT),
                Status.IN_TRANSIT,
            )
            van, home = _spot(parcel.get("van")), _spot(parcel.get("home"))
            going = status not in (Status.DELIVERED, Status.RETURNED)
            if going and status is Status.IN_TRANSIT and (van or stops is not None):
                status = Status.OUT_FOR_DELIVERY  # the van is on its round with it
            result = TrackingResult(
                status=status,
                description=told[0],
                collect=True,  # the page shows the state, not the way there
                told_at=_time(parcel.get("when")) if not going else None,
                eta_from=eta_from if going else None,
                eta_to=eta_to if going else None,
                keep_window=not going or eta_from is None,
                stops_left=stops if going else None,
                van=van if going else None,
                home=home if going and van else None,
            )
            shown.append((number, parcel, result))
        return shown

    def take_from_companion(self, payload: Any) -> list[tuple[str, TrackingResult]]:
        """What DPD's parcel page showed in the user's browser."""
        return [(number, result) for number, _, result in self._shown(payload)]

    def discover(self, payload: Any) -> list[Found]:
        return [
            Found(
                number=number,
                title=_words(parcel.get("sender"))[:200],
                settled=result.status in (Status.DELIVERED, Status.RETURNED),
            )
            for number, parcel, result in self._shown(payload)
        ]

    def describe_companion_news(self, payload: Any, known: set[str]) -> list[str]:
        lines = []
        for number, parcel, result in self._shown(payload):
            parts = parcel.get("parts")
            names = (
                [p[:40] for p in parts[:60] if isinstance(p, str)]
                if isinstance(parts, list)
                else []
            )
            lines.append(
                f"{number} ({'tracked' if number in known else 'not tracked'}), {result.status}"
                f", stage {parcel.get('stage')!r:.6}, van {'yes' if result.van else 'no'}"
                f", window {'yes' if result.eta_from else 'no'}, stops {result.stops_left}"
                f", {len(result.events)} event(s)"
                f", parts {' '.join(names)}"
            )
        return lines

    def normalize(self, tracking_number: str) -> str:
        # A scanner reads the barcode with a "%" in front.
        number = super().normalize(tracking_number).lstrip("%")
        # The label prints a check character after the fourteen digits.
        if re.fullmatch(r"\d{14}[0-9A-Z]", number):
            return number[:14]
        # The line below the barcode: seven digits of the postal code, the parcel
        # number, service and country, and a check character.
        if re.fullmatch(r"\d{27}[0-9A-Z]?", number):
            return number[7:21]
        return number

    def tracking_url(self, tracking_number: str, extra: dict[str, str], language: str) -> str:
        return PAGE_URL.format(number=tracking_number)

    def extract_from_url(self, url: str) -> str | None:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if not any(host == site or host.endswith("." + site) for site in ("dpd.de", "dpd.com")):
            return None
        query = parse_qs(parsed.query)
        candidates = [
            value
            for key in ("parcelNumber", "parcelno", "pknr", "pno", "query", "match")
            for value in query.get(key, [])
        ]
        candidates += re.findall(r"/parcel/([0-9A-Za-z]{14,15})(?:/|$)", parsed.path)
        for candidate in candidates:
            number = self.normalize(candidate)
            if self.matches(number):
                return number
        return None


MODULE = DpdDe()
