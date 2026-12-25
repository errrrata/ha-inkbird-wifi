"""Runs the integration in Home Assistant with a stand-in gateway and cloud. See run.sh."""
import asyncio
import base64
import json
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from homeassistant import bootstrap, config_entries, core, loader
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.setup import async_setup_component

REPO = Path(__file__).parent.parent
sys.path.insert(0, str(REPO))

from custom_components.inkbird_wifi import coordinator as module, tuya_cloud  # noqa: E402
from custom_components.inkbird_wifi.products import CoordinatorData, get_product  # noqa: E402

PRODUCT = "vftsypplefmoy4uc"
decode = get_product(PRODUCT).decoder
DATA = {"device_id": "dev1", "product_id": PRODUCT, "host": "192.0.2.1", "local_key": "k", "version": "3.4",
        "email": "a@example.com", "password": "x", "google_sub": "", "region": "eu", "country_code": "1"}
INDOOR, POOL = "sensor.gateway_indoor_temperature", "sensor.gateway_pool_temperature"
UNREACHABLE = "http://127.0.0.1:1"


def blob(**sensors: float) -> str:
    return records({name.encode(): value for name, value in sensors.items()})


def records(sensors: dict[bytes, float]) -> str:
    data = b""
    for name, value in sensors.items():
        head = bytes([1]) + bytes(8) + struct.pack("<hH", round(value * 10), 450) + bytes(16) + bytes([100]) + bytes(6)
        data += head + name.ljust(15, b"\x00")
    return base64.b64encode(data).decode()


class DecoderTest(unittest.TestCase):
    def test_damaged_names_are_skipped(self) -> None:
        readings = decode(records({b"P03R_IN": 21.5, b"P03R_INU\xc4": 3.0, b"\xc4": 4.0, b"A\x01": 5.0, "Café".encode(): 6.0}))
        self.assertEqual([(r.name, r.temperature, r.humidity, r.battery) for r in readings],
                         [("P03R_IN", 21.5, 45.0, 100), ("Café", 6.0, 45.0, 100)])


class IntegrationTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.lan: str | None = blob(Indoor=21.0, Pool=12.0)
        self.cloud: dict[str, Any] | None = None  # None: a real request that cannot connect
        real_call = tuya_cloud.TuyaCloud._call

        def fetch_lan(*_: Any) -> CoordinatorData:
            if self.lan is None:
                raise UpdateFailed("LAN: no route")
            return CoordinatorData(decode(self.lan), {"102": self.lan})

        async def login(*_: Any, **__: Any) -> dict[str, Any]:
            return {"user": {"tuyaUid": "u1"}}

        async def call(client: tuya_cloud.TuyaCloud, action: str, *args: Any, **kwargs: Any) -> Any:
            if action.endswith("token.get"):
                return {"publicKey": str((2**1023 + 1) * (2**1024 - 1)), "exponent": "3", "token": "t"}
            if action.endswith("login.reg"):
                return {"sid": "SECRET-SID", "ecode": "SECRET-ECODE", "uid": "u1", "domain": {"regionCode": "EU"}}
            if self.cloud is None:
                return await real_call(client, action, *args, **kwargs)
            return self.cloud if action == "tuya.m.device.get" else True

        for target in (
            patch.object(module, "_fetch_lan", fetch_lan),
            patch.object(module, "_find_lan_ip", lambda _: None),
            patch.object(module, "inkbird_login", login),
            patch.object(tuya_cloud.TuyaCloud, "_call", call),
            patch.object(tuya_cloud, "_rsa_encrypt", lambda *_: "00"),
            patch.dict(tuya_cloud.REGIONS, eu=UNREACHABLE),
        ):
            target.start()
            self.addCleanup(target.stop)

        config = tempfile.mkdtemp()
        Path(config, "custom_components").symlink_to(REPO / "custom_components")
        self.hass = hass = core.HomeAssistant(config)
        loader.async_setup(hass)
        hass.config.skip_pip = True
        hass.config_entries = config_entries.ConfigEntries(hass, {})
        await bootstrap.async_load_base_functionality(hass)
        await async_setup_component(hass, "network", {})
        await hass.async_start()

        self.entry = config_entries.ConfigEntry(
            data=DATA, discovery_keys={}, domain="inkbird_wifi", minor_version=1, options={},
            source="user", subentries_data=None, title="Gateway", unique_id="dev1", version=1)
        await hass.config_entries.async_add(self.entry)
        async with asyncio.timeout(5):
            while not hass.states.get(INDOOR):
                await asyncio.sleep(0.02)

    async def asyncTearDown(self) -> None:
        await self.hass.async_stop(force=True)

    async def poll(self) -> tuple[str, str]:
        await self.entry.runtime_data.async_refresh()
        await asyncio.sleep(0.05)
        return self.hass.states.get(INDOOR).state, self.hass.states.get(POOL).state

    async def test_cloud_failure_does_not_stop_lan(self) -> None:
        self.assertEqual(await self.poll(), ("21.0", "12.0"))
        self.lan = blob(Indoor=22.0, Pool=12.5)
        self.entry.runtime_data._preferred = "cloud"
        self.assertEqual(await self.poll(), ("22.0", "12.5"))
        self.assertEqual(self.entry.runtime_data._preferred, "lan")

    async def test_cloud_takes_over(self) -> None:
        self.lan = None
        self.cloud = {"dps": {"102": blob(Indoor=23.0, Pool=13.0)}, "isOnline": True}
        self.assertEqual(await self.poll(), ("23.0", "13.0"))

    async def test_old_readings_expire(self) -> None:
        self.lan = None
        self.assertEqual(await self.poll(), ("21.0", "12.0"))
        with patch.object(module, "MAX_READING_AGE", 0):
            self.assertEqual(await self.poll(), ("unavailable", "unavailable"))
        self.lan = blob(Indoor=20.0, Pool=11.0)
        self.assertEqual(await self.poll(), ("20.0", "11.0"))

    async def test_offline_gateway_gives_no_new_readings(self) -> None:
        self.lan = None
        self.cloud = {"dps": {"102": blob(Indoor=99.0, Pool=99.0)}, "isOnline": False}
        self.assertEqual(await self.poll(), ("21.0", "12.0"))
        with patch.object(module, "MAX_READING_AGE", 0):
            self.assertEqual(await self.poll(), ("unavailable", "unavailable"))

    async def test_missing_readings_are_kept(self) -> None:
        self.lan = blob(Indoor=22.0)
        self.assertEqual(await self.poll(), ("22.0", "12.0"))
        self.lan, self.cloud = None, {"dps": {"9": "c"}, "isOnline": True}
        self.assertEqual(await self.poll(), ("22.0", "12.0"))
        self.assertEqual(self.hass.states.get("select.gateway_temperature_unit").state, "Celsius")

    async def test_login_is_not_logged(self) -> None:
        self.entry.runtime_data._cloud = None
        with self.assertLogs("custom_components.inkbird_wifi", "DEBUG") as logs:
            await self.poll()
        self.assertIn("Logged in", "".join(logs.output))
        self.assertNotIn("SECRET", "".join(logs.output))

    async def test_google_form_gets_every_link(self) -> None:
        flow = await self.hass.config_entries.flow.async_init(
            "inkbird_wifi", context={"source": config_entries.SOURCE_USER})
        flow = await self.hass.config_entries.flow.async_configure(flow["flow_id"], {"next_step_id": "google"})
        self.assertEqual(flow["step_id"], "google")
        strings = json.loads((REPO / "custom_components/inkbird_wifi/strings.json").read_text())
        text = strings["config"]["step"]["google"]["description"]
        self.assertIn("https://developers.google.com/oauthplayground", text.format(**flow["description_placeholders"]))


if __name__ == "__main__":
    unittest.main()
