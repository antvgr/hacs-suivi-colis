"""Tracking through Cainiao, AliExpress's logistics network.

Some AliExpress numbers (for example "FR" + 10 digits, carrier "France
Aliexpress delivery WH") are unknown to 17track: its registration fails with
"Carrier cannot be detected", or tracking stays "not found". The public
Cainiao tracking service (the one global.cainiao.com uses) knows them.
Unofficial endpoint: any failure is ignored and the package keeps its data.

Alibaba throttles traffic it finds unusual: every number is asked in one
batched request, and not more than once per CAINIAO_INTERVAL.

Action codes cross-checked with ha-cainiao (MIT,
github.com/ha-parcel-integrations/ha-cainiao).
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import aiohttp

from .models import Package, PackageStatus, TrackingEvent

_LOGGER = logging.getLogger(__name__)

CAINIAO_URL = "https://global.cainiao.com/global/detail.json"
CAINIAO_SOURCE = "Cainiao"
CAINIAO_CARRIER = "cainiao"
# 17track codes of the Cainiao / AliExpress carriers
CAINIAO_17TRACK_CODES = {190271, 190625, 191076, 101469}
TRACKER_17TRACK = "17track"
TRACKER_CAINIAO = "cainiao"
CAINIAO_INTERVAL = timedelta(hours=1)
MAX_NUMBERS_PER_REQUEST = 10
_TIMEOUT = aiohttp.ClientTimeout(total=20)
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
}

_IN_TRANSIT_CODES = {
    # Warehouse and origin sorting
    "CW_INBOUND", "CW_OUTBOUND", "CW_COMMON_PROCESSING1", "PU_PICKUP_SUCCESS",
    "GWMS_OUTBOUND", "SC_INBOUND_SUCCESS", "SC_OUTBOUND_SUCCESS",
    "SC_TRANS_INBOUND_SUCCESS", "SC_TRANS_OUTBOUND_SUCCESS",
    # Customs
    "CC_EX_START", "CC_EX_SUCCESS", "CC_HO_IN_SUCCESS", "CC_IM_START",
    "CC_IM_SUCCESS", "CC_HO_OUT_SUCCESS",
    # Line haul and transit depots
    "LH_HO_IN_SUCCESS", "LH_HO_AIRLINE", "LH_DEPART", "LH_ARRIVE",
    "LH_POST_COLLECTION", "COMMON_INTRANSIT", "TD_TRANS_DEPART",
    "TD_TRANS_ARRIVE", "TD_TRANS_ARRIVE_C",
    # Local carrier
    "GTMS_ACCEPT", "GTMS_SC_ARRIVE", "GTMS_SC_DEPART", "GTMS_OE_DEPART",
    "LAST_MILE_ASN_NOTIFY",
}
ACTION_STATUS: dict[str, PackageStatus] = {
    # Seller side: order accepted, packed, shipment booked
    "GWMS_ACCEPT": PackageStatus.INFO_RECEIVED,
    "GWMS_PACKAGE": PackageStatus.INFO_RECEIVED,
    "PRE_READY_TO_SHIP": PackageStatus.INFO_RECEIVED,
    "CONSIGN": PackageStatus.INFO_RECEIVED,
    **dict.fromkeys(_IN_TRANSIT_CODES, PackageStatus.IN_TRANSIT),
    "GTMS_DO_DEPART": PackageStatus.OUT_FOR_DELIVERY,
    "GTMS_DELIVERING": PackageStatus.OUT_FOR_DELIVERY,
    # The pickup point signing for the parcel: ready to collect, not delivered
    "GSTA_INFORM_BUYER": PackageStatus.AVAILABLE_FOR_PICKUP,
    "GTMS_WAIT_SELF_PICK": PackageStatus.AVAILABLE_FOR_PICKUP,
    "GTMS_STA_SIGNED": PackageStatus.AVAILABLE_FOR_PICKUP,
    "GTMS_SIGNED": PackageStatus.DELIVERED,
    "GTMS_STA_SIGN_FAILURE": PackageStatus.DELIVERY_FAILURE,
    "CC_IM_FAILURE": PackageStatus.EXCEPTION,
    "CC_IM_EXCEPTION": PackageStatus.EXCEPTION,
    "EXCEPTION": PackageStatus.EXCEPTION,
}


def cainiao_lang(language: str | None) -> str:
    """Cainiao language for the event texts."""
    return "fr-FR" if (language or "").lower().startswith("fr") else "en-US"


def is_cainiao_candidate(pkg: Package) -> bool:
    """Package to ask Cainiao about.

    Packages tracked through Cainiao, and AliExpress packages for which
    17track has nothing.
    """
    if pkg.tracker == TRACKER_CAINIAO:
        return True
    aliexpress = (
        pkg.carrier == CAINIAO_CARRIER or pkg.carrier_code in CAINIAO_17TRACK_CODES
    )
    return aliexpress and not pkg.events and pkg.status in (
        PackageStatus.UNKNOWN,
        PackageStatus.NOT_FOUND,
    )


def _time(value: Any) -> datetime | None:
    """Epoch milliseconds -> aware datetime."""
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
        return None
    try:
        return datetime.fromtimestamp(value / 1000, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _code(entry: dict) -> str:
    return str(entry.get("actionCode") or "").strip().upper()


def parse_module(module: dict) -> dict[str, Any]:
    """Cainiao answer for one number -> same shape as the parsed 17track data."""
    details = [d for d in module.get("detailList") or [] if isinstance(d, dict)]
    events: list[TrackingEvent] = []
    delivered_time: datetime | None = None
    for detail in details:
        timestamp = _time(detail.get("time"))
        if timestamp is None:
            continue
        if _code(detail) == "GTMS_SIGNED" and (
            delivered_time is None or timestamp > delivered_time
        ):
            delivered_time = timestamp
        events.append(
            TrackingEvent(
                timestamp=timestamp,
                description=detail.get("desc") or detail.get("standerdDesc") or "",
            )
        )
    events.sort(key=lambda e: e.timestamp, reverse=True)

    latest = module.get("latestTrace")
    if not (isinstance(latest, dict) and latest.get("actionCode")):
        latest = max(details, key=lambda d: d.get("time") or 0) if details else {}
    action = _code(latest)
    if events:
        status = ACTION_STATUS.get(action, PackageStatus.IN_TRANSIT)
        if action and action not in ACTION_STATUS:
            _LOGGER.debug("Unknown Cainiao action code %s", action)
    else:
        # No event yet: also the answer for a number Cainiao does not know
        status = PackageStatus.NOT_FOUND

    eta = module.get("globalEtaInfo") or {}
    estimate_from = _time(eta.get("deliveryMinTime"))
    estimate_to = _time(eta.get("deliveryMaxTime"))
    has_estimate = bool(estimate_from or estimate_to) and status != PackageStatus.DELIVERED

    return {
        "status": status,
        "sub_status": action,
        "sub_status_descr": module.get("statusDesc") or "",
        "info_text": (events[0].description if events else "")
        or module.get("statusDesc")
        or "",
        "location": "",
        "events": events,
        "carrier": CAINIAO_CARRIER,
        "delivered_time": delivered_time if status == PackageStatus.DELIVERED else None,
        "estimated_delivery_from": estimate_from if has_estimate else None,
        "estimated_delivery_to": estimate_to if has_estimate else None,
        "estimated_delivery_source": CAINIAO_SOURCE if has_estimate else "",
    }


async def async_fetch(
    session: aiohttp.ClientSession,
    numbers: list[str],
    lang: str = "en-US",
    raw: dict[str, Any] | None = None,
) -> dict[str, dict] | None:
    """Ask Cainiao about ``numbers``. Returns {number: module}, None on failure.

    ``raw`` receives the answer for each number, for the diagnostics.
    """
    modules: dict[str, dict] = {}
    for start in range(0, len(numbers), MAX_NUMBERS_PER_REQUEST):
        batch = numbers[start : start + MAX_NUMBERS_PER_REQUEST]
        params = {"mailNos": ",".join(batch), "lang": lang, "language": lang}
        try:
            async with session.get(
                CAINIAO_URL, params=params, headers=_HEADERS, timeout=_TIMEOUT
            ) as resp:
                if resp.status != 200:
                    _LOGGER.debug("Cainiao answered HTTP %s", resp.status)
                    return None
                payload = await resp.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            _LOGGER.debug("Cainiao request failed: %s", err)
            return None
        if not isinstance(payload, dict) or not payload.get("success"):
            _LOGGER.debug("Cainiao refused the request: %s", payload)
            return None
        for module in payload.get("module") or []:
            if isinstance(module, dict) and module.get("mailNo"):
                number = str(module["mailNo"]).upper()
                modules[number] = module
                if raw is not None:
                    raw[number] = module
    return modules
