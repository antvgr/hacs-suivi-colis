"""Data update coordinator for Suivi de Colis."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta


from collections.abc import Callable
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .api_17track import Api17TrackClient, Api17TrackError, Api17TrackRateLimited
from .cainiao import (
    CAINIAO_CARRIER,
    CAINIAO_INTERVAL,
    TRACKER_CAINIAO,
    async_fetch as async_fetch_cainiao,
    cainiao_lang,
    is_cainiao_candidate,
    parse_module as parse_cainiao_module,
)
from .carrier_detect import detect_carrier_from_number
from .const import (
    CONF_ARCHIVE_AFTER_DAYS,
    CONF_EMAIL_INTERVAL,
    CONF_MAILBOXES,
    DEFAULT_ARCHIVE_AFTER_DAYS,
    DEFAULT_EMAIL_INTERVAL,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    EVENT_STATUS_CHANGED,
    UNDETECTED_CARRIER_FALLBACKS,
    MB_ENABLED,
    MB_ID,
    MB_NAME,
    MB_SERVER,
)
from .email_parser import (
    ExtractedPackage,
    is_plausible_tracking_number,
    run_imap_fetch,
)
from .laposte import (
    LAPOSTE_SOURCE,
    async_get_estimate,
    async_get_laposte_session,
    is_laposte_package,
)
from .models import Package, PackageSource, PackageStatus, normalize_tracking_number
from .store import SuiviColisStore

_LOGGER = logging.getLogger(__name__)

# Seconds after a registration at which to poll 17track again
FOLLOWUP_REFRESH_DELAYS = (60, 180, 600)


class SuiviColisCoordinator(DataUpdateCoordinator[dict[str, Package]]):
    """Coordinate updates for all tracked packages."""

    def __init__(
        self,
        hass: HomeAssistant,
        api_client: Api17TrackClient,
        store: SuiviColisStore,
        config: dict,
        options: dict,
        config_entry: ConfigEntry | None = None,
    ) -> None:
        """Initialize."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=timedelta(minutes=DEFAULT_UPDATE_INTERVAL),
        )
        self.api_client = api_client
        self.store = store
        self.config = config
        self.options = options
        self._last_email_check: datetime | None = None
        # Per-mailbox status of the last check: {id: {"last_check", "error", "found"}}
        self.mailbox_status: dict[str, dict] = {}
        # Last /getquota answer (quota_total, quota_used, quota_remain, ...)
        self.quota: dict | None = None
        # Last successful 17track refresh (polling) and webhook notification
        self.last_refresh: datetime | None = None
        self.last_push: datetime | None = None
        self._status_listeners: list[Callable[[dict], None]] = []
        self._followup_unsubs: list = []
        # La Poste: last 17track estimate seen per package, packages to ask
        self._last_17track_estimate: dict[str, tuple] = {}
        self._laposte_pending: set[str] = set()
        # Last raw La Poste answer per package, for the diagnostics
        self.laposte_raw: dict[str, Any] = {}
        # Cainiao (AliExpress numbers 17track does not know)
        self._last_cainiao_poll: datetime | None = None
        self.cainiao_raw: dict[str, Any] = {}

    @property
    def mailboxes(self) -> list[dict]:
        """Return the enabled mailboxes."""
        return [
            mb
            for mb in self.options.get(CONF_MAILBOXES, [])
            if mb.get(MB_ENABLED, True)
        ]

    @property
    def imap_configured(self) -> bool:
        """Return True if at least one mailbox is enabled."""
        return bool(self.mailboxes)

    @property
    def archive_after_days(self) -> int:
        """Return auto-archive delay in days."""
        return self.options.get(
            CONF_ARCHIVE_AFTER_DAYS, DEFAULT_ARCHIVE_AFTER_DAYS
        )

    @property
    def email_interval_minutes(self) -> int:
        """Return email check interval in minutes."""
        return self.options.get(CONF_EMAIL_INTERVAL, DEFAULT_EMAIL_INTERVAL)

    async def _async_update_data(self) -> dict[str, Package]:
        """Fetch latest data from 17track + emails."""
        # 1. Check emails if configured and interval elapsed
        if self.imap_configured and self._should_check_email():
            await self._check_emails()
            self._last_email_check = datetime.now()

        # 2. Update active packages via 17track, then Cainiao
        await self._update_tracking()
        await self._update_cainiao()

        # 2b. Quota left on the 17track account
        await self._update_quota()

        # 3. Auto-remove delivered
        await self._auto_remove_delivered()

        self.last_refresh = dt_util.utcnow()

        # 4. Save to storage
        await self.store.async_save()

        return self.store.active_packages

    async def _update_tracking(self) -> None:
        """Update all active packages via 17track."""
        active = {
            k: v
            for k, v in self.store.active_packages.items()
            if (v.status != PackageStatus.DELIVERED or v.last_updated is None)
            and v.tracker != TRACKER_CAINIAO
        }

        if not active:
            return

        numbers = list(active.keys())
        try:
            results = await self.api_client.get_track_info(numbers)
        except Api17TrackRateLimited:
            _LOGGER.warning("17track rate limited, will retry next cycle")
            return
        except Api17TrackError as err:
            _LOGGER.error("17track API error: %s", err)
            return

        now = datetime.now()
        for number, data in results.items():
            pkg = self.store.get_package(number)
            if pkg:
                self._apply_track_data(pkg, data, now)

        await self._update_laposte_estimates()

    async def _update_cainiao(self, force: bool = False) -> None:
        """Ask Cainiao about the AliExpress packages 17track has nothing for.

        A package tracked by 17track switches to Cainiao as soon as Cainiao
        has events for it. At most once per CAINIAO_INTERVAL (Alibaba
        throttles unusual traffic), except for a package just added.
        """
        candidates = [
            pkg
            for pkg in self.store.active_packages.values()
            if (pkg.status != PackageStatus.DELIVERED or pkg.last_updated is None)
            and is_cainiao_candidate(pkg)
        ]
        if not candidates:
            return
        now = datetime.now()
        waiting = any(
            p.tracker == TRACKER_CAINIAO and p.last_updated is None for p in candidates
        )
        if (
            not force
            and not waiting
            and self._last_cainiao_poll is not None
            and now - self._last_cainiao_poll < CAINIAO_INTERVAL
        ):
            return
        self._last_cainiao_poll = now
        modules = await async_fetch_cainiao(
            async_get_clientsession(self.hass),
            [p.tracking_number for p in candidates],
            cainiao_lang(self.hass.config.language),
            self.cainiao_raw,
        )
        if modules is None:
            return
        for pkg in candidates:
            module = modules.get(pkg.tracking_number)
            if module is None:
                continue
            data = parse_cainiao_module(module)
            if pkg.tracker != TRACKER_CAINIAO:
                if not data["events"]:
                    continue  # nothing more than 17track
                _LOGGER.info(
                    "%s unknown to 17track, now tracked through Cainiao",
                    pkg.display_name,
                )
                pkg.tracker = TRACKER_CAINIAO
            self._apply_track_data(pkg, data, now)

    async def _update_laposte_estimates(self) -> None:
        """Ask La Poste for the delivery slot of the packages 17track announced.

        Only the Colissimo / La Poste packages for which 17track just gave a
        new estimated delivery, or which just went out for delivery, are
        asked: La Poste is not polled at every refresh.
        """
        pending, self._laposte_pending = self._laposte_pending, set()
        if not pending:
            return
        session = async_get_laposte_session(self.hass)
        for number in pending:
            pkg = self.store.get_package(number)
            if pkg is None or pkg.status == PackageStatus.DELIVERED:
                continue
            answered, estimate = await async_get_estimate(
                session, number, self.laposte_raw
            )
            if not answered:
                continue  # keep the 17track estimate
            if estimate:
                pkg.estimated_delivery_from = estimate["from"]
                pkg.estimated_delivery_to = estimate["to"]
                pkg.estimated_delivery_source = LAPOSTE_SOURCE

    def _apply_track_data(self, pkg: Package, data: dict, now: datetime) -> None:
        """Apply parsed 17track data (polling or webhook) to a package."""
        old_status = pkg.status
        pkg.tracking_stopped = False
        if data.get("carrier_code"):
            pkg.carrier_code = data["carrier_code"]
        pkg.status = data["status"]
        pkg.sub_status = data.get("sub_status", "")
        pkg.sub_status_descr = data.get("sub_status_descr", "")
        # Update carrier from 17track (always trust API over local detection),
        # first: it decides whether La Poste is asked
        if data.get("carrier"):
            pkg.carrier = data["carrier"]
        announced = self._delivery_announced(pkg, data, old_status)
        # The La Poste slot is more precise: kept until 17track announces
        # something new, then La Poste is asked again
        if announced or pkg.estimated_delivery_source != LAPOSTE_SOURCE:
            pkg.estimated_delivery_from = data.get("estimated_delivery_from")
            pkg.estimated_delivery_to = data.get("estimated_delivery_to")
            pkg.estimated_delivery_source = data.get("estimated_delivery_source", "")
        if announced:
            self._laposte_pending.add(pkg.tracking_number)
        pkg.info_text = data["info_text"]
        pkg.location = data["location"]
        pkg.events = data["events"]
        pkg.last_updated = now

        if pkg.status != old_status:
            self._notify_status_change(pkg, old_status)

        if pkg.status == PackageStatus.DELIVERED and (
            old_status != PackageStatus.DELIVERED or pkg.delivered_at is None
        ):
            # Real delivery time from the carrier, in local naive time like
            # the other timestamps of the package; detection time otherwise
            delivered = data.get("delivered_time")
            pkg.delivered_at = (
                dt_util.as_local(delivered).replace(tzinfo=None)
                if delivered
                else now
            )
            if old_status != PackageStatus.DELIVERED:
                _LOGGER.info("Package %s delivered!", pkg.display_name)

    @property
    def last_email_check(self) -> datetime | None:
        """Last time the mailboxes were checked (local time)."""
        return self._last_email_check

    @callback
    def async_add_status_listener(
        self, listener: Callable[[dict], None]
    ) -> CALLBACK_TYPE:
        """Call ``listener`` with the event data on every status change."""
        self._status_listeners.append(listener)
        return lambda: self._status_listeners.remove(listener)

    def _notify_status_change(self, pkg: Package, old_status: str) -> None:
        """Fire suivi_colis_status_changed (bus event + event entity)."""
        data = {
            "tracking_number": pkg.tracking_number,
            "name": pkg.display_name,
            "carrier": pkg.carrier,
            "old_status": old_status,
            "new_status": pkg.status,
            "sub_status": pkg.sub_status,
            "info": pkg.info_text,
            "location": pkg.location,
        }
        self.hass.bus.async_fire(EVENT_STATUS_CHANGED, data)
        for listener in list(self._status_listeners):
            listener(data)

    def _delivery_announced(self, pkg: Package, data: dict, old_status: str) -> bool:
        """17track announces the coming delivery of a La Poste package.

        True when 17track gives a new estimated delivery, or when the package
        just went out for delivery.
        """
        if not is_laposte_package(pkg) or pkg.status == PackageStatus.DELIVERED:
            return False
        estimate = (
            data.get("estimated_delivery_from"),
            data.get("estimated_delivery_to"),
        )
        previous = self._last_17track_estimate.get(pkg.tracking_number)
        self._last_17track_estimate[pkg.tracking_number] = estimate
        new_estimate = any(estimate) and estimate != previous
        out_for_delivery = (
            pkg.status == PackageStatus.OUT_FOR_DELIVERY
            and old_status != PackageStatus.OUT_FOR_DELIVERY
        )
        return bool(new_estimate or out_for_delivery)

    async def async_handle_push(self, event: str, items: list[dict]) -> int:
        """Apply a 17track webhook notification. Returns the packages updated."""
        now = datetime.now()
        updated = 0
        for item in items:
            number = normalize_tracking_number(item.get("number") or "")
            pkg = self.store.get_package(number)
            if pkg is None:
                _LOGGER.debug("17track push for untracked number %s ignored", number)
                continue
            if event == "TRACKING_STOPPED":
                pkg.tracking_stopped = True
                _LOGGER.info("17track stopped tracking %s", pkg.display_name)
            else:
                self._apply_track_data(pkg, self.api_client.parse_tracked_item(item), now)
            updated += 1
        if updated:
            self.last_push = dt_util.utcnow()
            await self._update_laposte_estimates()
            await self.store.async_save()
            self.async_set_updated_data(self.store.active_packages)
        return updated

    async def change_carrier(
        self, tracking_number: str, new_code: int, carrier_name: str
    ) -> None:
        """Track a package with another carrier. Raises Api17TrackError."""
        tracking_number = normalize_tracking_number(tracking_number)
        pkg = self.store.get_package(tracking_number)
        if pkg is None:
            raise Api17TrackError(f"Package {tracking_number} is not tracked")
        await self.api_client.change_carrier(tracking_number, new_code, pkg.carrier_code)
        # 17track fetches the new carrier from scratch: wait for fresh data
        pkg.carrier = carrier_name
        pkg.carrier_code = new_code
        pkg.status = PackageStatus.UNKNOWN
        pkg.sub_status = ""
        pkg.sub_status_descr = ""
        pkg.info_text = ""
        pkg.location = ""
        pkg.events = []
        pkg.last_updated = None
        pkg.estimated_delivery_from = None
        pkg.estimated_delivery_to = None
        pkg.estimated_delivery_source = ""
        await self.store.async_save()
        self.async_set_updated_data(self.store.active_packages)
        self._schedule_followup_refreshes()

    async def _update_quota(self) -> None:
        """Refresh the 17track quota (free call)."""
        try:
            self.quota = await self.api_client.get_quota()
        except Api17TrackError as err:
            _LOGGER.debug("Could not fetch 17track quota: %s", err)

    async def _check_emails(self) -> None:
        """Check every enabled mailbox for new tracking numbers."""
        # Tracked, archived and recently removed numbers are never imported again
        known = set(self.store.packages.keys()) | self.store.removed_numbers
        extracted: list[ExtractedPackage] = []

        for mailbox in self.mailboxes:
            label = mailbox.get(MB_NAME) or mailbox.get(MB_SERVER)
            status = {"last_check": datetime.now(), "error": None, "found": 0}
            try:
                # `known` is shared so a number found in two mailboxes is added once
                found: list[ExtractedPackage] = await self.hass.async_add_executor_job(
                    run_imap_fetch, mailbox, known
                )
            except Exception as err:
                _LOGGER.error("Email check failed for mailbox %s: %s", label, err)
                status["error"] = str(err) or type(err).__name__
            else:
                status["found"] = len(found)
                extracted.extend(found)
            self.mailbox_status[mailbox[MB_ID]] = status

        for item in extracted:
            await self.add_package(
                tracking_number=item.tracking_number,
                carrier=item.carrier,
                friendly_name=item.friendly_name,
                source=PackageSource.EMAIL,
            )

    def _should_check_email(self) -> bool:
        """Check if enough time has passed for email check."""
        if self._last_email_check is None:
            return True
        elapsed = datetime.now() - self._last_email_check
        return elapsed >= timedelta(minutes=self.email_interval_minutes)

    async def _auto_remove_delivered(self) -> None:
        """Remove delivered packages after configured delay."""
        if self.archive_after_days <= 0:
            return

        cutoff = datetime.now() - timedelta(days=self.archive_after_days)
        to_remove: list[str] = []
        for pkg in list(self.store.active_packages.values()):
            if (
                pkg.status == PackageStatus.DELIVERED
                and pkg.delivered_at
                and pkg.delivered_at < cutoff
            ):
                to_remove.append(pkg.tracking_number)

        for number in to_remove:
            pkg = self.store.remove_package(number)
            self.store.mark_removed(number)
            self._remove_entity(number)
            if pkg is not None and pkg.tracker != TRACKER_CAINIAO:
                try:
                    await self.api_client.stop_tracking(number)
                except Api17TrackError as err:
                    _LOGGER.warning("Failed to stop 17track for %s: %s", number, err)
            _LOGGER.info("Auto-removed delivered package %s", number)

    async def add_package(
        self,
        tracking_number: str,
        carrier: str = "",
        friendly_name: str = "",
        source: str = PackageSource.MANUAL,
    ) -> bool:
        """Add a new package and register with 17track."""
        tracking_number = normalize_tracking_number(tracking_number)

        if self.store.has_package(tracking_number):
            _LOGGER.warning("Package %s already tracked", tracking_number)
            return False

        # Never spend 17track quota on a word picked up from an email
        if source == PackageSource.EMAIL and not is_plausible_tracking_number(
            tracking_number
        ):
            _LOGGER.debug("Ignoring implausible tracking number %s", tracking_number)
            return False
        if source == PackageSource.EMAIL and tracking_number in self.store.removed_numbers:
            _LOGGER.debug("Not importing removed package %s again", tracking_number)
            return False

        # Auto-detect carrier if not specified
        if not carrier or carrier == "unknown":
            carrier = detect_carrier_from_number(tracking_number)

        # Register with 17track
        tracker = "17track"
        carrier_code: int | None = None
        try:
            registered = await self.api_client.register_package(
                tracking_number, carrier
            )
            # Carriers 17track cannot detect from the number alone
            for pattern, code, name in UNDETECTED_CARRIER_FALLBACKS:
                if registered:
                    break
                if pattern.match(tracking_number):
                    registered = await self.api_client.register_package(
                        tracking_number, carrier_code=code
                    )
                    if registered:
                        _LOGGER.info(
                            "%s registered on 17track with carrier %s",
                            tracking_number, code,
                        )
                        carrier, carrier_code = name, code
        except Api17TrackError as err:
            _LOGGER.error("17track register error for %s: %s", tracking_number, err)
            return False
        cainiao_data: dict | None = None
        if not registered:
            # 17track does not know some AliExpress numbers: Cainiao may. Only
            # a number Cainiao has events for is kept (it also answers, with
            # no event, for a number that does not exist): unknown otherwise.
            modules = await async_fetch_cainiao(
                async_get_clientsession(self.hass),
                [tracking_number],
                cainiao_lang(self.hass.config.language),
                self.cainiao_raw,
            )
            module = (modules or {}).get(tracking_number)
            cainiao_data = parse_cainiao_module(module) if module else None
            if not cainiao_data or not cainiao_data["events"]:
                _LOGGER.warning(
                    "Unknown tracking number %s: rejected by 17track, "
                    "no event at Cainiao",
                    tracking_number,
                )
                return False
            _LOGGER.info(
                "17track rejected %s, tracking it through Cainiao", tracking_number
            )
            tracker = TRACKER_CAINIAO
            carrier = CAINIAO_CARRIER

        pkg = Package(
            tracking_number=tracking_number,
            carrier=carrier,
            friendly_name=friendly_name,
            source=source,
            tracker=tracker,
            carrier_code=carrier_code,
        )
        if cainiao_data is not None:
            self._apply_track_data(pkg, cainiao_data, datetime.now())
        self.store.add_package(pkg)
        # Added back by hand: a later removal is remembered afresh
        self.store.forget_removed(tracking_number)
        await self.store.async_save()

        # Trigger an immediate refresh
        await self.async_request_refresh()
        self._schedule_followup_refreshes()
        return True

    def _schedule_followup_refreshes(self) -> None:
        """Poll again shortly after a registration.

        17track fetches a new number from the carrier within seconds to several
        minutes, so the immediate refresh usually comes too early; without this
        the package would stay "unknown" until the next 30-minute cycle.
        """
        for unsub in self._followup_unsubs:
            unsub()
        self._followup_unsubs = [
            async_call_later(self.hass, delay, self._async_followup_refresh)
            for delay in FOLLOWUP_REFRESH_DELAYS
        ]

    async def _async_followup_refresh(self, _now: datetime) -> None:
        """Refresh only while a package still waits for its first data."""
        if any(p.last_updated is None for p in self.store.active_packages.values()):
            await self.async_request_refresh()

    async def async_shutdown(self) -> None:
        """Cancel pending follow-up refreshes."""
        for unsub in self._followup_unsubs:
            unsub()
        self._followup_unsubs = []
        await super().async_shutdown()

    def _remove_entity(self, tracking_number: str) -> None:
        """Remove the entity from HA entity registry."""
        registry = er.async_get(self.hass)
        entity_id = registry.async_get_entity_id(
            "sensor", DOMAIN, f"{DOMAIN}_{tracking_number}"
        )
        if entity_id:
            registry.async_remove(entity_id)

    async def remove_package(self, tracking_number: str) -> bool:
        """Remove a package and stop tracking on 17track."""
        tracking_number = normalize_tracking_number(tracking_number)

        pkg = self.store.remove_package(tracking_number)
        if not pkg:
            return False
        # Do not import it again from an email still in the search window
        self.store.mark_removed(tracking_number)

        if pkg.tracker != TRACKER_CAINIAO:
            try:
                await self.api_client.stop_tracking(tracking_number)
            except Api17TrackError as err:
                _LOGGER.warning(
                    "Failed to stop 17track for %s: %s", tracking_number, err
                )

        self._remove_entity(tracking_number)
        await self.store.async_save()
        await self.async_request_refresh()
        return True

    async def async_remove_invalid_email_packages(self) -> int:
        """Remove packages wrongly created from email markup.

        Before 1.3.1 the email parser could read HTML/CSS words such as
        "DECORATION" or "INGNUMBERROW" as tracking numbers, creating a new
        sensor for each carrier update email.
        """
        invalid = [
            pkg.tracking_number
            for pkg in self.store.packages.values()
            if pkg.source == PackageSource.EMAIL
            and not is_plausible_tracking_number(pkg.tracking_number)
        ]
        for number in invalid:
            self.store.remove_package(number)
            self._remove_entity(number)
            try:
                await self.api_client.stop_tracking(number)
            except Api17TrackError as err:
                _LOGGER.debug("Failed to stop 17track for %s: %s", number, err)
            _LOGGER.warning("Removed invalid tracking number %s found in an email", number)
        if invalid:
            await self.store.async_save()
        return len(invalid)

    async def archive_delivered(self) -> int:
        """Archive all delivered packages. Returns count."""
        count = 0
        for pkg in list(self.store.active_packages.values()):
            if pkg.status == PackageStatus.DELIVERED:
                pkg.archived = True
                count += 1
        if count:
            await self.store.async_save()
            await self.async_request_refresh()
        return count
