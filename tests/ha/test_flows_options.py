"""The options menu (flows/options.py), and what each entry in it does."""

from __future__ import annotations

import asyncio

from fake_connect_panel import FAKE_USERS
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.texecom.connect import protocol as P
from custom_components.texecom.const import DOMAIN

from .common import ALARM, after_progress, setup_connect, wait_for

CRESTRON = {
    "protocol": "crestron",
    "connection": "network",
    "host": "127.0.0.1",
    "port": 1,
    "udl": "1234",
    "zone_count": 3,
    "area_count": 1,
}


async def open_options(hass, entry, choice):
    """Opens Configure and picks an entry from the menu."""
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU and result["step_id"] == "init"
    return await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": choice})


async def options(hass, entry, choice, **values):
    """Picks a menu entry and submits its form."""
    result = await open_options(hass, entry, choice)
    return await hass.config_entries.options.async_configure(result["flow_id"], values)


async def settle(hass) -> None:
    """Lets any reload run, so connections can be counted."""
    for _ in range(5):
        await asyncio.sleep(0.1)
        await hass.async_block_till_done()


async def test_the_menu(hass, fake):
    entry = await setup_connect(hass, fake)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["menu_options"] == [
        "arm_modes",
        "alarm_code",
        "user_names",
        "notices",
        "clock",
        "rediscover",
        "dashboard",
    ]
    assert result["description_placeholders"]["help"].startswith("https://")
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_the_menu_for_crestron(hass):
    entry = MockConfigEntry(domain=DOMAIN, data=CRESTRON, options={"night_part_arm": 1, "home_part_arm": 0})
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    # "readings" (power and the event log through Connect) only with a UDL code
    assert result["menu_options"] == ["arm_modes", "alarm_code", "user_names", "status_poll", "readings", "dashboard"]
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "arm_modes"})
    assert result["step_id"] == "arm_modes_crestron"  # with "when armed at the keypad, show as"
    assert "refuse_arm_zone_active" not in [str(k) for k in result["data_schema"].schema]  # Connect only
    result = await options(hass, entry, "status_poll", status_poll=120)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {"night_part_arm": 1, "home_part_arm": 0, "status_poll": 120}
    result = await open_options(hass, entry, "readings")
    assert [str(k) for k in result["data_schema"].schema] == ["session_reads"]
    assert result["data_schema"]({})["session_reads"] is False  # off by default
    result = await options(hass, entry, "readings", session_reads=True)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["session_reads"] is True


async def test_crestron_without_a_udl_code_has_no_readings(hass):
    entry = MockConfigEntry(domain=DOMAIN, data={**CRESTRON, "udl": None}, options={"night_part_arm": 1})
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert "readings" not in result["menu_options"]
    result = await open_options(hass, entry, "user_names")
    assert [str(k) for k in result["data_schema"].schema] == ["user_names"]  # can't read names over Crestron


async def test_night_and_home_buttons_reconnect(hass, fake):
    entry = await setup_connect(hass, fake)
    result = await options(hass, entry, "arm_modes", night_part_arm="1", home_part_arm="1")
    assert result["errors"] == {"base": "same_part_arm"}
    connections = fake.connections
    result = await options(hass, entry, "arm_modes", night_part_arm="1", home_part_arm="2")
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["home_part_arm"] == 2
    await settle(hass)
    await wait_for(lambda: entry.runtime_data.connected)  # reconnected with the new buttons
    assert fake.connections == connections + 1
    assert hass.states.get(ALARM).attributes["supported_features"] == 1 | 2 | 4
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_vacation_and_custom_bypass_buttons_in_options(hass, fake):
    entry = await setup_connect(hass, fake)
    result = await open_options(hass, entry, "arm_modes")
    assert [str(k) for k in result["data_schema"].schema] == [
        "night_part_arm",
        "home_part_arm",
        "vacation_part_arm",
        "custom_bypass_part_arm",
        "refuse_arm_zone_active",
    ]
    result = await options(hass, entry, "arm_modes", night_part_arm="1", vacation_part_arm="1")
    assert result["errors"] == {"base": "same_part_arm"}
    result = await options(
        hass,
        entry,
        "arm_modes",
        night_part_arm="1",
        home_part_arm="0",
        vacation_part_arm="2",
        custom_bypass_part_arm="3",
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["vacation_part_arm"] == 2 and entry.options["custom_bypass_part_arm"] == 3
    await settle(hass)
    await wait_for(lambda: entry.runtime_data.connected)
    assert hass.states.get(ALARM).attributes["supported_features"] == 2 | 4 | 16 | 32
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_the_zone_check_switch_saves_without_reconnecting(hass, fake):
    buttons = {"night_part_arm": 1, "home_part_arm": 0, "vacation_part_arm": 0, "custom_bypass_part_arm": 0}
    entry = await setup_connect(hass, fake, options=buttons)
    result = await open_options(hass, entry, "arm_modes")
    assert result["data_schema"]({})["refuse_arm_zone_active"] is True  # on unless switched off
    connections = fake.connections
    result = await options(
        hass, entry, "arm_modes", night_part_arm="1", home_part_arm="0", refuse_arm_zone_active=False
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["refuse_arm_zone_active"] is False
    assert entry.options["night_part_arm"] == 1  # the buttons are kept
    await settle(hass)
    assert fake.connections == connections  # nothing reloaded
    result = await open_options(hass, entry, "arm_modes")
    assert result["data_schema"]({})["refuse_arm_zone_active"] is False
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_alarm_code_applies_without_reconnecting(hass, fake):
    entry = await setup_connect(hass, fake)
    result = await open_options(hass, entry, "alarm_code")
    # Links to what a code affects (Apple Home and automations) before one is set.
    assert result["description_placeholders"]["help"].endswith("using.md#codes")
    result = await options(hass, entry, "alarm_code", alarm_code="12a", code_arm_required=False)
    assert result["errors"] == {"alarm_code": "invalid_code_format"}
    connections = fake.connections
    result = await options(hass, entry, "alarm_code", alarm_code="4321", code_arm_required=True)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["alarm_code"] == "4321" and entry.options["code_arm_required"] is True
    assert entry.options["night_part_arm"] == 1  # the other options are kept
    await settle(hass)
    assert hass.states.get(ALARM).attributes["code_format"] == "number"
    assert hass.states.get(ALARM).attributes["code_arm_required"] is True
    assert fake.connections == connections  # no reconnect
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_names_can_be_filled_in_from_the_panel(hass, fake, caplog):
    caplog.set_level("DEBUG", logger="custom_components.texecom")
    entry = await setup_connect(hass, fake)
    result = await open_options(hass, entry, "user_names")
    assert [str(k) for k in result["data_schema"].schema] == ["user_names", "read_names"]
    # Names already given are kept; the panel's fill in the rest, to check before saving.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"user_names": "3 = Alex", "read_names": True}
    )
    assert result["type"] is FlowResultType.FORM and result["errors"] == {}
    text = next(f for f in result["data_schema"].schema if f == "user_names").description["suggested_value"]
    assert text == "0 = Engineer\n1 = Master\n3 = Alex"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"user_names": text})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["user_names"] == {"0": "Engineer", "1": "Master", "3": "Alex"}
    for _name, code in FAKE_USERS.values():
        assert code not in caplog.text and code not in str(entry.options)
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_filling_in_names_when_the_panel_is_busy(hass, fake):
    entry = await setup_connect(hass, fake)
    fake.ignore_next[P.CMD_GET_USER] = 2  # not answered, even when asked again
    result = await options(hass, entry, "user_names", user_names="3 = Alex", read_names=True)
    assert result["type"] is FlowResultType.FORM and result["errors"] == {"base": "read_names_failed"}
    fake.users = {}
    result = await options(hass, entry, "user_names", user_names="3 = Alex", read_names=True)
    assert result["errors"] == {"base": "no_user_names"}
    assert entry.options["user_names"] == {}  # nothing saved
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_names_for_keypad_users(hass, fake):
    entry = await setup_connect(hass, fake)
    result = await options(hass, entry, "user_names", user_names="Sam is user three")
    assert result["errors"] == {"user_names": "invalid_user_names"}
    connections = fake.connections
    result = await options(hass, entry, "user_names", user_names="1 = Alex\nUser 3: Sam\n")
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["user_names"] == {"1": "Alex", "3": "Sam"}
    await settle(hass)
    assert fake.connections == connections  # no reconnect
    fake.send_user(3)
    fake.set_area(3)  # armed at the keypad by user 3
    await wait_for(lambda: hass.states.get(ALARM).attributes.get("changed_by") == "Sam")
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_notifications_setting(hass, fake):
    entry = await setup_connect(hass, fake)
    result = await open_options(hass, entry, "notices")
    assert result["data_schema"]({}) == {"notify_mains": True, "notify_tamper": True}  # on unless turned off
    result = await options(hass, entry, "notices", notify_mains=False, notify_tamper=True)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["notify_mains"] is False and entry.options["notify_tamper"] is True
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_clock_setting_reconnects(hass, fake):
    entry = await setup_connect(hass, fake)
    connections = fake.connections
    result = await options(hass, entry, "clock", time_sync=True)
    assert result["type"] is FlowResultType.CREATE_ENTRY and entry.options["time_sync"] is True
    await settle(hass)
    await wait_for(lambda: entry.runtime_data.connected)
    assert fake.connections == connections + 1
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_read_zones_again_uses_the_open_connection(hass, fake):
    entry = await setup_connect(hass, fake)
    fake.zone_list = [(1, "Porch Door", 1), *fake.zone_list[1:]]  # renamed in Wintex
    connections = fake.connections
    result = await open_options(hass, entry, "rediscover")
    assert result["type"] is FlowResultType.SHOW_PROGRESS and result["progress_action"] == "reading"
    result = await after_progress(hass, result, hass.config_entries.options)
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "rediscovered"
    assert result["description_placeholders"] == {"zones": "8", "areas": "1"}
    await settle(hass)
    await wait_for(lambda: entry.runtime_data.connected)
    names = {d.name for d in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)}
    assert "Porch Door" in names
    assert entry.data["zones"][0]["name"] == "Porch Door"
    # Read over the open session, then one reload: one new connection in all
    # (a SmartCom refuses a second for a minute).
    assert fake.connections == connections + 1
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_read_zones_again_when_the_panel_doesnt_answer(hass, fake):
    entry = await setup_connect(hass, fake)
    fake.nak_next[P.CMD_GET_PANEL_IDENTIFICATION] = 1  # busy
    result = await open_options(hass, entry, "rediscover")
    result = await after_progress(hass, result, hass.config_entries.options)
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "rediscover_failed"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_dashboard_without_lovelace_fails_gently(hass, fake):
    entry = await setup_connect(hass, fake)
    result = await open_options(hass, entry, "dashboard")
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "dashboard"  # asks first
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "dashboard_failed"
    assert result["description_placeholders"]["help"].endswith("#build-the-dashboard-yourself")
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_dashboard_from_the_options(hass, fake):
    from homeassistant.setup import async_setup_component

    assert await async_setup_component(hass, "lovelace", {})
    entry = await setup_connect(hass, fake)
    result = await open_options(hass, entry, "dashboard")
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "dashboard_created"
    assert "texecom-alarm" in hass.data["lovelace"].dashboards
    assert await hass.config_entries.async_unload(entry.entry_id)
