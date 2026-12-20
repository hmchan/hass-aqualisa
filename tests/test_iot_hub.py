"""Unit tests for Aqualisa Azure IoT Hub client helpers."""

from __future__ import annotations

import base64
import importlib.util
from pathlib import Path
import sys
import types
import unittest

ROOT = Path(__file__).resolve().parents[1]
PKG_DIR = ROOT / "custom_components" / "aqualisa"

pkg = sys.modules.get("custom_components.aqualisa")
if pkg is None:
    pkg = types.ModuleType("custom_components.aqualisa")
    pkg.__path__ = [str(PKG_DIR)]
    sys.modules.setdefault("custom_components", types.ModuleType("custom_components"))
    sys.modules["custom_components.aqualisa"] = pkg

spec = importlib.util.spec_from_file_location(
    "custom_components.aqualisa.iot_hub", PKG_DIR / "iot_hub.py"
)
iot_hub = importlib.util.module_from_spec(spec)
sys.modules["custom_components.aqualisa.iot_hub"] = iot_hub
spec.loader.exec_module(iot_hub)


class TestIoTHub(unittest.TestCase):
    """Tests for Azure IoT Hub connection string parsing, SAS tokens, and payloads."""

    def test_parse_connection_string(self) -> None:
        raw_key = base64.b64encode(b"0123456789abcdef0123456789abcdef").decode()
        cs = f"HostName=aqualisa-prod.azure-devices.net;DeviceId=dev-123;SharedAccessKey={raw_key}"
        creds = iot_hub.parse_connection_string(cs)
        self.assertEqual(creds.hostname, "aqualisa-prod.azure-devices.net")
        self.assertEqual(creds.device_id, "dev-123")
        self.assertEqual(creds.shared_access_key, raw_key)

    def test_parse_explicit_fields_fallback(self) -> None:
        creds = iot_hub.parse_connection_string(
            None,
            hostname="hub.azure-devices.net",
            device_id="guid-1",
            shared_access_key="YWJjZA==",
        )
        self.assertEqual(creds.hostname, "hub.azure-devices.net")
        self.assertEqual(creds.device_id, "guid-1")
        self.assertEqual(creds.shared_access_key, "YWJjZA==")

    def test_generate_sas_token_format_and_determinism(self) -> None:
        creds = iot_hub.IoTHubCredentials(
            hostname="aqualisa-prod.azure-devices.net",
            device_id="ctrl-42",
            shared_access_key=base64.b64encode(b"secret-key-bytes").decode(),
        )
        tok = iot_hub.generate_sas_token(creds, ttl=3600, now=1700000000.0)
        self.assertTrue(tok.startswith("SharedAccessSignature sr=aqualisa-prod.azure-devices.net%2Fdevices%2Fctrl-42&sig="))
        self.assertTrue(tok.endswith("&se=1700003600"))
        # Deterministic for identical inputs
        self.assertEqual(tok, iot_hub.generate_sas_token(creds, ttl=3600, now=1700000000.0))

    def test_parse_iot_payload_json(self) -> None:
        payload = (
            b'{"appliancesId": 4815, "live_on_off": 1, "live_at_temperature": 1, '
            b'"live_temperature": 39, "live_time_run": 42, "echo_string": null}'
        )
        parsed = iot_hub.parse_iot_payload(payload)
        self.assertEqual(parsed, {
            "appliancesId": "4815",
            "live_on_off": "1",
            "live_at_temperature": "1",
            "live_temperature": "39",
            "live_time_run": "42",
        })

    def test_parse_iot_payload_rejects_invalid(self) -> None:
        self.assertIsNone(iot_hub.parse_iot_payload(b""))
        self.assertIsNone(iot_hub.parse_iot_payload(b"not-json"))
        self.assertIsNone(iot_hub.parse_iot_payload(b"[1, 2, 3]"))

    def test_parse_iot_payload_nested_and_pipe_delimited(self) -> None:
        nested = b'{"data": {"appliancesId": 4815, "live_at_temperature": 1}}'
        self.assertEqual(
            iot_hub.parse_iot_payload(nested),
            {"appliancesId": "4815", "live_at_temperature": "1"},
        )
        piped = b"<appliancesId>:<4815>|<live_at_temperature>:<1>|<live_temperature>:<39>"
        self.assertEqual(
            iot_hub.parse_iot_payload(piped),
            {"appliancesId": "4815", "live_at_temperature": "1", "live_temperature": "39"},
        )


if __name__ == "__main__":
    unittest.main()
