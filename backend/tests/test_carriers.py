import json
from datetime import datetime
from pathlib import Path

import httpx
import pytest

from parcelmaster.carriers.base import CarrierError, TrackRequest
from parcelmaster.carriers.de.dhl import MODULE as DHL
from parcelmaster.carriers.de.dhl import parse_parcel_de, parse_response, parse_web_response
from parcelmaster.carriers.de.dpd import MODULE as DPD
from parcelmaster.carriers.de.dpd import step_status as dpd_step
from parcelmaster.carriers.de.gls import MODULE as GLS
from parcelmaster.carriers.de.gls import parse_response as gls_parse
from parcelmaster.carriers.de.gls import read_window as gls_window
from parcelmaster.carriers.de.gls import step_status as gls_step
from parcelmaster.carriers.de.hermes import MODULE as HERMES
from parcelmaster.carriers.de.hermes import parse_response as hermes_parse
from parcelmaster.carriers.demo import MODULE as DEMO
from parcelmaster.carriers.registry import discover
from parcelmaster.status import Status, aggregate

FIXTURES = Path(__file__).parent / "fixtures"


def request(number="00340434161094042557", **settings):
    return TrackRequest(
        number, {"postal_code": "50667"}, settings, "de", datetime.now().astimezone()
    )


def test_discovery_finds_modules_and_their_texts():
    registry = discover()
    assert {"de.dhl", "demo"} <= {module.id for module in registry.all()}
    assert registry.locales["de"]["carrier.de.dhl.settings.api_key.label"] == "API-Schlüssel"


def test_dhl_recognises_its_numbers_and_links():
    assert DHL.matches("0034 0434 1610 9404 2557")
    assert DHL.matches("JJD000390007812345678")
    assert not DHL.matches("DEMO1234")
    link = (
        "https://www.dhl.de/de/privatkunden/pakete-empfangen/verfolgen.html?piececode=003404341610"
    )
    assert DHL.extract_from_url(link) == "003404341610"
    assert DHL.extract_from_url("https://example.com/?piececode=003404341610") is None
    assert "piececode=123&zip=50667" in DHL.tracking_url("123", {"postal_code": "50667"}, "de")


def test_dhl_response_is_mapped_to_the_common_model():
    result = parse_response(json.loads((FIXTURES / "dhl_transit.json").read_text()))
    # The API says "transit"; only the text reveals it is on the van.
    assert result.status is Status.OUT_FOR_DELIVERY
    assert result.location == "Köln"
    assert result.eta_from == datetime(2026, 11, 16, 11, 30)
    assert result.eta_to == datetime(2026, 11, 16, 13, 30)
    assert [event.status for event in result.events] == [
        Status.OUT_FOR_DELIVERY,
        Status.IN_TRANSIT,
        Status.REGISTERED,
    ]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Die Sendung liegt in der PACKSTATION 123 zur Abholung bereit.", Status.READY_FOR_PICKUP),
        ("The shipment is ready for pick-up at the parcel shop.", Status.READY_FOR_PICKUP),
        ("Die Sendung wird zurück an den Absender geschickt.", Status.RETURNED),
        ("Die Sendung wurde im Paketzentrum bearbeitet.", Status.IN_TRANSIT),
    ],
)
def test_dhl_fine_grained_status_from_text(text, expected):
    payload = {"shipments": [{"status": {"statusCode": "transit", "description": text}}]}
    assert parse_response(payload).status is expected


async def run_dhl(handler, **settings):
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        return await DHL.track(request(**settings), http)


@pytest.mark.anyio
async def test_dhl_sends_key_and_postal_code():
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["key"] = req.headers["DHL-API-Key"]
        seen["params"] = dict(req.url.params)
        return httpx.Response(200, json=json.loads((FIXTURES / "dhl_transit.json").read_text()))

    result = await run_dhl(handler, api_key="secret", prefer="api")
    assert result.status is Status.OUT_FOR_DELIVERY
    assert seen["key"] == "secret"
    assert seen["params"]["recipientPostalCode"] == "50667"
    assert seen["params"]["trackingNumber"] == "00340434161094042557"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("status", "code"),
    [(404, "not_found"), (429, "rate_limited"), (503, "unavailable")],
)
async def test_dhl_errors_become_readable_codes(status, code):
    with pytest.raises(CarrierError) as caught:
        await run_dhl(lambda req: httpx.Response(status, json={}), api_key="secret", prefer="api")
    assert caught.value.code == code


def test_dhl_website_answer_is_mapped_to_the_common_model():
    result = parse_web_response(json.loads((FIXTURES / "dhl_web_transit.json").read_text()))
    assert result.status is Status.IN_TRANSIT
    assert result.description.startswith("Die Sendung ist in der Region des Empfängers")
    assert result.eta_from == datetime(2026, 11, 18, 0, 0)
    assert result.eta_to == datetime(2026, 11, 18, 23, 59)
    assert [event.status for event in result.events] == [
        Status.IN_TRANSIT,
        Status.IN_TRANSIT,
        Status.IN_TRANSIT,
        Status.REGISTERED,
    ]
    assert result.events[0].timestamp.isoformat() == "2026-11-18T02:11:56+01:00"


def web_answer(**changes):
    payload = json.loads((FIXTURES / "dhl_web_transit.json").read_text())
    details = payload["sendungen"][0]["sendungsdetails"]
    for key, value in changes.items():
        if key in details["sendungsverlauf"]:
            details["sendungsverlauf"][key] = value
        else:
            details[key] = value
    return payload


def test_dhl_website_states():
    assert parse_web_response(web_answer(fortschritt=4)).status is Status.OUT_FOR_DELIVERY
    delivered = parse_web_response(web_answer(fortschritt=5, istZugestellt=True))
    assert delivered.status is Status.DELIVERED
    assert delivered.eta_from is None
    assert parse_web_response(web_answer(ruecksendung=True)).status is Status.RETURNED
    with pytest.raises(CarrierError) as caught:
        parse_web_response({"sendungen": [{"id": "1", "sendungNichtGefunden": {}}]})
    assert caught.value.code == "not_found"
    with pytest.raises(CarrierError) as caught:
        parse_web_response({"sendungen": [], "rateLimited": True})
    assert caught.value.code == "rate_limited"


@pytest.mark.anyio
async def test_dhl_without_key_asks_the_website_once():
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req.url.path.rsplit("/", 1)[1])
        assert "DHL-API-Key" not in req.headers
        assert req.url.params["piececode"] == "00340434161094042557"
        return httpx.Response(200, json=web_answer())

    assert (await run_dhl(handler)).status is Status.IN_TRANSIT
    assert calls == ["search"]


@pytest.mark.anyio
async def test_dhl_website_turning_us_away_is_reported():
    with pytest.raises(CarrierError) as caught:
        await run_dhl(lambda req: httpx.Response(404, text="<html>Not Found</html>"))
    assert caught.value.code == "unavailable"
    assert "404" in caught.value.detail


@pytest.mark.parametrize(
    ("number", "status"),
    [
        ("DEMO0001", Status.REGISTERED),
        ("DEMO0002", Status.IN_TRANSIT),
        ("DEMO0003", Status.OUT_FOR_DELIVERY),
        ("DEMO0004", Status.READY_FOR_PICKUP),
        ("DEMO0005", Status.DELIVERED),
        ("DEMO0006", Status.PROBLEM),
    ],
)
def test_demo_carrier_scenarios(number, status):
    now = datetime.now().astimezone()
    result = DEMO.simulate(TrackRequest(number, {}, {}, "en", now), now)
    assert result.status is status
    assert result.events[-1].description == result.description


def test_aggregate_prefers_what_needs_attention():
    assert aggregate([Status.DELIVERED, Status.IN_TRANSIT]) is Status.IN_TRANSIT
    assert aggregate([Status.IN_TRANSIT, Status.PROBLEM]) is Status.PROBLEM
    assert aggregate([Status.DELIVERED, Status.DELIVERED]) is Status.DELIVERED
    assert aggregate([]) is Status.UNKNOWN


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_dhl_falls_back_to_the_website_if_the_key_is_refused():
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "api-eu.dhl.com":
            return httpx.Response(401, json={})
        if req.url.path.endswith("/search"):
            return httpx.Response(200, json=web_answer())
        return httpx.Response(403, text="no")

    assert (await run_dhl(handler, api_key="refused", prefer="api")).status is Status.IN_TRANSIT


@pytest.mark.anyio
async def test_dhl_prefers_the_website_and_keeps_the_api_in_reserve():
    hosts = []

    def handler(req: httpx.Request) -> httpx.Response:
        hosts.append(req.url.host)
        if req.url.host == "www.dhl.de":
            return httpx.Response(404, text="<html>Not Found</html>")
        return httpx.Response(200, json=json.loads((FIXTURES / "dhl_transit.json").read_text()))

    assert (await run_dhl(handler, api_key="k")).status is Status.OUT_FOR_DELIVERY
    assert hosts[0] == "www.dhl.de"
    assert hosts[-1] == "api-eu.dhl.com"


def test_dhl_budget_depends_on_the_way_it_asks():
    assert DHL.budget({}) == 1000
    assert DHL.budget({"api_key": "k"}) == 1000
    assert DHL.budget({"api_key": "k", "prefer": "api"}) == 250
    assert DHL.budget({"api_key": "k", "api_secret": "s", "prefer": "api"}) == 1000
    assert not DHL.scarce({"api_key": "k", "api_secret": "s", "prefer": "api"})
    assert DHL.source({"api_key": "k"}) == "website_api"
    assert DHL.source({"prefer": "api"}) == "website"


def test_dhl_reads_the_stops_left_from_live_tracking():
    from parcelmaster.carriers.de.dhl import live_stops

    assert live_stops({"state": "OK", "countdownTextKey": "CD20"}) == (20, True)
    assert live_stops({"state": "ok", "countdownTextKey": "CD01"}) == (1, False)
    assert live_stops({"state": "ok", "countdownTextKey": "CD02", "countdown": 4}) == (4, False)
    assert live_stops({"state": "ok", "countdownTextKey": "CD02"}) == (9, True)
    assert live_stops({"state": "notavailable", "countdownTextKey": "CD20"}) == (None, False)
    assert live_stops({"state": "ok"}) == (None, False)

    payload = web_answer(fortschritt=4)
    payload["sendungen"][0]["sendungsdetails"]["liveTracking"] = {
        "state": "ok",
        "countdownTextKey": "CD10",
        "timeframe": {"from": "2026-11-18T12:30:00+01:00", "to": "2026-11-18T14:00:00+01:00"},
    }
    result = parse_web_response(payload)
    assert (result.stops_left, result.stops_about) == (10, True)
    # The script brings these on: lookups of our own wait an hour after its last word.
    # Ten stops and more: the usual pace. Fewer: only the script is listened to.
    ((_, far),) = DHL.take_from_companion(payload)
    assert (far.stops_left, far.hold_minutes, far.again_in_minutes) == (10, None, None)
    payload["sendungen"][0]["sendungsdetails"]["liveTracking"]["countdownTextKey"] = "CD02"
    ((_, live),) = DHL.take_from_companion(payload)
    assert (live.stops_left, live.hold_minutes, live.again_in_minutes) == (9, 60, None)
    del payload["sendungen"][0]["sendungsdetails"]["liveTracking"]
    ((_, plain),) = DHL.take_from_companion(payload)
    assert plain.hold_minutes is None
    assert result.eta_from.isoformat() == "2026-11-18T12:30:00+01:00"


def test_dhl_parcel_de_answer_is_mapped_to_the_common_model():
    result = parse_parcel_de((FIXTURES / "dhl_parcel_de.xml").read_text())
    assert result.status is Status.OUT_FOR_DELIVERY
    assert result.description.startswith("Die Sendung wurde in das Zustellfahrzeug geladen")
    assert (result.eta_from, result.eta_to) == (
        datetime(2026, 11, 18, 12, 30),
        datetime(2026, 11, 18, 14, 0),
    )
    assert [(e.timestamp, e.location) for e in result.events][-2:] == [
        (datetime(2026, 11, 17, 14, 55), "Leipzig"),
        (datetime(2026, 11, 17, 3, 36), None),
    ]
    assert result.events[-1].status is Status.REGISTERED
    with pytest.raises(CarrierError) as caught:
        parse_parcel_de('<data><data name="piece-status-public-list" code="100"/></data>')
    assert caught.value.code == "not_found"
    # DHL answers, but only to say it has nothing for this number and postal code.
    nothing = (
        '<data><data name="piece-status-public-list" code="57"><data name="piece-status-public" '
        'searched-piece-code="10000000000001" piece-status="57" piece-status-desc="Zur '
        'vorgegebenen PLZ sind keine Informationen verfügbar" /></data></data>'
    )
    with pytest.raises(CarrierError) as caught:
        parse_parcel_de(nothing)
    assert caught.value.code == "not_found"


@pytest.mark.anyio
async def test_dhl_with_key_and_secret_asks_parcel_de_tracking():
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["host"], seen["auth"] = req.url.host, req.headers["Authorization"]
        seen["xml"] = req.url.params["xml"]
        return httpx.Response(200, text=(FIXTURES / "dhl_parcel_de.xml").read_text())

    result = await run_dhl(handler, api_key="key", api_secret="secret", prefer="api")
    assert result.status is Status.OUT_FOR_DELIVERY
    assert seen["host"] == "api-eu.dhl.com"
    assert seen["auth"] == "Basic a2V5OnNlY3JldA=="  # key:secret
    assert 'piece-code="00340434161094042557" zip-code="50667"' in seen["xml"]
    assert 'request="get-status-for-public-user"' in seen["xml"]


def test_dhl_follows_the_delivery_day_ever_more_closely():
    from parcelmaster.carriers.de.dhl import round_pace

    def at(hour, minute):
        return datetime(2026, 11, 18, hour, minute)

    wide = (at(12, 30), at(14, 0))
    assert round_pace(None, None, at(9, 0)) == 10  # no window yet
    assert round_pace(at(0, 0), datetime(2026, 11, 18, 23, 59), at(9, 0)) == 10  # only a day
    assert round_pace(*wide, at(11, 0)) == 10
    assert round_pace(*wide, at(12, 0)) == 5  # half an hour before it starts
    assert round_pace(*wide, at(14, 30)) == 5  # late, but still on its way
    assert round_pace(*wide, at(17, 0)) == 10
    narrow = (at(13, 10), at(13, 40))
    assert round_pace(*narrow, at(12, 45)) == 5
    assert round_pace(*narrow, at(12, 55)) == 1  # narrowed down and nearly due


# -- Hermes ---------------------------------------------------------------


def hermes_answer(**changes):
    shipment = json.loads((FIXTURES / "hermes_transit.json").read_text())[0]
    return [{**shipment, **changes}]


def hermes_step(text, code="", mood="HAPPY"):
    step = {"status": mood, "parcelStatus": code, "historyText": text}
    return {**step, "timestamp": "2026-11-24T08:00:00Z"}


def test_hermes_recognises_its_numbers_and_links():
    assert HERMES.matches("H1000730000826301046")
    assert HERMES.matches("1234 5678 9012 34")
    assert not HERMES.matches("JJD000390016886395774")
    link = "https://www.myhermes.de/empfangen/sendungsverfolgung/sendungsinformation"
    assert HERMES.extract_from_url(f"{link}#H1000730000826301046") == "H1000730000826301046"
    assert HERMES.extract_from_url("https://example.org/#H1000730000826301046") is None
    assert HERMES.tracking_url("12345678901234", {}, "de") == f"{link}#12345678901234"


def test_hermes_history_is_sorted_and_carries_the_window():
    result = hermes_parse(hermes_answer())
    assert result.status is Status.IN_TRANSIT
    assert result.description == "Die Sendung wurde im Hermes Logistikzentrum sortiert."
    assert [event.status for event in result.events] == [
        Status.IN_TRANSIT,
        Status.IN_TRANSIT,
        Status.REGISTERED,
    ]
    assert result.eta_from.isoformat() == "2026-11-24T09:00:00+00:00"
    assert result.eta_to.isoformat() == "2026-11-24T13:00:00+00:00"


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        (
            {"parcelProgress": [hermes_step("Die Sendung befindet sich in der Zustellung.")]},
            Status.OUT_FOR_DELIVERY,
        ),
        ({"parcelProgress": [hermes_step("Die Sendung wurde zugestellt.")]}, Status.DELIVERED),
        ({"parcelAttributes": {"delivered": True}}, Status.DELIVERED),
        ({"viewParameters": {"readyForCollection": True}}, Status.READY_FOR_PICKUP),
        ({"viewParameters": {"collected": True}}, Status.DELIVERED),
        (
            {
                "parcelProgress": [
                    hermes_step("Die Sendung liegt im PaketShop zur Abholung bereit.")
                ]
            },
            Status.READY_FOR_PICKUP,
        ),
        (
            {
                "parcelProgress": [
                    hermes_step("Der Empfänger wurde nicht angetroffen.", mood="UNHAPPY")
                ]
            },
            Status.PROBLEM,
        ),
        ({"viewParameters": {"deliveryFailedAttempt": "2026-11-24T10:00:00Z"}}, Status.PROBLEM),
        (
            {"parcelAttributes": {"returnDeliveredTimestamp": "2026-11-24T10:00:00Z"}},
            Status.RETURNED,
        ),
        ({"parcelProgress": [hermes_step("", code="RETURN_DELIVERED_TO_SENDER")]}, Status.RETURNED),
        ({"parcelProgress": []}, Status.REGISTERED),
        ({"viewParameters": {"readyForParcelBoxCollection": True}}, Status.READY_FOR_PICKUP),
        ({"parcelAttributes": {"shipmentStopped": True}}, Status.PROBLEM),
        # Not delivered yet, whatever the word "zugestellt" suggests.
        (
            {
                "parcelProgress": [
                    hermes_step("Die Sendung wird voraussichtlich morgen zugestellt.")
                ]
            },
            Status.IN_TRANSIT,
        ),
        (
            {"parcelProgress": [hermes_step("Die Sendung konnte nicht zugestellt werden.")]},
            Status.PROBLEM,
        ),
        # Loaded onto the van, as Hermes really words it: "wurde" is the loading.
        (
            {
                "parcelAttributes": {"delivered": False},
                "parcelProgress": [
                    hermes_step(
                        "Die Sendung wurde ins Zustellfahrzeug geladen und wird "
                        "voraussichtlich heute zugestellt.",
                        code="DELIVERY_TOUR_STARTED",
                    )
                ],
            },
            Status.OUT_FOR_DELIVERY,
        ),
        (
            {
                "parcelProgress": [
                    hermes_step(
                        "Die Sendung wurde ins Zustellfahrzeug geladen und wird "
                        "voraussichtlich heute zugestellt."
                    )
                ]
            },
            Status.OUT_FOR_DELIVERY,
        ),
        ({"parcelProgress": [hermes_step("Die Sendung wurde zugestellt.")]}, Status.DELIVERED),
        ({"parcelProgress": [hermes_step("", code="DELIVERED")]}, Status.DELIVERED),
        # Codes and sentences that only contain the word are no delivery.
        ({"parcelProgress": [hermes_step("", code="NOT_DELIVERED")]}, Status.PROBLEM),
        (
            {"parcelProgress": [hermes_step("", code="DELIVERED_TO_PARCELSHOP")]},
            Status.READY_FOR_PICKUP,
        ),
        (
            {"parcelProgress": [hermes_step("The shipment will be delivered tomorrow.")]},
            Status.IN_TRANSIT,
        ),
        (
            {"parcelProgress": [hermes_step("Die Sendung wurde an Hermes übergeben.")]},
            Status.IN_TRANSIT,
        ),
        # What is no list of steps is no history: nothing has happened yet.
        ({"parcelProgress": 5}, Status.REGISTERED),
    ],
)
def test_hermes_status(changes, expected):
    result = hermes_parse(hermes_answer(**changes))
    assert result.status is expected
    if expected in (Status.DELIVERED, Status.RETURNED):
        assert result.eta_from is None


@pytest.mark.anyio
async def test_hermes_asks_the_public_search_in_the_users_language():
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["url"], seen["language"] = str(req.url), req.headers["X-Language"]
        return httpx.Response(200, json=hermes_answer())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        result = await HERMES.track(request("H1000730000826301046"), http)
    assert result.status is Status.IN_TRANSIT
    assert seen["url"].endswith("/tnt/v2/shipments/search/H1000730000826301046")
    assert seen["language"] == "de"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("status", "code"),
    [(400, "not_found"), (404, "not_found"), (429, "rate_limited"), (503, "unavailable")],
)
async def test_hermes_errors_become_readable_codes(status, code):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(status))
    ) as http:
        with pytest.raises(CarrierError) as caught:
            await HERMES.track(request("H1000730000826301046"), http)
    assert caught.value.code == code


@pytest.mark.anyio
async def test_hermes_asks_for_the_live_round_only_with_a_postal_code_on_the_delivery_day():
    calls = []
    on_the_van = hermes_answer(
        parcelProgress=[hermes_step("Die Sendung befindet sich in der Zustellung.")]
    )

    def handler(answer, live):
        def handle(req: httpx.Request) -> httpx.Response:
            calls.append((req.url.path, req.headers.get("X-ZipCode")))
            if "/address/" in req.url.path:
                return live
            return httpx.Response(200, json=answer)

        return handle

    async def track(answer, live, postal_code="50667"):
        calls.clear()
        wanted = TrackRequest(
            "H1000730000826301046", {"postal_code": postal_code}, {}, "de", datetime.now()
        )
        transport = httpx.MockTransport(handler(answer, live))
        async with httpx.AsyncClient(transport=transport) as http:
            return await HERMES.track(wanted, http)

    stops = httpx.Response(200, json={"zipCode": "50667", "livetracking": {"stopsRemaining": 4}})
    result = await track(on_the_van, stops)
    assert (result.stops_left, result.stops_about, result.again_in_minutes) == (4, False, 1)
    assert calls[-1] == ("/tnt/v2/address/H1000730000826301046", "50667")

    many = httpx.Response(200, json={"address": {"livetracking": {"stopsRemaining": 31}}})
    result = await track(on_the_van, many)
    assert (result.stops_left, result.stops_about, result.again_in_minutes) == (30, True, 5)

    # A wrong postal code or no live view costs nothing but the stops.
    for live in (httpx.Response(403), httpx.Response(200, json={"zipCode": "50667"})):
        result = await track(on_the_van, live)
        assert result.status is Status.OUT_FOR_DELIVERY and result.stops_left is None

    # Not on the van, or no postal code: Hermes is not asked a second time.
    await track(hermes_answer(), stops)
    assert len(calls) == 1
    await track(on_the_van, stops, postal_code="")
    assert len(calls) == 1


def test_brand_colours_are_plain_hex():
    import re

    for module in discover().all():
        assert module.colour == "" or re.fullmatch(r"#[0-9a-f]{6}", module.colour), module.id


# -- GLS ------------------------------------------------------------------


def gls_answer(stage="INTRANSIT", **changes):
    payload = json.loads((FIXTURES / "gls_transit.json").read_text())
    parcel = payload["tuStatus"][0]
    parcel["progressBar"]["statusInfo"] = stage
    parcel["progressBar"].update(changes)
    return payload


def test_gls_recognises_its_numbers_and_links():
    assert GLS.matches("10000000001")
    assert GLS.matches("100000000012")
    assert not GLS.matches("1000000000")
    link = "https://www.gls-pakete.de/reach-sendungsverfolgung?match=10000000001"
    assert GLS.extract_from_url(link + "&trackingNumber=10000000001") == "10000000001"
    assert GLS.extract_from_url("https://example.com/?match=10000000001") is None
    assert GLS.tracking_url("10000000001", {}, "de").startswith(link)


def test_gls_reads_stage_sentence_and_window():
    result = gls_parse(gls_answer())
    assert result.status is Status.IN_TRANSIT
    assert result.description == "Das Paket ist unterwegs zum Ziel-Paketzentrum."
    assert result.eta_from == datetime(2026, 11, 25, 12, 45)
    assert result.eta_to == datetime(2026, 11, 25, 16, 0)
    assert result.collect and result.events == []


@pytest.mark.parametrize(
    ("stage", "changes", "status"),
    [
        ("PREADVICE", {}, Status.REGISTERED),
        ("INWAREHOUSE", {}, Status.IN_TRANSIT),
        ("INDELIVERY", {}, Status.OUT_FOR_DELIVERY),
        ("DELIVERED", {}, Status.DELIVERED),
        ("DELIVERED", {"retourFlag": True}, Status.RETURNED),
        ("DELIVEREDPS", {}, Status.READY_FOR_PICKUP),
        ("NOTDELIVERED", {}, Status.PROBLEM),
        ("SOMETHING_NEW", {}, Status.IN_TRANSIT),
    ],
)
def test_gls_stages(stage, changes, status):
    result = gls_parse(gls_answer(stage, **changes))
    assert result.status is status
    if status in (Status.DELIVERED, Status.RETURNED):
        assert result.eta_from is None  # the time named then is no forecast


def test_gls_window_in_both_languages():
    assert gls_window("25-Nov-2026, 12:45 - 16:00") == (
        datetime(2026, 11, 25, 12, 45),
        datetime(2026, 11, 25, 16, 0),
    )
    assert gls_window("25.11.2026") == (datetime(2026, 11, 25), datetime(2026, 11, 25, 23, 59))
    assert gls_window("bald") == (None, None)
    assert gls_window(None) == (None, None)


def test_gls_without_a_parcel_is_not_found():
    with pytest.raises(CarrierError) as caught:
        gls_parse({"tuStatus": []})
    assert caught.value.code == "not_found"


@pytest.mark.parametrize(
    ("text", "status"),
    [
        (
            "Die Paketdaten wurden im GLS IT-System erfasst; "
            "das Paket wurde noch nicht an GLS übergeben.",
            Status.REGISTERED,
        ),
        ("Das Paket wurde durch GLS übernommen.", Status.IN_TRANSIT),
        ("Das Paket ist im Paketzentrum eingetroffen.", Status.IN_TRANSIT),
        ("Das Paket wird voraussichtlich im Laufe des Tages zugestellt.", Status.OUT_FOR_DELIVERY),
        ("Das Paket wurde zugestellt.", Status.DELIVERED),
        ("Das Paket wurde erfolgreich zugestellt.", Status.DELIVERED),  # as GLS words it
        ("Das Paket wurde im PaketShop zugestellt.", Status.READY_FOR_PICKUP),
        ("Das Paket konnte nicht zugestellt werden.", Status.PROBLEM),
        # Not delivered yet, which is what matters; on its way to the door today.
        ("Das Paket wurde verladen und wird heute zugestellt.", Status.OUT_FOR_DELIVERY),
        ("Das Paket wurde im Depot sortiert.", Status.IN_TRANSIT),
        ("The parcel has been delivered.", Status.DELIVERED),
        ("The parcel could not be delivered.", Status.PROBLEM),
        ("The parcel is out for delivery.", Status.OUT_FOR_DELIVERY),
        ("The parcel will be returned to the sender if it is not collected.", Status.IN_TRANSIT),
    ],
)
def test_gls_sentences_of_the_page(text, status):
    assert gls_step(text) is status


def test_gls_page_history_keeps_times_and_drops_what_is_not_a_step():
    payload = {
        "parcels": [
            {
                "number": "100 0000 0001",
                "events": [
                    {
                        "time": "2026-11-23 17:31:20",
                        "text": "Das Paket wurde durch GLS übernommen.",
                    },
                    {"time": "2026-11-24 09:27:28", "text": "Im Paketzentrum.", "place": "Polen"},
                    {"time": "bald", "text": "x"},
                    "nonsense",
                ],
            },
            {"number": "nope", "events": []},
        ]
    }
    [(number, result)] = GLS.take_from_companion(payload)
    assert number == "10000000001"
    assert [event.description for event in result.events] == [
        "Im Paketzentrum.",
        "Das Paket wurde durch GLS übernommen.",
    ]
    assert result.events[0].timestamp == datetime(2026, 11, 24, 9, 27, 28)
    assert result.location == "Polen" and result.keep_window


def test_gls_live_view_brings_window_and_stops():
    live = {"from": "2026-11-25T12:51:00Z", "to": "2026-11-25T15:11:00Z"}
    step = {"time": "2026-11-25 06:56:00", "text": "Das Paket ist in Zustellung."}
    full = {"number": "10000000001", "events": [step], "window": live, "stops": 7}
    [(_, result)] = GLS.take_from_companion({"parcels": [full]})
    assert result.status is Status.OUT_FOR_DELIVERY and not result.live_only
    assert result.eta_from.isoformat() == "2026-11-25T12:51:00+00:00"
    assert result.stops_left == 7 and result.hold_minutes == 60 and not result.keep_window
    # With the history folded away only the live view is news.
    folded = {"number": "10000000001", "events": [], "window": live, "stops": None}
    [(_, result)] = GLS.take_from_companion({"parcels": [folded]})
    assert result.live_only and result.stops_left is None and result.eta_to is not None
    # Neither history nor live view: nothing to pass on.
    assert GLS.take_from_companion({"parcels": [{"number": "10000000001", "events": []}]}) == []
    odd = {"number": "10000000001", "events": [step], "window": {"from": "x"}, "stops": "50+"}
    [(_, result)] = GLS.take_from_companion({"parcels": [odd]})
    assert result.stops_left is None and result.keep_window


def test_gls_live_map_places():
    step = {"time": "2026-11-25 06:56:00", "text": "Das Paket ist in Zustellung."}
    parcel = {"number": "10000000001", "events": [step], "van": [52.51, 13.41], "home": [52.5, 13]}
    [(_, result)] = GLS.take_from_companion({"parcels": [parcel]})
    assert result.van == (52.51, 13.41) and result.home == (52.5, 13.0)
    for odd in ([52.51], [True, 1], ["52", "13"], [520, 13], "52,13", None):
        [(_, result)] = GLS.take_from_companion({"parcels": [{**parcel, "van": odd}]})
        assert result.van is None and result.home is None  # no van, no map


def test_gls_page_text_is_cut_before_it_is_read():
    import time

    long = "paketshop " * 20000  # 200 000 characters
    step = {"time": "2026-11-25 06:56:00", "text": long}
    started = time.perf_counter()
    [(_, result)] = GLS.take_from_companion(
        {"parcels": [{"number": "10000000001", "events": [step]}]}
    )
    assert time.perf_counter() - started < 0.5
    assert len(result.description) <= 300 and result.status is Status.IN_TRANSIT
    assert gls_step("Im PaketShop Musterweg wurde das Paket abgegeben.") is Status.READY_FOR_PICKUP


# -- DPD ------------------------------------------------------------------


def test_dpd_recognises_its_numbers_and_links():
    assert DPD.matches("10000000000001")
    assert not DPD.matches("1000000000000")
    assert DPD.normalize("1000 0000 0000 01 X") == "10000000000001"
    # The line below the label's barcode holds the number in its middle.
    assert DPD.normalize("0012 345 1000 0000 0000 01 327 276 V") == "10000000000001"
    assert DPD.matches("0012 345 1000 0000 0000 01 327 276 V")
    # What a scanner reads from that barcode.
    assert DPD.normalize("%001234510000000000001327276") == "10000000000001"
    # DPD wants a captcha solved before it shows a parcel: the link leads there.
    way_in = "https://my.dpd.de/redirect.aspx?action=1&pno=10000000000001"
    assert DPD.tracking_url("10000000000001", {}, "de") == way_in
    assert DPD.extract_from_url(way_in) == "10000000000001"
    assert not DPD.asks
    page = "https://my.dpd.de/myParcel-tracking.aspx?parcelno=10000000000001"
    assert DPD.extract_from_url(page) == "10000000000001"
    old = "https://tracking.dpd.de/status/de_DE/parcel/10000000000001"
    assert DPD.extract_from_url(old) == "10000000000001"
    query = "https://tracking.dpd.de/parcelstatus?query=10000000000001&locale=de_DE"
    assert DPD.extract_from_url(query) == "10000000000001"
    assert DPD.extract_from_url("https://my.dpd.de/x?parcelNumber=10000000000001") == (
        "10000000000001"
    )
    assert DPD.extract_from_url("https://notdpd.de/status/de_DE/parcel/10000000000001") is None


@pytest.mark.parametrize(
    ("text", "status"),
    [
        ("Die Auftragsdaten wurden an DPD übermittelt.", Status.REGISTERED),
        ("Das Paket ist im Paketsortierzentrum.", Status.IN_TRANSIT),
        ("Paket im Zustelldepot.", Status.IN_TRANSIT),
        ("Das Paket ist in Zustellung.", Status.OUT_FOR_DELIVERY),
        ("Das Paket wird heute zugestellt.", Status.OUT_FOR_DELIVERY),
        ("Das Paket wurde zugestellt.", Status.DELIVERED),
        ("Zugestellt", Status.DELIVERED),
        ("Das Paket konnte nicht zugestellt werden.", Status.PROBLEM),
        ("Empfänger nicht angetroffen.", Status.PROBLEM),
        (
            "Bei Pickup Paketshop abgegeben, vom Empfänger noch nicht abgeholt.",
            Status.READY_FOR_PICKUP,
        ),
        ("Das Paket geht zurück an den Absender.", Status.RETURNED),
        ("Schade, ich habe Sie verpasst! Ich komme noch mal.", Status.PROBLEM),
        ("Sorry we missed you.", Status.PROBLEM),
        ("Leider konnten wir Ihr Paket nicht zustellen.", Status.PROBLEM),
        ("Paket wurde hinterlegt in: Briefkasten", Status.DELIVERED),
        ("Erfolgreich zugestellt.", Status.DELIVERED),
        ("Paket an DPD übergeben", Status.IN_TRANSIT),
        # Handed over to DPD, or fetched at the sender: the start of the way, not its end.
        ("Das Paket wurde an DPD übergeben.", Status.IN_TRANSIT),
        ("Das Paket wurde beim Versender abgeholt.", Status.IN_TRANSIT),
        ("Paket abgeholt", Status.IN_TRANSIT),
        ("Your parcel has been collected by our driver.", Status.IN_TRANSIT),
        ("Das Paket wurde vom Empfänger im Paketshop abgeholt.", Status.DELIVERED),
        (
            "Das Paket ist im Pickup Paketshop angekommen und kann abgeholt werden.",
            Status.READY_FOR_PICKUP,
        ),
        ("Out for delivery.", Status.OUT_FOR_DELIVERY),
        ("The parcel has been delivered.", Status.DELIVERED),
        ("The parcel could not be delivered.", Status.PROBLEM),
    ],
)
def test_dpd_sentences(text, status):
    assert dpd_step(text) is status


def test_dpd_page_is_read_without_trusting_it():
    page = {"number": "10000000000001", "status": "Paket zugestellt", "note": "x" * 900}
    [(number, result)] = DPD.take_from_companion({"parcels": [page, {"number": 5}, "x"]})
    assert number == "10000000000001" and len(result.description) == 300
    assert result.status is Status.DELIVERED and result.collect
    assert DPD.take_from_companion({"parcels": [{"number": "10000000000001"}]}) == []
    assert DPD.take_from_companion("x") == []
    odd = {"number": "10000000000001", "status": "Unterwegs", "van": ["a", 2], "when": "bald"}
    [(_, result)] = DPD.take_from_companion({"parcels": [odd]})
    assert result.van is None and result.told_at is None
    [line] = DPD.describe_companion_news({"parcels": [{**odd, "parts": ["labA", 7]}]}, set())
    assert line.endswith("parts labA") and "not tracked" in line


def test_dpd_page_lists_the_steps_with_their_days():
    from datetime import date

    from parcelmaster.carriers.de.dpd import page_steps

    listed = [
        {"step": "Start", "text": "Paketinfo an DPD übergeben", "day": "24.11."},
        {"step": "OnTheRoad", "text": "Paket unterwegs", "day": "25.11."},
        {"step": "CarLoad", "text": "Paket in Zustellung", "day": "26.11."},
        {"step": "Delivered", "text": "Paket zugestellt", "day": "26.11."},
        {"step": "Other", "text": "x", "day": "26.11."},
        {"step": "Start", "text": "x", "day": "bald"},
    ]
    steps = page_steps(listed, date(2026, 11, 26))
    assert [s.status for s in steps] == [
        Status.DELIVERED,
        Status.OUT_FOR_DELIVERY,
        Status.IN_TRANSIT,
        Status.REGISTERED,
    ]
    assert steps[0].timestamp > steps[1].timestamp  # the same day, kept in order
    assert steps[-1].timestamp.date() == date(2026, 11, 24)
    # Read in January, a day in December was last year's.
    [late] = page_steps([{"step": "Start", "text": "x", "day": "30.12."}], date(2027, 1, 2))
    assert late.timestamp.date() == date(2026, 12, 30)
    page = {"number": "10000000000001", "status": "Paket zugestellt", "steps": listed}
    [(_, result)] = DPD.take_from_companion({"parcels": [page]})
    assert result.status is Status.DELIVERED and len(result.events) == 4 and not result.collect


def test_dpd_live_view_brings_window_stops_and_the_van():
    from datetime import datetime, timedelta

    today = datetime.now().replace(hour=13, minute=54, second=0, microsecond=0)
    window = {
        "from": today.isoformat(timespec="minutes"),
        "to": (today + timedelta(hours=1)).isoformat(timespec="minutes"),
    }
    page = {
        "number": "10000000000001",
        "sender": "Beispiel Shop",
        "status": "In Zustellung",
        "van": [50.12345, 8.23456],
        "home": [50.1, 8.2],
        "window": window,
        "stops": 29,
    }
    [(number, result)] = DPD.take_from_companion({"parcels": [page]})
    assert number == "10000000000001" and result.status is Status.OUT_FOR_DELIVERY
    assert (result.eta_from, result.eta_to) == (today, today + timedelta(hours=1))
    assert result.stops_left == 29 and result.van == (50.12345, 8.23456)
    assert result.collect and not result.keep_window and not result.live_only
    [line] = DPD.describe_companion_news({"parcels": [page]}, {"10000000000001"})
    assert "window yes, stops 29" in line

    # Words DPD has for "on its way" give way to the van that is on its round.
    [(_, moving)] = DPD.take_from_companion({"parcels": [{**page, "status": "Paket unterwegs"}]})
    assert moving.status is Status.OUT_FOR_DELIVERY
    # A window alone, with no word on the state, changes nothing but the window.
    bare = {"number": "10000000000001", "window": window}
    [(_, only)] = DPD.take_from_companion({"parcels": [bare]})
    assert only.live_only and only.eta_from == today and only.stops_left is None
    # Once delivered, the live view has nothing more to say.
    done = {**page, "status": "Paket zugestellt"}
    [(_, arrived)] = DPD.take_from_companion({"parcels": [done]})
    assert arrived.status is Status.DELIVERED and arrived.keep_window
    assert arrived.eta_from is None and arrived.stops_left is None and arrived.van is None

    # What does not make sense is left out, not believed.
    odd = [
        {"from": "bald", "to": "später"},
        {"from": window["to"], "to": window["from"]},  # ends before it begins
        {"from": f"{today.year + 4}-01-01T10:00", "to": f"{today.year + 4}-01-01T11:00"},  # far off
        {"from": window["from"] + "+01:00", "to": window["to"] + "+01:00"},
        "13:54-14:54",
    ]
    for value in odd:
        assert (
            DPD.take_from_companion({"parcels": [{"number": "10000000000001", "window": value}]})
            == []
        )
        [(_, kept)] = DPD.take_from_companion(
            {"parcels": [{**page, "window": value, "stops": True}]}
        )
        assert kept.eta_from is None and kept.keep_window and kept.stops_left is None


def test_dpd_history_brings_the_scans_with_time_and_place():
    from datetime import datetime

    scans = [
        {"when": "2026-12-17T08:14", "text": "In Zustellung.", "place": "Musterstadt (DE)"},
        {
            "when": "2026-12-17T04:29",
            "text": "Im Paketzustellzentrum.",
            "place": "Musterstadt (DE)",
        },
        {"when": "2026-12-14T17:11", "text": "Paket unterwegs.", "place": "Beispielort (DE)"},
        {"when": "2026-12-14T16:27", "text": "Paket an DPD übergeben", "place": "Beispielort (DE)"},
        {
            "when": "2026-12-14T09:00",
            "text": "Auftragsdaten übermittelt",
            "place": "DPD Datenzentrum",
        },
        {"when": "bald", "text": "x"},
        {"when": "2026-12-14T09:00+01:00", "text": "x"},
        "x",
    ]
    page = {"number": "10000000000001", "status": "In Zustellung", "history": scans}
    [(_, result)] = DPD.take_from_companion({"parcels": [page]})
    assert result.status is Status.OUT_FOR_DELIVERY and not result.collect
    assert result.description == "In Zustellung" and result.location == "Musterstadt (DE)"
    assert [event.status for event in result.events] == [
        Status.OUT_FOR_DELIVERY,
        Status.IN_TRANSIT,
        Status.IN_TRANSIT,
        Status.IN_TRANSIT,
        Status.REGISTERED,
    ]
    assert result.events[0].timestamp == datetime(2026, 12, 17, 8, 14)
    assert result.events[-1].location == "DPD Datenzentrum"

    # The list was read in the morning; by now the page says the parcel arrived.
    done = {
        **page,
        "status": "Paket zugestellt",
        "note": "Erfolgreich zugestellt.",
        "when": "2026-12-17T14:20",
    }
    [(_, arrived)] = DPD.take_from_companion({"parcels": [done]})
    assert arrived.status is Status.DELIVERED and len(arrived.events) == 6
    assert arrived.events[0].timestamp == datetime(2026, 12, 17, 14, 20)
    assert arrived.events[0].description == "Erfolgreich zugestellt."
    # A list that already ends with the delivery is left as it is.
    full = [
        {"when": "2026-12-17T14:20", "text": "Zugestellt.", "place": "Musterstadt (DE)"},
        *scans,
    ]
    [(_, whole)] = DPD.take_from_companion({"parcels": [{**done, "history": full}]})
    assert whole.status is Status.DELIVERED and len(whole.events) == 6
    assert whole.events[0].location == "Musterstadt (DE)"


def test_dpd_driver_says_nobody_was_met():
    missed = (
        "Schade, ich habe Sie verpasst! Ich komme noch mal. Wenn alles passt - super. "
        "Ansonsten nutzen Sie einfach die Änderungs-Optionen."
    )
    page = {"number": "10000000000001", "status": "In Zustellung", "message": missed}
    [(_, result)] = DPD.take_from_companion({"parcels": [page]})
    assert result.status is Status.PROBLEM and result.collect
    assert result.description == "Schade, ich habe Sie verpasst! Ich komme noch mal."

    # On the way the message only repeats the label, and its window keeps changing: left out.
    going = "Das Paket ist in Zustellung und wird heute zwischen 14:08 und 14:38 Uhr zugestellt."
    [(_, result)] = DPD.take_from_companion({"parcels": [{**page, "message": going}]})
    assert result.status is Status.OUT_FOR_DELIVERY and result.description == "In Zustellung"

    # A history read in the morning does not hide what happened at the door.
    scans = [{"when": "2026-12-17T08:14", "text": "In Zustellung.", "place": "Musterstadt (DE)"}]
    [(_, result)] = DPD.take_from_companion({"parcels": [{**page, "history": scans}]})
    assert result.status is Status.PROBLEM and len(result.events) == 2
    assert result.events[0].description.startswith("Schade")


def test_dpd_history_of_a_parcel_left_behind_after_nobody_was_met():
    from datetime import datetime

    scans = [
        {
            "when": "2026-12-17T14:41",
            "text": "Erfolgreich zugestellt.",
            "place": "Musterstadt (DE)",
        },
        {"when": "2026-12-17T14:41", "text": "Paket wurde hinterlegt in: Briefkasten"},
        {
            "when": "2026-12-17T14:34",
            "text": "Leider konnten wir Ihr Paket nicht zustellen.",
            "more": "Der Empfänger wurde nicht angetroffen. Benachrichtigung wurde hinterlassen.",
        },
        {"when": "2026-12-17T08:14", "text": "In Zustellung.", "more": "Unterschrift: Erika M."},
    ]
    # The driver's message from before still stands on the page: the delivery leads.
    missed = "Schade, ich habe Sie verpasst! Ich komme noch mal."
    page = {"number": "10000000000001", "status": "In Zustellung", "message": missed}
    [(_, result)] = DPD.take_from_companion({"parcels": [{**page, "history": scans}]})
    assert result.status is Status.DELIVERED and result.left_at == "Briefkasten"
    assert result.description == ("Erfolgreich zugestellt. Paket wurde hinterlegt in: Briefkasten")
    assert [event.status for event in result.events] == [
        Status.DELIVERED,
        Status.DELIVERED,
        Status.PROBLEM,
        Status.OUT_FOR_DELIVERY,
    ]
    # Two scans of one minute stay in the order the page lists them.
    assert result.events[0].timestamp > result.events[1].timestamp
    assert result.events[1].timestamp.replace(second=0) == datetime(2026, 12, 17, 14, 41)
    assert result.events[2].description == (
        "Leider konnten wir Ihr Paket nicht zustellen. "
        "Der Empfänger wurde nicht angetroffen. Benachrichtigung wurde hinterlassen"
    )
    assert result.events[3].description == "In Zustellung"  # who signed is left out

    # Without the list: the label says it arrived, the old message says nobody was met.
    [(_, result)] = DPD.take_from_companion({"parcels": [{**page, "status": "Paket zugestellt"}]})
    assert result.status is Status.DELIVERED and result.description == "Paket zugestellt"


def test_dpd_steps_do_not_hide_what_else_the_page_tells():
    from datetime import datetime, timedelta

    start = datetime.now().replace(hour=13, minute=54, second=0, microsecond=0)
    day = f"{start.day}.{start.month}."
    steps = [
        {"step": "Start", "text": "Paketinfo an DPD übergeben", "day": day},
        {"step": "CarLoad", "text": "Paket in Zustellung", "day": day},
    ]
    window = {k: (start + timedelta(hours=h)).isoformat(timespec="minutes")
              for k, h in (("from", 0), ("to", 1))}  # fmt: skip
    page = {"number": "10000000000001", "status": "In Zustellung", "steps": steps}
    live = {**page, "window": window, "stops": 7, "van": [50.1, 8.1], "home": [50.2, 8.2]}
    [(_, result)] = DPD.take_from_companion({"parcels": [live]})
    assert result.status is Status.OUT_FOR_DELIVERY and len(result.events) == 2
    assert result.eta_from == start and result.stops_left == 7 and result.van == (50.1, 8.1)

    missed = "Schade, ich habe Sie verpasst! Ich komme noch mal."
    [(_, result)] = DPD.take_from_companion({"parcels": [{**page, "message": missed}]})
    assert result.status is Status.PROBLEM and len(result.events) == 3

    # The last of the five steps is also reached when the parcel waits at a shop.
    at_shop = "Bei Pickup Paketshop abgegeben, vom Empfänger noch nicht abgeholt."
    arrived = [*steps, {"step": "Delivered", "text": "Paket zugestellt", "day": day}]
    [(_, result)] = DPD.take_from_companion(
        {"parcels": [{**page, "status": at_shop, "steps": arrived}]}
    )
    assert result.status is Status.READY_FOR_PICKUP


def test_amazon_takes_today_from_germany_and_reads_only_real_hours():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from parcelmaster.carriers.de import amazon

    # Half past midnight in Germany is still the day before on a server in UTC.
    late = datetime(2026, 12, 23, 23, 30, tzinfo=ZoneInfo("UTC"))
    assert late.date().day == 23 and amazon.today(late).day == 24
    assert amazon.today() == datetime.now(ZoneInfo("Europe/Berlin")).date()
    assert amazon.hours_in_headline("Heute 15:45 - 17:45") == ((15, 45), (17, 45))
    assert amazon.hours_in_headline("Heute 15:75 - 17:99") is None
    assert amazon.stops_on_map(5) is None and amazon.stops_on_map("3 Stopps entfernt") == 3


def test_dpd_page_says_more_than_a_list_read_earlier():
    from datetime import datetime, timedelta

    today = datetime.now().replace(hour=8, minute=14, second=0, microsecond=0)
    yesterday = today - timedelta(days=1)

    def scan(when, text):
        return {"when": when.isoformat(timespec="minutes"), "text": text, "place": "Musterstadt"}

    # The list was read in the morning; the label has moved on, and the van is on the map.
    morning = [scan(today.replace(hour=4), "Im Paketzustellzentrum.")]
    page = {"number": "10000000000001", "status": "In Zustellung", "history": morning}
    live = {**page, "stops": 7, "van": [50.1, 8.1], "home": [50.2, 8.2]}
    [(_, result)] = DPD.take_from_companion({"parcels": [live]})
    assert result.status is Status.OUT_FOR_DELIVERY and result.stops_left == 7
    assert result.van == (50.1, 8.1) and len(result.events) == 2
    # Told again a minute later, the added line keeps its time: no news is made of it.
    [(_, again)] = DPD.take_from_companion({"parcels": [{**live, "stops": 6}]})
    assert again.events[0].timestamp == result.events[0].timestamp
    assert result.events[0].timestamp > result.events[1].timestamp

    # Nobody met yesterday, out again today: the label counts. The same scan from
    # today stands, for the label may simply not have caught up.
    failed = "Leider konnten wir Ihr Paket nicht zustellen."
    for when, wanted in ((yesterday, Status.OUT_FOR_DELIVERY), (today, Status.PROBLEM)):
        [(_, result)] = DPD.take_from_companion(
            {"parcels": [{**page, "history": [scan(when, failed)]}]}
        )
        assert result.status is wanted
    # A label that is behind the list does not take it back.
    ahead = [scan(today, "In Zustellung."), *morning]
    [(_, result)] = DPD.take_from_companion(
        {"parcels": [{**page, "status": "Paket unterwegs", "history": ahead}]}
    )
    assert result.status is Status.OUT_FOR_DELIVERY and len(result.events) == 2


def test_dpd_more_info_belongs_to_the_failed_scan_only():
    waiting = {
        "when": "2026-12-17T14:34",
        "text": "Bei Pickup Paketshop abgegeben, vom Empfänger noch nicht abgeholt.",
        "more": "Zustellversuch 1, Empfänger nicht da",
    }
    page = {"number": "10000000000001", "status": "x", "history": [waiting]}
    [(_, result)] = DPD.take_from_companion({"parcels": [page]})
    assert result.status is Status.READY_FOR_PICKUP
    assert "Zustellversuch" not in result.events[0].description


def test_dhl_and_hermes_keep_the_newest_of_a_history_without_end():
    steps = [
        {
            **hermes_step(f"Schritt {n}"),
            "timestamp": f"2026-11-{1 + n // 24:02d}T{n % 24:02d}:00:00Z",
        }
        for n in range(205)
    ]
    steps.append(
        {**hermes_step("Die Sendung wurde zugestellt."), "timestamp": "2026-11-20T08:00:00Z"}
    )
    result = hermes_parse(hermes_answer(parcelProgress=steps))
    assert result.status is Status.DELIVERED and len(result.events) == 200


def test_amazon_reads_no_hours_from_a_time_that_is_none():
    from parcelmaster.carriers.de import amazon

    assert amazon.parse_hours("Arriving today 3:45 pm - 5:45 pm") == ((15, 45), (17, 45))
    assert amazon.parse_hours("Arriving today 3:75 pm - 5:99 pm") is None


@pytest.mark.parametrize(
    "text, status",
    [
        ("Delivered today", Status.DELIVERED),
        ("Handed directly to a resident", Status.DELIVERED),
        ("Left in the letterbox", Status.DELIVERED),
        ("Package could not be delivered", Status.PROBLEM),
        ("Your package was not delivered", Status.PROBLEM),
        ("Delivery attempted", Status.PROBLEM),
        ("Package handed to the carrier", Status.IN_TRANSIT),
        ("Package left with carrier", Status.IN_TRANSIT),
        ("Arriving tomorrow. Return window closes on 31 January", Status.IN_TRANSIT),
        ("Returned to carrier facility, delivery will be reattempted", Status.PROBLEM),
        ("Return complete", Status.RETURNED),
        ("Refunded", Status.RETURNED),
        ("Out for delivery", Status.OUT_FOR_DELIVERY),
    ],
)
def test_amazon_reads_what_did_not_happen_as_not_happened(text, status):
    from parcelmaster.carriers.de import amazon

    assert amazon.parse_status(text) is status


@pytest.mark.parametrize(
    "text, status",
    [
        ("Die Sendung wird an den Absender zurückgesandt.", Status.RETURNED),
        ("Rücksendung an den Absender eingeleitet.", Status.RETURNED),
        (
            "Die Sendung liegt zur Abholung bereit. Sie wird zurückgesandt, falls sie nicht"
            " innerhalb von 7 Tagen abgeholt wird.",
            Status.READY_FOR_PICKUP,
        ),
        (
            "Zustellung nicht möglich. Erfolgt keine Abholung, wird die Sendung an den Absender"
            " zurückgesandt.",
            Status.PROBLEM,
        ),
    ],
)
def test_dhl_takes_a_warning_of_a_return_for_no_return(text, status):
    from parcelmaster.carriers.de.dhl import _web_status

    assert _web_status(text, 3, False, False) is status
