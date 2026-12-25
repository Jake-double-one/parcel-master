import asyncio
import dataclasses
import re
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from parcelmaster import importer
from parcelmaster.carriers.base import (
    CarrierError,
    CarrierModule,
    Field,
    ImportedParcel,
    ImportedShipment,
    ImporterModule,
    TrackingEvent,
    TrackingResult,
)
from parcelmaster.carriers.de.amazon import (
    MODULE as AMAZON,
)
from parcelmaster.carriers.de.amazon import (
    clean_otp_secret,
    parse_eta,
    parse_status,
    to_shipments,
)
from parcelmaster.carriers.registry import Registry
from parcelmaster.db import Store
from parcelmaster.status import Status
from parcelmaster.tracking import NEVER, record_result, timezone

#: The zone the settings start with: times without a zone are read in it.
BERLIN = ZoneInfo("Europe/Berlin")


class Shop(ImporterModule):
    id = "test.shop"
    name = "Shop"
    settings_fields = (Field("email", required=True), Field("password", type="secret"))

    def __init__(self):
        self.answer = []
        self.calls = 0

    def sync(self, request):
        self.calls += 1
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


class Post(CarrierModule):
    id = "test.post"
    name = "Post"
    patterns = (re.compile(r"PO\d{6}"),)
    settings_fields = (Field("api_key", type="secret", required=True),)

    def tracking_url(self, tracking_number, extra, language):
        return f"https://post.example/{tracking_number}"


@pytest.fixture
def world(tmp_path):
    store = Store(None)
    shop, post = Shop(), Post()
    registry = Registry([shop, post], {})
    settings = store.get_settings()
    settings["carriers"] = {"test.shop": {"email": "me@example.org", "password": "pw"}}
    # Most tests here are about the hand-over itself, so it happens at once.
    settings["polling"]["saver"]["enabled"] = False
    settings["polling"]["night"]["enabled"] = False
    store.save_settings(settings)
    return store, registry, shop, tmp_path


def order(reference="302-1", title="Kettle", **parcel):
    values = {"key": "s1", "status": Status.IN_TRANSIT, "description": "Arriving tomorrow"}
    return ImportedShipment(reference, title, [ImportedParcel(**{**values, **parcel})])


def news(notices):
    """What is told of. The new line in the history comes along as a "step" only when
    the clock moved on a second since the sync before, and is never sent beside the
    change of status it belongs to."""
    return [notice.kind for notice in notices if notice.kind != "step"]


def sync(world, *answer):
    store, registry, shop, tmp_path = world
    shop.answer = list(answer)
    return asyncio.run(importer.run(store, registry, shop, tmp_path))


def configure_post(store):
    settings = store.get_settings()
    settings["carriers"]["test.post"] = {"api_key": "k"}
    store.save_settings(settings)


def test_open_order_becomes_a_shipment_tracked_by_the_shop(world):
    store = world[0]
    assert sync(world, order(eta_from=datetime(2026, 11, 18))) == []  # the first sight is not news
    (shipment,) = store.list_shipments(False)
    assert (shipment["source"], shipment["reference"], shipment["title"]) == (
        "Shop",
        "302-1",
        "Kettle",
    )
    (parcel,) = shipment["parcels"]
    assert parcel["carrier"] == "test.shop"
    assert parcel["status"] == "in_transit"
    assert parcel["eta_from"] is not None
    assert parcel["next_check_at"] == NEVER  # no lookups of its own
    assert store.due_parcels("2100-01-01", 10) == []


def test_orders_that_already_arrived_are_not_listed(world):
    sync(world, order(status=Status.DELIVERED, description="Delivered"))
    assert world[0].list_shipments(False) == []


def test_status_change_from_the_shop_is_news_and_history_grows(world):
    store = world[0]
    sync(world, order())
    notices = sync(world, order(status=Status.OUT_FOR_DELIVERY, description="Out for delivery"))
    assert news(notices) == ["out_for_delivery"]
    assert sync(world, order(status=Status.OUT_FOR_DELIVERY, description="Out for delivery")) == []
    parcel = store.list_shipments(False)[0]["parcels"][0]
    assert [e["description"] for e in parcel["events"]] == ["Out for delivery", "Arriving tomorrow"]


def test_parcel_is_handed_over_once_the_carrier_is_known_and_set_up(world):
    store = world[0]
    sync(world, order())
    before = store.list_shipments(False)[0]["parcels"][0]

    # The carrier is known, but its module has no key yet: the shop keeps the parcel.
    sync(world, order(carrier_name="Post", tracking_number="PO123456"))
    waiting = store.list_shipments(False)[0]["parcels"][0]
    assert waiting["id"] == before["id"]
    assert (waiting["carrier"], waiting["tracking_number"]) == ("test.shop", "PO123456")
    assert waiting["extra"]["carrier_name"] == "Post"

    configure_post(store)
    sync(world, order(carrier_name="Post", tracking_number="po 123456"))
    handed = store.list_shipments(False)[0]["parcels"][0]
    assert handed["id"] == before["id"]  # still the same entry in the overview
    assert (handed["carrier"], handed["tracking_number"]) == ("test.post", "PO123456")
    assert handed["extra"]["import_key"] == "s1"
    assert store.due_parcels("2100-01-01", 10) == [handed["id"]]  # the carrier is asked next
    # Until the carrier answers, the shop's status stays visible.
    assert handed["status"] == "in_transit"


def test_second_parcel_joins_the_same_shipment(world):
    store = world[0]
    sync(world, order())
    two = ImportedShipment(
        "302-1",
        "Kettle",
        [
            ImportedParcel("s1", Status.DELIVERED, "Delivered"),
            ImportedParcel("s2", Status.IN_TRANSIT, "Arriving Friday"),
        ],
    )
    sync(world, two)
    (shipment,) = store.list_shipments(False)
    assert [p["status"] for p in shipment["parcels"]] == ["delivered", "in_transit"]


def test_archived_and_renamed_shipments_are_left_alone(world):
    store = world[0]
    sync(world, order())
    shipment = store.list_shipments(False)[0]
    store.save_shipment(
        shipment["id"],
        {"title": "My kettle", "direction": "incoming", "note": ""},
        shipment["parcels"],
    )
    sync(world, order(title="Kettle 1.7 l stainless"))
    assert store.list_shipments(False)[0]["title"] == "My kettle"

    store.set_archived(shipment["id"], True)
    sync(world, order())
    assert store.list_shipments(False) == []
    assert len(store.list_shipments(True)) == 1


def test_a_number_the_user_already_tracks_is_not_looked_up_twice(world):
    store = world[0]
    configure_post(store)
    store.save_shipment(
        None,
        {"title": "By hand", "direction": "incoming", "note": ""},
        [{"carrier": "test.post", "tracking_number": "PO123456"}],
    )
    sync(world, order(carrier_name="Post", tracking_number="PO123456"))
    by_title = {s["title"]: s["parcels"] for s in store.list_shipments(False)}
    # The order still shows up, but its parcel stays with the shop instead of
    # asking the carrier a second time.
    assert [(p["carrier"], p["tracking_number"]) for p in by_title["Kettle"]] == [
        ("test.shop", "PO123456")
    ]
    assert [p["carrier"] for p in by_title["By hand"]] == ["test.post"]


def test_two_orders_in_one_box_both_show_their_parcel(world):
    store = world[0]
    box = {"status": Status.IN_TRANSIT, "carrier_name": "Post", "tracking_number": "PO123456"}
    sync(world, order("302-1", "Kettle", key="a", **box), order("302-2", "Cable", key="b", **box))
    shipments = {
        importer.order_of(s["reference"]): s["parcels"] for s in store.list_shipments(False)
    }
    assert len(shipments["302-1"]) == 1 and len(shipments["302-2"]) == 1

    # Once the carrier is set up, one of them is handed over; the other stays visible.
    configure_post(store)
    sync(world, order("302-1", "Kettle", key="a", **box), order("302-2", "Cable", key="b", **box))
    shipments = {
        importer.order_of(s["reference"]): s["parcels"] for s in store.list_shipments(False)
    }
    assert [p["carrier"] for p in shipments["302-1"]] == ["test.post"]
    assert [p["carrier"] for p in shipments["302-2"]] == ["test.shop"]
    assert all(p[0]["tracking_number"] == "PO123456" for p in shipments.values())


def test_orders_in_one_box_share_one_card_and_speak_once(world):
    from parcelmaster import together

    store, registry = world[0], world[1]
    box = {"carrier_name": "Post", "tracking_number": "PO123456"}

    def three(status, text):
        return [
            order(ref, title, key=key, status=status, description=text, items=[item], **box)
            for ref, title, key, item in (
                ("302-1", "Kettle", "a", "Kettle"),
                ("302-2", "Cable", "b", "Cable"),
                ("302-3", "Mug", "c", "Mug"),
            )
        ]

    sync(world, *three(Status.IN_TRANSIT, "Arriving tomorrow"))
    # Only the oldest order tells the news of the box.
    notices = sync(world, *three(Status.OUT_FOR_DELIVERY, "Out for delivery"))
    assert len(news(notices)) == 1

    shipments = store.list_shipments(False)
    ids = {s["reference"]: s["id"] for s in shipments}
    # Each order's parcel has a card of its own, and the three meet on one.
    assert set(ids) == {"302-1#a", "302-2#b", "302-3#c"}
    joined = together.groups(shipments, registry)
    assert joined == {ids["302-1#a"]: [ids["302-2#b"], ids["302-3#c"]]}
    assert together.companions(shipments, registry, ids["302-3#c"]) == [
        ids["302-1#a"],
        ids["302-2#b"],
        ids["302-3#c"],
    ]

    # A second parcel of one of the orders gets a card of its own.
    extra = ImportedShipment(
        "302-3",
        "Mug",
        [
            ImportedParcel(key="c", status=Status.OUT_FOR_DELIVERY, **box),
            ImportedParcel(key="d", status=Status.IN_TRANSIT, tracking_number="PO999999"),
        ],
    )
    sync(world, *three(Status.OUT_FOR_DELIVERY, "Out for delivery")[:2], extra)
    shipments = store.list_shipments(False)
    refs = {s["reference"]: s for s in shipments}
    assert refs["302-3#d"]["parcels"][0]["extra"]["part"] == "2/2"
    assert together.groups(shipments, registry) == {
        ids["302-1#a"]: [ids["302-2#b"], ids["302-3#c"]]
    }


def test_a_parcel_leaves_its_order_once_its_number_is_known(world):
    store = world[0]
    waiting = {"status": Status.REGISTERED, "description": "Not yet dispatched"}
    two = [
        ImportedParcel(key="a", items=["Kettle"], **waiting),
        ImportedParcel(key="b", items=["Cable"], **waiting),
    ]
    sync(world, ImportedShipment("302-1", "Kettle", two))
    [card] = store.list_shipments(False)
    assert card["reference"] == "302-1" and len(card["parcels"]) == 2
    kept = card["parcels"][1]["id"]

    # Parcel b is handed to a carrier: it moves out, with its history, as "Cable".
    sent = dataclasses.replace(
        two[1], status=Status.IN_TRANSIT, carrier_name="Post", tracking_number="PO123456"
    )
    sync(world, ImportedShipment("302-1", "Kettle", [two[0], sent]))
    cards = {s["reference"]: s for s in store.list_shipments(False)}
    assert set(cards) == {"302-1", "302-1#b"}
    assert cards["302-1#b"]["title"] == "Cable"
    assert cards["302-1#b"]["parcels"][0]["id"] == kept
    assert cards["302-1#b"]["parcels"][0]["extra"]["part"] == "2/2"
    assert [p["extra"]["import_key"] for p in cards["302-1"]["parcels"]] == ["a"]

    # Once every parcel has its number, the order's own card is gone.
    first = dataclasses.replace(
        two[0], status=Status.IN_TRANSIT, carrier_name="Post", tracking_number="PO654321"
    )
    sync(world, ImportedShipment("302-1", "Kettle", [first, sent]))
    assert sorted(s["reference"] for s in store.list_shipments(False)) == ["302-1#a", "302-1#b"]


def test_an_arrived_parcel_that_comes_back_without_its_number_is_not_filed_twice(world):
    store = world[0]
    today = datetime.now(BERLIN).replace(tzinfo=None)
    arrived = {"status": Status.DELIVERED, "description": "Delivered today", "status_time": today}
    sent = [
        ImportedParcel(key="a", items=["Kettle"], tracking_number="XX1", **arrived),
        ImportedParcel(key="b", items=["Cable"], tracking_number="XX2", **arrived),
    ]
    sync(world, ImportedShipment("302-1", "Kettle", sent))
    assert sorted(s["reference"] for s in store.list_shipments(False)) == ["302-1#a", "302-1#b"]

    # The shop no longer reads the parcels' pages: they come back without a number.
    bare = [dataclasses.replace(parcel, tracking_number=None) for parcel in sent]
    sync(world, ImportedShipment("302-1", "Kettle", bare))
    assert sorted(s["reference"] for s in store.list_shipments(False)) == ["302-1#a", "302-1#b"]

    # Stand-ins an earlier version filed for them are cleared away, the others stay.
    doubled = store.save_shipment(
        None,
        {
            "title": "Kettle",
            "direction": "incoming",
            "note": "",
            "source": "Shop",
            "reference": "302-1",
        },
        [],
    )
    store.add_parcel(doubled, "test.shop", "302-1/1", {"import_key": "a"})
    new = ImportedParcel(key="c", status=Status.REGISTERED, description="Not yet dispatched")
    sync(world, ImportedShipment("302-1", "Kettle", [*bare, new]))
    cards = {s["reference"]: s for s in store.list_shipments(False)}
    assert set(cards) == {"302-1", "302-1#a", "302-1#b"}
    assert [p["extra"]["import_key"] for p in cards["302-1"]["parcels"]] == ["c"]


CREDENTIALS = {"email": "me@example.org", "password": "pw"}


def connect(world, answer, credentials=CREDENTIALS):
    store, registry, shop, tmp_path = world
    shop.answer = answer
    return asyncio.run(importer.connect(store, registry, shop, tmp_path, credentials))


def test_connecting_checks_the_sign_in_and_keeps_only_working_credentials(world):
    store, registry, shop, tmp_path = world
    settings = store.get_settings()
    settings["carriers"] = {}
    store.save_settings(settings)

    error = connect(world, CarrierError("sign_in_failed", "wrong password"))
    assert (error.code, error.detail) == ("sign_in_failed", "wrong password")
    assert "test.shop" not in store.get_settings()["carriers"]  # nothing was kept
    assert not importer.get_state(store, shop.id).get("connected")
    assert not importer.due(store, shop, CREDENTIALS)

    assert connect(world, [order()]) is None
    assert store.get_settings()["carriers"]["test.shop"] == CREDENTIALS
    state = importer.get_state(store, shop.id)
    assert (state["connected"], state["account"], state["found"]) == (True, "me@example.org", 1)
    assert len(store.list_shipments(False)) == 1  # the check already imported


def test_only_a_connected_account_is_synced_on_its_own(world):
    store, registry, shop, tmp_path = world
    assert not importer.due(store, shop, CREDENTIALS)  # saved, but never checked
    connect(world, [])
    assert not importer.due(store, shop, CREDENTIALS)  # just synced
    shop.sync_interval_minutes = 0
    assert importer.due(store, shop, CREDENTIALS)


def test_a_sign_in_that_starts_failing_is_not_retried_automatically(world):
    store, registry, shop, tmp_path = world
    connect(world, [])
    shop.sync_interval_minutes = 0
    shop.answer = CarrierError("sign_in_failed")
    asyncio.run(importer.run(store, registry, shop, tmp_path))
    assert importer.get_state(store, shop.id)["last_error"]["code"] == "sign_in_failed"
    assert not importer.due(store, shop, CREDENTIALS)
    # Asking by hand still works, and a success lifts the block.
    shop.answer = []
    asyncio.run(importer.run(store, registry, shop, tmp_path))
    assert importer.due(store, shop, CREDENTIALS)


def test_other_errors_are_retried_after_the_interval(world):
    store, registry, shop, tmp_path = world
    connect(world, [])
    shop.answer = CarrierError("unavailable")
    asyncio.run(importer.run(store, registry, shop, tmp_path))
    assert not importer.due(store, shop, CREDENTIALS)  # not yet
    shop.sync_interval_minutes = 0
    assert importer.due(store, shop, CREDENTIALS)


def test_disconnecting_forgets_the_account_but_keeps_the_shipments(world):
    store, registry, shop, tmp_path = world
    connect(world, [order()])
    session_file = tmp_path / "modules" / shop.id / "cookies.json"
    session_file.parent.mkdir(parents=True, exist_ok=True)
    session_file.write_text("{}")

    importer.disconnect(store, shop, tmp_path)
    assert "test.shop" not in store.get_settings()["carriers"]
    assert importer.get_state(store, shop.id) == {}
    assert not session_file.exists()
    assert len(store.list_shipments(False)) == 1


def test_amazon_status_lines():
    assert parse_status("Delivered 14 November") is Status.DELIVERED
    assert parse_status("Arriving tomorrow") is Status.IN_TRANSIT
    assert parse_status("Out for delivery") is Status.OUT_FOR_DELIVERY
    assert parse_status("Not yet dispatched") is Status.REGISTERED
    assert parse_status("Running late") is Status.PROBLEM
    assert parse_status("Ready for collection") is Status.READY_FOR_PICKUP
    assert parse_status("Refunded") is Status.RETURNED
    assert parse_status(None) is Status.UNKNOWN


def test_amazon_arrival_dates():
    today = date(2026, 11, 17)  # a Tuesday
    assert parse_eta("Arriving tomorrow", today) == datetime(2026, 11, 18)
    assert parse_eta("Arriving today by 9pm", today) == datetime(2026, 11, 17)
    assert parse_eta("Arriving Thursday", today) == datetime(2026, 11, 19)
    assert parse_eta("Now arriving 20 November", today) == datetime(2026, 11, 20)
    assert parse_eta("Arriving November 20 - November 22", today) == datetime(2026, 11, 20)
    assert parse_eta("Arriving 3 January", date(2026, 12, 20)) == datetime(2027, 1, 3)
    assert parse_eta("Delivered 14 November", today) is None


def test_amazon_orders_are_turned_into_shipments():
    item = SimpleNamespace(title="Stainless steel kettle with a very long product name " * 5)
    orders = [
        SimpleNamespace(
            order_number="302-1111111-2222222",
            cancelled=False,
            items=[item],
            shipments=[
                SimpleNamespace(
                    delivery_status="Arriving tomorrow",
                    shipment_id="SHIP1",
                    tracking_link="/progress-tracker/package?shipmentId=SHIP1",
                    items=[item],
                ),
                SimpleNamespace(
                    delivery_status=None, shipment_id=None, tracking_link=None, items=[]
                ),
            ],
        ),
        SimpleNamespace(order_number="302-9", cancelled=True, items=[], shipments=[]),
    ]
    tracking = {
        ("302-1111111-2222222", "SHIP1"): SimpleNamespace(carrier="DHL", tracking_number="0034")
    }
    (shipment,) = to_shipments(orders, tracking, date(2026, 11, 17))
    assert shipment.reference == "302-1111111-2222222"
    assert len(shipment.title) <= 200 and shipment.title.endswith("…")
    (parcel,) = shipment.parcels
    assert (parcel.key, parcel.status) == ("SHIP1", Status.IN_TRANSIT)
    assert (parcel.carrier_name, parcel.tracking_number) == ("DHL", "0034")
    assert parcel.url == "https://www.amazon.de/progress-tracker/package?shipmentId=SHIP1"
    assert parcel.eta_from == datetime(2026, 11, 18)


def test_two_step_secret_is_checked_before_any_sign_in(tmp_path):
    key = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
    assert clean_otp_secret("jbsw y3dp ehpk 3pxp jbsw y3dp ehpk 3pxp") == key
    assert clean_otp_secret(f"otpauth://totp/Amazon:me?secret={key}&issuer=Amazon") == key
    assert clean_otp_secret("") is None and clean_otp_secret(None) is None
    for wrong in ("123456", "not a key at all, sorry!", "otpauth://totp/Amazon:me"):
        with pytest.raises(CarrierError) as caught:
            clean_otp_secret(wrong)
        assert caught.value.code == "invalid_otp_secret"

    # The module refuses such a key itself, without contacting Amazon.
    from parcelmaster.carriers.base import SyncRequest

    request = SyncRequest(
        {"email": "a@example.org", "password": "x", "otp_secret": "123456"},
        "en",
        tmp_path / "state",
    )
    with pytest.raises(CarrierError) as caught:
        AMAZON.sync(request)
    assert caught.value.code == "invalid_otp_secret"
    assert not (tmp_path / "state").exists()


TRACKING_PAGE = """
<div class="pt-main-container">
  <div id="tracking-events-container">
    <h2 class="tracking-event-carrier-header">Delivered by DHL</h2>
    <div class="a-row tracking-event-date-header">Tuesday, 17 November</div>
    <div class="a-row">
      <span class="tracking-event-time">8:07 PM</span>
      <span class="tracking-event-message">Package delivered</span>
      <span class="tracking-event-location">Cologne, DE</span>
    </div>
    <div class="a-row">
      <span class="tracking-event-time">7:12 AM</span>
      <span class="tracking-event-message">Out for delivery</span>
    </div>
    <div class="a-row tracking-event-date-header">Monday, 16 November</div>
    <div class="a-row">
      <span class="tracking-event-time">22:40</span>
      <span class="tracking-event-message">Package arrived at a carrier facility</span>
      <span class="tracking-event-location">Hagen, DE</span>
    </div>
  </div>
</div>
"""


def test_amazon_tracking_page_becomes_a_history():
    from bs4 import BeautifulSoup

    from parcelmaster.carriers.de.amazon import parse_events

    page = BeautifulSoup(TRACKING_PAGE, "html.parser")
    events = parse_events(page, date(2026, 11, 17))
    assert [(e.timestamp, e.status, e.description, e.location) for e in events] == [
        (
            datetime(2026, 11, 16, 22, 40),
            Status.IN_TRANSIT,
            "Package arrived at a carrier facility",
            "Hagen, DE",
        ),
        (datetime(2026, 11, 17, 7, 12), Status.OUT_FOR_DELIVERY, "Out for delivery", None),
        (datetime(2026, 11, 17, 20, 7), Status.DELIVERED, "Package delivered", "Cologne, DE"),
    ]
    # A page without a history leaves the stored one alone.
    assert (
        parse_events(
            BeautifulSoup("<div>Arriving tomorrow</div>", "html.parser"), date(2026, 11, 17)
        )
        is None
    )
    assert parse_events(None, date(2026, 11, 17)) is None


def test_amazon_parcels_list_their_articles():
    kettle = SimpleNamespace(title="Kettle  1.7 l", quantity=1)
    filters = SimpleNamespace(title="Water filter", quantity=3)
    orders = [
        SimpleNamespace(
            order_number="302-1",
            cancelled=False,
            items=[kettle, filters],
            shipments=[
                SimpleNamespace(
                    delivery_status="Arriving tomorrow",
                    shipment_id="S1",
                    tracking_link=None,
                    items=[kettle, filters],
                )
            ],
        )
    ]
    (shipment,) = to_shipments(orders, {}, date(2026, 11, 17))
    assert shipment.parcels[0].items == ["Kettle 1.7 l", "3 × Water filter"]
    assert shipment.parcels[0].events is None


def test_contents_and_full_history_from_the_shop_are_stored(world):
    from parcelmaster.carriers.base import TrackingEvent

    store = world[0]
    sync(world, order(items=["Kettle", "3 × Water filter"]))
    parcel = store.list_shipments(False)[0]["parcels"][0]
    assert parcel["extra"]["items"] == '["Kettle", "3 × Water filter"]'
    assert len(parcel["events"]) == 1  # no history from the shop yet: one line per change

    history = [
        TrackingEvent(
            datetime(2026, 11, 16, 22, 40), Status.IN_TRANSIT, "Arrived at facility", "Hagen"
        ),
        TrackingEvent(datetime(2026, 11, 17, 7, 12), Status.OUT_FOR_DELIVERY, "Out for delivery"),
    ]
    sync(
        world,
        order(
            status=Status.OUT_FOR_DELIVERY,
            description="Out for delivery",
            items=["Kettle"],
            events=history,
        ),
    )
    parcel = store.list_shipments(False)[0]["parcels"][0]
    assert [(e["description"], e["location"]) for e in parcel["events"]] == [
        ("Out for delivery", None),
        ("Arrived at facility", "Hagen"),
    ]
    assert parcel["last_event_at"].startswith("2026-11-17T06:12")  # Berlin time, stored as UTC


def test_hand_over_fills_the_carriers_fields_from_the_users_defaults(world):
    store = world[0]
    post = world[1].get("test.post")
    post.parcel_fields = (Field("postal_code"),)
    try:
        settings = store.get_settings()
        settings["carriers"]["test.post"] = {"api_key": "k", "default_postal_code": "50667"}
        store.save_settings(settings)
        sync(world, order(carrier_name="Post", tracking_number="PO123456"))
        parcel = store.list_shipments(False)[0]["parcels"][0]
        assert parcel["carrier"] == "test.post"
        assert parcel["extra"]["postal_code"] == "50667"

        # What the user corrects by hand survives the next sync.
        store.set_parcel_extra(parcel["id"], {**parcel["extra"], "postal_code": "10115"})
        sync(world, order(carrier_name="Post", tracking_number="PO123456"))
        assert store.list_shipments(False)[0]["parcels"][0]["extra"]["postal_code"] == "10115"
    finally:
        post.parcel_fields = ()


def test_amazon_status_lines_are_translated_and_unknown_ones_kept():
    from parcelmaster.carriers.registry import discover
    from parcelmaster.i18n import Translations

    registry = discover()
    translations = Translations(registry.locales)
    amazon = registry.get("de.amazon")

    def german(text):
        return translations.localize(amazon, text, "de")

    assert german("Delivered today") == "Heute zugestellt"
    assert german("Delivered 14 November") == "Am 14. November zugestellt"
    assert german("Arriving tomorrow") == "Kommt morgen"
    assert german("Arriving tomorrow by 9 PM") == "Kommt morgen bis 21:00 Uhr"
    assert german("Arriving Thursday") == "Kommt am Donnerstag"
    assert german("Now arriving 20 November") == "Kommt am 20. November"
    assert german("Arriving November 20 - November 22") == (
        "Kommt zwischen dem 20. November und dem 22. November"
    )
    assert german("Out for delivery") == "In Zustellung"
    assert german("Package arrived at a carrier facility.") == (
        "Paket ist beim Paketdienst angekommen"
    )
    # Unknown wording and unknown languages fall back to Amazon's own text.
    assert german("Something Amazon never said before") == "Something Amazon never said before"
    assert translations.localize(amazon, "Delivered today", "en") == "Delivered today"
    assert translations.localize(amazon, "Delivered today", "fr") == "Delivered today"
    # Carriers that answer in the user's language are passed through.
    assert translations.localize(registry.get("de.dhl"), "Zugestellt", "de") == "Zugestellt"


def test_translated_status_reaches_overview_and_notifications(world):
    from parcelmaster.i18n import Translations
    from parcelmaster.notify import Notifier
    from parcelmaster.tracking import Notice

    store, registry, shop, _ = world
    shop.localize = lambda text, phrase: {"Out for delivery": "In Zustellung"}.get(text, text)
    try:
        settings = store.get_settings()
        settings["language"] = "de"
        store.save_settings(settings)
        sync(world, order())
        parcel = store.list_shipments(False)[0]["parcels"][0]
        notifier = Notifier(store, registry, Translations({}), "mailto:test@example.org")
        message = notifier.compose(
            Notice("problem", parcel, {"description": "Out for delivery"}), "de"
        )
        assert message["body"] == "Problem bei Shop: In Zustellung"
    finally:
        del shop.localize


def test_orders_that_arrived_recently_are_listed_too(world):
    from datetime import UTC, timedelta

    from parcelmaster.carriers.de.amazon import parse_delivery_day

    store = world[0]
    now = datetime.now(UTC)
    today = order(
        "302-today",
        status=Status.DELIVERED,
        description="Delivered today",
        status_time=now.replace(tzinfo=None) - timedelta(hours=3),
    )
    last_week = order(
        "302-old",
        status=Status.DELIVERED,
        description="Delivered 9 November",
        status_time=now.replace(tzinfo=None) - timedelta(days=8),
    )
    undated = order("302-undated", status=Status.DELIVERED, description="Delivered")
    sync(world, today, last_week, undated)

    (shipment,) = store.list_shipments(False)
    assert shipment["reference"] == "302-today"
    parcel = shipment["parcels"][0]
    assert parcel["status"] == "delivered"
    # Arrival is dated by the service, so the shipment is archived on schedule.
    assert parcel["delivered_at"] < now.isoformat()
    assert parcel["events"][0]["timestamp"] == parcel["delivered_at"]

    assert parse_delivery_day("Delivered today", date(2026, 11, 17)) == datetime(2026, 11, 17)
    assert parse_delivery_day("Delivered 14 November", date(2026, 11, 17)) == datetime(2026, 11, 14)
    assert parse_delivery_day("Arriving today", date(2026, 11, 17)) is None


def test_an_old_amazon_order_without_parcels_is_kept_when_asked_for():
    item = SimpleNamespace(title="Kettle", quantity=1)
    old = SimpleNamespace(order_number="302-1", cancelled=False, items=[item], shipments=[])
    assert to_shipments([old], {}, date(2026, 11, 17)) == []
    (shipment,) = to_shipments([old], {}, date(2026, 11, 17), keep_empty=True)
    assert shipment.title == "Kettle"
    assert [(p.status, p.items) for p in shipment.parcels] == [(Status.DELIVERED, ["Kettle"])]
    assert (
        AMAZON.extract_from_url(
            "https://www.amazon.de/gp/your-account/order-details?orderID=302-1234567-7654321"
        )
        == "302-1234567-7654321"
    )
    assert AMAZON.extract_from_url("https://example.com/?orderID=302-1234567-7654321") is None


def test_with_the_saver_a_parcel_goes_to_a_scarce_carrier_only_once_it_matters(world, monkeypatch):
    store = world[0]
    configure_post(store)
    monkeypatch.setattr(Post, "scarce", lambda self, settings: True)
    settings = store.get_settings()
    settings["polling"]["saver"]["enabled"] = True
    store.save_settings(settings)

    def parcel():
        return store.list_shipments(False)[0]["parcels"][0]

    shipped = {"carrier_name": "Post", "tracking_number": "PO123456"}
    sync(world, order(**shipped))
    assert parcel()["carrier"] == "test.shop"  # on its way: the shop's word is enough
    assert store.due_parcels("2100-01-01", 10) == []  # and costs no lookup

    sync(world, order(status=Status.OUT_FOR_DELIVERY, description="Out for delivery", **shipped))
    assert parcel()["carrier"] == "test.post"  # today the carrier knows the time window

    # Once handed over it stays there, whatever the shop says next.
    sync(world, order(**shipped))
    assert parcel()["carrier"] == "test.post"


def test_with_the_saver_a_carrier_without_scarce_lookups_takes_over_at_once(world):
    store = world[0]
    configure_post(store)
    settings = store.get_settings()
    settings["polling"]["saver"]["enabled"] = True
    store.save_settings(settings)
    sync(world, order(carrier_name="Post", tracking_number="PO123456"))
    assert store.list_shipments(False)[0]["parcels"][0]["carrier"] == "test.post"


def test_a_parcel_without_a_tracking_page_is_still_read():
    from types import SimpleNamespace

    from parcelmaster.carriers.de.amazon import _read_tracking

    # No link at all, and a link whose page cannot be parsed: neither may stop the sync.
    bare = SimpleNamespace(shipment_id=None, tracking_link=None)
    assert _read_tracking(None, None, "028-1", bare) is None
    linked = SimpleNamespace(shipment_id=None, tracking_link="/gp/your-account/ship-track?itemId=1")
    client = SimpleNamespace(config=None, _parse_tracking=lambda parsed, config: None)
    session = SimpleNamespace(get=lambda url: SimpleNamespace(parsed=None))
    assert _read_tracking(client, session, "028-1", linked) is None

    from bs4 import BeautifulSoup

    # The card from amazon.de, outside of what the library keeps of the page.
    html = (
        '<section class="pt-card delivery-card"><h3>Versendet mit DHL</h3>'
        '<div class="pt-delivery-card-trackingId">Trackingnummer JJD000390016811040829</div>'
        "</section>"
    )
    session = SimpleNamespace(
        get=lambda url: SimpleNamespace(parsed=BeautifulSoup(html, "html.parser"))
    )
    from parcelmaster.carriers.de.amazon import tracking_facts

    found = _read_tracking(client, session, "028-1", linked)
    assert tracking_facts(found) == ("DHL", "JJD000390016811040829")


def test_carrier_and_number_are_read_from_the_words_if_the_markup_is_unknown():
    from types import SimpleNamespace

    from bs4 import BeautifulSoup

    from parcelmaster.carriers.de.amazon import tracking_facts

    def page(html):
        soup = BeautifulSoup(html, "html.parser")
        return SimpleNamespace(carrier=None, tracking_number=None, parsed=soup)

    german = page(
        "<div><h2>Versendet mit DHL</h2><p>Trackingnummer JJD000390016811040829</p></div>"
    )
    assert tracking_facts(german) == ("DHL", "JJD000390016811040829")
    english = page("<div><h2>Shipped with DHL</h2><span>Tracking ID: JJD0003900168</span></div>")
    assert tracking_facts(english) == ("DHL", "JJD0003900168")
    british = page(
        '<div class="tracking-event-carrier-header"><h2>Dispatched with DHL</h2></div>'
        '<div class="pt-delivery-card-trackingId">Tracking ID: JJD0003900168</div>'
    )
    assert tracking_facts(british) == ("DHL", "JJD0003900168")
    assert tracking_facts(page("<p>Arriving Monday</p>")) == (None, None)
    known = SimpleNamespace(carrier="UPS", tracking_number="1Z999", parsed=None)
    assert tracking_facts(known) == ("UPS", "1Z999")
    assert tracking_facts(None) == (None, None)


def test_history_is_read_from_the_window_behind_all_updates():
    from bs4 import BeautifulSoup

    from parcelmaster.carriers.de.amazon import parse_events

    def row(time, message, place):
        return (
            f'<div><span class="tracking-event-time">{time}</span>'
            f'<span class="tracking-event-message">{message}</span>'
            f'<span class="tracking-event-location">{place}</span></div>'
        )

    def day(name):
        return f'<div><span class="tracking-event-date">{name}</span></div>'

    html = (
        '<div id="tracking-events-container">'
        + day("Mittwoch, 18. November")
        + row("9:35", "Sendung ist beim Verteilzentrum eingegangen.", "DE")
        + row("4:32", "Sendung ist beim Verteilzentrum eingegangen.", "XX, XX ")
        + day("Tuesday, November 17")
        + row("2:55 PM", "Package arrived at a carrier facility", "DE")
        + row("", "Package left the shipper facility", "")
        + "</div>"
    )
    events = parse_events(BeautifulSoup(html, "html.parser"), date(2026, 11, 18))
    assert [(e.timestamp, e.location) for e in events] == [
        (datetime(2026, 11, 17, 0, 0), None),
        (datetime(2026, 11, 17, 14, 55), "DE"),
        (datetime(2026, 11, 18, 4, 32), None),
        (datetime(2026, 11, 18, 9, 35), "DE"),
    ]


def test_the_progress_bar_tells_the_step_in_any_language():
    from bs4 import BeautifulSoup

    from parcelmaster.carriers.de.amazon import _settle_status, milestone_status

    def bar(reached, steps=4):
        return BeautifulSoup(
            "".join(
                f'<div class="pt-status-milestone" data-reached="{str(i < reached).lower()}">'
                '<div class="pt-status-milestone-label">x</div></div>'
                for i in range(steps)
            ),
            "html.parser",
        )

    assert milestone_status(bar(2)) is Status.IN_TRANSIT
    assert milestone_status(bar(3)) is Status.OUT_FOR_DELIVERY
    assert milestone_status(bar(4)) is Status.DELIVERED
    assert milestone_status(bar(2, steps=5)) is None  # an unknown bar is not guessed at
    assert _settle_status(Status.UNKNOWN, bar(3)) is Status.OUT_FOR_DELIVERY
    assert _settle_status(Status.PROBLEM, bar(2)) is Status.PROBLEM
    assert _settle_status(Status.IN_TRANSIT, None) is Status.IN_TRANSIT


def test_a_parcel_that_arrived_is_left_alone_by_later_syncs(world):
    from parcelmaster.importer import settled_keys

    store = world[0]
    arrived = {
        "status": Status.DELIVERED,
        "description": "Delivered",
        "status_time": datetime.now(BERLIN).replace(tzinfo=None),
    }
    sync(world, order(tracking_number="AB1", **arrived))
    before = store.list_shipments(False)[0]["parcels"][0]
    assert settled_keys(store) == {before["extra"]["import_key"]}
    # The shop's page for it is no longer read, so the next sync knows less. Nothing is lost.
    sync(world, order(**arrived))
    after = store.list_shipments(False)[0]["parcels"][0]
    assert (after["tracking_number"], after["events"]) == (
        before["tracking_number"],
        before["events"],
    )


def test_a_window_of_hours_in_amazons_status_is_read_and_translated():
    import json
    from pathlib import Path

    from parcelmaster.carriers.de import amazon

    line = "Arriving today 2:45 pm - 5:45 pm"
    assert amazon.parse_hours(line) == ((14, 45), (17, 45))
    assert amazon._eta(line, date(2026, 11, 18)) == (
        datetime(2026, 11, 18, 14, 45),
        datetime(2026, 11, 18, 17, 45),
    )
    assert amazon._eta("Arriving tomorrow", date(2026, 11, 18)) == (datetime(2026, 11, 19), None)
    german = json.loads((Path(amazon.__file__).parent / "locales" / "de.json").read_text())

    def phrase(key):
        section, name = key.split(".")
        return german[section].get(name)

    assert amazon.translate(line, phrase) == "Kommt heute zwischen 14:45 und 17:45 Uhr"
    assert amazon.translate("Arriving tomorrow 9 am - 1 pm", phrase) == (
        "Kommt morgen zwischen 9:00 und 13:00 Uhr"
    )


def test_the_shop_is_asked_more_often_while_it_delivers_a_parcel_itself_today(world):
    store, _, shop, _ = world
    own = store.get_settings()["carriers"]["test.shop"]
    sync(world, order())
    assert importer.pace_minutes(store, shop, own) == 180  # on its way: the usual interval
    sync(world, order(status=Status.OUT_FOR_DELIVERY, description="Arriving today"))
    assert importer.pace_minutes(store, shop, own) == 30
    arrived = {
        "status": Status.DELIVERED,
        "description": "Delivered",
        "status_time": datetime.now(BERLIN).replace(tzinfo=None),
    }
    sync(world, order(**arrived))
    assert importer.pace_minutes(store, shop, own) == 180


def test_an_order_is_followed_closely_while_the_shop_brings_its_parcel(world, monkeypatch):
    store, registry, shop, tmp_path = world
    monkeypatch.setattr(importer, "_followed", {})
    importer._set_state(store, shop.id, connected=True)
    fetched = []

    def fetch(request, reference):
        fetched.append(reference)
        return order(
            status=Status.DELIVERED,
            description="Delivered",
            status_time=datetime.now(BERLIN).replace(tzinfo=None),
        )

    monkeypatch.setattr(shop, "fetch", fetch, raising=False)

    def follow():
        return asyncio.run(importer.follow_deliveries(store, registry, shop, tmp_path))

    sync(world, order())  # on its way, no window: nothing to follow
    follow()
    assert fetched == []
    now = datetime.now(BERLIN).replace(tzinfo=None)
    window = {"eta_from": now - timedelta(minutes=5), "eta_to": now + timedelta(hours=1)}
    sync(world, order(status=Status.OUT_FOR_DELIVERY, description="Arriving today", **window))
    notices = follow()
    assert fetched == ["302-1"]
    assert news(notices) == ["delivered"]
    follow()
    assert fetched == ["302-1"]  # arrived: nothing left to follow


def test_the_headline_of_the_tracking_page_outranks_the_order_list():
    from types import SimpleNamespace

    from bs4 import BeautifulSoup

    from parcelmaster.carriers.de.amazon import promise_line, to_shipments

    def page(html):
        return SimpleNamespace(
            carrier="Amazon", tracking_number="DE1", parsed=BeautifulSoup(html, "html.parser")
        )

    fresh = page(
        '<h1 class="pt-promise-main-slot">Arriving today <span class="nowrap">3:45 pm - 5:45 pm'
        '<a title="Windows may change." href="#"><div class="pt-pdw-info-icon"></div></a>'
        "</span></h1>"
    )
    assert promise_line(fresh.parsed) == "Arriving today 3:45 pm - 5:45 pm"

    def read(found):
        shipment = SimpleNamespace(
            delivery_status="Arriving today 3:30 pm - 5:30 pm",
            shipment_id="S1",
            tracking_link=None,
            items=[],
        )
        orders = [
            SimpleNamespace(order_number="302-1", cancelled=False, items=[], shipments=[shipment])
        ]
        (found_shipment,) = to_shipments(orders, {("302-1", "S1"): found}, date(2026, 11, 18))
        return found_shipment.parcels[0]

    parcel = read(fresh)
    assert parcel.description == "Arriving today 3:45 pm - 5:45 pm"
    assert parcel.eta_from == datetime(2026, 11, 18, 15, 45)
    # A headline that cannot be read (another language, a new wording) changes nothing.
    german = page('<h1 class="pt-promise-main-slot">Zustellung heute 15:45 - 17:45</h1>')
    assert read(german).eta_from == datetime(2026, 11, 18, 15, 30)


def test_a_shared_amazon_link_is_read_like_a_tracking_page():
    from bs4 import BeautifulSoup

    from parcelmaster.carriers.de.amazon import MODULE, SHARED_LINK, shared_shipment

    link = "https://amzn.eu/d/01AbCdEf"
    assert SHARED_LINK.fullmatch(link)
    assert MODULE.extract_from_url(link) == link
    assert MODULE.reference_pattern.fullmatch(link)
    assert MODULE.reference_pattern.fullmatch("302-1234567-7654321")
    assert not MODULE.reference_pattern.fullmatch("https://example.com/d/01AbCdEf")

    steps = "".join(
        f'<div class="pt-status-milestone" data-reached="{str(i < 3).lower()}"></div>'
        for i in range(4)
    )
    page = BeautifulSoup(
        '<h1 class="pt-promise-main-slot">Zustellung heute <span>15:45 - 17:45</span></h1>'
        f'<section class="pt-card status-card">{steps}</section>'
        '<section class="pt-card delivery-card"><h3>Versand durch Amazon</h3>'
        '<div class="pt-delivery-card-trackingId">Trackingnummer DE6053615519</div></section>',
        "html.parser",
    )
    found = shared_shipment(page, link, date(2026, 11, 18))
    (parcel,) = found.parcels
    assert found.reference == parcel.key and parcel.key.startswith("share:")
    assert parcel.status is Status.OUT_FOR_DELIVERY
    assert (parcel.carrier_name, parcel.tracking_number) == ("Amazon", "DE6053615519")
    assert parcel.eta_from == datetime(2026, 11, 18, 15, 45)
    assert parcel.url == link
    assert (
        shared_shipment(BeautifulSoup("<p>Robot check</p>", "html.parser"), link, date.today())
        is None
    )


def test_a_parcel_heard_of_twice_stays_one(world):
    store = world[0]
    sync(world, order(tracking_number="AB1"))
    # The same order through a shared link: another key, the same parcel.
    sync(world, order(key="share:1", tracking_number="AB1"))
    assert len(store.list_shipments(False)[0]["parcels"]) == 1
    assert importer.shared_links(store, world[2]) == ()  # no link was filed with it


def test_a_delivery_shared_with_oneself_ends_up_in_its_order(world):
    store = world[0]
    shared = ImportedShipment(
        "share:abc",
        "Amazon AB1",
        [
            ImportedParcel(
                key="share:abc",
                status=Status.IN_TRANSIT,
                tracking_number="AB1",
                url="https://amzn.eu/d/x",
            )
        ],
    )
    # Shared first: it stands alone until the account shows the order it belongs to.
    sync(world, shared)
    assert [s["reference"] for s in store.list_shipments(False)] == ["share:abc"]
    sync(world, order(tracking_number="AB1"), shared)
    assert [importer.order_of(s["reference"]) for s in store.list_shipments(False)] == ["302-1"]
    assert len(store.list_shipments(False)[0]["parcels"]) == 1
    # Shared afterwards: nothing new appears.
    sync(world, shared)
    assert [importer.order_of(s["reference"]) for s in store.list_shipments(False)] == ["302-1"]


def test_an_order_takes_the_place_of_a_shipment_found_at_the_carrier(world):
    store = world[0]
    store.save_shipment(
        None,
        {
            "title": "Amazon",
            "direction": "incoming",
            "note": "",
            "source": "discovered",
            "reference": "de.dhl:AB1",
            "suggested": True,
        },
        [{"carrier": "de.dhl", "tracking_number": "AB1", "extra": {}}],
    )
    sync(world, order(tracking_number="AB1"))
    assert [importer.order_of(s["reference"]) for s in store.list_shipments(False)] == ["302-1"]
    # And an order in the bin stays there.
    store.set_deleted(store.list_shipments(False)[0]["id"], True)
    sync(world, order(tracking_number="AB1"))
    assert store.list_shipments(False) == [] and len(store.list_trash()) == 1


def test_a_stand_in_goes_once_the_shop_names_the_parcel(world):
    store = world[0]
    # Before dispatch the shop has no id for the parcel yet: it is filed as "302-1/1".
    waiting = ImportedParcel(key="302-1/1", status=Status.REGISTERED, items=["Kettle"])
    sync(world, ImportedShipment("302-1", "Kettle", [waiting]))
    assert [s["reference"] for s in store.list_shipments(False)] == ["302-1"]

    # Later the same parcel comes back under its own id and with a carrier number.
    named = ImportedParcel(
        key="SHIP1",
        status=Status.IN_TRANSIT,
        items=["Kettle"],
        carrier_name="Post",
        tracking_number="PO123456",
    )
    sync(world, ImportedShipment("302-1", "Kettle", [named]))
    cards = store.list_shipments(False)
    assert [s["reference"] for s in cards] == ["302-1#SHIP1"]
    assert [p["tracking_number"] for p in cards[0]["parcels"]] == ["PO123456"]


def test_stops_the_shop_names_reach_the_card_and_quicken_the_following(world, monkeypatch):
    from bs4 import BeautifulSoup

    from parcelmaster.carriers.de.amazon import stops_in_page

    page = BeautifulSoup(
        '<div id="mapTracker"></div><script>{"bubble":"7 stops away"}</script>', "html.parser"
    )
    assert stops_in_page(page) == 7
    assert stops_in_page(BeautifulSoup("<p>Du bist der nächste Halt</p>", "html.parser")) == 0
    assert stops_in_page(BeautifulSoup("<p>Arriving today</p>", "html.parser")) is None

    store, registry, shop, tmp_path = world
    monkeypatch.setattr(importer, "_followed", {})
    importer._set_state(store, shop.id, connected=True)
    now = datetime.now(BERLIN).replace(tzinfo=None)
    on_van = {
        "status": Status.OUT_FOR_DELIVERY,
        "description": "Arriving today",
        "eta_from": now - timedelta(minutes=5),
        "eta_to": now + timedelta(hours=1),
    }
    sync(world, order(**on_van))
    notices = sync(world, order(**on_van, stops_left=7))
    assert [(n.kind, n.params["count"]) for n in notices] == [("stops", 7)]
    parcel = store.list_shipments(False)[0]["parcels"][0]
    assert parcel["extra"]["stops_left"] == "7"

    fetched = []
    clock = [1000.0]
    monkeypatch.setattr(importer, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        shop,
        "fetch",
        lambda request, ref: fetched.append(ref) or order(**on_van, stops_left=6),
        raising=False,
    )

    def follow():
        return asyncio.run(importer.follow_deliveries(store, registry, shop, tmp_path))

    follow()
    clock[0] += 4 * 60
    follow()
    assert len(fetched) == 1  # not yet
    clock[0] += 61
    follow()
    assert len(fetched) == 2  # five minutes while the stops are named
    # Fewer than five stops: every two minutes.
    monkeypatch.setattr(
        shop,
        "fetch",
        lambda request, ref: fetched.append(ref) or order(**on_van, stops_left=4),
        raising=False,
    )
    clock[0] += 5 * 60
    follow()
    clock[0] += 119
    follow()
    assert len(fetched) == 3
    clock[0] += 2
    follow()
    assert len(fetched) == 4


def test_a_found_shipment_stays_when_the_order_is_not_filed(world):
    store = world[0]
    # The user deleted the order for good; a sync must not take the found twin away.
    store.set_value(importer.DISMISSED_KEY, [["Amazon", "302-1"]])
    store.save_shipment(
        None,
        {"title": "Kettle", "direction": "incoming", "note": "", "source": importer.DISCOVERED},
        [{"carrier": "de.dhl", "tracking_number": "AB1", "extra": {}}],
    )
    sync(world, order(tracking_number="AB1"))
    assert [s["title"] for s in store.list_shipments(False)] == ["Kettle"]


def test_a_found_shipment_with_more_than_the_order_goes_to_the_bin(world):
    store = world[0]
    store.save_shipment(
        None,
        {"title": "Kettle", "direction": "incoming", "note": "mine", "source": importer.DISCOVERED},
        [
            {"carrier": "de.dhl", "tracking_number": "AB1", "extra": {}},
            {"carrier": "de.dhl", "tracking_number": "AB2", "extra": {}},
        ],
    )
    sync(world, order(tracking_number="AB1"))
    assert [s["title"] for s in store.list_trash()] == ["Kettle"]


def test_a_page_that_is_no_delivery_page_is_not_read_as_a_shared_delivery():
    from bs4 import BeautifulSoup

    from parcelmaster.carriers.de.amazon import shared_shipment

    # Any page holds text; words that look like an order and a number are not enough.
    page = BeautifulSoup(
        "<p>Review: Bestellung 302-1234567-7654321, Sendungsnummer ZZ00000000001</p>",
        "html.parser",
    )
    assert shared_shipment(page, "https://amzn.eu/d/01AbCdEf", date.today()) is None


def test_following_a_delivery_is_not_a_wish_of_the_user(world, monkeypatch):
    store, registry, shop, tmp_path = world
    monkeypatch.setattr(importer, "_followed", {})
    importer._set_state(store, shop.id, connected=True)
    now = datetime.now(BERLIN).replace(tzinfo=None)
    window = {"eta_from": now - timedelta(minutes=5), "eta_to": now + timedelta(hours=1)}
    sync(world, order(status=Status.OUT_FOR_DELIVERY, description="Arriving today", **window))
    monkeypatch.setattr(shop, "fetch", lambda request, reference: order(), raising=False)
    asked = []
    real = importer.apply

    def apply(*args, **kwargs):
        asked.append(kwargs.get("wanted", args[4] if len(args) > 4 else False))
        return real(*args, **kwargs)

    monkeypatch.setattr(importer, "apply", apply)
    asyncio.run(importer.follow_deliveries(store, registry, shop, tmp_path))
    # Nothing comes back from the bin or the archive because of a look in the background.
    assert asked == [False]


# -- a carrier the service does not name ------------------------------------


class Lookalike(CarrierModule):
    """A tracker whose numbers look like those of others: fourteen digits."""

    patterns = (re.compile(r"\d{14}"),)

    def __init__(self, ident):
        self.id, self.name = ident, ident.split(".")[1].title()


def unclear(world, **changes):
    store, registry, shop, tmp_path = world
    registry = Registry([shop, Lookalike("test.red"), Lookalike("test.blue")], {})
    seen = {"carrier_name": "Vendors Own Carrier", "tracking_number": "10000000000001", **changes}

    def again(**more):
        shop.answer = [order(**{**seen, **more})]
        return asyncio.run(importer.run(store, registry, shop, tmp_path))

    return store, again


def parcel_of(store):
    return store.list_shipments(False)[0]["parcels"][0]


def test_a_parcel_whose_carrier_is_unclear_is_a_problem_until_the_user_chooses(world):
    store, again = unclear(world)
    again()
    waiting = parcel_of(store)
    assert (waiting["carrier"], waiting["status"]) == ("test.shop", "problem")
    assert waiting["extra"]["choose_carrier"] == "test.blue,test.red"
    assert waiting["extra"]["shop_status"] == "in_transit"
    assert waiting["description"] == "Arriving tomorrow"  # what the shop says stays readable
    assert again() == []  # asked once, not at every sync


def test_the_question_about_the_carrier_is_told_in_its_own_words(world):
    store, again = unclear(world)
    asyncio.run(importer.run(store, Registry([world[2]], {}), world[2], world[3]))
    world[2].answer = [order()]
    asyncio.run(importer.run(store, Registry([world[2]], {}), world[2], world[3]))
    (notice,) = again()
    assert (notice.kind, notice.params) == ("problem", {"variant": "carrier"})


def test_a_carrier_the_shop_names_or_a_number_only_one_could_have_is_not_asked_about(world):
    store, again = unclear(world, carrier_name="Red")
    again()
    assert parcel_of(store)["carrier"] == "test.red"
    assert "choose_carrier" not in parcel_of(store)["extra"]


def test_an_unclear_parcel_that_arrived_needs_no_answer(world):
    store, again = unclear(world)
    again()
    again(status=Status.DELIVERED, description="Delivered")
    assert parcel_of(store)["status"] == "delivered"


def test_a_carrier_once_guessed_is_asked_about_after_all(world):
    store, again = unclear(world)
    again()
    waiting = parcel_of(store)
    # An earlier version took the first carrier that answered.
    guessed = {**waiting["extra"], "carrier_guess": "test.red"}
    store.retarget_parcel(waiting["id"], "test.red", "10000000000001", guessed)
    again()
    back = parcel_of(store)
    assert (back["carrier"], back["status"]) == ("test.shop", "problem")
    assert "carrier_guess" not in back["extra"] and back["extra"]["choose_carrier"]


def test_the_carrier_the_user_chose_keeps_the_parcel(world):
    store, again = unclear(world)
    again()
    waiting = parcel_of(store)
    chosen = {"import_key": "s1", "url": "", "chosen_carrier": "test.blue"}
    store.retarget_parcel(waiting["id"], "test.blue", "10000000000001", chosen)
    again()
    kept = parcel_of(store)
    assert kept["carrier"] == "test.blue" and "choose_carrier" not in kept["extra"]
    # Left with the shop on purpose: not asked again either.
    store.retarget_parcel(waiting["id"], "test.shop", "10000000000001", {"chosen_carrier": "-"})
    again()
    left = parcel_of(store)
    assert (left["carrier"], left["status"]) == ("test.shop", "in_transit")
    assert "choose_carrier" not in left["extra"]


class Silent(CarrierModule):
    """A carrier nobody can ask, like DPD: its news come from a companion script only."""

    id = "test.silent"
    name = "Silent"
    patterns = (re.compile(r"SI\d{6}"),)
    asks = False

    def tracking_url(self, tracking_number, extra, language):
        return f"https://silent.example/{tracking_number}"


def quiet_world(world):
    """The world with a carrier in it that is never asked."""
    store, _, shop, tmp_path = world
    return store, Registry([shop, Post(), Silent()], {}), shop, tmp_path


def only_parcel(store):
    [card] = store.list_shipments(False) or store.list_shipments(True)
    [parcel] = card["parcels"]
    return parcel


def test_the_shop_keeps_telling_of_a_parcel_its_carrier_has_not_told_of_yet(world):
    world = quiet_world(world)
    store = world[0]
    sync(world, order(status=Status.REGISTERED, description="Not yet dispatched"))
    sent = {"carrier_name": "Silent", "tracking_number": "SI123456"}
    # Handed over with the shop's next word: told, although the carrier is silent.
    assert news(sync(world, order(**sent))) == ["in_transit"]
    parcel = only_parcel(store)
    assert (parcel["carrier"], parcel["status"]) == ("test.silent", "in_transit")
    assert parcel["extra"]["relayed"] == "1"

    # The shop goes on: each step reaches the card and is told.
    notices = sync(
        world, order(status=Status.OUT_FOR_DELIVERY, description="Out for delivery", **sent)
    )
    assert news(notices) == ["out_for_delivery"]
    notices = sync(world, order(status=Status.DELIVERED, description="Delivered", **sent))
    assert news(notices) == ["delivered"]
    parcel = only_parcel(store)
    assert parcel["status"] == "delivered" and parcel["delivered_at"]  # so it can be archived
    assert [e["description"] for e in store.parcel_events(parcel["id"])][-2:] == [
        "Out for delivery",
        "Delivered",
    ]


def test_a_carrier_that_told_of_the_parcel_is_only_overtaken_where_the_shop_is_ahead(world):
    world = quiet_world(world)
    store = world[0]
    sent = {"carrier_name": "Silent", "tracking_number": "SI123456"}
    sync(world, order(**sent))
    parcel = only_parcel(store)
    # The carrier's own page told, through its companion script: on the van.
    told = TrackingResult(Status.OUT_FOR_DELIVERY, "On the van", collect=True)
    record_result(store, parcel, told, 120, timezone(store.get_settings()), datetime.now(UTC))
    assert "relayed" not in only_parcel(store)["extra"]

    # The shop lags behind: its "on the way" does not undo what the carrier said.
    assert sync(world, order(description="On the way", **sent)) == []
    assert only_parcel(store)["status"] == "out_for_delivery"
    # Nobody asks this carrier, so the shop's "delivered" is the only word there is.
    notices = sync(world, order(status=Status.DELIVERED, description="Delivered", **sent))
    assert news(notices) == ["delivered"]
    assert only_parcel(store)["status"] == "delivered"


def test_a_carrier_that_answers_is_not_overruled_by_the_shop(world):
    store = world[0]
    configure_post(store)
    sent = {"carrier_name": "Post", "tracking_number": "PO123456"}
    sync(world, order(**sent))
    parcel = only_parcel(store)
    due = parcel["next_check_at"]
    told = TrackingResult(Status.IN_TRANSIT, "Sorted")
    record_result(store, parcel, told, 120, timezone(store.get_settings()), datetime.now(UTC))
    asked_next = only_parcel(store)["next_check_at"]
    assert asked_next != due
    # The carrier is asked and has answered: the shop's "delivered" waits for its word.
    assert sync(world, order(status=Status.DELIVERED, description="Delivered", **sent)) == []
    parcel = only_parcel(store)
    assert parcel["status"] == "in_transit" and parcel["next_check_at"] == asked_next


def test_news_the_shop_passes_on_leave_the_carriers_schedule_alone(world):
    store = world[0]
    configure_post(store)
    sent = {"carrier_name": "Post", "tracking_number": "PO123456"}
    sync(world, order(**sent))
    parcel = only_parcel(store)
    store.update_parcel(parcel["id"], last_error="unavailable", error_count=3)
    due = only_parcel(store)["next_check_at"]
    notices = sync(
        world, order(status=Status.OUT_FOR_DELIVERY, description="Out for delivery", **sent)
    )
    assert news(notices) == ["out_for_delivery"]
    parcel = only_parcel(store)
    # When the carrier is asked next, and what went wrong asking it, is its own business.
    assert (parcel["next_check_at"], parcel["last_error"], parcel["error_count"]) == (
        due,
        "unavailable",
        3,
    )


def test_an_order_the_shop_stops_listing_is_called_gone_after_a_day(world):
    store = world[0]
    sync(world, order(status=Status.OUT_FOR_DELIVERY, description="Out for delivery"))
    assert sync(world) == []  # one answer without it proves nothing
    parcel = only_parcel(store)
    assert parcel["status"] == "out_for_delivery" and parcel["extra"]["missing_since"]

    # Listed again: all is as before.
    sync(world, order(status=Status.OUT_FOR_DELIVERY, description="Out for delivery"))
    assert "missing_since" not in only_parcel(store)["extra"]

    sync(world)
    parcel = only_parcel(store)
    long_ago = (datetime.now(UTC) - timedelta(hours=25)).isoformat(timespec="seconds")
    store.set_parcel_extra(parcel["id"], {**parcel["extra"], "missing_since": long_ago})
    notices = sync(world)
    assert news(notices) == ["problem"]
    parcel = only_parcel(store)
    assert parcel["status"] == "problem" and parcel["description"] == importer.GONE_TEXT
    assert sync(world) == []  # said once
    # The shop then syncs at its usual pace again, not as on a delivery day.
    own = store.get_settings()["carriers"]["test.shop"]
    assert importer.pace_minutes(store, world[2], own) == importer.interval_minutes(world[2], own)

    # A parcel that arrived, or that its carrier follows, is none of this.
    sync(
        world,
        order(status=Status.DELIVERED, description="Delivered", status_time=datetime.now(UTC)),
    )
    assert sync(world) == [] and only_parcel(store)["status"] == "delivered"


def test_an_order_put_away_stays_away_when_its_parcel_gets_a_number(world):
    store = world[0]
    waiting = {"status": Status.REGISTERED, "description": "Not yet dispatched"}
    sync(world, order(**waiting))
    [card] = store.list_shipments(False)
    store.set_deleted(card["id"], True)
    sent = order(status=Status.IN_TRANSIT, carrier_name="Other", tracking_number="XX1")
    sync(world, sent)
    assert store.list_shipments(False) == []
    assert [s["reference"] for s in store.list_trash()] == ["302-1"]

    store.set_deleted(card["id"], False)
    store.set_archived(card["id"], True)
    sync(world, sent)
    assert store.list_shipments(False) == []
    assert [s["reference"] for s in store.list_shipments(True)] == ["302-1"]

    # Asked for by name, it comes back, and the parcel gets its card.
    store, registry, shop, _ = world
    importer.apply(store, registry, shop, [sent], wanted=True)
    assert [s["reference"] for s in store.list_shipments(False)] == ["302-1#s1"]
    assert store.list_shipments(True) == []


def test_a_parcel_card_removed_for_good_does_not_return_as_a_stand_in(world):
    store = world[0]
    sent = order(status=Status.IN_TRANSIT, carrier_name="Other", tracking_number="XX1")
    sync(world, sent)
    [card] = store.list_shipments(False)
    assert card["reference"] == "302-1#s1"
    importer.dismiss(store, "Shop", card["reference"])
    store.delete_shipment(card["id"])
    # Its page could not be read this once: it comes back under the order, without a number.
    sync(world, order())
    assert store.list_shipments(False) == []


def asked_one_by_one(shop, monkeypatch, answers):
    """Let the shop be asked for single orders: ``answers`` maps a reference to what it tells."""
    asked = []

    def fetch(request, reference):
        asked.append(reference)
        answer = answers.get(reference)
        if isinstance(answer, Exception):
            raise answer
        if answer is None:
            raise CarrierError("not_found")
        return answer

    monkeypatch.setattr(shop, "fetch", fetch, raising=False)
    return asked


def a_day_later(store):
    parcel = only_parcel(store)
    long_ago = (datetime.now(UTC) - timedelta(hours=25)).isoformat(timespec="seconds")
    store.set_parcel_extra(parcel["id"], {**parcel["extra"], "missing_since": long_ago})


def test_an_order_too_old_for_the_listing_is_asked_for_by_itself_and_goes_on(world, monkeypatch):
    store, _, shop, _ = world
    sync(world, order())
    answers = {"302-1": order(status=Status.OUT_FOR_DELIVERY, description="Out for delivery")}
    asked = asked_one_by_one(shop, monkeypatch, answers)
    # The listing no longer holds it; asked for by its number, the shop still tells of it.
    notices = sync(world)
    assert asked == ["302-1"] and news(notices) == ["out_for_delivery"]
    parcel = only_parcel(store)
    assert parcel["status"] == "out_for_delivery" and "missing_since" not in parcel["extra"]
    # However long that goes on, it is never called gone.
    a_day_later(store)
    assert news(sync(world)) == [] and only_parcel(store)["status"] == "out_for_delivery"


def test_an_order_the_shop_no_longer_knows_is_called_gone_after_a_day(world, monkeypatch):
    store, _, shop, _ = world
    sync(world, order())
    asked_one_by_one(shop, monkeypatch, {})
    assert sync(world) == [] and only_parcel(store)["extra"]["missing_since"]
    # Missing again an hour later: still nothing is said, and nothing changes.
    assert sync(world) == [] and only_parcel(store)["status"] == "in_transit"
    almost = (datetime.now(UTC) - timedelta(hours=23)).isoformat(timespec="seconds")
    parcel = only_parcel(store)
    store.set_parcel_extra(parcel["id"], {**parcel["extra"], "missing_since": almost})
    assert sync(world) == []
    a_day_later(store)
    assert news(sync(world)) == ["problem"]
    assert only_parcel(store)["description"] == importer.GONE_TEXT
    assert [e["description"] for e in store.parcel_events(only_parcel(store)["id"])] == [
        "Arriving tomorrow",
        importer.GONE_TEXT,
    ]
    assert sync(world) == []  # said once


def test_a_parcel_its_carrier_follows_or_that_arrived_is_never_called_gone(world, monkeypatch):
    store, _, shop, _ = world
    configure_post(store)
    sync(
        world,
        order(carrier_name="Post", tracking_number="PO123456"),
        order(reference="302-2", status=Status.DELIVERED, description="Delivered"),
    )
    asked = asked_one_by_one(shop, monkeypatch, {})
    assert sync(world) == [] and asked == []  # neither is the shop's to tell of any more
    assert all(
        "missing_since" not in p["extra"] for s in store.list_shipments(False) for p in s["parcels"]
    )


def test_an_order_removed_for_good_stays_away(world):
    store = world[0]
    sync(world, order())
    [card] = store.list_shipments(False)
    importer.dismiss(store, "Shop", card["reference"])
    store.delete_shipment(card["id"])
    sync(world, order(status=Status.OUT_FOR_DELIVERY, description="Out for delivery"))
    assert store.list_shipments(False) == [] and store.list_trash() == []


def test_an_answer_that_could_not_be_had_says_nothing_about_an_order(world, monkeypatch):
    store, _, shop, _ = world
    sync(world, order())
    asked_one_by_one(shop, monkeypatch, {"302-1": CarrierError("unavailable")})
    assert sync(world) == []
    assert "missing_since" not in only_parcel(store)["extra"]


def test_a_parcel_its_order_no_longer_holds_is_called_gone_too(world, monkeypatch):
    store, _, shop, _ = world
    # The shop brings the parcel itself, under a number of its own: it has its own card.
    sync(world, order(tracking_number="TB1"))
    assert only_parcel(store)["carrier"] == "test.shop"
    # The order is still known, but it shows another parcel: ours is not told of any more.
    other = order(key="s9", status=Status.DELIVERED, description="Delivered")
    asked_one_by_one(shop, monkeypatch, {"302-1": other})
    assert sync(world) == [] and only_parcel(store)["extra"]["missing_since"]
    a_day_later(store)
    assert news(sync(world)) == ["problem"]


def test_only_so_many_orders_are_asked_for_one_by_one_in_a_sync(world, monkeypatch):
    store, _, shop, _ = world
    sync(world, *[order(reference=f"302-{n}") for n in range(1, 9)])
    asked = asked_one_by_one(shop, monkeypatch, {})
    sync(world)
    assert len(asked) == importer.MAX_UNLISTED


def test_a_carrier_that_lags_behind_the_shop_does_not_take_the_card_back(world):
    store = world[0]
    configure_post(store)
    sent = {"carrier_name": "Post", "tracking_number": "PO123456"}
    sync(world, order(**sent))
    shop_said = sync(
        world, order(status=Status.OUT_FOR_DELIVERY, description="Out for delivery", **sent)
    )
    assert news(shop_said) == ["out_for_delivery"]
    zone = timezone(store.get_settings())

    def carrier_says(status, words):
        result = TrackingResult(
            status, words, events=[TrackingEvent(datetime.now(UTC), status, words)]
        )
        return record_result(store, only_parcel(store), result, 120, zone, datetime.now(UTC))

    # The carrier answers for the first time and is behind: the card stays where it is.
    assert news(carrier_says(Status.IN_TRANSIT, "Sorted")) == []
    parcel = only_parcel(store)
    assert parcel["status"] == "out_for_delivery" and parcel["description"] == "Out for delivery"
    assert parcel["extra"]["relayed"] == "1" and parcel["last_error"] is None
    # It catches up: nothing new to tell, and from here on its word counts alone.
    assert news(carrier_says(Status.OUT_FOR_DELIVERY, "On the van")) == []
    assert "relayed" not in only_parcel(store)["extra"]
    assert news(carrier_says(Status.DELIVERED, "Handed over")) == ["delivered"]


def test_the_shops_word_at_the_hand_over_joins_the_history(world):
    store = world[0]
    configure_post(store)
    sync(world, order())  # "Arriving tomorrow", told by the shop
    sent = {"carrier_name": "Post", "tracking_number": "PO123456"}
    sync(world, order(status=Status.OUT_FOR_DELIVERY, description="Out for delivery", **sent))
    told = [e["description"] for e in store.parcel_events(only_parcel(store)["id"])]
    assert told == ["Arriving tomorrow", "Out for delivery"]


def test_news_the_shop_passes_on_do_not_pose_as_the_carriers_answer(world):
    store = world[0]
    configure_post(store)
    sent = {"carrier_name": "Post", "tracking_number": "PO123456"}
    sync(world, order(**sent))
    parcel = only_parcel(store)
    earlier = "2026-01-01T00:00:00+00:00"
    store.update_parcel(
        parcel["id"],
        last_checked_at=earlier,
        last_success_at=earlier,
        last_error="not_found",
        error_count=1,
    )
    sync(world, order(status=Status.OUT_FOR_DELIVERY, description="Out for delivery", **sent))
    parcel = only_parcel(store)
    assert (parcel["last_checked_at"], parcel["last_success_at"]) == (earlier, earlier)
    assert parcel["last_error"] == "not_found"
    # Once it arrived nobody is asked again: the old error goes with it.
    sync(world, order(status=Status.DELIVERED, description="Delivered", **sent))
    parcel = only_parcel(store)
    assert parcel["status"] == "delivered" and parcel["last_error"] is None


def test_a_carrier_that_keeps_failing_is_overtaken_by_the_shop(world):
    store = world[0]
    configure_post(store)
    sent = {"carrier_name": "Post", "tracking_number": "PO123456"}
    sync(world, order(**sent))
    parcel = only_parcel(store)
    zone = timezone(store.get_settings())
    record_result(
        store, parcel, TrackingResult(Status.IN_TRANSIT, "Sorted"), 120, zone, datetime.now(UTC)
    )
    delivered = order(status=Status.DELIVERED, description="Delivered", **sent)
    store.update_parcel(
        parcel["id"], last_error="unauthorized", error_count=importer.SILENT_AFTER - 1
    )
    assert sync(world, delivered) == []  # a slip or two: the carrier's word still counts
    store.update_parcel(parcel["id"], error_count=importer.SILENT_AFTER)
    assert news(sync(world, delivered)) == ["delivered"]


def test_the_carrier_the_user_chose_is_stood_in_for_until_it_tells(world):
    store, again = unclear(world)
    again()
    registry = Registry([world[2], Lookalike("test.red"), Lookalike("test.blue")], {})
    importer.settle_carrier(store, parcel_of(store), registry.get("test.red"))
    assert parcel_of(store)["extra"]["relayed"] == "1"
    # The wrong one, perhaps: it never answers. The shop's news reach the card all the same.
    notices = again(status=Status.OUT_FOR_DELIVERY, description="Out for delivery")
    assert news(notices) == ["out_for_delivery"]
    assert parcel_of(store)["carrier"] == "test.red"


def test_a_parcel_with_its_carrier_stays_there_when_the_shop_stops_naming_it(world):
    store, registry, shop, tmp_path = world
    registry = Registry([shop, Lookalike("test.red"), Lookalike("test.blue")], {})
    world = (store, registry, shop, tmp_path)
    number = {"tracking_number": "10000000000001"}
    sync(world, order(carrier_name="test.red", **number))
    assert parcel_of(store)["carrier"] == "test.red"
    # The name is gone from the shop's page, and the number alone fits two carriers.
    assert sync(world, order(**number)) == []
    parcel = parcel_of(store)
    assert parcel["carrier"] == "test.red" and "choose_carrier" not in parcel["extra"]


def test_an_old_order_asked_for_by_name_stays_in_sight(world, monkeypatch):
    from parcelmaster.tracking import auto_archive

    store, registry, shop, tmp_path = world
    importer._set_state(store, shop.id, connected=True)
    long_ago = datetime.now(UTC) - timedelta(days=20)
    old = order(status=Status.DELIVERED, description="Delivered", status_time=long_ago)
    asked_one_by_one(shop, monkeypatch, {"302-1": old})
    asyncio.run(importer.fetch_one(store, registry, shop, tmp_path, "302-1"))
    assert auto_archive(store) == 0
    assert [s["reference"] for s in store.list_shipments(False)] == ["302-1"]


def test_what_was_removed_for_good_comes_back_when_asked_for_by_name(world, monkeypatch):
    store, registry, shop, tmp_path = world
    importer._set_state(store, shop.id, connected=True)
    sent = order(status=Status.IN_TRANSIT, carrier_name="Other", tracking_number="XX1")
    sync(world, sent)
    [card] = store.list_shipments(False)
    importer.dismiss(store, "Shop", card["reference"])
    store.delete_shipment(card["id"])
    # Its page cannot be read just now, so the parcel comes without its number.
    asked_one_by_one(shop, monkeypatch, {"302-1": order()})
    asyncio.run(importer.fetch_one(store, registry, shop, tmp_path, "302-1"))
    assert [s["reference"] for s in store.list_shipments(False)] == ["302-1"]


def test_signing_in_anew_keeps_what_else_is_set_for_the_account(world):
    store, _, shop, _ = world
    settings = store.get_settings()
    settings["carriers"]["test.shop"] |= {"sync_minutes": 60, "enabled": False}
    store.save_settings(settings)
    assert connect(world, [], {"email": "new@example.org", "password": "pw2"}) is None
    own = store.get_settings()["carriers"]["test.shop"]
    assert own == {
        "email": "new@example.org",
        "password": "pw2",
        "sync_minutes": 60,
        "enabled": False,
    }


def test_a_parcel_of_a_carrier_without_a_module_stays_with_the_shop(world):
    store = world[0]
    configure_post(store)
    # Its number looks like Post's, but the shop says who brings it.
    for name in ("FedEx", "UPS Express", "Shop Logistics"):
        sync(world, order(reference=f"302-{name}", carrier_name=name, tracking_number="PO123456"))
        parcel = store.find_order("Shop", f"302-{name}")[0]["parcels"][0]
        assert parcel["carrier"] == "test.shop", name
        assert "choose_carrier" not in parcel["extra"]
    # Named in words no module and no list knows: the number decides, as for no name at all.
    sync(world, order(reference="302-9", carrier_name="Die Gelben", tracking_number="PO123457"))
    assert store.find_order("Shop", "302-9")[0]["parcels"][0]["carrier"] == "test.post"


def test_a_carrier_that_is_named_but_switched_off_is_not_replaced_by_a_look_alike(world):
    store, registry, _, _ = world

    class Twin(Post):
        id = "test.twin"
        name = "Twin"

    registry._modules["test.twin"] = Twin()
    settings = store.get_settings()
    settings["carriers"]["test.post"] = {"api_key": "k", "enabled": False}
    settings["carriers"]["test.twin"] = {"api_key": "k"}
    store.save_settings(settings)
    sync(world, order(carrier_name="Post", tracking_number="PO123456"))
    assert only_parcel(store)["carrier"] == "test.shop"


def shared_link(reference, number="AB1"):
    parcel = ImportedParcel(
        key="share:abc", status=Status.IN_TRANSIT, tracking_number=number, url="https://x/y"
    )
    return ImportedShipment(reference, f"Amazon {number}", [parcel])


def test_a_shared_link_to_an_order_of_ones_own_leaves_that_order_alone(world):
    store = world[0]
    mine = order(tracking_number="AB1", description="Arriving tomorrow")
    sync(world, mine)
    before = store.list_shipments(False)
    # With the order in the listing, and without it: the order's own entry tells of it.
    sync(world, mine, shared_link("302-1"))
    sync(world, shared_link("302-1"))
    after = store.list_shipments(False)
    assert [s["reference"] for s in after] == [s["reference"] for s in before]
    assert [importer.order_of(s["reference"]) for s in after] == ["302-1"]
    assert [p["extra"]["import_key"] for p in after[0]["parcels"]] == ["s1"]
    assert after[0]["title"] == "Kettle"


def test_a_shared_link_to_somebody_elses_order_stands_under_its_link(world):
    store = world[0]
    sync(world, shared_link("999-7"))
    assert [s["reference"] for s in store.list_shipments(False)] == ["share:abc"]


def test_the_shop_may_take_back_an_arrival_it_told_of_itself(world):
    world = quiet_world(world)
    store = world[0]
    sent = {"carrier_name": "Silent", "tracking_number": "SI123456"}
    sync(world, order(**sent))
    assert news(sync(world, order(status=Status.DELIVERED, description="Delivered", **sent))) == [
        "delivered"
    ]
    assert only_parcel(store)["status"] == "delivered"
    # It was not: the shop says so, and the card follows.
    back = sync(world, order(status=Status.OUT_FOR_DELIVERY, description="Out again", **sent))
    assert news(back) == ["out_for_delivery"]
    assert only_parcel(store)["status"] == "out_for_delivery"
