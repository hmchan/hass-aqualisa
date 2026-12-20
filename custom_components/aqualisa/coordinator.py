"""Data coordinator for Aqualisa integration."""

import asyncio
import logging
import time
import uuid
from datetime import datetime, timedelta

from firebase_messaging import FcmPushClient, FcmRegisterConfig, FcmPushClientConfig

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.storage import Store

from .api import API_ERRORS, AqualisaApi, AqualisaApiError
from .iot_hub import AqualisaIoTHubClient, parse_connection_string
from .usage_stats import async_sync_shower_usage
from .const import (
    DOMAIN,
    DURATION_DEFAULT,
    FCM_API_KEY,
    FCM_APP_ID,
    FCM_PROJECT_ID,
    FCM_SENDER_ID,
    FLOW_MAX,
    FLOW_NAMES,
    KEY_APPLIANCES_ID,
    KEY_LIVE_AT_TEMPERATURE,
    KEY_LIVE_FLOW,
    KEY_LIVE_ON_OFF,
    KEY_LIVE_OUTLET,
    KEY_LIVE_TEMPERATURE,
    KEY_LIVE_TIME_RUN,
    KEY_REQUEST_FLOW,
    KEY_REQUEST_ON_OFF,
    KEY_REQUEST_OUTLET,
    KEY_REQUEST_TEMPERATURE,
    KEY_REQUEST_TIMER,
    KEY_SOURCE,
    KEY_TIMESTAMP,
    KEY_USAGE_AVG_TEMP,
    KEY_USAGE_RUN_TIME,
    SOURCE_IOTHUB,
    SOURCE_POLL,
    SOURCE_PUSH,
    TEMP_DEFAULT,
    TEMP_MAX,
    TEMP_MIN,
)
from .fcm_patch import apply_fcm_header_fix, apply_fcm_padding_patch

_LOGGER = logging.getLogger(__name__)

SIGNAL_SHOWER_UPDATE = f"{DOMAIN}_shower_update"
SIGNAL_USAGE_UPDATE = f"{DOMAIN}_usage_update"

FCM_WATCHDOG_INTERVAL = 60  # seconds between watchdog checks while healthy
FCM_WATCHDOG_MAX_INTERVAL = 1800  # back off to 30 min while the client keeps dying
FCM_STARTUP_RETRIES = 10
FCM_CREDENTIALS_STORAGE_KEY = f"{DOMAIN}_fcm_credentials"
FCM_CREDENTIALS_STORAGE_VERSION = 1
IOT_CONTROLLER_STORAGE_VERSION = 1

# Fallback REST poll while idle. Push is still the primary path; this only
# exists so that a broken push connection degrades to slow updates instead of
# freezing entities at their last known value indefinitely.
POLL_INTERVAL = timedelta(minutes=5)

# Aqualisa's cloud does not reliably send FCM pushes as the shower warms up or
# reaches target temperature (pushes mainly fire on start/stop/control changes).
# Poll appliancesmodule/view at a short interval ONLY while a shower is running
# so temperature_state ("Warming" -> "At Temperature"), live_temperature, and
# live_time_run stay current, and stop immediately when the shower turns off.
ACTIVE_POLL_INTERVAL = 5  # seconds while a shower is actively running
ACTIVE_POLL_PUSH_SKIP = 2.0  # seconds to skip poll right after a fresh FCM push

# Cloud usage statistics (v2 API) are synced hourly and shortly after a shower
# stops so external Long-Term Statistics stay up to date without tight polling.
USAGE_SYNC_INTERVAL = timedelta(minutes=60)
POST_SHOWER_USAGE_SYNC_DELAY = 90  # seconds after shower stops

# How long after a start or stop to disregard on/off reports that contradict it.
# A message already on its way when the command was sent still describes the
# old state, and would otherwise flip an entity back for a second or so before
# the shower's own confirmation arrives.
COMMAND_GRACE = 5.0  # seconds

# appliancesmodule/view reports live state as camelCase under lastUsageData,
# while push messages use snake_case. Normalise to the push names so entities
# have a single code path for both sources.
REST_TO_PUSH_KEYS = {
    "liveOnOff": KEY_LIVE_ON_OFF,
    "liveAtTemperature": KEY_LIVE_AT_TEMPERATURE,
    "liveFlow": KEY_LIVE_FLOW,
    "liveOutlet": KEY_LIVE_OUTLET,
    "liveTemperature": KEY_LIVE_TEMPERATURE,
    "liveTimeRun": KEY_LIVE_TIME_RUN,
    "requestOnOff": KEY_REQUEST_ON_OFF,
    "requestTemperature": KEY_REQUEST_TEMPERATURE,
    "requestOutlet": KEY_REQUEST_OUTLET,
    "requestFlow": KEY_REQUEST_FLOW,
    "requestTimer": KEY_REQUEST_TIMER,
    "usageRunTime": KEY_USAGE_RUN_TIME,
    "usageAverageTemperature": KEY_USAGE_AVG_TEMP,
}


def normalise_live(shower: dict) -> dict:
    """Build a push-shaped live state dict from a REST shower payload."""
    usage = shower.get("lastUsageData") or {}
    live = {
        push_key: str(usage[rest_key])
        for rest_key, push_key in REST_TO_PUSH_KEYS.items()
        if usage.get(rest_key) is not None
    }
    if live:
        shower_id = shower.get("appliancesId") or shower.get("id")
        if shower_id:
            live[KEY_APPLIANCES_ID] = str(shower_id)
        live[KEY_SOURCE] = SOURCE_POLL
    return live


def is_requested_on(data: dict) -> bool:
    """True when an update describes a shower that is running or being started."""
    return data.get(KEY_LIVE_ON_OFF) == "1" or data.get(KEY_REQUEST_ON_OFF) == "1"


class AqualisaCoordinator:
    """Coordinates data for all Aqualisa showers."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, api: AqualisaApi):
        self.hass = hass
        self.entry = entry
        self.api = api
        self.showers: dict[int, dict] = {}  # shower_id -> shower data
        # What the next start will ask for, per shower: temperature, flow,
        # outlet_id and duration. This is the single source of truth. Entities
        # write it when the user changes something and render from it, so what
        # is displayed is always what a start will actually request.
        self.shower_settings: dict[int, dict] = {}
        self._seeded: set[int] = set()
        self._last_push: dict[int, float] = {}  # shower_id -> monotonic time
        # shower_id -> (expected on/off, monotonic deadline) for a command that
        # has been accepted but that the shower has not yet reported acting on.
        self._pending_command: dict[int, tuple[bool, float]] = {}
        self._poll_failing: bool = False
        self._fcm_client: FcmPushClient | None = None
        self._fcm_credentials: dict | None = None
        self._installation_id: str = str(uuid.uuid4())
        self._fcm_token: str | None = None
        self._registered_token: str | None = None
        self._register_retry_at: float = 0
        self._register_retry_delay: float = FCM_WATCHDOG_INTERVAL
        self._watchdog_task: asyncio.Task | None = None
        self._unsub_poll = None
        self._unsub_usage_poll = None
        self._usage_summary: dict[int, dict] = {}
        self._usage_locks: dict[int, asyncio.Lock] = {}
        self._post_shower_sync_unsubs: dict[int, object] = {}
        self._active_poll_tasks: dict[int, asyncio.Task] = {}
        self._iot_client: AqualisaIoTHubClient | None = None
        self._iot_store = Store(
            hass, IOT_CONTROLLER_STORAGE_VERSION, f"{DOMAIN}_iot_controller_{entry.entry_id}"
        )
        self._shutting_down: bool = False
        self._credential_store = Store(hass, FCM_CREDENTIALS_STORAGE_VERSION, FCM_CREDENTIALS_STORAGE_KEY)

    async def async_setup(self) -> None:
        """Initial data fetch, Azure IoT Hub and FCM setup."""
        await self.async_refresh()
        # Restore persisted FCM credentials
        stored = await self._credential_store.async_load()
        if stored:
            self._fcm_credentials = stored.get("credentials")
            self._installation_id = stored.get("installation_id", self._installation_id)
            _LOGGER.debug("Restored persisted FCM credentials")
        # Start Azure IoT Hub real-time listener (official v2 app channel) in background
        self.entry.async_create_background_task(
            self.hass, self._async_start_iot_hub(), f"{DOMAIN}_iot_hub_startup"
        )
        # Keep FCM watchdog as secondary push channel
        self._watchdog_task = self.entry.async_create_background_task(
            self.hass, self._async_fcm_watchdog(), f"{DOMAIN}_fcm_watchdog"
        )
        self._unsub_poll = async_track_time_interval(self.hass, self._async_poll, POLL_INTERVAL)
        self._unsub_usage_poll = async_track_time_interval(
            self.hass, self._async_usage_poll, USAGE_SYNC_INTERVAL
        )
        self.entry.async_create_background_task(
            self.hass, self.async_sync_all_usage(), f"{DOMAIN}_usage_initial_sync"
        )
        # If any shower is already running at startup, start active polling.
        for shower_id in self.showers:
            if (self.live_state(shower_id) or {}).get(KEY_LIVE_ON_OFF) == "1":
                self._start_active_poll(shower_id)

    # ----- shower data -----

    async def async_refresh(self) -> None:
        """Fetch all shower data from the API."""
        showers = await self.api.get_all_showers()
        for shower in showers:
            shower_id = shower.get("appliancesId") or shower.get("id")
            if not shower_id:
                continue
            live = normalise_live(shower)
            previous = self.showers.get(shower_id)
            if previous and self._push_is_fresh(shower_id):
                # Push is evidently working and is more current than this.
                live = previous.get("_live") or live
            shower["_live"] = live
            self.showers[shower_id] = shower
            if shower_id not in self._seeded:
                # Start from the values the shower was last used with, rather
                # than fixed defaults.
                self._seeded.add(shower_id)
                self._adopt_requested(shower_id, live, seed=True)
        _LOGGER.debug("Refreshed %d showers", len(self.showers))

    def live_state(self, shower_id: int) -> dict | None:
        """Last known live state for a shower, in push message form."""
        return (self.showers.get(shower_id) or {}).get("_live") or None

    def usage_summary(self, shower_id: int) -> dict | None:
        """Last synced cloud usage summary (today's totals) for a shower."""
        return self._usage_summary.get(shower_id)

    async def async_sync_usage(self, shower_id: int) -> None:
        """Sync cloud usage statistics (v2 API) for one shower."""
        if self._shutting_down or shower_id not in self.showers:
            return
        lock = self._usage_locks.setdefault(shower_id, asyncio.Lock())
        if lock.locked():
            return
        async with lock:
            shower = self.showers.get(shower_id) or {}
            shower_name = (
                shower.get("applianceName")
                or shower.get("name")
                or f"Aqualisa Shower {shower_id}"
            )
            try:
                summary = await async_sync_shower_usage(
                    self.hass,
                    self.api,
                    shower_id,
                    shower_name,
                    len(self.showers),
                )
            except API_ERRORS as err:
                _LOGGER.warning(
                    "Aqualisa cloud usage sync failed for shower %d: %s",
                    shower_id,
                    str(err) or type(err).__name__,
                )
                return
            except Exception:  # noqa: BLE001 - usage sync must never disrupt live control
                _LOGGER.exception(
                    "Unexpected error syncing Aqualisa cloud usage for shower %d",
                    shower_id,
                )
                return

            if summary is not None:
                self._usage_summary[shower_id] = summary
                async_dispatcher_send(
                    self.hass, f"{SIGNAL_USAGE_UPDATE}_{shower_id}", summary
                )

    async def async_sync_all_usage(self) -> None:
        """Sync cloud usage statistics for all configured showers."""
        for shower_id in list(self.showers):
            if self._shutting_down:
                break
            await self.async_sync_usage(shower_id)

    async def _async_usage_poll(self, _now=None) -> None:
        """Periodic hourly usage sync."""
        await self.async_sync_all_usage()

    def _schedule_post_shower_usage_sync(self, shower_id: int) -> None:
        """Schedule a delayed usage sync after a shower turns off."""
        if self._shutting_down:
            return
        prev = self._post_shower_sync_unsubs.pop(shower_id, None)
        if prev is not None:
            prev()

        @callback
        def _trigger(_now) -> None:
            self._post_shower_sync_unsubs.pop(shower_id, None)
            if not self._shutting_down:
                self.hass.async_create_task(self.async_sync_usage(shower_id))

        self._post_shower_sync_unsubs[shower_id] = async_call_later(
            self.hass, POST_SHOWER_USAGE_SYNC_DELAY, _trigger
        )

    def _start_active_poll(self, shower_id: int) -> None:
        """Start fast REST polling for a running shower."""
        if self._shutting_down:
            return
        existing = self._active_poll_tasks.get(shower_id)
        if existing is not None and not existing.done():
            return
        self._active_poll_tasks[shower_id] = self.entry.async_create_background_task(
            self.hass,
            self._async_active_poll_loop(shower_id),
            f"{DOMAIN}_active_poll_{shower_id}",
        )

    def _stop_active_poll(self, shower_id: int) -> None:
        """Stop fast REST polling for a shower that is no longer running."""
        task = self._active_poll_tasks.pop(shower_id, None)
        if task is not None and not task.done():
            task.cancel()

    async def _async_active_poll_loop(self, shower_id: int) -> None:
        """Poll appliancesmodule/view every few seconds while the shower is running."""
        _LOGGER.debug("Starting active poll loop for shower %d", shower_id)
        try:
            while not self._shutting_down:
                await asyncio.sleep(ACTIVE_POLL_INTERVAL)
                if self._shutting_down or shower_id not in self.showers:
                    break
                current_live = self.live_state(shower_id) or {}
                if (
                    current_live.get(KEY_LIVE_ON_OFF) != "1"
                    and shower_id not in self._pending_command
                ):
                    break
                # Avoid overwriting a brand-new FCM push with an older cloud snapshot.
                last_push = self._last_push.get(shower_id)
                if last_push is not None and time.monotonic() - last_push < ACTIVE_POLL_PUSH_SKIP:
                    continue
                try:
                    details = await self.api.view_shower(shower_id)
                except API_ERRORS as err:
                    _LOGGER.debug(
                        "Active poll for shower %d failed: %s",
                        shower_id,
                        str(err) or type(err).__name__,
                    )
                    continue
                except Exception:  # noqa: BLE001 - never crash the active poller
                    _LOGGER.exception("Unexpected error in active poll for shower %d", shower_id)
                    continue

                live = normalise_live(details)
                _LOGGER.debug("Active poll v2 view for shower %d: %s", shower_id, live)
                if not live:
                    continue
                was_running = (
                    (self.showers.get(shower_id) or {}).get("_live", {}).get(KEY_LIVE_ON_OFF) == "1"
                )
                self._adopt_requested(shower_id, live)
                update = self._settle(shower_id, live)
                self.showers[shower_id].setdefault("_live", {}).update(update)
                async_dispatcher_send(
                    self.hass, f"{SIGNAL_SHOWER_UPDATE}_{shower_id}", update
                )
                if update.get(KEY_LIVE_ON_OFF) == "0":
                    if was_running:
                        self._schedule_post_shower_usage_sync(shower_id)
                    break
        except asyncio.CancelledError:
            pass
        finally:
            if self._active_poll_tasks.get(shower_id) is asyncio.current_task():
                self._active_poll_tasks.pop(shower_id, None)
            _LOGGER.debug("Stopped active poll loop for shower %d", shower_id)

    def _push_is_fresh(self, shower_id: int) -> bool:
        """True when a push for this shower arrived within the last poll interval."""
        last = self._last_push.get(shower_id)
        return last is not None and time.monotonic() - last < POLL_INTERVAL.total_seconds()

    async def _async_poll(self, _now=None) -> None:
        """Refresh over REST and push the result to entities."""
        try:
            await self.async_refresh()
        except Exception as err:  # noqa: BLE001 - a failed poll must never escape
            self._poll_failed(err)
            return

        if self._poll_failing:
            self._poll_failing = False
            _LOGGER.info("Aqualisa cloud is reachable again")

        for shower_id in self.showers:
            # The poll is a fallback. While pushes are arriving it has nothing
            # to add, and the cloud's stored record can lag a running shower.
            if self._push_is_fresh(shower_id):
                continue
            live = self.live_state(shower_id)
            if live:
                self._adopt_requested(shower_id, live)
                settled = self._settle(shower_id, live)
                async_dispatcher_send(
                    self.hass, f"{SIGNAL_SHOWER_UPDATE}_{shower_id}",
                    settled,
                )
                if settled.get(KEY_LIVE_ON_OFF) == "1":
                    self._start_active_poll(shower_id)

    def _poll_failed(self, err: Exception) -> None:
        """Log a poll failure once, not on every attempt of an outage."""
        if isinstance(err, AqualisaApiError) and err.is_auth_failure:
            if not self._poll_failing:
                _LOGGER.error(
                    "Aqualisa no longer accepts the stored credentials: %s", err
                )
            # Does nothing if a reauth flow is already in progress.
            self.entry.async_start_reauth(self.hass)
        elif self._poll_failing:
            _LOGGER.debug("Aqualisa refresh still failing: %s", err)
        elif isinstance(err, API_ERRORS):
            _LOGGER.warning(
                "Aqualisa refresh failed, will keep trying: %s",
                str(err) or type(err).__name__,
            )
        else:
            _LOGGER.exception("Unexpected error refreshing Aqualisa data")
        self._poll_failing = True

    # ----- settings for the next start -----

    def settings(self, shower_id: int) -> dict:
        """The mutable settings dict for a shower."""
        return self.shower_settings.setdefault(shower_id, {})

    def outlets(self, shower_id: int) -> list[dict]:
        return (self.showers.get(shower_id) or {}).get("outlets") or []

    def outlet_id(self, shower_id: int) -> int | None:
        """The outlet a start will use: the selected one, else the first."""
        selected = self.shower_settings.get(shower_id, {}).get("outlet_id")
        if selected is not None:
            return selected
        outlets = self.outlets(shower_id)
        return outlets[0].get("outletsId") if outlets else None

    def target_temperature(self, shower_id: int) -> float:
        return self.shower_settings.get(shower_id, {}).get("temperature", float(TEMP_DEFAULT))

    def flow(self, shower_id: int) -> int:
        return self.shower_settings.get(shower_id, {}).get("flow", FLOW_MAX)

    def duration(self, shower_id: int) -> int:
        return self.shower_settings.get(shower_id, {}).get("duration", DURATION_DEFAULT)

    def _adopt_requested(self, shower_id: int, data: dict, *, seed: bool = False) -> None:
        """Take the device's requested values as the settings, when they are current.

        The request_* fields describe what the shower was last asked to do. They
        are only current while it is running or being started. Once it is off
        they are history, and adopting them would silently undo a temperature or
        flow the user has just chosen for the next shower. So they are taken
        while the shower is on, and once at startup as sensible initial values.
        """
        if shower_id not in self.showers or not (seed or is_requested_on(data)):
            return
        settings = self.settings(shower_id)

        try:
            temperature = float(data[KEY_REQUEST_TEMPERATURE])
            if TEMP_MIN <= temperature <= TEMP_MAX:
                settings["temperature"] = temperature
        except (KeyError, ValueError, TypeError):
            pass

        try:
            flow = int(data[KEY_REQUEST_FLOW])
            if flow in FLOW_NAMES:
                settings["flow"] = flow
        except (KeyError, ValueError, TypeError):
            pass

        try:
            order = int(data[KEY_REQUEST_OUTLET])
            for outlet in self.outlets(shower_id):
                if outlet.get("orderNumber") == order and outlet.get("outletsId") is not None:
                    settings["outlet_id"] = outlet["outletsId"]
                    break
        except (KeyError, ValueError, TypeError):
            pass

    # ----- control -----

    def _expect(self, shower_id: int, on: bool) -> None:
        """Note that a command was accepted and the shower should follow it."""
        self._pending_command[shower_id] = (on, time.monotonic() + COMMAND_GRACE)

    def _settle(self, shower_id: int, data: dict) -> dict:
        """Remove on/off flags that contradict a command still taking effect.

        Only the flags are dropped. Everything else in the update is current
        and is kept. A running shower reports its on/off state in every message
        and an idle one in every heartbeat, so if a command did not take effect
        the truth comes through as soon as the grace period is over.
        """
        pending = self._pending_command.get(shower_id)
        if pending is None:
            return data
        expected, deadline = pending
        if time.monotonic() >= deadline:
            del self._pending_command[shower_id]
            return data

        if KEY_LIVE_ON_OFF in data and (data[KEY_LIVE_ON_OFF] == "1") == expected:
            # The shower has caught up, so there is nothing left to wait for.
            del self._pending_command[shower_id]
            return data

        return {
            key: value
            for key, value in data.items()
            if key not in (KEY_LIVE_ON_OFF, KEY_REQUEST_ON_OFF)
            or (value == "1") == expected
        }

    async def async_start_shower(self, shower_id: int) -> None:
        """Start the shower with the current settings."""
        outlet_id = self.outlet_id(shower_id)
        if outlet_id is None:
            raise HomeAssistantError(f"No outlet is configured for shower {shower_id}")
        try:
            await self.api.start_shower(
                shower_id, outlet_id, self.flow(shower_id),
                self.target_temperature(shower_id), self.duration(shower_id),
            )
        except API_ERRORS as err:
            raise HomeAssistantError(f"Failed to turn on the shower: {err}") from err
        self._expect(shower_id, True)
        self._start_active_poll(shower_id)

    async def async_stop_shower(self, shower_id: int) -> None:
        """Stop the shower."""
        try:
            await self.api.stop_shower(shower_id)
        except API_ERRORS as err:
            raise HomeAssistantError(f"Failed to turn off the shower: {err}") from err
        self._expect(shower_id, False)

    async def async_update_shower(self, shower_id: int) -> None:
        """Apply the current temperature, flow and outlet to a running shower."""
        outlet_id = self.outlet_id(shower_id)
        if outlet_id is None:
            raise HomeAssistantError(f"No outlet is configured for shower {shower_id}")
        try:
            await self.api.update_shower(
                shower_id, outlet_id, self.flow(shower_id),
                self.target_temperature(shower_id),
            )
        except API_ERRORS as err:
            raise HomeAssistantError(f"Failed to update the shower: {err}") from err

    # ----- real-time push (Azure IoT Hub + FCM) -----

    async def _async_start_iot_hub(self) -> None:
        """Register as a v2 virtual controller and connect to Azure IoT Hub."""
        if self._shutting_down:
            return
        try:
            stored = await self._iot_store.async_load() or {}
            external_id = stored.get("external_id") or str(uuid.uuid4())
            conn_str = stored.get("connection_string")
            host_name = stored.get("host_name")
            iot_guid = stored.get("iot_guid")
            hub_key = stored.get("hub_access_key")

            if not conn_str and not (host_name and iot_guid and hub_key):
                _LOGGER.info("Registering Home Assistant controller for Aqualisa Azure IoT Hub")
                details = await self.api.register_controller(external_id, "Home Assistant")
                conn_str = details.get("connectionString")
                host_name = details.get("hostName")
                iot_guid = details.get("ioTGUID")
                hub_key = details.get("hubAccessKey")
                await self._iot_store.async_save({
                    "external_id": external_id,
                    "connection_string": conn_str,
                    "host_name": host_name,
                    "iot_guid": iot_guid,
                    "hub_access_key": hub_key,
                })

            creds = parse_connection_string(
                conn_str,
                hostname=host_name,
                device_id=iot_guid,
                shared_access_key=hub_key,
            )
            self._iot_client = AqualisaIoTHubClient(
                self.hass.loop, creds, self._on_iot_message
            )
            await self._iot_client.async_start()
        except API_ERRORS as err:
            _LOGGER.warning(
                "Could not register Aqualisa Azure IoT Hub controller (FCM fallback remains active): %s",
                str(err) or type(err).__name__,
            )
        except Exception:  # noqa: BLE001 - IoT Hub failure must never break FCM/REST
            _LOGGER.warning(
                "Failed to start Aqualisa Azure IoT Hub client (FCM fallback remains active)",
                exc_info=True,
            )

    @callback
    def _on_iot_message(self, parsed: dict[str, str]) -> None:
        """Handle incoming real-time JSON message from Azure IoT Hub."""
        self._apply_realtime_update(parsed, SOURCE_IOTHUB)

    def _on_notification(self, notification: dict, persistent_id: str, obj=None) -> None:
        """Handle incoming FCM notification."""
        _LOGGER.debug("FCM raw notification: %s", notification)

        # Try to extract the data payload
        raw_data = notification.get("data") or notification
        parsed = self._parse_push_message(raw_data)
        if not parsed:
            _LOGGER.debug("Could not parse FCM message: %s", notification)
            return
        self._apply_realtime_update(parsed, SOURCE_PUSH)

    def _apply_realtime_update(self, parsed: dict[str, str], source: str) -> None:
        """Apply a real-time update from Azure IoT Hub or FCM to coordinator state."""
        shower_id_str = parsed.get(KEY_APPLIANCES_ID) or parsed.get("appliances_id")
        if not shower_id_str:
            _LOGGER.debug("No appliancesId in %s message: %s", source, parsed)
            return
        try:
            shower_id = int(shower_id_str)
        except (ValueError, TypeError):
            _LOGGER.debug("Unusable appliancesId in %s message: %s", source, parsed)
            return

        # Check timestamp freshness (discard if >15s old)
        ts = parsed.get(KEY_TIMESTAMP)
        if ts:
            try:
                msg_time = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                age = (datetime.now(tz=msg_time.tzinfo) - msg_time).total_seconds()
                if age > 15:
                    _LOGGER.debug("Discarding stale %s message (%.1fs old)", source, age)
                    return
            except (ValueError, TypeError):
                pass

        parsed[KEY_SOURCE] = source
        label = "IoT Hub" if source == SOURCE_IOTHUB else "FCM"
        _LOGGER.info("%s update for shower %d: %s", label, shower_id, parsed)
        self._last_push[shower_id] = time.monotonic()

        # Detect shower stop transition so we pull finalised cloud usage shortly after.
        was_running = (
            (self.showers.get(shower_id) or {}).get("_live", {}).get(KEY_LIVE_ON_OFF) == "1"
        )

        # Update shower live data
        if shower_id in self.showers:
            self._adopt_requested(shower_id, parsed)
        update = self._settle(shower_id, parsed)
        if shower_id in self.showers:
            self.showers[shower_id].setdefault("_live", {}).update(update)

        if update.get(KEY_LIVE_ON_OFF) == "1":
            self._start_active_poll(shower_id)
        elif update.get(KEY_LIVE_ON_OFF) == "0":
            self._stop_active_poll(shower_id)
            if was_running:
                self._schedule_post_shower_usage_sync(shower_id)

        # Notify entities
        async_dispatcher_send(self.hass, f"{SIGNAL_SHOWER_UPDATE}_{shower_id}", update)

    def _on_credentials_updated(self, credentials: dict) -> None:
        """Handle FCM credentials update."""
        _LOGGER.debug("FCM credentials updated")
        self._fcm_credentials = credentials
        # Persist credentials so we reuse the same push token after restart
        self.hass.async_create_task(
            self._credential_store.async_save({
                "credentials": credentials,
                "installation_id": self._installation_id,
            })
        )

    async def _async_register_push(self) -> None:
        """Tell Aqualisa where to send pushes, if it does not already know.

        Only when the token actually changes: the watchdog restarts the client
        on every failure and re-posting an unchanged token each time is noise.
        A registration that failed is retried by the watchdog, since without it
        the listener runs but never receives anything.
        """
        if not self._fcm_token or self._fcm_token == self._registered_token:
            return
        try:
            result = await self.api.register_push(self._installation_id, self._fcm_token)
        except Exception:  # noqa: BLE001 - registration must not stop the listener
            _LOGGER.warning("Failed to register push token with Aqualisa", exc_info=True)
            result = None

        if result:
            self._registered_token = self._fcm_token
            self._register_retry_delay = FCM_WATCHDOG_INTERVAL
        else:
            self._register_retry_at = time.monotonic() + self._register_retry_delay
            self._register_retry_delay = min(
                self._register_retry_delay * 2, FCM_WATCHDOG_MAX_INTERVAL
            )

    async def _async_start_fcm(self) -> bool:
        """Start FCM push notification listener with retries."""
        apply_fcm_padding_patch()
        apply_fcm_header_fix()

        fcm_config = FcmRegisterConfig(
            project_id=FCM_PROJECT_ID,
            app_id=FCM_APP_ID,
            api_key=FCM_API_KEY,
            messaging_sender_id=FCM_SENDER_ID,
        )

        client_config = FcmPushClientConfig(
            connection_retry_count=10,
            log_warn_limit=5,
        )

        http_session = async_get_clientsession(self.hass)

        for attempt in range(FCM_STARTUP_RETRIES):
            if self._shutting_down:
                return False
            try:
                self._fcm_client = FcmPushClient(
                    callback=self._on_notification,
                    fcm_config=fcm_config,
                    credentials=self._fcm_credentials,
                    credentials_updated_callback=self._on_credentials_updated,
                    config=client_config,
                    http_client_session=http_session,
                )

                _LOGGER.info("Starting Aqualisa FCM push client (attempt %d)...", attempt + 1)
                fcm_token = await self._fcm_client.checkin_or_register()

                if fcm_token:
                    _LOGGER.info("FCM checkin/register complete, token: %s...", fcm_token[:20])
                    self._fcm_token = fcm_token
                    await self._async_register_push()
                else:
                    _LOGGER.error("Could not obtain push token - live updates will not work")

                await self._fcm_client.start()
                _LOGGER.info("Aqualisa FCM listener started")
                return True

            except Exception:  # noqa: BLE001 - any startup failure is retried
                delay = min(2 ** attempt, 60)
                _LOGGER.warning(
                    "FCM startup failed (attempt %d/%d), retrying in %ds",
                    attempt + 1, FCM_STARTUP_RETRIES, delay, exc_info=True,
                )
                await asyncio.sleep(delay)

        _LOGGER.error("Failed to start FCM listener after %d attempts", FCM_STARTUP_RETRIES)
        return False

    async def _async_fcm_watchdog(self) -> None:
        """Start the FCM client and restart it if it dies."""
        await self._async_start_fcm()

        interval = FCM_WATCHDOG_INTERVAL
        while not self._shutting_down:
            await asyncio.sleep(interval)
            if self._shutting_down:
                break

            if self._fcm_client is not None and self._fcm_client.is_started():
                interval = FCM_WATCHDOG_INTERVAL
                if (
                    self._fcm_token != self._registered_token
                    and time.monotonic() >= self._register_retry_at
                ):
                    await self._async_register_push()
                continue

            # Back off while it keeps dying. A client that fails repeatedly is
            # usually failing for a reason a restart cannot fix, and each restart
            # costs a checkin round trip.
            interval = min(interval * 2, FCM_WATCHDOG_MAX_INTERVAL)
            _LOGGER.warning(
                "FCM client is not running, restarting (next check in %ds)", interval
            )
            if self._fcm_client is not None:
                try:
                    await self._fcm_client.stop()
                except Exception:  # noqa: BLE001 - it is already dead
                    pass
                self._fcm_client = None
            await self._async_start_fcm()

    def _parse_push_message(self, raw) -> dict | None:
        """Parse FCM message into dict. Handles both dict and pipe-delimited string formats."""
        if isinstance(raw, dict):
            # If the dict already has the keys we need, return it directly
            if any(k in raw for k in (KEY_APPLIANCES_ID, "live_on_off")):
                return {k: str(v) for k, v in raw.items()}
            # Check for nested message/body
            msg = raw.get("message", "") or raw.get("body", "")
            if isinstance(msg, dict):
                # Entities compare against strings, as the flat form delivers.
                return {k: str(v) for k, v in msg.items()}
            if isinstance(msg, str) and msg:
                raw = msg
            else:
                # Try all string values for pipe-delimited format
                for v in raw.values():
                    if isinstance(v, str) and "|" in v:
                        raw = v
                        break
                else:
                    return None

        if not isinstance(raw, str) or not raw:
            return None

        result = {}
        parts = raw.split("|")
        for part in parts:
            # Format: <key>:<value> or key:value (may have angle brackets)
            cleaned = part.replace(">:<", "|").replace("<", "").replace(">", "")
            segments = cleaned.split("|") if "|" in cleaned else cleaned.split(":", 1)
            if len(segments) == 2 and segments[0] and segments[1]:
                result[segments[0].strip()] = segments[1].strip()

        return result if result else None

    async def async_shutdown(self) -> None:
        """Shut down FCM listener, watchdog and poller."""
        self._shutting_down = True
        if self._unsub_poll:
            self._unsub_poll()
            self._unsub_poll = None
        if self._unsub_usage_poll:
            self._unsub_usage_poll()
            self._unsub_usage_poll = None
        for unsub in self._post_shower_sync_unsubs.values():
            unsub()
        self._post_shower_sync_unsubs.clear()
        for task in self._active_poll_tasks.values():
            if not task.done():
                task.cancel()
        self._active_poll_tasks.clear()
        if self._watchdog_task and not self._watchdog_task.done():
            self._watchdog_task.cancel()
        if self._iot_client is not None:
            await self._iot_client.async_stop()
            self._iot_client = None
        if self._fcm_client and self._fcm_client.is_started():
            await self._fcm_client.stop()
            _LOGGER.info("Aqualisa FCM listener stopped")
