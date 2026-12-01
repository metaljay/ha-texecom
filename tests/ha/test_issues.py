"""Repairs notices (issues.py): the panel clock, the panel being
unreachable, and messages the integration doesn't recognise."""

from __future__ import annotations

import time
from datetime import timedelta

import pytest
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.texecom.const import HELP_OFFLINE, HELP_SMARTCOM_V5
from custom_components.texecom.diagnostics import async_get_config_entry_diagnostics
from custom_components.texecom.issues import offline_notice, plain_reason

from .common import setup_connect, wait_for


async def test_a_clock_with_an_impossible_date(hass, fake):
    fake.clock_raw = bytes([0, 0, 0, 0, 0, 0])  # day 0, month 0
    entry = await setup_connect(hass, fake)
    issue = ir.async_get(hass).async_get_issue("texecom", f"panel_clock_{entry.entry_id}")
    assert issue is not None and issue.translation_placeholders["drift"].startswith("not set")
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["panel"]["panel_clock"].startswith("unreadable")
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_offline_repair_notice(hass, fake):
    entry = await setup_connect(hass, fake)
    panel = entry.runtime_data
    await fake.close()
    await wait_for(lambda: not panel.connected)
    panel.disconnected_since = time.monotonic() - 16 * 60
    panel.last_error = "cannot reach 127.0.0.1:10001 ()"  # timed out
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=2))
    await hass.async_block_till_done()
    issue = ir.async_get(hass).async_get_issue("texecom", f"panel_offline_{entry.entry_id}")
    assert issue is not None and issue.translation_placeholders["minutes"] == "16"
    assert issue.translation_key == "panel_offline"
    assert issue.translation_placeholders["error"] == "nothing answers at that address"
    assert issue.translation_placeholders["help"] == HELP_OFFLINE
    # Then every connection is refused (a SmartCom on firmware V5 or in
    # Monitor Mode, #61): the same notice, now saying so, with the way round it.
    panel.last_error = "cannot reach 127.0.0.1:10001 (connection refused)"
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=4))
    await hass.async_block_till_done()
    issue = ir.async_get(hass).async_get_issue("texecom", f"panel_offline_{entry.entry_id}")
    assert issue.translation_key == "panel_offline_refused"
    assert issue.translation_placeholders["help"] == HELP_SMARTCOM_V5
    panel.set_connected(True)  # back again
    assert ir.async_get(hass).async_get_issue("texecom", f"panel_offline_{entry.entry_id}") is None
    panel.set_connected(False)
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_unrecognised_messages_ask_to_share_once(hass, fake):
    entry = await setup_connect(hass, fake)
    panel = entry.runtime_data
    issue_id = f"unrecognised_messages_{entry.entry_id}"
    registry = ir.async_get(hass)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=11))
    await hass.async_block_till_done()
    assert registry.async_get_issue("texecom", issue_id) is None  # nothing new: no notice

    fake.send_log(250, 1, 7)  # a log type nobody has named
    fake.send(bytes([9, 1, 2, 3]))  # a message kind nobody knows
    await wait_for(lambda: len(panel.capture.unrecognised) == 2)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=22))
    await hass.async_block_till_done()
    issue = registry.async_get_issue("texecom", issue_id)
    assert issue is not None and issue.severity == ir.IssueSeverity.WARNING and not issue.is_fixable
    assert issue.translation_placeholders["count"] == "2"
    assert issue.learn_more_url.endswith("template=3-data.yml")

    # Ignored once, it stays ignored: more unknown messages, a reload of the entry.
    ir.async_ignore_issue(hass, "texecom", issue_id, True)
    fake.send_log(251, 1, 7)
    await wait_for(lambda: len(panel.capture.unrecognised) == 3)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=33))
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(entry.entry_id)
    issue = registry.async_get_issue("texecom", issue_id)
    assert issue is not None and issue.dismissed_version is not None


@pytest.mark.parametrize(
    ("error", "plain"),
    [
        ("cannot reach 10.0.0.9:10001 (connection refused)", "something at that address turned the connection away"),
        ("cannot open 10.0.0.9:23: connection refused", "something at that address turned the connection away"),
        ("cannot reach 10.0.0.9:10001 ()", "nothing answers at that address"),  # timed out
        # What Python actually says for no route to the host (any failure but a refusal).
        (
            "cannot reach 10.0.0.9:10001 ([Errno 113] Connect call failed ('10.0.0.9', 10001))",
            "nothing answers at that address",
        ),
        ("cannot reach 10.0.0.9:10001 ([Errno 113] No route to host)", "nothing answers at that address"),
        ("cannot reach panel.lan:10001 ([Errno -2] Name or service not known)", "that name isn't known on the network"),
        ("the panel refused the UDL code", "the panel refused the UDL code"),
        (
            "the panel closed the connection (busy with another session?)",
            "the panel closed the connection (busy with another session?)",
        ),
        (None, "no reply"),
    ],
)
def test_plain_reasons_for_the_offline_notice(error, plain):
    assert plain_reason(error) == plain


@pytest.mark.parametrize(
    ("protocol", "error", "notice"),
    [
        ("connect", "cannot reach 10.0.0.9:10001 (connection refused)", ("panel_offline_refused", HELP_SMARTCOM_V5)),
        ("connect", "cannot reach 10.0.0.9:10001 ()", ("panel_offline", HELP_OFFLINE)),
        ("connect", None, ("panel_offline", HELP_OFFLINE)),
        # A Crestron adapter refusing isn't a SmartCom: the usual notice.
        ("crestron", "cannot reach 10.0.0.9:23 (connection refused)", ("panel_offline", HELP_OFFLINE)),
    ],
)
def test_which_offline_notice(protocol, error, notice):
    assert offline_notice(protocol, error) == notice
