"""What keeps the app running between requests: the loop, an old database, the entry point."""

import asyncio
import importlib
import sqlite3

from parcelmaster import scheduler as scheduling
from parcelmaster.db import Store
from parcelmaster.scheduler import Scheduler

OLD_SCHEMA = """
CREATE TABLE shipments (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    direction TEXT NOT NULL DEFAULT 'incoming',
    note TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'manual',
    reference TEXT NOT NULL DEFAULT '',
    archived_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE parcels (
    id INTEGER PRIMARY KEY,
    shipment_id INTEGER NOT NULL REFERENCES shipments(id) ON DELETE CASCADE,
    position INTEGER NOT NULL DEFAULT 0,
    carrier TEXT NOT NULL,
    tracking_number TEXT NOT NULL,
    extra TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'unknown',
    description TEXT NOT NULL DEFAULT '',
    location TEXT,
    eta_from TEXT,
    eta_to TEXT,
    last_event_at TEXT,
    delivered_at TEXT,
    pickup_ready_at TEXT,
    last_checked_at TEXT,
    last_success_at TEXT,
    last_error TEXT,
    error_count INTEGER NOT NULL DEFAULT 0,
    next_check_at TEXT,
    stale_notified_at TEXT,
    pickup_reminded_at TEXT,
    created_at TEXT NOT NULL
);
"""


def test_a_database_of_the_first_days_is_brought_up_to_date_and_keeps_its_shipments(tmp_path):
    path = tmp_path / "parcelmaster.db"
    old = sqlite3.connect(path)
    old.executescript(OLD_SCHEMA)
    day = "2026-01-05T10:00:00+00:00"
    old.execute(
        "INSERT INTO shipments(title, created_at, updated_at) VALUES('Boots', ?, ?)", (day,) * 2
    )
    old.execute(
        "INSERT INTO parcels(shipment_id, carrier, tracking_number, status, created_at) "
        "VALUES(1, 'demo', 'DEMO0002', 'in_transit', ?)",
        (day,),
    )
    old.commit()
    old.close()

    for _ in range(2):  # the second start finds nothing left to do
        store = Store(path)
        [shipment] = store.list_shipments(False)
        assert (shipment["title"], shipment["notify"], shipment["deleted_at"]) == ("Boots", 1, None)
        assert shipment["suggested_at"] is None and shipment["unarchived_at"] is None
        [parcel] = shipment["parcels"]
        assert (parcel["status"], parcel["remind"], parcel["reminded_for"]) == (
            "in_transit",
            0,
            None,
        )
        store.close()

    # What came later works on it: the bin, the bell, a silent shipment.
    store = Store(path)
    store.update_parcel(parcel["id"], remind=1, reminded_for=None)
    store.set_deleted(shipment["id"], True)
    assert [s["title"] for s in store.list_trash()] == ["Boots"]
    assert store.list_trash()[0]["parcels"][0]["remind"] == 1
    store.close()


def a_scheduler(tmp_path):
    return Scheduler(Store(None), None, None, None, tmp_path)


def test_the_loop_goes_on_after_a_run_that_failed_and_ends_when_told(tmp_path, monkeypatch):
    monkeypatch.setattr(scheduling, "TICK_SECONDS", 0.01)
    scheduler = a_scheduler(tmp_path)
    runs = []

    async def run_once():
        runs.append(len(runs))
        if len(runs) == 1:
            raise RuntimeError("the first run breaks")

    monkeypatch.setattr(scheduler, "run_once", run_once)

    async def a_while():
        assert not scheduler.running
        scheduler.start()
        assert scheduler.running
        await asyncio.sleep(0.2)
        await scheduler.stop()
        assert not scheduler.running
        seen = len(runs)
        await asyncio.sleep(0.05)
        return seen

    seen = asyncio.run(a_while())
    assert seen >= 3  # it ran on after the failure
    assert len(runs) == seen  # and not once more after it was stopped


def test_stopping_a_scheduler_that_never_started_is_fine(tmp_path):
    asyncio.run(a_scheduler(tmp_path).stop())


def test_the_entry_point_builds_the_app_from_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("PM_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("PM_SCHEDULER", "0")
    monkeypatch.setenv("PM_PASSWORD", "sesam-test")
    monkeypatch.delenv("PM_STATIC_DIR", raising=False)
    from fastapi.testclient import TestClient

    from parcelmaster import asgi

    asgi = importlib.reload(asgi)
    with TestClient(asgi.app) as client:
        meta = client.get("/api/meta").json()
        assert meta["login_required"] is True
        assert client.get("/api/shipments").status_code == 401
    assert (tmp_path / "data").is_dir()
