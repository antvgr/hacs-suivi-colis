"""Tracking through Cainiao for AliExpress numbers 17track does not know."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

from custom_components.suivi_colis.cainiao import (
    CAINIAO_SOURCE,
    CAINIAO_URL,
    TRACKER_CAINIAO,
    cainiao_lang,
    is_cainiao_candidate,
    parse_module,
)
from custom_components.suivi_colis.models import Package, PackageSource

from .test_push_and_carrier import _coordinator, _store

# Real answer for an AliExpress number 17track rejects ("FR" + 10 digits)
WAITING = {
    "mailNo": "FR3310499287",
    "originCountry": "France",
    "destCountry": "France",
    "status": "SELLER_PREPARING",
    "statusDesc": "En attente de l'envoi du vendeur",
    "mailNoSource": "OTHER",
    "detailList": [],
}


def _ms(text: str) -> int:
    return int(datetime.fromisoformat(text).timestamp() * 1000)


def _detail(code, when, desc):
    return {
        "actionCode": code,
        "time": _ms(when),
        "timeStr": when[:19].replace("T", " "),
        "timeZone": "GMT+1",
        "desc": desc,
        "standerdDesc": desc.upper(),
    }


SHIPPED = {
    **WAITING,
    "status": "DELIVERING",
    "statusDesc": "En cours de livraison",
    "detailList": [  # newest first, like Cainiao
        _detail("GTMS_DO_DEPART", "2026-12-18T08:05:00+01:00", "En cours de livraison"),
        _detail("GTMS_SC_ARRIVE", "2026-12-17T21:40:00+01:00", "Arrivé au centre de tri"),
        _detail("GWMS_ACCEPT", "2026-12-16T10:00:00+01:00", "Commande acceptée"),
    ],
    "globalEtaInfo": {
        "deliveryMinTime": _ms("2026-12-18T09:00:00+01:00"),
        "deliveryMaxTime": _ms("2026-12-18T18:00:00+01:00"),
    },
}


def test_waiting_number_is_not_found_with_cainiao_text():
    data = parse_module(WAITING)
    assert data["status"] == "not_found"
    assert data["events"] == []
    assert data["info_text"] == "En attente de l'envoi du vendeur"
    assert data["carrier"] == "cainiao"
    assert data["estimated_delivery_from"] is None


def test_events_status_and_estimate():
    data = parse_module(SHIPPED)
    assert data["status"] == "out_for_delivery"
    assert data["sub_status"] == "GTMS_DO_DEPART"
    assert [e.description for e in data["events"]] == [
        "En cours de livraison", "Arrivé au centre de tri", "Commande acceptée",
    ]
    assert data["events"][0].timestamp == datetime(2026, 12, 18, 7, 5, tzinfo=UTC)
    assert data["info_text"] == "En cours de livraison"
    assert data["estimated_delivery_from"] == datetime(2026, 12, 18, 8, 0, tzinfo=UTC)
    assert data["estimated_delivery_to"] == datetime(2026, 12, 18, 17, 0, tzinfo=UTC)
    assert data["estimated_delivery_source"] == CAINIAO_SOURCE


def test_statuses():
    def status(code):
        return parse_module(
            {**WAITING, "detailList": [_detail(code, "2026-12-18T10:00:00+01:00", "x")]}
        )

    signed = status("GTMS_SIGNED")
    assert signed["status"] == "delivered"
    assert signed["delivered_time"] == datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
    # The pickup point signing: ready to collect, not delivered
    assert status("GTMS_STA_SIGNED")["status"] == "available_for_pickup"
    assert status("GTMS_STA_SIGN_FAILURE")["status"] == "delivery_failure"
    assert status("CC_IM_EXCEPTION")["status"] == "exception"
    assert status("LH_DEPART")["status"] == "in_transit"
    assert status("SOMETHING_NEW")["status"] == "in_transit"
    assert status("GWMS_ACCEPT")["status"] == "info_received"
    # latestTrace wins over the event list
    latest = {**SHIPPED, "latestTrace": SHIPPED["detailList"][2]}
    assert parse_module(latest)["status"] == "info_received"


def test_candidates():
    assert is_cainiao_candidate(Package("FR3310499287", tracker=TRACKER_CAINIAO))
    # AliExpress package for which 17track has nothing
    assert is_cainiao_candidate(
        Package("FR3310499287", carrier_code=191076, status="not_found")
    )
    assert is_cainiao_candidate(Package("LP00123456789012", carrier="cainiao"))
    # 17track has data: Cainiao not asked
    tracked = Package("LP00123456789012", carrier="cainiao", status="in_transit")
    tracked.events = parse_module(SHIPPED)["events"]
    assert not is_cainiao_candidate(tracked)
    assert not is_cainiao_candidate(Package("1ZWV49986892191508", carrier="ups"))


def test_lang():
    assert cainiao_lang("fr") == "fr-FR"
    assert cainiao_lang("en") == "en-US" and cainiao_lang(None) == "en-US"


def _coord(hass, *packages, api=None):
    return _coordinator(hass, _store(*packages), api or MagicMock())


async def test_cainiao_package_updated_in_one_batched_request(hass, aioclient_mock):
    pkg = Package("FR3310499287", carrier="cainiao", tracker=TRACKER_CAINIAO)
    other = Package("FR3267142202", carrier="cainiao", tracker=TRACKER_CAINIAO)
    coord = _coord(hass, pkg, other)
    aioclient_mock.get(CAINIAO_URL, json={"success": True, "module": [SHIPPED]})

    await coord._update_cainiao()

    assert aioclient_mock.call_count == 1
    url = aioclient_mock.mock_calls[0][1]
    assert url.query["mailNos"] == "FR3310499287,FR3267142202"
    assert pkg.status == "out_for_delivery" and len(pkg.events) == 3
    assert pkg.tracker == TRACKER_CAINIAO
    assert pkg.last_updated is not None
    assert coord.cainiao_raw["FR3310499287"] == SHIPPED
    # Number missing from the answer: left as it was
    assert other.status == "unknown" and other.last_updated is None


async def test_cainiao_polled_at_most_hourly(hass, aioclient_mock):
    pkg = Package("FR3310499287", carrier="cainiao", tracker=TRACKER_CAINIAO)
    coord = _coord(hass, pkg)
    aioclient_mock.get(CAINIAO_URL, json={"success": True, "module": [WAITING]})

    await coord._update_cainiao()
    await coord._update_cainiao()
    assert aioclient_mock.call_count == 1

    coord._last_cainiao_poll -= timedelta(hours=2)
    await coord._update_cainiao()
    assert aioclient_mock.call_count == 2
    assert pkg.status == "not_found"


async def test_17track_package_switches_to_cainiao_once_it_has_events(
    hass, aioclient_mock
):
    pkg = Package("FR3310499287", carrier="cainiao", carrier_code=191076, status="not_found")
    coord = _coord(hass, pkg)

    # Cainiao has nothing more than 17track: package left on 17track
    aioclient_mock.get(CAINIAO_URL, json={"success": True, "module": [WAITING]})
    await coord._update_cainiao()
    assert pkg.tracker == "17track" and pkg.status == "not_found"

    aioclient_mock.clear_requests()
    aioclient_mock.get(CAINIAO_URL, json={"success": True, "module": [SHIPPED]})
    await coord._update_cainiao(force=True)
    assert pkg.tracker == TRACKER_CAINIAO
    assert pkg.status == "out_for_delivery"


async def test_cainiao_failure_keeps_the_data(hass, aioclient_mock):
    pkg = Package("FR3310499287", carrier="cainiao", tracker=TRACKER_CAINIAO,
                  status="in_transit")
    coord = _coord(hass, pkg)
    aioclient_mock.get(CAINIAO_URL, status=503)
    await coord._update_cainiao()
    assert pkg.status == "in_transit"

    aioclient_mock.clear_requests()
    aioclient_mock.get(CAINIAO_URL, json={"success": False, "errorCode": "RGV587_ERROR"})
    await coord._update_cainiao(force=True)
    assert pkg.status == "in_transit"


async def test_cainiao_packages_not_sent_to_17track(hass, aioclient_mock):
    api = MagicMock()
    api.get_track_info = AsyncMock(return_value={})
    pkg = Package("FR3310499287", carrier="cainiao", tracker=TRACKER_CAINIAO)
    ups = Package("1ZWV49986892191508", carrier="ups")
    coord = _coord(hass, pkg, ups, api=api)

    await coord._update_tracking()

    api.get_track_info.assert_awaited_once_with(["1ZWV49986892191508"])


def _add_coord(hass):
    api = MagicMock()
    api.register_package = AsyncMock(return_value=False)  # carrier not detected
    store = _store()
    store.has_package = lambda n: False
    store.removed_numbers = set()
    store.add_package = MagicMock()
    coord = _coordinator(hass, store, api)
    coord.async_request_refresh = AsyncMock()
    coord._schedule_followup_refreshes = MagicMock()
    return coord, store


async def test_rejected_number_with_cainiao_events_tracked_through_cainiao(
    hass, aioclient_mock
):
    coord, store = _add_coord(hass)
    aioclient_mock.get(CAINIAO_URL, json={"success": True, "module": [SHIPPED]})

    assert await coord.add_package("fr 3310499287", source=PackageSource.EMAIL)

    pkg = store.add_package.call_args[0][0]
    assert pkg.tracking_number == "FR3310499287"
    assert pkg.tracker == TRACKER_CAINIAO and pkg.carrier == "cainiao"
    # Data from the answer already applied
    assert pkg.status == "out_for_delivery" and len(pkg.events) == 3


async def test_number_unknown_everywhere_rejected(hass, aioclient_mock):
    """No event at Cainiao (also its answer for a fake number): rejected."""
    coord, store = _add_coord(hass)
    aioclient_mock.get(CAINIAO_URL, json={"success": True, "module": [WAITING]})

    assert not await coord.add_package("FR3310499287")
    store.add_package.assert_not_called()

    aioclient_mock.clear_requests()
    aioclient_mock.get(CAINIAO_URL, status=503)
    assert not await coord.add_package("FR3310499287")
    store.add_package.assert_not_called()


async def test_cainiao_package_removed_without_17track(hass):
    api = MagicMock()
    api.stop_tracking = AsyncMock()
    pkg = Package("FR3310499287", carrier="cainiao", tracker=TRACKER_CAINIAO)
    store = _store(pkg)
    store.remove_package = MagicMock(return_value=pkg)
    coord = _coordinator(hass, store, api)
    coord.async_request_refresh = AsyncMock()

    assert await coord.remove_package("FR3310499287")
    api.stop_tracking.assert_not_called()


def test_tracker_stored():
    pkg = Package("FR3310499287", tracker=TRACKER_CAINIAO)
    assert Package.from_dict(pkg.to_dict()).tracker == TRACKER_CAINIAO
    old = pkg.to_dict()
    del old["tracker"]
    assert Package.from_dict(old).tracker == "17track"


async def test_fr_number_registered_with_amazon_shipping_fr(hass, aioclient_mock):
    """17track does not detect "FR" + 10 digits: Amazon Shipping (FR) is tried."""
    coord, store = _add_coord(hass)
    coord.api_client.register_package = AsyncMock(side_effect=[False, True])

    assert await coord.add_package("FR3310499287")

    calls = coord.api_client.register_package.await_args_list
    assert calls[1].args == ("FR3310499287",) and calls[1].kwargs == {"carrier_code": 101001}
    pkg = store.add_package.call_args[0][0]
    assert pkg.tracker == "17track"
    assert pkg.carrier == "amazon" and pkg.carrier_code == 101001
    assert aioclient_mock.call_count == 0  # Cainiao not asked


async def test_other_numbers_skip_the_amazon_fallback(hass, aioclient_mock):
    coord, store = _add_coord(hass)
    shipped = {**SHIPPED, "mailNo": "LP00123456789012"}
    aioclient_mock.get(CAINIAO_URL, json={"success": True, "module": [shipped]})

    assert await coord.add_package("LP00123456789012")

    assert coord.api_client.register_package.await_count == 1
    assert store.add_package.call_args[0][0].tracker == TRACKER_CAINIAO
