"""What every entity shares (entity.py): through a short drop in the
connection it stays available, showing its last state; and devices are
described in a way every supported Home Assistant accepts."""

from __future__ import annotations

from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo

import custom_components.texecom as texecom
from custom_components.texecom import entity
from custom_components.texecom.const import DOMAIN

from .common import setup_connect, state, wait_for


async def test_stays_available_while_the_smartcom_reports_an_alarm(hass, fake):
    entry = await setup_connect(hass, fake)
    panel = entry.runtime_data
    fake.set_area(3)
    await wait_for(lambda: state(hass) == "armed_away")
    panel.offline_grace = 0.5
    await fake.close()  # the SmartCom stops answering
    await wait_for(lambda: hass.states.get("binary_sensor.texecom_panel_connection").state == "off")
    assert state(hass) == "armed_away"  # last known state, not "unavailable"
    await wait_for(lambda: state(hass) == "unavailable", timeout=3)  # gone for too long
    assert await hass.config_entries.async_unload(entry.entry_id)


class StrictDeviceInfo:
    """Shaped like Home Assistant 2026.12's DeviceInfo, a dataclass whose fields are
    attributes. There, reading or setting it like a dict, or unpacking it with **,
    logs a deprecation warning, and it stops working in 2027.12. This stand-in
    fails the test instead, so the code is checked on any Home Assistant. Its
    fields are the installed Home Assistant's (set below), so code that checks
    them takes the same path as with the real DeviceInfo."""

    def __init__(self, **fields) -> None:
        unknown = set(fields) - set(type(self).__annotations__)
        assert not unknown, f"not DeviceInfo fields: {unknown}"
        self._fields = fields

    def as_dict(self) -> dict:
        return dict(self._fields)

    def _used_as_a_dict(self, *args, **kwargs):
        raise AssertionError("DeviceInfo used as a dict (deprecated in Home Assistant 2026.12)")

    keys = items = get = update = __getitem__ = __setitem__ = __contains__ = __iter__ = _used_as_a_dict


StrictDeviceInfo.__annotations__ = dict(DeviceInfo.__annotations__)


def as_fields(info) -> dict:
    """A real DeviceInfo's fields: a dict before Home Assistant 2026.12."""
    return info if isinstance(info, dict) else info.as_dict()


def panel_device(hass, entry):
    registry = dr.async_get(hass)
    if hasattr(registry, "async_get_device_by_identifier"):  # Home Assistant 2026.8+
        return registry.async_get_device_by_identifier((DOMAIN, entry.entry_id), entry.entry_id)
    return registry.async_get_device(identifiers={(DOMAIN, entry.entry_id)})


async def test_the_panel_device_is_made_without_unpacking_its_device_info(hass, fake, monkeypatch):
    real = texecom.panel_device_info
    monkeypatch.setattr(
        texecom, "panel_device_info", lambda entry, panel: StrictDeviceInfo(**as_fields(real(entry, panel)))
    )
    entry = await setup_connect(hass, fake)
    hub = panel_device(hass, entry)
    assert hub is not None and hub.name == "Premier Elite 24 panel"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_zone_devices_link_to_the_panel_and_a_room_without_setting_dict_keys(hass, fake, monkeypatch):
    entry = await setup_connect(hass, fake)
    ar.async_get(hass).async_create("Hallway")
    hub = panel_device(hass, entry)
    monkeypatch.setattr(entity, "DeviceInfo", StrictDeviceInfo)
    info = entity.child_device_info(hass, entry, "zone_1", "Hallway", "Zone 1", "Hallway").as_dict()
    if "via_device_id" in DeviceInfo.__annotations__:
        assert info["via_device_id"] == hub.id
    else:  # older Home Assistant (before 2026.8) only knows via_device
        assert info["via_device"] == (DOMAIN, entry.entry_id)
    assert info["suggested_area"] == "Hallway"
    assert info["name"] == "Hallway" and info["identifiers"] == {(DOMAIN, f"{entry.entry_id}_zone_1")}
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_no_device_info_deprecation_warnings(hass, fake, caplog):
    # Home Assistant 2026.12+ logs these; on older versions this passes trivially.
    entry = await setup_connect(hass, fake)
    assert "DeviceInfo" not in caplog.text
    assert await hass.config_entries.async_unload(entry.entry_id)
