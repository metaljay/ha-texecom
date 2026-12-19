"""Connect protocol and driver tests against the fake panel."""

from __future__ import annotations

import asyncio
import logging
import socket
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import _paths  # noqa: F401
import pytest
from fake_connect_panel import FAKE_USERS, FakeConnectPanel, load_diagnostics, user_record

from custom_components.texecom import panel as panel_model
from custom_components.texecom.connect import capture
from custom_components.texecom.connect import protocol as P
from custom_components.texecom.connect.client import (
    ConnectClient,
    ConnectError,
    LoginRejected,
    PanelBusyError,
    Timing,
    Unreachable,
)
from custom_components.texecom.connect.discovery import probe
from custom_components.texecom.connect.panel import ConnectPanel
from custom_components.texecom.panel import (
    ARMED_AWAY,
    ARMED_HOME,
    ARMED_NIGHT,
    ARMED_VACATION,
    ARMING,
    DISARMED,
    PENDING,
    TRIGGERED,
    PanelError,
    PanelZone,
    TexecomPanel,
)

GUARD = 3  # Texecom zone type Guard

FAST = Timing(command_timeout=0.3, command_attempts=2, keepalive=30, login_delay=0)


async def wait_for(predicate, timeout: float = 3.0) -> None:
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not predicate():
        if loop.time() > end:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.01)


@pytest.fixture
async def fake():
    panel = FakeConnectPanel()
    await panel.start()
    yield panel
    await panel.close()


async def make_panel(fake: FakeConnectPanel, **kwargs) -> ConnectPanel:
    client = ConnectClient("127.0.0.1", fake.port, "1234", timing=FAST)
    await client.connect()
    from custom_components.texecom.connect.discovery import discover

    info, zones, areas = await discover(client)
    await client.close()
    timing = kwargs.pop("timing", FAST)
    opts = {"part_arms": {"night": 1, "home": 0}, **kwargs}
    panel = ConnectPanel(
        "127.0.0.1", fake.port, "1234", info=info, zones=zones, areas=areas, timing=timing, reconnect_min=0.05, **opts
    )
    await panel.start()
    await wait_for(lambda: panel.connected)
    return panel


# ─── Protocol ──────────────────────────────────────────────────────────────


def test_crc_and_frame_roundtrip():
    frames = []
    parser = P.FrameParser(frames.append)
    raw = P.encode_command(7, P.CMD_GET_DATE_TIME)
    parser.push(b"\x00junk" + raw[:3])
    parser.push(raw[3:])
    assert len(frames) == 1 and frames[0].sequence == 7 and frames[0].body == bytes([P.CMD_GET_DATE_TIME])


def test_bad_crc_is_dropped_and_plus_plus_plus_is_a_hangup():
    frames, drops = [], []
    parser = P.FrameParser(frames.append, drops.append)
    bad = bytearray(P.encode_command(1, 2))
    bad[-1] ^= 0xFF
    parser.push(bytes(bad))
    assert frames == []
    parser.push(b"+++")
    assert drops


def test_a_user_record_gives_only_the_name():
    assert P.decode_user_name(user_record("Sam", "864208")) == "Sam"
    assert P.decode_user_name(user_record("", "")) == ""  # a user without a name
    assert P.decode_user_name(bytes([P.NAK])) is None  # no such user


def test_a_frame_with_a_bad_crc_is_never_logged_in_full():
    """A reply can hold a user's code (GET_USER), and so can a message whose
    length byte is garbled: it runs on into the frame after it, which may be
    a GET_USER reply. So a bad frame's bytes are never shown."""
    errors: list[str] = []
    parser = P.FrameParser(lambda _f: None, on_error=errors.append)
    reply = P.encode_frame(P.TYPE_RESPONSE, 2, bytes([P.CMD_GET_USER]) + user_record("Sam", "864208"))
    bad_reply = bytearray(reply)
    bad_reply[-1] ^= 0xFF
    parser.push(bytes(bad_reply))
    message = bytearray(P.encode_frame(P.TYPE_MESSAGE, 1, bytes([1, 3, 0])))
    message[2] += len(reply)  # garbled: takes the reply in
    parser.push(bytes(message) + reply)
    assert len(errors) == 2
    assert all("864208" not in error and "bytes" in error for error in errors)


def test_area_flags_decoding():
    flags = bytearray(72)
    flags[P.FLAG_ARMED] = flags[P.FLAG_PART_ARMED] = flags[P.FLAG_PART_ARM_2] = 1
    assert P.decode_area_flags(bytes(flags), [1, 2], 24) == {1: ("part armed", 2), 2: ("disarmed", None)}
    flags = bytearray(72)
    flags[P.FLAG_PART_ARMING] = 1
    assert P.decode_area_flags(bytes(flags), [1], 24)[1] == ("in exit", None)


def test_the_alarm_flag_alone_is_alarm_memory():
    """Flag 0 (Alarm) stayed set after the disarm on an Elite 48 (V4.02.01)
    and an Elite 88 (V6.06.03, #63), so a reconnect the morning after a
    disarmed alarm showed the area in alarm. It counts only while the area
    is armed; the owner's Elite 24 (V6.05.03) never set it at all."""

    def decode(*names: int) -> tuple[str, int | None]:
        flags = bytearray(72)
        for flag in names:
            flags[flag] = 1
        return P.decode_area_flags(bytes(flags), [1], 24)[1]

    assert decode(P.FLAG_ALARM, 16, 25, 29) == ("alarm memory", None)  # after a disarm, or a 24-hour alarm
    assert decode(P.FLAG_ALARM, P.FLAG_ARMED, P.FLAG_FULL_ARMED) == ("in alarm", None)
    assert decode(P.FLAG_ALARM, P.FLAG_PART_ARMED, P.FLAG_PART_ARM_1) == ("in alarm", None)
    assert decode(P.FLAG_ALARM, P.FLAG_ARMED, P.FLAG_ENTRY) == ("in alarm", None)


def test_area_flags_from_a_real_part_arm():
    """Read from a Premier Elite 24 (V6.05.03) on 14 Oct 2026, part arming
    with Part Arm 3 at the keypad. Part Arming (24) stayed set all the time
    it was armed: only Armed (21) tells the exit delay and armed apart."""

    def decode(*names: int) -> tuple[str, int | None]:
        flags = bytearray(72)
        for flag in names:
            flags[flag] = 1
        return P.decode_area_flags(bytes(flags), [1], 24)[1]

    common = (16, 25, 29, 31, 32)  # Ready, Force Armable, Bell SCB, Detector Latch, Detector Reset
    assert decode(*common, 19, 20, 24, 52) == ("in exit", 3)  # the exit delay, arming to Part Arm 3
    assert decode(*common, 21, 24, 52) == ("part armed", 3)  # just armed
    assert decode(*common, 21, 23, 24, 52, 60) == ("part armed", 3)  # a minute later
    assert decode(21, 22, 19) == ("armed", None)  # a stale Exit flag just after a full arm


def test_area_flags_say_what_an_exit_delay_is_arming_to():
    """Read from a Premier Elite 24 (V6.05.03) on 14 Oct 2026, arming at the
    keypad, where the panel's messages are the same for every mode. In an
    exit delay the second value is what the area is arming to: a part arm,
    or 0 for a full arm. Part Arming (24) and the part arm's flag came with
    Exit (19); a full arm set Full Armed/Exit (63) about 1.5 s later."""

    def decode(*names: int) -> tuple[str, int | None]:
        flags = bytearray(72)
        for flag in names:
            flags[flag] = 1
        return P.decode_area_flags(bytes(flags), [1], 24)[1]

    assert decode(16, 19, 24, 25, 29, 31, 50) == ("in exit", 1)  # Part Arm 1
    assert decode(16, 19, 20, 24, 25, 29, 31, 51) == ("in exit", 2)  # Part Arm 2
    assert decode(16, 19, 25, 29, 31) == ("in exit", None)  # a full arm, 0.7 s in: not known yet
    assert decode(16, 19, 20, 25, 29, 31, 62, 63) == ("in exit", 0)  # the same, 1.6 s in


def test_message_decoding():
    zone = P.decode_message(bytes([P.MSG_ZONE, 3, 0x21]))
    assert zone["zone"] == 3 and zone["state"].active and zone["state"].manual_bypass
    assert P.decode_message(bytes([P.MSG_AREA, 1, 4]))["state"] == "part armed"
    six = P.decode_message(bytes([P.MSG_AREA, 1, 6]))
    assert (six["state"], six["part_arm"]) == ("part armed", 1)
    assert P.decode_message(bytes([P.MSG_AREA, 1, 9]))["state"] == "unknown (9)"


def test_display_message_drops_the_clock():
    assert P.display_message("HOME 13:48.52 Wed 07") == "HOME"
    assert P.display_message("HOME Wed 07 Oct 2026") == "HOME"
    assert P.display_message("System Alerts! 14:03.17 Wed 07") == "System Alerts!"
    assert P.display_message("Panel Lid Tamper 14:04.19 Wed 07") == "Panel Lid Tamper"
    assert P.display_message("Exit Time 10") == "Exit Time 10"


def test_display_message_with_only_the_clock_stays_the_same():
    # Keypads with no banner show just the time (#51): one fixed text, so the
    # sensor doesn't change, and fill the activity list, every half a minute.
    assert P.display_message("11:54.50 Mon 26") == P.DISPLAY_CLOCK_ONLY
    assert P.display_message("11:55.22 Mon 26") == P.DISPLAY_CLOCK_ONLY
    assert P.display_message("Mon 26 Oct 2026") == P.DISPLAY_CLOCK_ONLY


def test_panel_identification():
    ident = P.decode_panel_identification(b"Elite 24     V6.05.03LS1".ljust(32, b"\0"))
    assert (ident.model, ident.zones, ident.firmware) == ("Premier Elite", 24, "V6.05.03LS1")


# ─── Driver ────────────────────────────────────────────────────────────────


async def test_probe_discovers_zones_and_areas(fake):
    info, zones, areas = await probe("127.0.0.1", fake.port, "1234")
    assert info.zones == 24
    assert [z.name for z in zones] == ["Hallway", "Lounge", "Kitchen", "Garage", "Landing"]
    assert [(a.number, a.name) for a in areas] == [(1, "HOUSE")]


async def test_wrong_udl_is_rejected(fake):
    with pytest.raises(LoginRejected):
        await probe("127.0.0.1", fake.port, "9999")


async def test_a_refused_connection_says_so():
    """A SmartCom on firmware V5 or in Monitor Mode refuses the connection
    outright (#61), like a closed port: the error says "connection refused" in
    the same words on every system, so the notices can tell it apart."""
    with socket.socket() as s:  # a port nothing listens on
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    with pytest.raises(Unreachable) as caught:
        await ConnectClient("127.0.0.1", port, "1234").connect()
    assert str(caught.value) == f"cannot reach 127.0.0.1:{port} (connection refused)"
    assert isinstance(caught.value.__cause__, ConnectionRefusedError)


async def test_zone_events_and_initial_state(fake):
    fake.zone_state[2] = 1
    panel = await make_panel(fake)
    try:
        assert panel.zones[2].active and not panel.zones[1].active
        assert panel.areas[1].state == DISARMED
        assert panel.extra["power"].panel_voltage == pytest.approx(13.77)
        assert panel.extra["display"] == "Premier Elite"
        fake.set_zone(1, 1)
        await wait_for(lambda: panel.zones[1].active)
        fake.set_zone(1, 2)
        await wait_for(lambda: panel.zones[1].tampered)
    finally:
        await panel.stop()


async def test_ready_to_arm_follows_the_panel(fake, monkeypatch):
    from custom_components.texecom.connect import panel as connect_panel

    monkeypatch.setattr(connect_panel, "READY_CHECK_DELAY", 0.05)
    panel = await make_panel(fake)
    try:
        assert panel.reports_ready and panel.areas[1].ready is True  # disarmed, nothing open
        fake.set_zone(2, 1)  # a door opens: re-read once zones settle
        await wait_for(lambda: panel.areas[1].ready is False)
        fake.set_zone(2, 0)
        await wait_for(lambda: panel.areas[1].ready is True)
        fake.ready = False  # whatever the panel says goes
        fake.set_zone(3, 0)
        await wait_for(lambda: panel.areas[1].ready is False)
    finally:
        await panel.stop()


async def test_zones_changing_dont_hold_up_the_regular_reads(fake, monkeypatch):
    """Re-reading "ready" as zones change mustn't put off the regular reads
    (the mains coming back is only seen in the power reading), as it did
    while people moved about in front of the detectors."""
    from custom_components.texecom.connect import panel as connect_panel

    monkeypatch.setattr(connect_panel, "READY_CHECK_DELAY", 0.05)
    panel = await make_panel(fake, timing=Timing(command_timeout=0.3, command_attempts=2, keepalive=0.5, login_delay=0))
    try:
        fake.on_battery = True
        fake.send_log(47, 9, 0, areas=0)  # AC Fail
        await wait_for(lambda: panel.extra.get("faults") == {"AC Fail"})
        fake.on_battery = False  # mains back: not logged, only in the readings
        loop = asyncio.get_running_loop()
        end = loop.time() + 3
        while panel.extra.get("faults") and loop.time() < end:
            fake.set_zone(3, 1)  # someone walking about, disarmed
            await asyncio.sleep(0.1)
            fake.set_zone(3, 0)
            await asyncio.sleep(0.1)
        assert panel.extra["faults"] == set()
    finally:
        await panel.stop()


async def test_arm_night_uses_mapped_part_arm_then_disarm(fake):
    panel = await make_panel(fake)
    try:
        await panel.arm(1, "night")
        assert (P.CMD_ARM_AREA, bytes([1, 1])) in fake.commands
        await wait_for(lambda: panel.areas[1].state == ARMED_NIGHT)
        assert panel.areas[1].part_arm == 1
        assert panel.areas[1].changed_by == "Home Assistant"
        await panel.disarm(1)
        await wait_for(lambda: panel.areas[1].state == DISARMED)
    finally:
        await panel.stop()


async def test_a_refused_request_doesnt_name_home_assistant(fake):
    """Home Assistant is named as who armed or disarmed only when the panel
    took the request: after a refusal, the next change (a fob, say) isn't."""
    from fake_connect_panel import run_command

    panel = await make_panel(fake)
    try:
        run_command(fake, "refuse arm")
        with pytest.raises(PanelError, match="refused"):
            await panel.arm(1, "away")
        run_command(fake, "area armed")
        await wait_for(lambda: panel.areas[1].state == ARMED_AWAY)
        assert panel.areas[1].changed_by is None
        run_command(fake, "refuse disarm")
        with pytest.raises(PanelError, match="refused"):
            await panel.disarm(1)
        run_command(fake, "area off")
        await wait_for(lambda: panel.areas[1].state == DISARMED)
        assert panel.areas[1].changed_by is None
    finally:
        await panel.stop()


async def test_a_disarm_doesnt_flick_back_to_armed(fake):
    """The area flags can still show armed just after the panel announces a
    disarm (seen on a real panel: 0.35 s later); the re-read after a disarm
    mustn't put the alarm back to armed for a few seconds."""
    panel = await make_panel(fake)
    try:
        fake.set_area(3)
        await wait_for(lambda: panel.areas[1].state == ARMED_AWAY)
        fake.flags_lag = 1.5
        seen: list[str] = []
        panel.add_listener(lambda: seen.append(panel.areas[1].state))
        fake.set_area(0)
        await wait_for(lambda: panel.areas[1].state == DISARMED)
        await asyncio.sleep(1.0)  # the re-read 0.5 s after the disarm, while the flags lag
        assert ARMED_AWAY not in seen[seen.index(DISARMED) :]
        await panel.refresh_areas()  # later, the flags have caught up
        assert panel.areas[1].state == DISARMED
    finally:
        await panel.stop()


async def test_an_arm_with_no_code_doesnt_keep_who_disarmed(fake):
    """An area that goes straight from disarmed to armed with no code (a fob,
    or no exit time) doesn't keep the name of whoever disarmed it (F4)."""
    panel = await make_panel(fake)
    try:
        fake.set_area(3)
        await wait_for(lambda: panel.areas[1].state == ARMED_AWAY)
        fake.send_user(4)
        fake.set_area(0)
        await wait_for(lambda: panel.areas[1].state == DISARMED)
        assert panel.areas[1].changed_by == "User 4"
        fake.set_area(3)
        await wait_for(lambda: panel.areas[1].state == ARMED_AWAY)
        assert panel.areas[1].changed_by is None
    finally:
        await panel.stop()


async def test_an_alarm_never_names_a_user(fake):
    """A code entered shortly before an alarm doesn't name that user as the
    alarm's cause while no zone has been reported."""
    panel = await make_panel(fake)
    try:
        fake.send_user(1)
        await asyncio.sleep(0.2)
        fake.set_area(5)
        await wait_for(lambda: panel.areas[1].state == TRIGGERED)
        assert panel.areas[1].changed_by is None
    finally:
        await panel.stop()


async def test_switching_mode_disarms_first_and_unmapped_mode_is_refused(fake):
    panel = await make_panel(fake, part_arms={"night": 1, "home": 2})
    try:
        await panel.arm(1, "away")
        await wait_for(lambda: panel.areas[1].state == ARMED_AWAY)
        await panel.arm(1, "home")
        cmds = [c for c, _a in fake.commands]
        assert cmds[-2:] == [P.CMD_DISARM_AREA, P.CMD_ARM_AREA]
        await wait_for(lambda: panel.areas[1].state == ARMED_HOME)
        panel.part_arms["home"] = 0
        with pytest.raises(PanelError):
            await panel.arm(1, "home")
    finally:
        await panel.stop()


async def test_switching_mode_never_shows_disarmed(fake):
    panel = await make_panel(fake, part_arms={"night": 1, "home": 0})
    seen = []
    try:
        await panel.arm(1, "night")
        await wait_for(lambda: panel.areas[1].state == ARMED_NIGHT)
        panel.add_listener(lambda: seen.append(panel.areas[1].state))
        await panel.arm(1, "away")
        await wait_for(lambda: panel.areas[1].state == ARMED_AWAY)
        assert DISARMED not in seen
    finally:
        await panel.stop()


async def test_a_mode_switch_hides_only_its_own_disarm(fake):
    """Switching mode hides the panel's one brief "disarmed", not a real
    disarm: a panel with no exit time arms straight away, and a disarm just
    after shows at once."""
    panel = await make_panel(fake)
    try:
        await panel.arm(1, "night")
        await wait_for(lambda: panel.areas[1].state == ARMED_NIGHT)
        fake.exit_delay = 0
        await panel.arm(1, "away")
        await wait_for(lambda: panel.areas[1].state == ARMED_AWAY)
        fake.set_area(0)  # disarmed at a keypad straight after
        await wait_for(lambda: panel.areas[1].state == DISARMED)
    finally:
        await panel.stop()


async def test_a_reread_of_the_old_mode_doesnt_end_a_mode_switch(fake):
    """A re-read the panel answered before it disarmed for the switch still
    shows the old mode: the switch's own "disarmed" must stay hidden."""
    panel = await make_panel(fake)
    try:
        await panel.arm(1, "night")
        await wait_for(lambda: panel.areas[1].state == ARMED_NIGHT)
        panel._switching[1] = time.monotonic() + 10  # as arm() does when switching to Away
        panel._apply_area(1, "part armed", 1)  # the re-read
        panel._apply_area(1, "disarmed", None)  # the switch's own disarm
        assert panel.areas[1].state == ARMED_NIGHT
        panel._apply_area(1, "in exit", None)
        assert panel.areas[1].state == ARMING
    finally:
        await panel.stop()


async def test_keypad_part_arm_not_mapped_shows_as_home(fake):
    """Home has no part arm here, so it can't be confused with one that has."""
    panel = await make_panel(fake, part_arms={"night": 1, "home": 0})
    try:
        fake.send_user(3)
        fake.send_log(79, 0, 0)  # PART_ARM_2 log
        fake.set_area(4, 2)
        await wait_for(lambda: panel.areas[1].state == ARMED_HOME and panel.areas[1].part_arm == 2)
        assert panel.areas[1].changed_by == "User 3"
    finally:
        await panel.stop()


async def test_keypad_part_arm_not_mapped_never_looks_like_a_mapped_one(fake):
    """Issue #32: with Home on part arm 2, part arm 3 (no button) used to show
    as Home too. Now it shows as a mode no part arm uses: Vacation."""
    panel = await make_panel(fake, part_arms={"night": 1, "home": 2})
    try:
        fake.send_log(80, 0, 0)  # PART_ARM_3 log
        fake.set_area(4, 3)
        await wait_for(lambda: panel.areas[1].state == ARMED_VACATION and panel.areas[1].part_arm == 3)
    finally:
        await panel.stop()


async def test_area_states_6_to_8_say_which_part_arm(fake):
    """Straight after *part armed* (4), V6 panels send 6, 7 or 8 for Part Arm
    1, 2 or 3 (issue #55: an Elite 24 on V6.06.02 sent 6). The area shows that
    part arm without waiting for the flags, and the diagnostics don't ask the
    user to share a message the driver knows."""
    panel = await make_panel(fake, part_arms={"night": 1, "home": 2})
    try:
        fake.nak_next[P.CMD_GET_AREA_FLAGS] = 99  # the flags can't say
        fake.send(bytes([P.MSG_AREA, 1, 4]))
        fake.send(bytes([P.MSG_AREA, 1, 7]))
        await wait_for(lambda: panel.areas[1].state == ARMED_HOME and panel.areas[1].part_arm == 2)
        fake.send(bytes([P.MSG_AREA, 1, 6]))
        await wait_for(lambda: panel.areas[1].state == ARMED_NIGHT and panel.areas[1].part_arm == 1)
        assert panel.capture.unrecognised == {}
    finally:
        await panel.stop()


async def test_all_three_part_arms_can_have_a_button(fake):
    """Night, Home, Vacation and Custom bypass can each use a part arm (issue #32)."""
    panel = await make_panel(fake, part_arms={"night": 1, "home": 3, "vacation": 2})
    try:
        assert panel.offered_modes == ["away", "home", "night", "vacation"]
        await panel.arm(1, "vacation")
        assert (P.CMD_ARM_AREA, bytes([2, 1])) in fake.commands  # part arm 2, area 1
        await wait_for(lambda: panel.areas[1].state == ARMED_VACATION and panel.areas[1].part_arm == 2)
        await panel.disarm(1)
        await wait_for(lambda: panel.areas[1].state == DISARMED)
        fake.send_log(80, 0, 0)  # PART_ARM_3 log, at the keypad
        fake.set_area(4, 3)
        await wait_for(lambda: panel.areas[1].state == ARMED_HOME and panel.areas[1].part_arm == 3)
        with pytest.raises(PanelError, match="custom_bypass isn't set up"):
            await panel.arm(1, "custom_bypass")
    finally:
        await panel.stop()


async def test_connecting_while_part_armed_with_part_arming_still_set(fake):
    """Seen on a real panel: connecting while part armed showed Arming… until
    the next disarm, because Part Arming stays set (14 Oct 2026)."""
    fake.sticky_part_arming = True
    fake.set_area(4, 3)
    panel = await make_panel(fake, part_arms={"night": 1, "home": 2})
    try:
        await wait_for(lambda: panel.areas[1].state == ARMED_VACATION and panel.areas[1].part_arm == 3)
    finally:
        await panel.stop()


async def test_a_keypad_arm_says_what_its_arming_to(fake):
    """Discussion #38: while arming, the alarm says which mode it's arming
    to, from the flags (the exit delay's messages don't say)."""
    from fake_connect_panel import run_command

    panel = await make_panel(fake, part_arms={"night": 1, "home": 2})
    try:
        run_command(fake, "area exit part 1")
        await wait_for(lambda: panel.areas[1].arming_to == ARMED_NIGHT)
        assert panel.areas[1].state == ARMING
        run_command(fake, "area off")
        await wait_for(lambda: panel.areas[1].state == DISARMED)
        assert panel.areas[1].arming_to is None
        run_command(fake, "area exit full")
        await wait_for(lambda: panel.areas[1].arming_to == ARMED_AWAY)
        run_command(fake, "area armed")
        await wait_for(lambda: panel.areas[1].state == ARMED_AWAY)
        assert panel.areas[1].arming_to is None
    finally:
        await panel.stop()


async def test_the_flags_are_read_again_until_they_say_what_its_arming_to(fake):
    """A full arm's flag came about 1.5 s after the exit delay started; a
    panel whose flags never say isn't read over and over."""
    panel = await make_panel(fake)
    try:
        fake.set_area(1)  # the flags don't say yet
        await wait_for(lambda: panel.areas[1].state == ARMING)
        await asyncio.sleep(0.8)
        assert panel.areas[1].arming_to is None
        fake.part_arms[1] = 0  # now they say: a full arm
        await wait_for(lambda: panel.areas[1].arming_to == ARMED_AWAY)
        fake.set_area(0)
        await wait_for(lambda: panel.areas[1].state == DISARMED)
        fake.set_area(1)  # and this time they never say
        await asyncio.sleep(4)
        reads = sum(1 for cmd, _ in fake.commands if cmd == P.CMD_GET_AREA_FLAGS)
        await asyncio.sleep(1)
        assert sum(1 for cmd, _ in fake.commands if cmd == P.CMD_GET_AREA_FLAGS) == reads
        assert panel.areas[1].arming_to is None
    finally:
        await panel.stop()


async def test_arming_from_home_assistant_says_what_its_arming_to_at_once(fake):
    fake.exit_delay = 1
    panel = await make_panel(fake)
    try:
        await panel.arm(1, "night")
        await wait_for(lambda: panel.areas[1].state == ARMING)
        assert panel.areas[1].arming_to == ARMED_NIGHT
        await wait_for(lambda: panel.areas[1].state == ARMED_NIGHT)
        assert panel.areas[1].arming_to is None
    finally:
        await panel.stop()


async def test_stale_exit_flag_is_ignored_while_armed(fake):
    panel = await make_panel(fake)
    try:
        fake.set_area(3)
        await wait_for(lambda: panel.areas[1].state == ARMED_AWAY)
        panel._apply_area(1, "in exit", None, from_flags=True)
        assert panel.areas[1].state == ARMED_AWAY
    finally:
        await panel.stop()


async def test_an_exit_message_while_armed_shows_arming(fake):
    """The panel's own message is believed, in case its "disarmed" was missed."""
    panel = await make_panel(fake)
    try:
        fake.set_area(3)
        await wait_for(lambda: panel.areas[1].state == ARMED_AWAY)
        panel._apply_area(1, "in exit", None)
        assert panel.areas[1].state == ARMING
    finally:
        await panel.stop()


async def test_an_alarm_stays_an_alarm_when_the_panel_goes_back_to_entry(fake):
    """After an alarm a real panel reported "in entry" again (the entry zone
    seen again) while the sirens sounded, then "in alarm" again: Home
    Assistant shows the alarm throughout, until it's disarmed."""
    from fake_connect_panel import run_command

    panel = await make_panel(fake)
    seen = []
    try:
        run_command(fake, "area armed")
        await wait_for(lambda: panel.areas[1].state == ARMED_AWAY)
        run_command(fake, "area entry")
        await wait_for(lambda: panel.areas[1].state == PENDING)
        panel.add_listener(lambda: seen.append(panel.areas[1].state))
        run_command(fake, "area alarm")
        await wait_for(lambda: panel.areas[1].state == TRIGGERED)
        run_command(fake, "area entry")
        await panel.refresh_areas()  # a re-read meanwhile says "in entry" too
        assert panel.areas[1].state == TRIGGERED
        run_command(fake, "area alarm")
        run_command(fake, "area off")
        await wait_for(lambda: panel.areas[1].state == DISARMED)
        assert PENDING not in seen
    finally:
        await panel.stop()


async def test_disarm_in_alarm_resets_first(fake):
    panel = await make_panel(fake)
    try:
        fake.set_area(5)
        await wait_for(lambda: panel.areas[1].state == TRIGGERED)
        await panel.disarm(1)
        assert [c for c, _a in fake.commands][-2:] == [P.CMD_RESET_AREA, P.CMD_DISARM_AREA]
    finally:
        await panel.stop()


async def test_busy_nak_does_not_change_state(fake):
    panel = await make_panel(fake)
    try:
        fake.zone_state[1] = 0
        fake.nak_next[P.CMD_GET_ZONE_STATE] = 1
        with pytest.raises(PanelBusyError):
            await panel.refresh()
        assert not panel.zones[1].active  # a NAK byte (0x15) would read as "active"
    finally:
        await panel.stop()


def single_flag_client(replies: dict[int, list[bytes]]) -> ConnectClient:
    """A client reading area flags one at a time, answered from `replies`
    (flag -> replies in turn; 0x00 for any other flag)."""
    client = ConnectClient("127.0.0.1", 1, "1234")
    client.single_flag_reads = True

    async def command(cmd, body=b"", *, optional=False):
        return replies[body[0]].pop(0) if replies.get(body[0]) else b"\x00"

    client.command = command
    return client


async def test_a_busy_nak_is_not_read_as_alarms_on_an_8_area_panel():
    """An Elite 88 has 8 areas in 1-byte bitmaps, so a NAK (0x15) is also a
    valid answer: areas 1, 3 and 5. A NAK followed by the real answer must
    not set those areas off."""
    client = single_flag_client({P.FLAG_ALARM: [bytes([P.NAK]), b"\x00"]})
    states = await client.area_states([1, 2, 3, 4, 5], 88)
    assert all(state == "disarmed" for state, _part in states.values())


async def test_the_same_answer_twice_is_believed_on_an_8_area_panel():
    client = single_flag_client({P.FLAG_FULL_ARMED: [bytes([0x15]), bytes([0x15])]})
    states = await client.area_states([1, 2, 3, 4, 5], 88)
    assert [states[a][0] for a in (1, 2, 3, 4, 5)] == ["armed", "disarmed", "armed", "disarmed", "armed"]


async def test_reconnects_after_the_panel_hangs_up(fake):
    events = []
    panel = await make_panel(fake, on_event=lambda t, d: events.append((t, d)))
    try:
        fake.drop_all(alarm=True)
        await wait_for(lambda: not panel.connected)
        await wait_for(lambda: panel.connected and panel.areas[1].state == TRIGGERED)
        fake.send_log(4, 3, 2)  # zone 2 alarm
        fake.send_log(4, 0x83, 2)  # logged again once reported
        await wait_for(lambda: events)
        await asyncio.sleep(0.1)
        assert events == [("zone_alarm", {"zone": 2, "zone_name": "Lounge", "tamper": False})]
    finally:
        await panel.stop()


async def test_a_reconnect_after_a_disarmed_alarm_stays_disarmed(fake):
    """A panel that keeps flag 0 set after an alarm is disarmed (alarm
    memory, #63) mustn't show the area in alarm again when Home Assistant
    reconnects. An alarm still going on when it reconnects still shows."""
    fake.alarm_memory = True
    panel = await make_panel(fake)
    try:
        fake.set_area(3)
        await wait_for(lambda: panel.areas[1].state == ARMED_AWAY)
        fake.set_area(5)
        await wait_for(lambda: panel.areas[1].state == TRIGGERED)
        fake.set_area(0)
        await wait_for(lambda: panel.areas[1].state == DISARMED)
        connections = fake.connections
        fake.drop_all()
        await wait_for(lambda: panel.connected and fake.connections > connections)
        panel._disarmed_at.clear()  # hours later, as in #63: past the stale-flags grace after a disarm
        await panel.refresh()
        assert panel.areas[1].state == DISARMED
        fake.set_area(3)
        fake.set_area(5)
        await wait_for(lambda: panel.areas[1].state == TRIGGERED)
        panel.areas[1].state = ARMED_AWAY  # a missed "in alarm" message: the re-read still finds the alarm
        await panel.refresh()
        assert panel.areas[1].state == TRIGGERED
    finally:
        await panel.stop()


async def test_a_24_hour_alarm_while_disarmed_survives_the_re_read(fake):
    """An alarm in a disarmed area (a 24-hour zone, a panic) on a panel that
    sets flag 0 while it sounds: the keep-alive re-read finds flag 0 but no
    Armed flag, and mustn't turn the alarm into "disarmed" (reviewer, #63)."""
    panel = await make_panel(fake)
    try:
        fake.set_area(5)
        await wait_for(lambda: panel.areas[1].state == TRIGGERED)
        await panel.refresh_areas()
        assert panel.areas[1].state == TRIGGERED
        fake.set_area(0)  # the panel's own "disarmed" still ends it
        await wait_for(lambda: panel.areas[1].state == DISARMED)
    finally:
        await panel.stop()


async def test_a_re_read_while_the_sirens_sound_keeps_the_alarm(fake):
    """On panels where flag 0 is clear while the alarm sounds (an Elite 48 on
    V4.02.01; not known on V6), a re-read during an alarm, as after the
    SmartCom hangs up to report it, says only "armed". While a sounder flag
    is on it's still the alarm (#64); once they're off (disarmed and
    re-armed while disconnected, say), the flags are believed."""
    panel = await make_panel(fake)
    try:
        fake.set_area(3)
        fake.set_area(5)
        await wait_for(lambda: panel.areas[1].state == TRIGGERED)
        # Armed and Full Armed, with Bell SAB, Strobe, Internal Alarm and Speaker Mimic (V4.02.01's alarm)
        fake.flags_override[1] = {P.FLAG_ARMED, P.FLAG_FULL_ARMED, 28, 30, P.FLAG_INTERNAL_ALARM, 62}
        await panel.refresh_areas()
        assert panel.areas[1].state == TRIGGERED
        fake.flags_override[1] = {P.FLAG_ARMED, P.FLAG_FULL_ARMED, 29}  # Bell SCB is always on: not a sounder
        await panel.refresh_areas()
        assert panel.areas[1].state == ARMED_AWAY
    finally:
        await panel.stop()


async def test_the_sounders_keep_a_part_armed_alarm_but_not_a_disarm(fake):
    panel = await make_panel(fake)
    try:
        fake.set_area(4, part_arm=1)
        fake.set_area(5)
        await wait_for(lambda: panel.areas[1].state == TRIGGERED)
        fake.flags_override[1] = {P.FLAG_ARMED, P.FLAG_PART_ARMED, P.FLAG_PART_ARM_1, 62}
        await panel.refresh_areas()
        assert panel.areas[1].state == TRIGGERED
        fake.flags_override[1] = {P.FLAG_READY, 28, 30}  # disarmed, sirens still winding down
        await panel.refresh_areas()
        assert panel.areas[1].state == DISARMED
    finally:
        await panel.stop()


async def test_the_sounders_are_read_on_a_single_flag_panel(fake):
    """A panel that can't read the flags in one go (an Elite 48 on V4.02.01,
    the one seen with flag 0 clear mid-alarm) reads only the flags the driver
    uses, so the sounder flags have to be among them."""
    panel = await make_panel(fake)
    try:
        panel.client.single_flag_reads = True
        fake.set_area(3)
        fake.set_area(5)
        await wait_for(lambda: panel.areas[1].state == TRIGGERED)
        fake.flags_override[1] = {P.FLAG_ARMED, P.FLAG_FULL_ARMED, 30}  # the strobe
        await panel.refresh_areas()
        assert panel.areas[1].state == TRIGGERED
    finally:
        await panel.stop()


async def test_the_simulated_panel_can_show_both_quirks(fake):
    """The simulated panel's "memory" and "sounders" commands, for trying
    #63 and #64 in a real Home Assistant."""
    from fake_connect_panel import run_command

    panel = await make_panel(fake)
    try:
        run_command(fake, "memory on")
        run_command(fake, "sounders on")
        run_command(fake, "area armed")
        run_command(fake, "area alarm")
        await wait_for(lambda: panel.areas[1].state == TRIGGERED)
        await panel.refresh_areas()
        found = P.area_flags_set(panel.client.last_area_flags, 1, panel.panel_zones)
        assert P.FLAG_ALARM not in found and P.FLAG_ARMED in found and 28 in found
        assert panel.areas[1].state == TRIGGERED  # #64
        run_command(fake, "area off")
        await wait_for(lambda: panel.areas[1].state == DISARMED)
        panel._disarmed_at.clear()  # hours later
        await panel.refresh_areas()
        assert P.FLAG_ALARM in P.area_flags_set(panel.client.last_area_flags, 1, panel.panel_zones)
        assert panel.areas[1].state == DISARMED  # #63
        run_command(fake, "memory off")
        await panel.refresh_areas()
        assert P.FLAG_ALARM not in P.area_flags_set(panel.client.last_area_flags, 1, panel.panel_zones)
    finally:
        await panel.stop()


def test_alarm_memory_from_an_earlier_alarm_isnt_a_new_alarm():
    """#67: after a remote disarm the panel keeps Alarm (0) set through the
    next arm, so the decoder needs to be told which areas hold old memory."""

    def decode(*names: int, latched: bool = False) -> tuple[str, int | None]:
        flags = bytearray(72)
        for flag in names:
            flags[flag] = 1
        return P.decode_area_flags(bytes(flags), [1], 24, latched=(1,) if latched else ())[1]

    # An exit delay is an exit delay whatever Alarm (0) says (not latched too).
    assert decode(P.FLAG_ALARM, P.FLAG_EXIT) == ("in exit", None)
    assert decode(P.FLAG_ALARM, P.FLAG_EXIT, P.FLAG_PART_ARMING, P.FLAG_PART_ARM_2) == ("in exit", 2)
    assert decode(P.FLAG_ALARM, P.FLAG_EXIT, P.FLAG_FULL_ARMED_EXIT) == ("in exit", 0)
    # ...unless a sounder is on: then it's an alarm during the exit delay.
    assert decode(P.FLAG_ALARM, P.FLAG_EXIT, 28) == ("in alarm", None)
    assert decode(P.FLAG_ALARM, P.FLAG_EXIT, 28, latched=True) == ("in alarm", None)
    part = (P.FLAG_ALARM, P.FLAG_ARMED, P.FLAG_PART_ARMED, P.FLAG_PART_ARM_2)
    assert decode(*part, latched=True) == ("part armed", 2)
    assert decode(*part, 28, latched=True) == ("in alarm", None)  # a sounder: a new alarm
    assert decode(P.FLAG_ALARM, P.FLAG_ARMED, P.FLAG_ENTRY, latched=True) == ("in entry", None)
    assert decode(P.FLAG_ALARM, P.FLAG_ARMED, P.FLAG_FULL_ARMED, latched=True) == ("armed", None)
    assert decode(P.FLAG_ALARM, 16, latched=True) == ("disarmed", None)
    # Not latched: as before (#63).
    assert decode(*part) == ("in alarm", None)
    assert decode(P.FLAG_ALARM, P.FLAG_ARMED, P.FLAG_ENTRY) == ("in alarm", None)
    assert decode(P.FLAG_ALARM, 16) == ("alarm memory", None)


async def test_a_remote_disarm_leaves_memory_that_isnt_a_new_alarm(fake):
    """#67: alarm, disarm from Home Assistant, re-arm. The panel keeps flag 0
    set all through (until a code is entered at a keypad), and the area must
    never show Triggered, nor Disarmed during the exit time."""
    from fake_connect_panel import run_command

    panel = await make_panel(fake)

    async def reread(times: int = 3) -> None:
        for _ in range(times):
            await panel.refresh_areas()
            await asyncio.sleep(0.02)

    try:
        run_command(fake, "memory on")
        fake.set_area(4, part_arm=2)
        await wait_for(lambda: panel.areas[1].state != DISARMED)
        assert panel.areas[1].alarm_memory is False
        fake.set_area(5)
        await wait_for(lambda: panel.areas[1].state == TRIGGERED)
        await reread()
        assert panel.areas[1].state == TRIGGERED and panel.areas[1].alarm_memory is False
        await panel.disarm(1)
        await wait_for(lambda: panel.areas[1].state == DISARMED)
        await reread()
        assert panel.areas[1].state == DISARMED and panel.areas[1].alarm_memory is True
        fake.set_area(1, part_arm=2)  # the exit delay
        await wait_for(lambda: panel.areas[1].state == ARMING)
        for _ in range(4):
            await reread(1)
            assert panel.areas[1].state == ARMING
        fake.set_area(4, part_arm=2)
        await wait_for(lambda: panel.areas[1].state != ARMING)
        for _ in range(4):
            await reread(1)
            assert panel.areas[1].state in panel_model.ARMED_STATES
            assert panel.areas[1].state != TRIGGERED
        assert panel.areas[1].alarm_memory is True
        run_command(fake, "code")
        await reread()
        assert panel.areas[1].alarm_memory is False
        assert panel.areas[1].state != TRIGGERED
    finally:
        await panel.stop()


@pytest.mark.parametrize("sounders", ["off", "on"])
async def test_a_new_alarm_still_shows_while_memory_is_latched(fake, sounders):
    """#67: with old memory latched, a real new alarm (the panel's own "in
    alarm" message, with or without sounder flags) shows and stays shown."""
    from fake_connect_panel import run_command

    run_command(fake, "memory on")
    run_command(fake, f"sounders {sounders}")
    panel = await make_panel(fake)
    try:
        fake.set_area(3)
        await wait_for(lambda: panel.areas[1].state == ARMED_AWAY)
        fake.set_area(5)
        await wait_for(lambda: panel.areas[1].state == TRIGGERED)
        fake.set_area(0)
        await wait_for(lambda: panel.areas[1].state == DISARMED)
        await panel.refresh_areas()
        assert panel.areas[1].alarm_memory is True
        fake.set_area(3)
        await wait_for(lambda: panel.areas[1].state == ARMED_AWAY)
        await panel.refresh_areas()
        assert panel.areas[1].state == ARMED_AWAY  # old memory
        fake.set_area(5)  # a new alarm
        await wait_for(lambda: panel.areas[1].state == TRIGGERED)
        for _ in range(3):
            await panel.refresh_areas()
            assert panel.areas[1].state == TRIGGERED
    finally:
        await panel.stop()


async def test_entry_delay_with_memory_latched_is_pending(fake):
    """#67: walking in while old memory is latched is an entry delay, not an alarm."""
    from fake_connect_panel import run_command

    panel = await make_panel(fake)
    try:
        run_command(fake, "memory on")
        fake.set_area(3)
        fake.set_area(5)
        await wait_for(lambda: panel.areas[1].state == TRIGGERED)
        fake.set_area(0)
        await wait_for(lambda: panel.areas[1].state == DISARMED)
        await panel.refresh_areas()
        fake.set_area(3)
        await wait_for(lambda: panel.areas[1].state == ARMED_AWAY)
        await panel.refresh_areas()
        fake.set_area(2)  # entry delay
        await wait_for(lambda: panel.areas[1].state == PENDING)
        for _ in range(3):
            await panel.refresh_areas()
            assert panel.areas[1].state == PENDING
    finally:
        await panel.stop()


async def test_alarm_memory_still_corrects_a_missed_disarm(fake):
    """An armed area whose "disarmed" message was missed: a re-read showing
    only alarm memory (flag 0, no Armed flag) means it's disarmed now."""
    panel = await make_panel(fake)
    try:
        fake.set_area(3)
        await wait_for(lambda: panel.areas[1].state == ARMED_AWAY)
        fake.flags_override[1] = {P.FLAG_ALARM, P.FLAG_READY}  # disarmed, with no message
        await panel.refresh_areas()
        assert panel.areas[1].state == DISARMED
    finally:
        await panel.stop()


async def test_the_simulated_smartcom_is_busy_after_an_alarm(fake):
    """As a real SmartCom: a moment after the disarm that follows an alarm it
    hangs up to report the alarm, and turns logins away for a while (with
    frames the driver doesn't know, then closing the connection)."""
    from fake_connect_panel import run_command

    run_command(fake, "busy 0.6")
    fake.report_after = 0.05
    panel = await make_panel(fake)
    try:
        run_command(fake, "area alarm")
        await wait_for(lambda: panel.areas[1].state == TRIGGERED)
        connections = fake.connections
        run_command(fake, "area off")
        await wait_for(lambda: not panel.connected)
        await asyncio.sleep(0.4)
        assert not panel.connected and fake.connections > connections  # tried, and turned away
        assert "closed the connection" in panel.last_error
        await wait_for(lambda: panel.connected)  # let back in afterwards
        assert panel.areas[1].state == DISARMED
    finally:
        await panel.stop()


async def test_a_smartcom_busy_reporting_an_alarm_is_no_warning_until_entities_go_unavailable(fake, caplog):
    """After an alarm a SmartCom turns Home Assistant away for about two
    minutes (92 s once): expected, so retries are quiet until it's been as
    long as entities keep their state (3 minutes), then one warning."""
    from fake_connect_panel import run_command

    def warnings() -> list[str]:
        return [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]

    async def alarm_then_disarm() -> None:
        run_command(fake, "area alarm")
        await wait_for(lambda: panel.areas[1].state == TRIGGERED)
        run_command(fake, "area off")
        await wait_for(lambda: not panel.connected)
        await wait_for(lambda: panel.connected, timeout=5)

    caplog.set_level("DEBUG", logger="custom_components.texecom")
    run_command(fake, "busy 1")
    fake.report_after = 0.05
    panel = await make_panel(fake)
    panel.offline_grace = 3.0  # the 3 minutes, shortened
    try:
        connections = fake.connections
        await alarm_then_disarm()
        assert fake.connections - connections >= 5  # four logins turned away, then back in
        assert warnings() == []
        panel.offline_grace = 0.3  # now longer than that
        await alarm_then_disarm()
        assert len(warnings()) == 1 and "still trying" in warnings()[0]
    finally:
        await panel.stop()


async def test_a_login_turned_away_is_not_logged_as_a_session_ending(fake, caplog):
    """A busy SmartCom turns logins away for minutes, and each one ended
    with an INFO line about a session that never started."""
    caplog.set_level("DEBUG", logger="custom_components.texecom")
    fake.busy_until = asyncio.get_running_loop().time() + 5
    client = ConnectClient("127.0.0.1", fake.port, "1234", timing=FAST)
    with pytest.raises(ConnectError):
        await client.connect()
    assert not [r for r in caplog.records if r.levelname == "INFO" and "session ended" in r.getMessage()]


async def test_area_flags_stop_at_71_as_on_a_real_elite_24(fake):
    """An Elite 24 (V6.05.03, 28 Oct 2026) answers flags 0-71 and a NAK from
    flag 72 (Seismic Alarm in the published names) on."""
    client = ConnectClient("127.0.0.1", fake.port, "1234", timing=FAST)
    await client.connect()
    try:
        assert len(await client.command(P.CMD_GET_AREA_FLAGS, bytes([0, 72]))) == 72
        for flag in (72, 79):
            assert P.is_nak(await client.command(P.CMD_GET_AREA_FLAGS, bytes([flag, 1])))
    finally:
        await client.close()


async def test_the_panels_own_conditions_are_no_warnings(fake, caplog, quick_internal_alarm):
    """Issue #45: Home Assistant shows a custom integration's warnings as
    faults to report. Tampers, faults, mains off, alarms, a failed arm and an
    impossible clock are the panel's state, which entities and notices
    already show, so they log at INFO."""
    from fake_connect_panel import run_command

    caplog.set_level("DEBUG", logger="custom_components.texecom")
    events, drifts = [], []
    fake.clock_raw = bytes(6)  # day 0, month 0
    panel = await make_panel(fake, on_event=lambda t, d: events.append(t), on_clock_drift=drifts.append)
    try:
        run_command(fake, "aux open unlogged")  # the internal alarm, with nothing logged
        await panel.refresh_areas()
        await wait_for(lambda: panel.extra.get("tampers") == {"Internal Alarm"})
        fake.send_log(60, 11, 0, areas=0)  # lid off
        fake.send_log(47, 9, 0, areas=0)  # AC Fail, from the log
        fake.send_log(85, 0, 3)  # arming failed: zone 3 active
        run_command(fake, "zone 3 alarm")
        await wait_for(lambda: events.count("tamper") == 2 and {"fault", "arm_failed", "zone_alarm"} <= set(events))
        fake.send_log(47, 10, 0, areas=0)  # mains back
        await wait_for(lambda: "fault_cleared" in events)
        fake.on_battery = True  # mains off again, this time from the power readings
        await panel.read_power()
        await panel.read_power()
        assert events.count("fault") == 2 and drifts == [None]
    finally:
        await panel.stop()
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING] == []
    info = "\n".join(r.getMessage() for r in caplog.records if r.levelno == logging.INFO)
    for line in (
        "internal alarm is on",
        "Panel Box Tamper",
        "AC Fail",
        "arming failed",
        "zone 3 (Kitchen) in alarm",
        "running on battery",
        "panel clock reads",
    ):
        assert line in info


async def test_arm_failed_names_the_zone(fake):
    events = []
    panel = await make_panel(fake, on_event=lambda t, d: events.append((t, d)))
    try:
        fake.send_log(85, 0, 3)  # ARM_FAILED, zone 3 active at the end of the exit time
        await wait_for(lambda: events)
        assert events[0] == ("arm_failed", {"areas": 1, "zone": 3, "zone_name": "Kitchen"})
    finally:
        await panel.stop()


async def test_alarm_names_the_zone_from_its_alarmed_flag(fake):
    panel = await make_panel(fake)
    try:
        fake.set_area(3)
        await wait_for(lambda: panel.areas[1].state == ARMED_AWAY)
        fake.set_area(5)
        fake.set_zone(3, 0x11)  # active + alarmed, as the panel sends it
        await wait_for(lambda: panel.areas[1].state == TRIGGERED and panel.areas[1].changed_by == "Kitchen")
    finally:
        await panel.stop()


async def test_a_zone_seen_later_in_an_alarm_doesnt_replace_the_one_that_set_it_off(fake, monkeypatch):
    """However long the alarm lasts: the hallway sets it off and the kitchen
    sees someone over a minute later; the alarm still names the hallway,
    also when the panel says "in alarm" again."""
    from custom_components.texecom.connect import events
    from custom_components.texecom.connect import panel as connect_panel

    for module in (events, connect_panel):
        monkeypatch.setattr(module, "USER_CHANGE_WINDOW", 0.2)  # the minute, shortened
    panel = await make_panel(fake)
    try:
        fake.set_area(3)
        await wait_for(lambda: panel.areas[1].state == ARMED_AWAY)
        fake.set_area(5)
        fake.set_zone(1, 0x11)  # Hallway: active and alarmed
        await wait_for(lambda: panel.areas[1].state == TRIGGERED and panel.areas[1].changed_by == "Hallway")
        await asyncio.sleep(0.3)
        fake.set_zone(3, 0x11)  # Kitchen, later
        fake.send_zone_alarm(3)
        await asyncio.sleep(0.1)
        await panel.refresh_areas()  # a re-read: still in alarm
        fake.set_area(5)  # the panel says "in alarm" again
        await asyncio.sleep(0.1)
        assert panel.areas[1].state == TRIGGERED and panel.areas[1].changed_by == "Hallway"
        fake.set_area(0)  # disarmed: the next alarm names its own zone
        await wait_for(lambda: panel.areas[1].state == DISARMED)
        fake.set_area(3)
        await wait_for(lambda: panel.areas[1].state == ARMED_AWAY)
        await asyncio.sleep(0.3)
        fake.set_area(5)
        fake.set_zone(3, 0x11)
        await wait_for(lambda: panel.areas[1].state == TRIGGERED and panel.areas[1].changed_by == "Kitchen")
    finally:
        await panel.stop()


async def test_system_tampers(fake):
    events = []
    panel = await make_panel(fake, on_event=lambda t, d: events.append((t, d)))
    try:
        fake.send_log(60, 11, 0, areas=0)  # lid off
        fake.send_log(62, 11, 0, areas=0)  # a detector on the aux tamper circuit
        await wait_for(lambda: panel.extra.get("tampers") == {"Panel Box Tamper", "Auxiliary Tamper"})
        assert events[0] == ("tamper", {"source": "Panel Box Tamper", "log_type": 60})
        fake.send_log(60, 12, 0, areas=0)  # lid back on
        await wait_for(lambda: panel.extra.get("tampers") == {"Auxiliary Tamper"})
    finally:
        await panel.stop()


@pytest.fixture
def quick_internal_alarm(monkeypatch):
    from custom_components.texecom.connect import conditions

    monkeypatch.setattr(conditions, "INTERNAL_ALARM_CONFIRM", 0.2)


async def test_a_tamper_the_panel_doesnt_log_shows_from_its_internal_alarm(fake, quick_internal_alarm):
    """Seen on a real panel: a detector's cover opened while disarmed, the
    internal sounder went off (area flag 44, Internal Alarm), but the panel
    didn't log the tamper; only its restore, when the cover closed. It shows
    as the tamper "Internal Alarm" until a code at the keypad clears it."""
    from fake_connect_panel import run_command

    events = []
    panel = await make_panel(fake, on_event=lambda t, d: events.append((t, d)))
    try:
        run_command(fake, "aux open unlogged")
        await panel.refresh_areas()  # the next regular read
        assert not panel.extra.get("tampers")  # not at once: it must stay on a moment
        await wait_for(lambda: panel.extra.get("tampers") == {"Internal Alarm"})  # read again by itself
        assert events == [("tamper", {"source": "Internal Alarm", "log_type": None})]
        run_command(fake, "aux closed")  # the restore of the tamper the panel didn't report
        await asyncio.sleep(0.1)
        await panel.refresh_areas()
        assert panel.extra["tampers"] == {"Internal Alarm"}  # the internal alarm is on until a code
        run_command(fake, "user 1")  # a code silences it: read again soon
        await wait_for(lambda: panel.extra.get("tampers") == set())
        assert events[-2:] == [
            ("user", {"user": 1, "method": "code"}),
            ("tamper_cleared", {"source": "Internal Alarm", "log_type": None}),
        ]
    finally:
        await panel.stop()


async def test_a_reported_tamper_doesnt_show_its_internal_alarm_too(fake, quick_internal_alarm, monkeypatch):
    """The internal alarm that goes with a logged tamper isn't a second
    tamper, before or after the tamper closes; the same cover opened again
    later, this time not logged, is shown."""
    from fake_connect_panel import run_command

    from custom_components.texecom.connect import conditions

    monkeypatch.setattr(conditions, "CAUSE_MARGIN", 0)  # the second opening isn't minutes later here
    panel = await make_panel(fake)
    try:
        run_command(fake, "aux open")  # logged, with the internal alarm
        await wait_for(lambda: panel.extra.get("tampers") == {"Auxiliary Tamper"})
        await panel.refresh_areas()
        await asyncio.sleep(0.3)
        await panel.refresh_areas()
        run_command(fake, "aux closed")
        await wait_for(lambda: panel.extra.get("tampers") == set())
        await asyncio.sleep(0.3)
        await panel.refresh_areas()  # the internal alarm is still on: explained by the tamper
        assert panel.extra["tampers"] == set()
        run_command(fake, "user 1")  # silenced
        await wait_for(lambda: not panel._internal_alarms[1].since)
        run_command(fake, "aux open unlogged")  # opened again; the panel doesn't log it this time
        await panel.refresh_areas()
        await wait_for(lambda: panel.extra.get("tampers") == {"Internal Alarm"})
    finally:
        await panel.stop()


async def test_the_internal_alarm_is_no_tamper_in_an_alarm_an_exit_or_a_failed_arm(fake, quick_internal_alarm):
    """Things that sound the internal sounders and are shown already: an
    alarm (and the disarm after it), an exit delay, the warning after a
    failed arm. A flag that's only on for a moment isn't shown either."""
    panel = await make_panel(fake)

    async def settle() -> None:
        await panel.refresh_areas()
        await asyncio.sleep(0.3)
        await panel.refresh_areas()

    try:
        fake.set_area(3)
        await wait_for(lambda: panel.areas[1].state == ARMED_AWAY)
        fake.set_area(5)
        fake.internal_alarm = True
        await wait_for(lambda: panel.areas[1].state == TRIGGERED)
        await settle()
        fake.set_area(0)  # disarmed; its internal alarm is still on until a code
        await wait_for(lambda: panel.areas[1].state == DISARMED)
        await settle()
        fake.send_user(1)
        await panel.refresh_areas()
        fake.set_area(1)  # an exit delay
        fake.internal_alarm = True
        await wait_for(lambda: panel.areas[1].state == ARMING)
        await settle()
        fake.send_log(85, 0, 3)  # the arm failed: Kitchen active at the end of the exit time
        fake.set_area(0)
        await wait_for(lambda: panel.areas[1].state == DISARMED)
        await settle()
        fake.send_user(1)
        await panel.refresh_areas()
        fake.internal_alarm = True  # on for a moment only
        await panel.refresh_areas()
        fake.internal_alarm = False
        await asyncio.sleep(0.4)  # the re-read finds it off
        await panel.refresh_areas()
        assert not panel.extra.get("tampers")
    finally:
        await panel.stop()


async def test_an_internal_alarm_already_on_when_connecting_is_shown(fake, quick_internal_alarm):
    """After a restart a tamper that was logged before is unknown, but the
    panel's internal alarm still says something's wrong."""
    fake.internal_alarm = True
    panel = await make_panel(fake)
    try:
        await wait_for(lambda: panel.extra.get("tampers") == {"Internal Alarm"})
    finally:
        await panel.stop()


async def test_simulated_panel_commands(fake):
    """The --commands mode of the simulated panel, used to try things on a test
    Home Assistant: each command reaches the driver as a real panel's would."""
    from fake_connect_panel import run_command

    events = []
    panel = await make_panel(fake, on_event=lambda t, d: events.append((t, d)))
    try:
        assert run_command(fake, "zone 2 open") == "ok: zone 2 open"
        await wait_for(lambda: panel.zones[2].active)
        run_command(fake, "lid open")
        await wait_for(lambda: panel.extra.get("tampers") == {"Panel Box Tamper"})
        run_command(fake, "Mains Off")
        await wait_for(lambda: panel.extra.get("faults") == {"AC Fail"})
        run_command(fake, "user 3")
        run_command(fake, "armfail 3")
        await wait_for(lambda: [t for t, _d in events] == ["tamper", "fault", "user", "arm_failed"])
        run_command(fake, "area part 2")
        await wait_for(lambda: panel.areas[1].state == ARMED_HOME)
        run_command(fake, "refuse disarm")
        with pytest.raises(PanelError, match="refused"):
            await panel.disarm(1)
        assert run_command(fake, "zone two open") == "? numbers only: 'zone two open'"
        assert run_command(fake, "sound the bells").startswith("? 'sound the bells'\nCommands")
    finally:
        await panel.stop()


async def test_simulated_zone_alarm_is_logged_as_a_real_panel_logs_it(fake):
    """`zone N alarm` sends the zone-alarm log too, typed as on a real panel:
    1 for the entry/exit zone, 3 for the others."""
    from fake_connect_panel import run_command

    logged, send_log = [], fake.send_log
    fake.send_log = lambda *args, **kwargs: (logged.append(args), send_log(*args, **kwargs))
    events = []
    panel = await make_panel(fake, on_event=lambda t, d: events.append((t, d)))
    try:
        run_command(fake, "zone 1 alarm")
        run_command(fake, "zone 3 alarm")
        await wait_for(lambda: len(events) == 2)
        assert logged == [(1, 3, 1), (3, 3, 3)]
        assert [d["zone_name"] for _t, d in events] == ["Hallway", "Kitchen"]
        assert panel.zones[3].active
    finally:
        await panel.stop()


def test_flag_and_log_names():
    flags = bytearray(72)
    flags[P.FLAG_ARMED] = flags[P.FLAG_FULL_ARMED] = 0b01  # area 1
    flags[39] = 0b10  # area 2: chime enabled
    assert P.area_flags_set(bytes(flags), 1, 24) == [21, 22]
    assert P.flag_names([21, 22]) == ["21 Armed", "22 Full Armed"]
    assert P.flag_names(P.area_flags_set(bytes(flags), 2, 24)) == ["39 Chime Enabled"]
    assert len(P.AREA_FLAG_NAMES) == 73 and P.AREA_FLAG_NAMES[16] == "Ready"
    m = {"type": 85, "group": 0, "parameter": 3, "areas": 1}
    assert P.describe_log(m) == "Arm Failed (85), group Not Reported (0), parameter 3, areas 0x1"
    assert P.describe_log({**m, "type": 129}).startswith("unknown (129)")


def test_remote_access_begin_is_a_known_log_entry():
    # Issue #58 (Elite 64, ComIP): the panel's log as the Texecom app shows it calls 137
    # "Remote Access Begin"; parameter 101 was an app user, 100 Texecom Cloud Services.
    m = P.decode_message(bytes.fromhex("05 89 09 65 01 a5 b7 b0 68"))
    assert P.describe_log(m) == ("Remote Access Begin (137), group Maintenance Alarm (9), parameter 101, areas 0x1")
    assert capture.unrecognised(m) is None


async def test_diagnostics_name_the_flags_and_read_the_system_flags(fake, caplog):
    caplog.set_level("DEBUG", logger="custom_components.texecom")
    fake.system_flags = bytes([0, 4, 0, 0, 0, 0, 0, 0])
    panel = await make_panel(fake)
    try:
        fake.set_area(3)
        await wait_for(lambda: panel.areas[1].state == ARMED_AWAY)
        await panel.refresh_areas()
        diagnostics = await panel.async_diagnostics()
        assert diagnostics["area_flags"] == {1: ["21 Armed", "22 Full Armed"]}
        assert diagnostics["system_flags"] == "00 04 00 00 00 00 00 00"
        assert "area 1 flags: 21 Armed, 22 Full Armed" in caplog.text
        # One request missed (a panel busy with a burst of events can): asked again.
        fake.ignore_next[P.CMD_GET_SYSTEM_FLAGS] = 1
        diagnostics = await panel.async_diagnostics()
        assert diagnostics["system_flags"] == "00 04 00 00 00 00 00 00"
        # A panel that doesn't answer it: diagnostics say so, and the session carries on.
        connections = fake.connections
        fake.ignore_next[P.CMD_GET_SYSTEM_FLAGS] = 2
        diagnostics = await panel.async_diagnostics()
        assert diagnostics["system_flags"].startswith("unreadable")
        assert panel.connected and fake.connections == connections
    finally:
        await panel.stop()


async def test_mains_fault_and_restore(fake):
    events = []
    panel = await make_panel(fake, on_event=lambda t, d: events.append((t, d)))
    try:
        fake.send_log(47, 9, 0, areas=0)  # AC Fail, maintenance alarm
        await wait_for(lambda: panel.extra.get("faults") == {"AC Fail"})
        fake.send_log(47, 10, 0, areas=0)  # restored
        await wait_for(lambda: panel.extra.get("faults") == set())
        assert [t for t, _d in events] == ["fault", "fault_cleared"]
    finally:
        await panel.stop()


async def test_mains_restore_comes_from_power_readings(fake):
    events = []
    panel = await make_panel(fake, on_event=lambda t, d: events.append((t, d)))
    try:
        fake.on_battery = True
        fake.send_log(47, 9, 0, areas=0)  # AC Fail; this panel never logs the restore
        await wait_for(lambda: panel.extra.get("faults") == {"AC Fail"})
        await panel.read_power()
        assert panel.extra["faults"] == {"AC Fail"}
        fake.on_battery = False
        await panel.read_power()
        assert panel.extra["faults"] == set()
        assert [t for t, _d in events] == ["fault", "fault_cleared"]
        fake.on_battery = True  # e.g. after a restart, with no log entry at all
        await panel.read_power()
        assert panel.extra["faults"] == set()  # one reading can be a blip
        await panel.read_power()
        assert panel.extra["faults"] == {"AC Fail"}
    finally:
        await panel.stop()


async def test_mains_from_a_real_panels_readings(fake):
    """Readings from a Premier Elite 24 with its mains switched off: both
    currents read 0 mA on battery (13.1 V falling to 12.2 V), against 297 and
    18 mA at 13.63 V on mains. After a restart on battery, 13.07 V at 0 mA
    could be a panel that never reports current, so only a clearly low
    voltage counts; once current has been seen, 0 mA is enough."""
    mains, battery, battery_low = bytes([100, 99, 98, 33, 2]), bytes([100, 91, 92, 0, 0]), bytes([100, 79, 81, 0, 0])
    events = []
    fake.power_override = battery
    panel = await make_panel(fake, on_event=lambda t, d: events.append((t, d)))
    try:
        assert panel.extra["power"].panel_voltage == pytest.approx(13.07)
        assert not panel.extra.get("faults")
        fake.power_override = battery_low
        await panel.read_power()
        assert not panel.extra.get("faults")  # one reading can be a blip
        await panel.read_power()
        assert panel.extra["faults"] == {"AC Fail"}
        fake.power_override = mains
        await panel.read_power()
        power = panel.extra["power"]
        assert (power.panel_current, power.battery_current, power.panel_voltage) == (297, 18, pytest.approx(13.63))
        assert panel.extra["faults"] == set()
        fake.power_override = battery
        await panel.read_power()
        await panel.read_power()
        assert panel.extra["faults"] == {"AC Fail"}
        assert [t for t, _d in events] == ["fault", "fault_cleared", "fault"]
    finally:
        await panel.stop()


async def test_mains_off_logs_ac_fail_again_after_the_repeat_time(fake):
    """A real Premier Elite 24 logs AC Fail the moment the mains goes, and once
    more 5 min 1 s later (8 Oct and 2 Nov 2026). The simulated panel does the
    same; mains back before the repeat means no second entry."""
    from fake_connect_panel import run_command

    def ac_fails() -> int:
        return sum(1 for entry in fake.log.values() if entry[0] == 47 and entry[1] == 9)

    fake.ac_fail_repeat = 0.1
    run_command(fake, "mains off")
    assert ac_fails() == 1
    await wait_for(lambda: ac_fails() == 2)
    await asyncio.sleep(0.2)
    assert ac_fails() == 2  # one repeat only
    run_command(fake, "mains on")
    run_command(fake, "mains off")
    run_command(fake, "mains on")  # back before the repeat
    await asyncio.sleep(0.2)
    assert ac_fails() == 3  # only the new failure's own entry
    fake.ac_fail_repeat = 0
    run_command(fake, "mains off")
    await asyncio.sleep(0.2)
    assert ac_fails() == 4  # 0: never repeats


async def test_a_single_battery_reading_is_a_blip(fake):
    """Issue #18 and our own panel (12 Oct: 0 mA at 13.14 V with mains on,
    333 mA at 13.63 V 30 s later): one "on battery" reading between mains
    readings, or a garbled one, never shows mains off."""
    mains, blip, garbled = bytes([100, 99, 98, 33, 2]), bytes([100, 92, 92, 0, 0]), bytes([100, 0, 0, 0, 0])
    events = []
    fake.power_override = mains
    panel = await make_panel(fake, on_event=lambda t, d: events.append((t, d)))
    try:
        for reading in (blip, mains, blip, garbled, mains, garbled, garbled):
            fake.power_override = reading
            await panel.read_power()
        assert not panel.extra.get("faults")
        assert events == []
    finally:
        await panel.stop()


async def test_a_remote_psu_mains_failure_waits_for_its_own_restore(fake):
    """PSU AC Fail is a remote power supply losing its mains: the panel's own
    healthy readings say nothing about it, so only its restore clears it."""
    events = []
    panel = await make_panel(fake, on_event=lambda t, d: events.append((t, d)))
    try:
        fake.send_log(107, 9, 0, areas=0)  # PSU AC Fail
        await wait_for(lambda: panel.extra.get("faults") == {"PSU AC Fail"})
        await panel.read_power()  # the panel itself is on mains
        assert panel.extra["faults"] == {"PSU AC Fail"}
        fake.send_log(107, 10, 0, areas=0)  # the remote PSU's mains is back
        await wait_for(lambda: panel.extra.get("faults") == set())
        assert [t for t, _d in events] == ["fault", "fault_cleared"]
    finally:
        await panel.stop()


async def test_a_supervision_fault_names_its_zone(fake):
    """A wireless detector that stops answering raises Supervision Fault
    against its own zone, in `parameter`. Naming it is the point: told only
    "Supervision Fault", nobody can tell which detector to go and look at, and
    the fault stops the panel arming."""
    events = []
    panel = await make_panel(fake, on_event=lambda t, d: events.append((t, d)))
    try:
        fake.send_log(97, 3, 5)  # Supervision Fault, zone 5 (Landing)
        await wait_for(lambda: panel.extra.get("faults") == {"Supervision Fault: Landing"})
        fake.send_log(97, 4, 5)  # the detector answers again
        await wait_for(lambda: panel.extra.get("faults") == set())
        assert [(t, d["source"]) for t, d in events] == [
            ("fault", "Supervision Fault: Landing"),
            ("fault_cleared", "Supervision Fault: Landing"),
        ]
    finally:
        await panel.stop()


async def test_a_supervision_fault_on_an_unknown_zone_keeps_its_bare_name(fake):
    """A zone the driver doesn't know (nothing programmed against it) still
    raises the fault, without a name rather than not at all."""
    panel = await make_panel(fake)
    try:
        fake.send_log(97, 3, 200)
        await wait_for(lambda: panel.extra.get("faults") == {"Supervision Fault"})
        fake.send_log(97, 4, 200)
        await wait_for(lambda: panel.extra.get("faults") == set())
    finally:
        await panel.stop()


async def test_clock_drift_is_reported_when_not_syncing(fake):
    drifts = []
    fake.clock_offset = timedelta(days=-700)
    panel = await make_panel(fake, on_clock_drift=drifts.append)
    try:
        await wait_for(lambda: drifts)
        assert drifts[0] < -700 * 86400 + 120
    finally:
        await panel.stop()


async def test_auth_failure_stops_retrying(fake):
    calls = []
    info, zones, areas = await probe("127.0.0.1", fake.port, "1234")
    panel = ConnectPanel(
        "127.0.0.1",
        fake.port,
        "0000",
        {"night": 1},
        info,
        zones,
        areas,
        on_auth_failed=lambda: calls.append(1),
        timing=FAST,
        reconnect_min=0.05,
    )
    await panel.start()
    try:
        await wait_for(lambda: calls)
        await asyncio.sleep(0.2)
        assert calls == [1]
    finally:
        await panel.stop()


async def test_one_refused_login_is_tried_again(fake):
    """A panel that refuses a working code once (busy) mustn't make the user
    enter it again."""
    calls = []
    info, zones, areas = await probe("127.0.0.1", fake.port, "1234")
    fake.nak_next[P.CMD_LOGIN] = 1
    panel = ConnectPanel(
        "127.0.0.1",
        fake.port,
        "1234",
        {"night": 1},
        info,
        zones,
        areas,
        on_auth_failed=lambda: calls.append(1),
        timing=FAST,
        reconnect_min=0.05,
    )
    await panel.start()
    try:
        await wait_for(lambda: panel.connected)
        assert calls == []
    finally:
        await panel.stop()


async def test_clock_sync_uses_the_configured_time_zone(fake):
    tz = ZoneInfo("Europe/London")
    panel = await make_panel(fake, time_zone=tz)
    try:
        now = datetime.now(tz)
        # The panel's clock is the fake's local time; pretend it's 10 minutes out.
        fake.clock_offset = (now.replace(tzinfo=None) - datetime.now()) + timedelta(minutes=10)
        assert await panel.sync_clock(now) is True
        assert fake.clock_set_to == P.encode_date_time(now.year, now.month, now.day, now.hour, now.minute, now.second)
        fake.clock_offset = now.replace(tzinfo=None) - datetime.now()
        assert await panel.sync_clock(datetime.now(tz)) is False
    finally:
        await panel.stop()


def test_nice_names_keep_acronyms():
    from custom_components.texecom.panel import nice_name

    assert nice_name("HALL PIR") == "Hall PIR"
    assert nice_name("HOUSE") == "House"
    assert nice_name("Front Door") == "Front Door"  # already mixed case: left alone


async def test_user_names_are_read_and_their_codes_dropped(fake, caplog):
    caplog.set_level("DEBUG", logger="custom_components.texecom")
    panel = await make_panel(fake)
    try:
        assert await panel.async_read_user_names() == {1: "Master", 3: "Sam"}
        # Users 1-24 asked once, then 25 twice (a NAK may only mean "busy").
        asked = [args[0] for cmd, args in fake.commands if cmd == P.CMD_GET_USER]
        assert asked == [*range(1, 26), 25]
        diagnostics = await panel.async_diagnostics()
        for _name, code in FAKE_USERS.values():
            assert code not in caplog.text and code not in str(diagnostics)
        assert panel.connected
    finally:
        await panel.stop()


async def test_reading_user_names_when_not_connected(fake):
    panel = await make_panel(fake)
    await panel.stop()
    with pytest.raises(PanelError):
        await panel.async_read_user_names()


# ─── More than one area ────────────────────────────────────────────────────


@pytest.fixture
async def two_areas():
    """A panel like the first one reported from outside (issue #4): an Elite
    12 on V6.03, two areas. The Garage is in area 2, GARAGE."""
    from fake_connect_panel import TWO_AREAS, with_garage_area

    panel = FakeConnectPanel(zones=with_garage_area(FakeConnectPanel().zone_list), areas=TWO_AREAS)
    panel.ident = b"Elite 12     V6.03.02LS1"
    await panel.start()
    yield panel
    await panel.close()


async def test_a_panel_with_two_areas(two_areas, monkeypatch):
    """Each area is read, shown, armed and ready to arm on its own."""
    from custom_components.texecom.connect import panel as connect_panel

    monkeypatch.setattr(connect_panel, "READY_CHECK_DELAY", 0.05)
    fake = two_areas
    info, zones, areas = await probe("127.0.0.1", fake.port, "1234")
    assert (info.zones, info.firmware) == (12, "V6.03.02LS1")
    assert [(a.number, a.name) for a in areas] == [(1, "HOUSE"), (2, "GARAGE")]
    assert {z.name: z.areas for z in zones}["Garage"] == [2]
    panel = await make_panel(fake)
    try:
        assert panel.areas[1].ready and panel.areas[2].ready
        await panel.arm(2, "away")
        assert (P.CMD_ARM_AREA, bytes([0, 0b10])) in fake.commands
        await wait_for(lambda: panel.areas[2].state == ARMED_AWAY)
        assert panel.areas[1].state == DISARMED
        fake.set_zone(2, 1)  # the lounge (area 1) opens
        await wait_for(lambda: panel.areas[1].ready is False)
        assert panel.areas[2].ready is False  # armed: not "ready to arm"
        await panel.disarm(2)
        await wait_for(lambda: panel.areas[2].state == DISARMED)
        assert panel.areas[1].state == DISARMED
    finally:
        await panel.stop()


async def test_each_area_names_the_zone_that_set_its_own_alarm_off(two_areas):
    """Two alarms within a minute: each area names its own zone, and
    disarming one doesn't change what the other says."""
    fake = two_areas
    panel = await make_panel(fake)
    try:
        fake.set_area(3, area=1)
        fake.set_area(3, area=2)
        await wait_for(lambda: panel.areas[1].state == panel.areas[2].state == ARMED_AWAY)
        fake.set_area(5, area=1)
        fake.set_zone(1, 0x11)  # Hallway (the house)
        await wait_for(lambda: panel.areas[1].state == TRIGGERED and panel.areas[1].changed_by == "Hallway")
        fake.set_zone(4, 0x11)  # Garage (the garage) seen first...
        fake.set_area(5, area=2)  # ...then its alarm
        await wait_for(lambda: panel.areas[2].state == TRIGGERED)
        await asyncio.sleep(0.1)
        assert panel.areas[2].changed_by == "Garage"
        fake.set_area(0, area=2)  # the garage disarmed
        await wait_for(lambda: panel.areas[2].state == DISARMED)
        fake.set_area(5, area=1)  # the house says "in alarm" again
        await asyncio.sleep(0.1)
        assert panel.areas[1].changed_by == "Hallway"
    finally:
        await panel.stop()


async def test_who_armed_or_disarmed_is_worked_out_for_each_area(two_areas):
    """Home Assistant arming the house doesn't explain the garage arming at
    the same time (a fob, say); one keypad code disarming both names the
    user on both."""
    fake = two_areas
    fake.exit_delay = 1.0
    panel = await make_panel(fake)
    try:
        await panel.arm(1, "away")  # the house: an exit delay
        await wait_for(lambda: panel.areas[1].state == ARMING)
        fake.set_area(3, area=2)  # meanwhile the garage arms, by a fob
        await wait_for(lambda: panel.areas[2].state == ARMED_AWAY)
        assert panel.areas[2].changed_by is None
        await wait_for(lambda: panel.areas[1].state == ARMED_AWAY)
        assert panel.areas[1].changed_by == "Home Assistant"
        fake.send_user(3)  # a code at a keypad disarms both
        fake.set_area(0, area=1)
        fake.set_area(0, area=2)
        await wait_for(lambda: panel.areas[1].state == panel.areas[2].state == DISARMED)
        assert (panel.areas[1].changed_by, panel.areas[2].changed_by) == ("User 3", "User 3")
    finally:
        await panel.stop()


async def test_ready_to_arm_is_read_again_after_a_disarm(fake):
    """It used to wait for the next regular read (up to 30 s) or a zone
    change, so a disarm from the phone left "Not ready" showing."""
    panel = await make_panel(fake)
    try:
        fake.set_area(3)
        await wait_for(lambda: panel.areas[1].state == ARMED_AWAY)
        await panel.refresh_areas()
        assert panel.areas[1].ready is False  # armed
        fake.set_area(0)  # disarmed, and nothing else happens
        await wait_for(lambda: panel.areas[1].ready is True, timeout=2)
    finally:
        await panel.stop()


async def test_a_short_keypad_message_is_read_soon_after_what_caused_it(fake, monkeypatch):
    """ "Area arm fail" shows for a few seconds: the 30 s read missed it. The
    keypad is read a moment after the panel reports something it may show,
    but not after zone changes."""
    from fake_connect_panel import run_command

    from custom_components.texecom.connect import panel as connect_panel

    monkeypatch.setattr(connect_panel, "DISPLAY_SOON_DELAY", 0.05)
    monkeypatch.setattr(connect_panel, "DISPLAY_SOON_EVERY", 0.2)
    panel = await make_panel(fake)
    try:
        run_command(fake, "display Area arm fail")
        run_command(fake, "armfail 3")
        await wait_for(lambda: panel.extra["display"] == "Area arm fail", timeout=2)
        await asyncio.sleep(0.3)
        run_command(fake, "display Area in Entry > A.")
        run_command(fake, "area entry")
        await wait_for(lambda: panel.extra["display"] == "Area in Entry > A.", timeout=2)
        await asyncio.sleep(0.3)
        reads = sum(cmd == P.CMD_GET_LCD_DISPLAY for cmd, _args in fake.commands)
        run_command(fake, "zone 2 open")
        await asyncio.sleep(0.3)
        assert sum(cmd == P.CMD_GET_LCD_DISPLAY for cmd, _args in fake.commands) == reads
    finally:
        await panel.stop()


async def test_a_drop_after_an_alarm_says_why(fake, caplog):
    """The SmartCom closes the session to report an alarm: the log says so,
    so a missing connection afterwards isn't a mystery."""
    from fake_connect_panel import run_command

    caplog.set_level("INFO", logger="custom_components.texecom")
    run_command(fake, "busy 0.3")
    fake.report_after = 0.05
    panel = await make_panel(fake)
    try:
        fake.drop_all()  # a drop with no alarm: nothing said
        await wait_for(lambda: not panel.connected)
        await wait_for(lambda: panel.connected)
        assert "to report it" not in caplog.text
        run_command(fake, "area alarm")
        await wait_for(lambda: panel.areas[1].state == TRIGGERED)
        run_command(fake, "area off")
        await wait_for(lambda: not panel.connected)
        assert "closed the connection after the alarm, probably to report it" in caplog.text
        await wait_for(lambda: panel.connected, timeout=5)
    finally:
        await panel.stop()


async def test_diagnostics_keep_the_recent_messages_and_the_unrecognised_ones(fake):
    # For panels, modules and devices we haven't seen: the user shares one file.
    panel = await make_panel(fake)
    try:
        fake.set_area(3)
        fake.send_log(250, 1, 7)  # a log type nobody has named
        fake.send_log(250, 1, 8)
        fake.send(bytes([9, 1, 2, 3]))  # a message kind nobody knows
        await wait_for(lambda: len(panel.capture.unrecognised) == 2)
        diagnostics = await panel.async_diagnostics()
        recent = [m["read"] for m in diagnostics["recent_messages"]]
        assert "area: area 1, state_code 3, state armed" in recent
        assert diagnostics["recent_messages"][-1]["raw"] == "09 01 02 03"
        unrecognised = diagnostics["unrecognised_messages"]
        assert unrecognised["log type 250, group 1"]["count"] == 2
        assert unrecognised["log type 250, group 1"]["first"]["read"].startswith("log: unknown (250)")
        assert unrecognised["unknown message 09"]["count"] == 1
        # Every kind of message, known or not, with a count and its first and last.
        kinds = diagnostics["message_kinds"]
        assert kinds["area state 3"]["count"] == 1
        assert kinds["log type 250, group 1"]["count"] == 2
        assert kinds["log type 250, group 1"]["first"] != kinds["log type 250, group 1"]["last"]
        # It keeps only so many messages, but a rare kind stays listed after it has scrolled out.
        for _ in range(capture.RECENT + 50):
            panel.capture.add(P.decode_message(bytes([P.MSG_ZONE, 1, 0])))
        assert len(panel.capture.recent) == capture.RECENT
        assert all(m["read"].startswith("zone") for m in panel.capture.recent)
        diagnostics = await panel.async_diagnostics()
        assert diagnostics["message_kinds"]["unknown message 09"]["count"] == 1
        assert diagnostics["message_kinds"]["zone bits 00"]["count"] >= capture.RECENT + 50
    finally:
        await panel.stop()


def test_the_capture_keeps_millisecond_times():
    # Replays need real timings: a part arm's two messages come 1 ms apart.
    recorded = capture.Capture()
    recorded.add(P.decode_message(bytes([P.MSG_ZONE, 1, 0])))
    assert datetime.fromisoformat(recorded.recent[0]["at"]).microsecond % 1000 == 0
    assert len(recorded.recent[0]["at"]) == len("2026-11-02 14:05:04.609")


SHARED = sorted((Path(__file__).parent / "diagnostics").glob("*.json"))


@pytest.mark.parametrize("path", SHARED, ids=[p.stem for p in SHARED])
async def test_a_shared_diagnostics_file_replays_to_the_same_picture(path):
    # Each diagnostics file in tests/diagnostics (shared by a user, made anonymous)
    # becomes a simulated panel: same zones and areas, and the same messages sent again.
    shared = load_diagnostics(path)
    fake = FakeConnectPanel.from_diagnostics(shared)
    await fake.start()
    panel = await make_panel(fake)
    try:
        assert (panel.info.zones, panel.info.firmware) == (shared["info"]["zones"], shared["info"]["firmware"])
        assert [(z.number, z.name, z.panel_type, z.areas) for z in panel.zones.values()] == [
            (z["number"], z["name"], z["panel_type"], z["areas"]) for z in shared["zones"]
        ]
        assert {a.number: a.name for a in panel.areas.values()} == {a["number"]: a["name"] for a in shared["areas"]}
        sent = await fake.replay(speed=0)
        await wait_for(lambda: len(panel.capture.recent) >= sent)
        assert [m["raw"] for m in list(panel.capture.recent)[-sent:]] == [m["raw"] for m in shared["recent_messages"]]
        await asyncio.sleep(0.2)
        assert {z.number: z.state for z in panel.zones.values()} == {z["number"]: z["state"] for z in shared["zones"]}
        assert {a.number: a.state for a in panel.areas.values()} == {a["number"]: a["state"] for a in shared["areas"]}
    finally:
        await panel.stop()
        await fake.close()


RECORDED = [p for p in SHARED if p.stem.startswith("real-")]


@pytest.mark.parametrize("path", RECORDED, ids=[p.stem for p in RECORDED])
async def test_a_recorded_session_on_a_real_panel_goes_the_same_way(path):
    # Each real-*.json is one step of a session on a real Elite 24, with millisecond
    # times: sent through the driver, it must give the states Home Assistant really
    # went through and the same events. Commands sent during the step go in "commands".
    shared = load_diagnostics(path)
    expect = shared["expect"]
    fake = FakeConnectPanel.from_diagnostics(shared)
    fake.area_states[1] = 0
    fake.zone_state = dict.fromkeys(fake.zone_state, 0)
    fake.scripted = True
    await fake.start()
    events: list[str] = []

    def on_event(kind: str, data: dict) -> None:
        about = data.get("source") or data.get("zone_name") or data.get("user")
        events.append(f"{kind} {about}")

    panel = await make_panel(fake, on_event=on_event)
    states = [panel.areas[1].state]

    def note() -> None:
        if panel.areas[1].state != states[-1]:
            states.append(panel.areas[1].state)

    async def received(count: int) -> None:
        await wait_for(lambda: len(panel.capture.recent) >= count)

    panel.add_listener(note)
    try:
        start = 0
        for index, mode in sorted((int(i), m) for i, m in expect.get("commands", {}).items()):
            await fake.replay(shared["recent_messages"][start:index], speed=0)
            await received(index)
            await panel.arm(1, mode)
            start = index
        await received(start + await fake.replay(shared["recent_messages"][start:], speed=0))
        await asyncio.sleep(0.1)
        assert states[1:] == expect["area_states"]
        assert events == expect["events"]
    finally:
        await panel.stop()
        await fake.close()


@pytest.mark.parametrize("path", RECORDED, ids=[p.stem for p in RECORDED])
async def test_a_recorded_session_answers_readings_as_the_real_panel_did(path):
    # A real-*.json also holds "recent_reads": what the real panel answered when asked for
    # area flags and power. After the replay the simulated panel answers the same, so the
    # driver reads what Home Assistant really read then.
    shared = load_diagnostics(path)
    reads = shared["recent_reads"]
    flags = [r for r in reads if r["read"] == "area_flags"]
    power = [r for r in reads if r["read"] == "power"]
    assert flags
    fake = FakeConnectPanel.from_diagnostics(shared)
    fake.area_states[1] = 0
    fake.zone_state = dict.fromkeys(fake.zone_state, 0)
    fake.scripted = True
    await fake.start()
    panel = await make_panel(fake)
    try:
        sent = await fake.replay(speed=0)
        await wait_for(lambda: len(panel.capture.recent) >= sent)
        await asyncio.sleep(0.1)
        await panel.refresh_areas()
        assert P.area_flags_set(panel.client.last_area_flags, 1, panel.panel_zones) == sorted(flags[-1]["flags"])
        if power:
            await panel.read_power()
            assert panel.extra["power"] == P.decode_system_power(bytes.fromhex(power[-1]["raw"]))
    finally:
        await panel.stop()
        await fake.close()


async def test_a_replay_in_parts_answers_each_reading_once_its_time_comes():
    fake = FakeConnectPanel()
    fake.recorded = [
        {"at": "2026-11-02 10:00:00.000", "raw": "01 01 00"},
        {"at": "2026-11-02 10:00:10.000", "raw": "01 01 00"},
    ]
    fake.recorded_reads = [
        {"at": "2026-11-02 09:59:59.000", "read": "area_flags", "area": 1, "flags": [16, 25]},
        {"at": "2026-11-02 10:00:05.000", "read": "power", "raw": "b0a4a60000"},
        {"at": "2026-11-02 10:00:10.000", "read": "area_flags", "area": 1, "flags": [29]},
    ]
    await fake.replay(fake.recorded[:1], speed=0)
    assert fake.flags_override == {1: {16, 25}}
    assert fake.power_override is None  # its time hasn't come
    await fake.replay(fake.recorded[1:], speed=0)
    assert fake.power_override == bytes.fromhex("b0a4a60000")
    assert fake.flags_override == {1: {29}}


@pytest.mark.parametrize(
    ("log_type", "how"),
    [(59, "engineer programming at a keypad"), (54, "a Wintex session ending"), (100, "Wintex writing settings")],
)
async def test_zones_are_read_again_after_the_panel_is_reprogrammed(fake, log_type, how, monkeypatch):
    # After any of these, a zone may have a new name, type or area: read them again.
    from custom_components.texecom.connect import events

    monkeypatch.setattr(events, "REDISCOVER_DELAY", 0.05)
    panel = await make_panel(fake)
    changed = []
    panel.on_layout_changed = lambda info, zones, areas: changed.append(zones)
    try:
        fake.zone_list = [(4, "Garage", 3, 2) if z[0] == 4 else z for z in fake.zone_list]
        fake.area_names[2] = "GARAGE"
        fake.area_states[2], fake.part_arms[2] = 0, None
        fake.send_log(log_type, 9, 3, areas=1)  # e.g. Download End, over Com Port 3
        if log_type == 100:
            fake.send_log(log_type, 9, 1, areas=1)  # one per write: read once, after the last
        await wait_for(lambda: changed)
        assert next(z for z in changed[0] if z.number == 4).areas == [2], how
        await asyncio.sleep(0.2)
        assert len(changed) == 1
    finally:
        await panel.stop()


async def test_a_wintex_session_reads_the_zones_once(fake, monkeypatch):
    """Wintex writes settings (Site Data Changed), then ends (Download End):
    one read of the zones covers both, not one for each."""
    from custom_components.texecom.connect import events

    monkeypatch.setattr(events, "REDISCOVER_DELAY", 0.05)
    panel = await make_panel(fake)
    try:
        before = sum(cmd == P.CMD_GET_PANEL_IDENTIFICATION for cmd, _args in fake.commands)
        fake.send_log(100, 9, 1, areas=1)  # Site Data Changed
        fake.send_log(54, 9, 3, areas=1)  # Download End
        await asyncio.sleep(0.5)
        assert sum(cmd == P.CMD_GET_PANEL_IDENTIFICATION for cmd, _args in fake.commands) == before + 1
    finally:
        await panel.stop()


async def test_a_refused_zone_read_never_drops_a_zone(fake, monkeypatch):
    # A busy panel (Wintex connected) can refuse a read. During a re-read that must
    # not look like a zone taken out of use: give up, and try again after reconnecting.
    from custom_components.texecom.connect import events

    monkeypatch.setattr(events, "REDISCOVER_DELAY", 0.05)
    panel = await make_panel(fake)
    changed = []
    panel.on_layout_changed = lambda info, zones, areas: changed.append(zones)
    try:
        fake.zone_list = [(4, "Garage", 3, 2) if z[0] == 4 else z for z in fake.zone_list]
        fake.area_names[2] = "GARAGE"
        fake.area_states[2], fake.part_arms[2] = 0, None
        fake.nak_next[P.CMD_GET_ZONE_DETAILS] = 1  # zone 1 refused
        fake.send_log(100, 9, 1)  # Site Data Changed
        await wait_for(lambda: panel._rediscover_pending)
        assert changed == []
        fake.drop_all()  # the next login reads them again
        await wait_for(lambda: changed, timeout=5)
        assert [(z.number, z.areas) for z in changed[0]] == [(1, [1]), (2, [1]), (3, [1]), (4, [2]), (5, [1])]
        assert not panel._rediscover_pending
    finally:
        await panel.stop()


async def test_a_timer_from_the_last_session_waits_for_the_next_login(fake, monkeypatch):
    """A re-read of the zones set for 5 s after Site Data Changed (or another
    timer) can come due during the next session's wait before its login. It
    mustn't be sent before the login: a panel that ignores it would hold the
    session up for ~17 s. It's read once logged in instead."""
    from custom_components.texecom.connect import events

    monkeypatch.setattr(events, "REDISCOVER_DELAY", 0.2)
    panel = await make_panel(fake, timing=Timing(command_timeout=0.3, command_attempts=2, login_delay=0.5))
    try:
        fake.send_log(100, 9, 1)  # Site Data Changed: the zones are read again in 0.2 s
        await wait_for(lambda: panel._rediscover_handle is not None)
        start = len(fake.commands)
        fake.drop_all()  # the next session waits 0.5 s to log in: the timer comes due meanwhile
        await wait_for(lambda: len(fake.commands) > start)
        assert fake.commands[start][0] == P.CMD_LOGIN
        await wait_for(lambda: any(cmd == P.CMD_GET_ZONE_DETAILS for cmd, _args in fake.commands[start:]))
    finally:
        await panel.stop()


# ─── Catching up from the event log after a drop ────────────────────────────


async def drop_for(fake: FakeConnectPanel, panel: ConnectPanel, seconds: float) -> None:
    """The panel hangs up and turns logins away for a while (as a SmartCom
    reporting an alarm does, for about 2 minutes)."""
    fake.busy_until = asyncio.get_running_loop().time() + seconds
    fake.drop_all()
    await wait_for(lambda: not panel.connected and not fake.writers)


async def test_tampers_and_faults_ending_while_disconnected_are_caught_up(fake):
    """What the panel logged while the session was down (e.g. the ~2 minutes
    a SmartCom takes to report an alarm) is read from its event log after the
    login: a tamper closed or a fault ended meanwhile no longer stays on."""
    events: list[tuple[str, dict]] = []
    panel = await make_panel(fake, on_event=lambda t, d: events.append((t, d)))
    try:
        fake.open_tamper(62)  # Auxiliary Tamper
        fake.send_log(48, 9, 0, areas=0)  # Low Battery
        await wait_for(lambda: "Auxiliary Tamper" in panel.extra.get("tampers", ()))
        await wait_for(lambda: "Low Battery" in panel.extra.get("faults", ()))
        await drop_for(fake, panel, 0.3)
        fake.send_log(62, 12, 0, areas=0)  # the cover closed again...
        fake.send_log(48, 10, 0, areas=0)  # ...and the battery recovered, while no one was connected
        await wait_for(lambda: panel.connected)
        await wait_for(lambda: "Auxiliary Tamper" not in panel.extra.get("tampers", ()))
        assert "Low Battery" not in panel.extra.get("faults", ())
        cleared = [d["source"] for t, d in events if t in ("tamper_cleared", "fault_cleared")]
        assert cleared == ["Auxiliary Tamper", "Low Battery"]
    finally:
        await panel.stop()


async def test_the_catch_up_repeats_nothing_seen_live_or_from_before_home_assistant_started(fake):
    """Only what was missed: not the log's history at the first login, not
    what came live, and not momentary events (a zone alarm or a failed arm
    reported late would look like a new one; the area states read at the
    login already show where things are)."""
    fake.send_log(47, 9, 0, areas=0)  # an AC Fail from long ago, before Home Assistant started
    events: list[tuple[str, dict]] = []
    panel = await make_panel(fake, on_event=lambda t, d: events.append((t, d)))
    try:
        assert "AC Fail" not in panel.extra.get("faults", ())
        fake.open_tamper(60)  # the lid, opened and closed while connected
        fake.send_log(60, 12, 0, areas=0)
        await wait_for(lambda: len(events) == 2)
        await drop_for(fake, panel, 0.3)
        fake.send_log(3, 3, 2)  # a zone alarm logged again once reported, during the drop
        fake.send_log(85, 0, 5)  # a failed arm at the keypad
        await wait_for(lambda: panel.connected)
        await asyncio.sleep(0.3)
        assert [t for t, _d in events] == ["tamper", "tamper_cleared"]
        assert "AC Fail" not in panel.extra.get("faults", ())
    finally:
        await panel.stop()


async def test_settings_changed_while_disconnected_are_read_after_the_login(fake):
    panel = await make_panel(fake)
    changed = []
    panel.on_layout_changed = lambda info, zones, areas: changed.append(zones)
    try:
        await drop_for(fake, panel, 0.3)
        fake.zone_list = [(4, "Garage", 3, 2) if z[0] == 4 else z for z in fake.zone_list]
        fake.area_names[2] = "GARAGE"
        fake.area_states[2], fake.part_arms[2] = 0, None
        fake.send_log(100, 9, 1)  # Site Data Changed, by Wintex
        fake.send_log(100, 9, 1)
        await wait_for(lambda: changed, timeout=5)
        assert next(z for z in changed[0] if z.number == 4).areas == [2]
        await asyncio.sleep(0.3)
        assert len(changed) == 1
    finally:
        await panel.stop()


async def test_a_panel_that_doesnt_answer_for_its_log_isnt_asked_again(fake):
    """One that refuses is asked again next time (it may have been busy for
    a moment); one that doesn't answer at all holds up each login (~7 s)."""
    fake.stored_log = False  # refuses
    panel = await make_panel(fake)
    try:
        fake.ignore_next[P.CMD_GET_LOG_POINTER] = 99  # from now on, no answer
        for _ in range(2):
            await drop_for(fake, panel, 0.1)
            await wait_for(lambda: panel.connected)
        # 1 refused, then 2 tries unanswered, then not asked
        assert sum(cmd == P.CMD_GET_LOG_POINTER for cmd, _args in fake.commands) == 3
    finally:
        await panel.stop()


async def test_the_catch_up_reads_across_the_end_of_the_log_and_only_the_latest_entries(fake, monkeypatch):
    from custom_components.texecom.connect import events as events_module

    monkeypatch.setattr(events_module, "MAX_LOG_CATCH_UP", 6)
    fake.log_pointer = 495  # near the end of an Elite 24's 500-entry ring
    panel = await make_panel(fake)
    try:
        fake.open_tamper(62)  # entry 495
        await wait_for(lambda: "Auxiliary Tamper" in panel.extra.get("tampers", ()))
        await drop_for(fake, panel, 0.3)
        fake.send_log(60, 11, 0, areas=0)  # 496, the lid opened: before the last 6, so not read
        for _ in range(4):
            fake.send_log(113, 9, 1)  # 497-499 and 0: Remote Command
        fake.send_log(62, 12, 0, areas=0)  # 1
        fake.send_log(113, 9, 1)  # 2
        await wait_for(lambda: panel.connected)
        await wait_for(lambda: "Auxiliary Tamper" not in panel.extra.get("tampers", ()))
        assert "Panel Box Tamper" not in panel.extra.get("tampers", ())
        reads = [args for cmd, args in fake.commands if cmd == P.CMD_GET_LOG_EVENTS]
        assert reads == [P.encode_get_log_events(497, 3), P.encode_get_log_events(0, 3)]
    finally:
        await panel.stop()


# ─── Zones that stop an Away arm (OI-36) ───────────────────────────────────


class _BarePanel(TexecomPanel):
    """The shared model with nothing connected, to test its own logic."""

    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    async def arm(self, area: int, mode: str) -> None: ...

    async def disarm(self, area: int) -> None: ...


def _set_clock(monkeypatch, clock: list[float]) -> None:
    """Makes the shared model read its time from clock[0] (and nothing else's)."""
    monkeypatch.setattr(panel_model, "time", SimpleNamespace(monotonic=lambda: clock[0]))


def _guard_panel(monkeypatch, zones: list[PanelZone]) -> tuple[_BarePanel, list[float]]:
    """A panel with these zones and a clock the test moves (monotonic seconds)."""
    clock = [1000.0]
    _set_clock(monkeypatch, clock)
    panel = _BarePanel({})
    panel.zones = {z.number: z for z in zones}
    return panel, clock


def _names(zones: list[PanelZone]) -> list[str]:
    return [z.name for z in zones]


def test_an_active_guard_zone_stops_an_away_arm(monkeypatch):
    panel, _ = _guard_panel(monkeypatch, [PanelZone(1, "Lounge", GUARD, [1])])
    assert panel.zones_stopping_away(1) == []  # nothing received yet: not known
    panel.set_zone(1, "active")
    assert _names(panel.zones_stopping_away(1)) == ["Lounge"]


@pytest.mark.parametrize("zone_type", [1, 2, 4, 14])  # Entry/Exit 1 and 2, Guard Access, Exit Terminator
def test_zones_on_the_way_out_do_not_stop_an_away_arm(monkeypatch, zone_type):
    panel, _ = _guard_panel(monkeypatch, [PanelZone(1, "Door", zone_type, [1])])
    panel.set_zone(1, "active")
    assert panel.zones_stopping_away(1) == []


def test_only_guard_zones_in_the_area_being_armed_stop_it(monkeypatch):
    panel, _ = _guard_panel(
        monkeypatch,
        [PanelZone(1, "Lounge", GUARD, [1]), PanelZone(2, "Garage", GUARD, [2]), PanelZone(3, "Shared", GUARD, [1, 2])],
    )
    for number in (1, 2, 3):
        panel.set_zone(number, "active")
    assert _names(panel.zones_stopping_away(1)) == ["Lounge", "Shared"]
    assert _names(panel.zones_stopping_away(2)) == ["Garage", "Shared"]
    assert panel.zones_stopping_away(3) == []


def test_bypassed_unknown_and_untyped_zones_do_not_stop_an_away_arm(monkeypatch):
    panel, _ = _guard_panel(
        monkeypatch,
        [PanelZone(1, "Bypassed", GUARD, [1]), PanelZone(2, "Unknown", GUARD, [1]), PanelZone(3, "Untyped", None, [1])],
    )
    panel.set_zone(1, "active", bypassed=True)
    panel.zones[2].state = "active"  # a state that was never received (known stays False)
    panel.set_zone(3, "active")
    assert panel.zones_stopping_away(1) == []


def test_a_zone_that_was_active_a_moment_ago_still_stops_an_away_arm(monkeypatch):
    panel, clock = _guard_panel(monkeypatch, [PanelZone(1, "Lounge", GUARD, [1])])
    panel.set_zone(1, "active")
    clock[0] += 8
    panel.set_zone(1, "secure")  # secure at 8 s
    clock[0] += 2
    assert _names(panel.zones_stopping_away(1)) == ["Lounge"]  # 2 s ago
    clock[0] += 8
    assert panel.zones_stopping_away(1) == []  # 10 s ago
    assert _names(panel.zones_stopping_away(1, now=clock[0] - 8)) == ["Lounge"]  # asked about an earlier moment


def test_the_recording_of_someone_moving_in_the_lounge_is_caught(monkeypatch):
    """In the 2 Nov 2026 recording the Lounge PIR flips active/secure about every
    second while someone moves. A single reading at a *secure* message looks
    quiet; the 5 s look-back still catches a PIR cycling like this. (The
    recording starts after the arm was pressed, so this doesn't claim that
    arm would have been refused.)"""
    recording = load_diagnostics(Path(__file__).parent / "diagnostics" / "real-elite24-armed-with-someone-moving.json")
    panel = _BarePanel({})
    panel.zones = {
        z["number"]: PanelZone(z["number"], z["name"], z["panel_type"], z["areas"]) for z in recording["zones"]
    }
    clock = [0.0]
    _set_clock(monkeypatch, clock)
    start = datetime.fromisoformat(recording["recent_messages"][0]["at"])
    lounge = []
    for message in recording["recent_messages"]:
        if message["raw"].split()[:2] != ["01", "02"]:
            continue
        clock[0] = (datetime.fromisoformat(message["at"]) - start).total_seconds()
        raw = int(message["raw"].split()[2], 16)
        if clock[0] > 9:  # the alarm began after this
            break
        panel.set_zone(2, "active" if raw & 1 else "secure")
        lounge.append((clock[0], panel.zones[2].state))
    assert [state for _, state in lounge] == ["secure", "active", "secure", "active", "secure"]
    assert not panel.zones[2].active  # a single reading at the last message says "secure"...
    assert _names(panel.zones_stopping_away(1, now=clock[0] + 0.05)) == ["Lounge"]  # ...the look-back does not
    assert panel.zones_stopping_away(1, now=clock[0] + 6) == []  # someone who left a while ago doesn't block
