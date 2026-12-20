"""Azure IoT Hub MQTT client for real-time Aqualisa shower updates.

The official Aqualisa v2 mobile app registers as a virtual controller via
`POST /api/v2/appuserrole/controllersmodule/register` and connects directly to
Azure IoT Hub over MQTT/TLS (port 8883) to receive real-time cloud-to-device
`ShowerActionMessage` and `HeartbeatMessage` JSON payloads.
"""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
import hashlib
import hmac
import json
import logging
import ssl
import time
from typing import Any, Callable
from urllib.parse import quote

_LOGGER = logging.getLogger(__name__)

IOT_HUB_API_VERSION = "2021-04-12"
IOT_HUB_MQTT_PORT = 8883
SAS_TOKEN_TTL = 3600  # seconds
SAS_TOKEN_REFRESH_INTERVAL = 2700  # refresh after 45 min (before 60 min expiry)
RECONNECT_MIN_DELAY = 5
RECONNECT_MAX_DELAY = 300


@dataclass(frozen=True)
class IoTHubCredentials:
    """Parsed Azure IoT Hub device credentials."""

    hostname: str
    device_id: str
    shared_access_key: str


def parse_connection_string(
    connection_string: str | None = None,
    *,
    hostname: str | None = None,
    device_id: str | None = None,
    shared_access_key: str | None = None,
) -> IoTHubCredentials:
    """Parse an Azure IoT Hub connection string or explicit field set."""
    parts: dict[str, str] = {}
    if connection_string:
        for segment in connection_string.split(";"):
            if "=" not in segment:
                continue
            key, value = segment.split("=", 1)
            parts[key.strip().lower()] = value.strip()

    host = parts.get("hostname") or (hostname or "").strip()
    dev = parts.get("deviceid") or (device_id or "").strip()
    key = parts.get("sharedaccesskey") or (shared_access_key or "").strip()

    if not host or not dev or not key:
        raise ValueError("Incomplete Azure IoT Hub credentials")
    return IoTHubCredentials(hostname=host, device_id=dev, shared_access_key=key)


def generate_sas_token(
    creds: IoTHubCredentials,
    *,
    ttl: int = SAS_TOKEN_TTL,
    now: float | None = None,
) -> str:
    """Build a standard Azure IoT Hub SharedAccessSignature token."""
    current = time.time() if now is None else now
    expiry = int(current) + ttl
    resource_uri = quote(f"{creds.hostname}/devices/{creds.device_id}", safe="")
    to_sign = f"{resource_uri}\n{expiry}".encode("utf-8")
    key_bytes = base64.b64decode(creds.shared_access_key)
    digest = hmac.new(key_bytes, to_sign, hashlib.sha256).digest()
    signature = quote(base64.b64encode(digest).decode("utf-8"), safe="")
    return f"SharedAccessSignature sr={resource_uri}&sig={signature}&se={expiry}"


def parse_iot_payload(raw_bytes: bytes) -> dict[str, str] | None:
    """Decode an Azure IoT Hub C2D payload into a flat string-valued dict."""
    try:
        text = raw_bytes.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None
    if not text:
        return None
    try:
        decoded = json.loads(text)
    except ValueError:
        decoded = None

    if isinstance(decoded, dict):
        # Unwrap common nested envelopes if present.
        for nested_key in ("data", "body", "message"):
            nested = decoded.get(nested_key)
            if isinstance(nested, dict):
                decoded = nested
                break
            if isinstance(nested, str) and "|" in nested:
                text = nested
                decoded = None
                break
        if isinstance(decoded, dict):
            return {str(k): str(v) for k, v in decoded.items() if v is not None}

    if "|" in text:
        result: dict[str, str] = {}
        for part in text.split("|"):
            cleaned = part.replace(">:<", "|").replace("<", "").replace(">", "")
            segments = cleaned.split("|") if "|" in cleaned else cleaned.split(":", 1)
            if len(segments) == 2 and segments[0] and segments[1]:
                result[segments[0].strip()] = segments[1].strip()
        return result or None

    return None


class AqualisaIoTHubClient:
    """Manages an Azure IoT Hub MQTT/TLS connection for live shower events."""

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        creds: IoTHubCredentials,
        on_message: Callable[[dict[str, str]], None],
    ) -> None:
        self._loop = loop
        self._creds = creds
        self._on_message = on_message
        self._client = None
        self._connected = False
        self._stopped = False
        self._refresh_task: asyncio.Task | None = None

    @property
    def is_connected(self) -> bool:
        return self._connected

    def _build_mqtt_client(self):
        import paho.mqtt.client as mqtt

        kwargs: dict[str, Any] = {
            "client_id": self._creds.device_id,
            "protocol": mqtt.MQTTv311,
        }
        if hasattr(mqtt, "CallbackAPIVersion"):
            kwargs["callback_api_version"] = mqtt.CallbackAPIVersion.VERSION2

        client = mqtt.Client(**kwargs)
        username = (
            f"{self._creds.hostname}/{self._creds.device_id}/"
            f"?api-version={IOT_HUB_API_VERSION}"
        )
        password = generate_sas_token(self._creds)
        client.username_pw_set(username=username, password=password)
        client.tls_set(cert_reqs=ssl.CERT_REQUIRED)
        client.reconnect_delay_set(min_delay=RECONNECT_MIN_DELAY, max_delay=RECONNECT_MAX_DELAY)

        topic = f"devices/{self._creds.device_id}/messages/devicebound/#"

        def _on_connect(cl, _userdata, _flags, reason_code, _properties=None):
            ok = reason_code == 0 or str(reason_code) == "Success"
            if ok:
                self._connected = True
                _LOGGER.info(
                    "Connected to Aqualisa Azure IoT Hub (%s), subscribing to C2D messages",
                    self._creds.hostname,
                )
                cl.subscribe(topic, qos=1)
            else:
                self._connected = False
                _LOGGER.warning("Aqualisa Azure IoT Hub connect rejected: %s", reason_code)

        def _on_disconnect(_cl, _userdata, *args):
            self._connected = False
            if not self._stopped:
                _LOGGER.warning("Disconnected from Aqualisa Azure IoT Hub (%s)", args)

        def _on_message(_cl, _userdata, msg):
            try:
                _LOGGER.debug(
                    "IoT Hub raw message on %s: %r", msg.topic, msg.payload[:400]
                )
                parsed = parse_iot_payload(msg.payload)
                if not parsed:
                    _LOGGER.warning("Unparsed IoT Hub message: %r", msg.payload[:200])
                    return
                self._loop.call_soon_threadsafe(self._on_message, parsed)
            except Exception:  # noqa: BLE001 - paho swallows callback exceptions otherwise
                _LOGGER.exception("Error handling Aqualisa Azure IoT Hub message")

        client.on_connect = _on_connect
        client.on_disconnect = _on_disconnect
        client.on_message = _on_message
        return client

    async def async_start(self) -> None:
        """Connect to Azure IoT Hub and start the background SAS refresh task."""
        self._stopped = False
        await self._async_connect_client()
        if self._refresh_task is None or self._refresh_task.done():
            self._refresh_task = self._loop.create_task(self._async_token_refresh_loop())

    async def _async_connect_client(self) -> None:
        await self._async_stop_client()
        client = await self._loop.run_in_executor(None, self._build_mqtt_client)
        self._client = client
        await self._loop.run_in_executor(
            None, client.connect_async, self._creds.hostname, IOT_HUB_MQTT_PORT, 60
        )
        client.loop_start()

    async def _async_stop_client(self) -> None:
        client = self._client
        self._client = None
        self._connected = False
        if client is None:
            return
        try:
            client.disconnect()
        except Exception:  # noqa: BLE001
            pass
        try:
            await self._loop.run_in_executor(None, client.loop_stop)
        except Exception:  # noqa: BLE001
            pass

    async def _async_token_refresh_loop(self) -> None:
        """Reconnect with a fresh SAS token before the 60-minute token expires."""
        try:
            while not self._stopped:
                await asyncio.sleep(SAS_TOKEN_REFRESH_INTERVAL)
                if self._stopped:
                    break
                _LOGGER.debug("Refreshing Aqualisa Azure IoT Hub SAS token")
                try:
                    await self._async_connect_client()
                except Exception:  # noqa: BLE001
                    _LOGGER.warning(
                        "Failed to refresh Aqualisa Azure IoT Hub connection", exc_info=True
                    )
        except asyncio.CancelledError:
            pass

    async def async_stop(self) -> None:
        """Disconnect cleanly and cancel background token refresh."""
        self._stopped = True
        if self._refresh_task is not None and not self._refresh_task.done():
            self._refresh_task.cancel()
        self._refresh_task = None
        await self._async_stop_client()
