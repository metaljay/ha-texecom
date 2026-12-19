"""Fake Texecom Connect panel (Premier Elite 24, one area or more) for tests and demos.

    python3 tests/fake_connect_panel.py [port] [--demo] [--two-areas] [--clock-reset] [--commands]
                                        [--from DIAGNOSTICS.json]

--demo uses friendlier zone names (for screenshots) and wanders a few zones
between active and secure. --two-areas puts the Garage in a second area,
GARAGE. --clock-reset starts its clock at 31 Oct 2023. --commands reads
commands from standard input (see COMMANDS below), so a test Home Assistant
can be shown tampers, mains failures, keypad users and alarms.
--from becomes the panel in a diagnostics file someone shared (its model,
firmware, zones, areas and their states); the command "replay" then sends
the messages that panel sent, in order.
"""

from __future__ import annotations

import asyncio
import json
import random
import struct
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _paths  # noqa: E402,F401  (makes custom_components.texecom.* importable without HA)

from custom_components.texecom.connect import protocol as P  # noqa: E402

TEST_ZONES = [
    (1, "Hallway", 1),
    (2, "Lounge", 3),
    (3, "Kitchen", 3),
    (4, "Garage", 3),
    (5, "Landing", 3),
]
DEMO_ZONES = [
    (1, "Front Door", 1),
    (2, "Hallway", 1),
    (3, "Lounge", 3),
    (4, "Kitchen", 3),
    (5, "Patio Door", 4),
    (6, "Garage", 3),
    (7, "Landing", 3),
    (8, "Smoke Detector", 9),
]


TWO_AREAS = {1: "HOUSE", 2: "GARAGE"}


def with_garage_area(zones: list[tuple]) -> list[tuple]:
    """The zones with the Garage in area 2 (zone entries: number, name, type,
    and optionally an area bitmap; area 1 when left out)."""
    return [(z[0], z[1], z[2], 2 if z[1] == "Garage" else 1) for z in zones]


def zone_areas(zone: tuple) -> int:
    return zone[3] if len(zone) > 3 else 1


def load_diagnostics(path: str | Path) -> dict:
    """The "panel" part of a diagnostics file (Home Assistant's download puts
    the integration's report under "data")."""
    report = json.loads(Path(path).read_text(encoding="utf-8"))
    return report.get("data", report)["panel"]


# Home Assistant's area states, as the panel's (index into P.AREA_STATES)
AREA_STATE_INDEX = {
    "disarmed": 0,
    "arming": 1,
    "pending": 2,
    "armed_away": 3,
    "armed_home": 4,
    "armed_night": 4,
    "triggered": 5,
}


def area_bitmap(areas: list[int]) -> int:
    return sum(1 << (a - 1) for a in areas) or 1


USER_COUNT = 24
FAKE_USERS = {1: ("Master", "975319"), 3: ("Sam", "864208")}


def user_record(name: str, code: str) -> bytes:
    """A GET_USER reply shaped like a Premier Elite 24's (23 bytes): the name,
    then the code as BCD padded with F (all F when there's none), then the
    user's settings (zeros here)."""
    digits = [int(c) for c in code] + [0xF] * (6 - len(code))
    bcd = bytes(digits[i] << 4 | digits[i + 1] for i in range(0, 6, 2))
    return name.encode("latin1").ljust(8)[:8] + bcd + bytes(12)


class FakeConnectPanel:
    def __init__(
        self,
        udl: str = "1234",
        zones=None,
        area_name: str = "HOUSE",
        exit_delay: float = 0.05,
        areas: dict[int, str] | None = None,
    ) -> None:
        self.udl = udl
        self.zone_list = zones or TEST_ZONES
        self.area_names = areas or {1: area_name}
        self.exit_delay = exit_delay
        self.zone_state = {z[0]: 0 for z in self.zone_list}
        self.area_states = dict.fromkeys(self.area_names, 0)  # area -> index into P.AREA_STATES
        self.part_arms: dict[int, int | None] = dict.fromkeys(self.area_names)
        self.ident = b"Elite 24     V6.05.03LS1"
        self.commands: list[tuple[int, bytes]] = []
        self.writers: set[asyncio.StreamWriter] = set()
        self.msg_seq = 0
        self.nak_next: dict[int, int] = {}
        self.ignore_next: dict[int, int] = {}
        self.clock_offset = timedelta()
        self.clock_set_to: bytes | None = None
        self.server: asyncio.base_events.Server | None = None
        self.port = 0
        self._exit_timers: dict[int, asyncio.TimerHandle] = {}
        self.on_battery = False
        self.connections = 0  # TCP connections accepted (a SmartCom counts these, logged in or not)
        self.power_override: bytes | None = None  # raw GET_SYSTEM_POWER reply
        # A real panel logs AC Fail again 5 min 1 s after the first (8 Oct and 2 Nov 2026): once.
        self.ac_fail_repeat = 301.0  # seconds; 0: never
        self._ac_fail_timer: asyncio.TimerHandle | None = None
        self.clock_raw: bytes | None = None  # raw GET_DATE_TIME reply (e.g. an impossible date)
        self.system_flags = bytes(8)  # GET_SYSTEM_FLAGS reply (its meaning isn't mapped yet)
        self.ready: bool | None = None  # area flag 16; None: ready while disarmed with no zone open
        # Area flags 44 Internal Alarm and 62 Speaker Mimic: the internal sounder going off, as for a
        # tamper while disarmed (seen on a real panel); a code at the keypad silences it.
        self.internal_alarm = False
        # A real panel kept Part Arming set while armed with a part arm that
        # has nothing programmed (Premier Elite 24, V6.05.03, 14 Oct 2026).
        self.sticky_part_arming = False
        # Area flag 0 (Alarm) left set after an alarm is disarmed, through
        # later arms and disarms, until a code is entered at a keypad (the
        # "code" command): alarm memory, as on an Elite 48 (V4.02.01) and an
        # Elite 88 (V6.06.03, #63, #67). The owner's Elite 24 never set flag 0.
        self.alarm_memory = False
        self._alarm_memory_areas: set[int] = set()
        self._armed_alarms: set[int] = set()  # alarms in areas that were set (Armed, 21, stays set)
        # While an alarm sounds, flag 0 clear and the sounder flags set
        # instead, as on an Elite 48 (V4.02.01) (#64).
        self.sounder_flags = False
        # After "part armed" (4), V6 panels send 5 + the part arm (6, 7 or 8); a V5.02 panel didn't.
        self.part_armed_states = True
        self.display: str | None = None  # the keypad's text; None: "Premier Elite" and the time
        # A SmartCom reports an alarm itself: about 1.5 s after the disarm that follows it, it hangs
        # up, and turns logins away for about 2 minutes (seen on a real panel). 0: never.
        self.busy_after_alarm = 0.0  # seconds logins are turned away
        self.report_after = 1.5  # seconds from the disarm to hanging up
        self.busy_until = 0.0  # loop time
        # The area flags can lag an area message: a real panel's flags still showed Full Armed
        # 0.35 s after it announced a disarm. For this many seconds after a change, the flags
        # show the state before it. 0: never.
        self.flags_lag = 0.0
        self._flags_before: dict[int, tuple[int, int | None, float]] = {}  # area -> state, part arm, until
        # GET_USER: {number: (name, code)} for users 1-24; the others are empty.
        # The codes are fakes, used to check that Home Assistant never keeps or logs one.
        self.users: dict[int, tuple[str, str]] = dict(FAKE_USERS)
        self.recorded: list[dict] = []  # messages from a diagnostics file, for replay()
        # What the real panel answered to readings while it was recorded (a diagnostics file's
        # "recent_reads": {"at", "read": "area_flags", "area", "flags"} or {"at", "read": "power",
        # "raw"}); replay() makes the panel answer the same from each time on.
        self.recorded_reads: list[dict] = []
        self.flags_override: dict[int, set[int]] = {}  # area -> flag numbers, in place of the model
        self._replayed_to: datetime | None = None
        # The stored event log: a ring (500 entries on an Elite 24) that send_log writes to whether
        # or not anyone is connected, read with GET_LOG_POINTER and GET_LOG_EVENTS. stored_log
        # False: a panel that refuses both.
        self.log: dict[int, bytes] = {}
        self.log_pointer = 0
        self.stored_log = True
        self.tasks: set[asyncio.Task] = set()  # replays running (asyncio holds tasks weakly)
        # A recorded scenario brings the panel's own answers: arm and disarm commands are only acknowledged.
        self.scripted = False

    @classmethod
    def from_diagnostics(cls, panel: dict, **kwargs) -> FakeConnectPanel:
        """The panel a diagnostics file describes (see load_diagnostics): its
        identity, zones (name, type, areas) and areas, with the states they
        were in when the file was downloaded."""
        zones = [(z["number"], z["name"], z["panel_type"] or 0, area_bitmap(z["areas"])) for z in panel["zones"]]
        fake = cls(zones=zones, areas={a["number"]: a["name"] for a in panel["areas"]}, **kwargs)
        info = panel["info"]
        fake.ident = f"Elite {info['zones']} {info['firmware']}".encode("latin1")
        for z in panel["zones"]:
            fake.zone_state[z["number"]] = P.ZONE_STATES.index(z["state"])
        for a in panel["areas"]:
            fake.area_states[a["number"]] = AREA_STATE_INDEX.get(a["state"], 0)
            fake.part_arms[a["number"]] = a.get("part_arm")
        fake.recorded = panel.get("recent_messages", [])
        fake.recorded_reads = panel.get("recent_reads", [])
        return fake

    async def replay(self, messages: list[dict] | None = None, speed: float = 1, longest: float = 5) -> int:
        """Sends recorded messages (a diagnostics file's "recent_messages")
        again, with their original gaps divided by speed (0: all at once) and
        no gap longer than longest seconds. Returns how many were sent."""
        if messages is None:
            messages, self._replayed_to = self.recorded, None
        # The panel's answers to readings join the messages on one timeline: from its time on,
        # each reading is answered as the real panel answered it. A reading belongs to the
        # first replay that reaches its time.
        timeline = [(datetime.fromisoformat(m["at"]), 1, m) for m in messages]
        if timeline:
            # Up to the last message's time, or to the end when this replay reaches the recording's last.
            last = datetime.max if self.recorded and messages[-1] is self.recorded[-1] else max(t[0] for t in timeline)
            timeline += [
                (at, 0, r)
                for r in self.recorded_reads
                if (at := datetime.fromisoformat(r["at"])) <= last
                and (self._replayed_to is None or at > self._replayed_to)
            ]
            self._replayed_to = last
        previous = None
        for at, is_message, item in sorted(timeline, key=lambda t: t[:2]):
            if speed and previous:
                await asyncio.sleep(min((at - previous).total_seconds() / speed, longest))
            previous = at
            if not is_message:
                if item["read"] == "area_flags":
                    self.flags_override[item["area"]] = set(item["flags"])
                elif item["read"] == "power":
                    self.power_override = bytes.fromhex(item["raw"])
                continue
            body = bytes.fromhex(item["raw"])
            if len(body) >= 3 and body[0] == P.MSG_ZONE:
                self.zone_state[body[1]] = body[2]
            elif len(body) >= 3 and body[0] == P.MSG_AREA and body[1] in self.area_states:
                self.area_states[body[1]] = body[2]
            self.send(body)
        return len(messages)

    async def start(self, port: int = 0, host: str = "127.0.0.1") -> int:
        self.server = await asyncio.start_server(self._on_client, host, port)
        self.port = self.server.sockets[0].getsockname()[1]
        return self.port

    async def close(self) -> None:
        for timer in [self._ac_fail_timer, *self._exit_timers.values()]:
            if timer:
                timer.cancel()
        self._ac_fail_timer = None
        self._exit_timers.clear()
        for w in list(self.writers):
            w.close()
        if self.server:
            self.server.close()

    @property
    def area_state(self) -> int:
        """Area 1's state (index into P.AREA_STATES)."""
        return self.area_states[1]

    @area_state.setter
    def area_state(self, state: int) -> None:
        self.area_states[1] = state

    @property
    def part_arm(self) -> int | None:
        return self.part_arms[1]

    def drop_all(self, alarm: bool = False) -> None:
        """Panel hangs up (as when it reports an alarm through the module)."""
        if alarm:
            self._armed_alarms.add(1)  # the SmartCom reports an alarm from a set area
            self.area_state = 5
        for w in list(self.writers):
            w.write(b"+++")
            w.close()

    # ─── Unsolicited messages ───────────────────────────────────────────────

    def send(self, body: bytes) -> None:
        frame = P.encode_frame(P.TYPE_MESSAGE, self.msg_seq, body)
        self.msg_seq = (self.msg_seq + 1) & 0xFF
        for w in list(self.writers):
            w.write(frame)

    def set_zone(self, number: int, state: int) -> None:
        self.zone_state[number] = state
        self.send(bytes([P.MSG_ZONE, number, state]))

    def set_area(self, state: int, part_arm: int | None = None, area: int = 1) -> None:
        if self.area_states[area] == 5 and state == 0 and self.busy_after_alarm:
            asyncio.get_running_loop().call_later(self.report_after, self._report_alarm)
        if self.flags_lag:
            until = asyncio.get_running_loop().time() + self.flags_lag
            self._flags_before[area] = (self.area_states[area], self.part_arms[area], until)
        if self.alarm_memory and self.area_states[area] == 5 and state == 0:
            self._alarm_memory_areas.add(area)
        if state == 5 and self.area_states[area] != 5:
            if self.area_states[area] in (2, 3, 4):
                self._armed_alarms.add(area)
            else:
                self._armed_alarms.discard(area)
        self.area_states[area], self.part_arms[area] = state, part_arm
        self.send(bytes([P.MSG_AREA, area, state]))
        if state == 4 and part_arm and self.part_armed_states:
            self.send(bytes([P.MSG_AREA, area, 5 + part_arm]))

    def _report_alarm(self) -> None:
        """Hangs up to send its own alarm report, and is busy meanwhile."""
        self.busy_until = asyncio.get_running_loop().time() + self.busy_after_alarm
        for w in list(self.writers):
            w.close()

    @property
    def busy(self) -> bool:
        return asyncio.get_running_loop().time() < self.busy_until

    @property
    def log_layout(self) -> tuple[int, int]:
        """The stored log's entry size and ring size for this panel's model."""
        zones = P.decode_panel_identification(self.ident.ljust(32)).zones
        return P.log_entry_size(zones) or 8, P.LOG_CAPACITY.get(zones, 500)

    def send_log(self, log_type: int, group: int, parameter: int, areas: int = 1, live: bool = True) -> None:
        """Logs an entry, and sends it to whoever is connected (live False:
        stored only, as the panel's log can hold what was never sent)."""
        now = datetime.now()
        ts = (
            now.second
            | (now.minute << 6)
            | (now.month << 12)
            | (now.hour << 16)
            | (now.day << 21)
            | ((now.year - 2000) << 26)
        )
        entry = bytes([log_type, group, parameter, areas & 0xFF]) + struct.pack("<I", ts)
        size, capacity = self.log_layout
        self.log[self.log_pointer] = entry + bytes([areas >> 8])[: size - 8]
        self.log_pointer = (self.log_pointer + 1) % capacity
        if live:
            self.send(bytes([P.MSG_LOG]) + entry)

    def send_zone_alarm(self, number: int) -> None:
        """The zone-alarm log entry. Its type is the zone's type, as on a real
        panel: 1 for an entry/exit zone, 3 for an interior one..."""
        zone = next((z for z in self.zone_list if z[0] == number), None)
        self.send_log(zone[2] if zone else 3, 3, number, areas=zone_areas(zone) if zone else 1)

    def send_user(self, user: int) -> None:
        self.internal_alarm = False  # a code silences the internal sounder
        self.send(bytes([P.MSG_USER, user, 0]))

    def open_tamper(self, log_type: int, logged: bool = True) -> None:
        """A tamper opens (e.g. 60 the lid, 62 a detector's cover). While
        disarmed the panel sounds its internal alarm. A real panel once
        didn't log it (logged=False): only its internal alarm flag showed it."""
        if self.area_state == 0:
            self.internal_alarm = True
        if logged:
            self.send_log(log_type, 11, 0, areas=0)

    # ─── Commands ───────────────────────────────────────────────────────────

    async def _on_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        if self.busy:
            await self._turn_away(reader, writer)
            return
        self.writers.add(writer)
        parser = P.FrameParser(lambda f: self._on_frame(writer, f))
        try:
            while data := await reader.read(1024):
                parser.push(data)
        except (ConnectionError, OSError):
            pass
        finally:
            self.writers.discard(writer)
            writer.close()

    @staticmethod
    async def _turn_away(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Busy reporting an alarm: a login gets 80-byte frames the driver
        doesn't know, one with a bad CRC, then the connection closes (as a
        real SmartCom did)."""
        try:
            await reader.read(1024)  # the login
            unknown = P.encode_frame(0x41, 0, bytes(75))
            writer.write(unknown + unknown[:-1] + bytes([unknown[-1] ^ 0xFF]))
            await writer.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            writer.close()

    def _on_frame(self, writer: asyncio.StreamWriter, frame: P.Frame) -> None:
        if frame.type != P.TYPE_COMMAND:
            return
        cmd, args = frame.body[0], frame.body[1:]
        self.commands.append((cmd, bytes(args)))

        def reply(payload: bytes) -> None:
            writer.write(P.encode_frame(P.TYPE_RESPONSE, frame.sequence, bytes([cmd]) + payload))

        if self.nak_next.get(cmd, 0) > 0:
            self.nak_next[cmd] -= 1
            reply(bytes([P.NAK]))
            return
        if self.ignore_next.get(cmd, 0) > 0:
            self.ignore_next[cmd] -= 1
            return
        ack = bytes([P.ACK])
        if cmd == P.CMD_LOGIN:
            reply(ack if args.decode("latin1") == self.udl else bytes([P.NAK]))
        elif cmd == P.CMD_SET_EVENT_MESSAGES:
            reply(ack)
        elif cmd == P.CMD_GET_DATE_TIME and self.clock_raw is not None:
            reply(self.clock_raw)
        elif cmd == P.CMD_GET_DATE_TIME:
            t = datetime.now() + self.clock_offset
            reply(P.encode_date_time(t.year, t.month, t.day, t.hour, t.minute, t.second))
        elif cmd == P.CMD_SET_DATE_TIME:
            self.clock_set_to = bytes(args)
            self.clock_offset = timedelta()
            self.clock_raw = None
            reply(ack)
        elif cmd == P.CMD_GET_PANEL_IDENTIFICATION:
            reply(self.ident.ljust(32))
        elif cmd == P.CMD_GET_ZONE_DETAILS:
            details = bytearray(34)
            for zone in self.zone_list:
                if zone[0] == args[0]:
                    details[0], details[1] = zone[2], zone_areas(zone)
                    details[2 : 2 + len(zone[1])] = zone[1].encode()
            reply(bytes(details))
        elif cmd == P.CMD_GET_AREA_DETAILS:
            details = bytearray(25)
            details[0] = args[0]
            name = self.area_names.get(args[0], "")
            details[1 : 1 + len(name)] = name.encode()
            struct.pack_into("<HH", details, 17, 15, 15)
            reply(bytes(details))
        elif cmd == P.CMD_GET_ZONE_STATE:
            start, count = args[0], args[1]
            reply(bytes(self.zone_state.get(start + i, 0) for i in range(count)))
        elif cmd == P.CMD_GET_AREA_FLAGS:
            flags = self._area_flags()
            reply(bytes(flags[args[0] : args[0] + args[1]]) if args[0] < len(flags) else bytes([P.NAK]))
        elif cmd == P.CMD_GET_LCD_DISPLAY:
            if self.display is not None:
                reply(self.display.encode("latin1").ljust(32)[:32])
            else:
                reply(b" Premier Elite  " + datetime.now().strftime(" %a %d %H:%M  ").encode())
        elif cmd == P.CMD_GET_SYSTEM_POWER:
            # ref, system V, battery V, system I, battery I (as a real panel:
            # on battery both currents read 0 and the voltage drops)
            if self.power_override is not None:
                reply(self.power_override)
            else:
                reply(bytes([100, 92, 94, 0, 0]) if self.on_battery else bytes([100, 101, 99, 30, 2]))
        elif cmd == P.CMD_ARM_AREA:
            arm_type, bitmap = args[0], args[1]
            reply(ack)
            if self.scripted:
                return
            if arm_type != P.ARM_FULL:
                self.send_log(77 + arm_type, 0, 0, bitmap)  # PART_ARM_n log, as the panel does
            armed = (3, None) if arm_type == P.ARM_FULL else (4, arm_type)
            for area in self._areas_in(bitmap):
                if self.exit_delay:
                    self.set_area(1, 0 if arm_type == P.ARM_FULL else arm_type, area=area)
                    self._exit_timers[area] = asyncio.get_running_loop().call_later(
                        self.exit_delay, self.set_area, *armed, area
                    )
                else:
                    self.set_area(*armed, area=area)  # no exit time: armed at once
        elif cmd == P.CMD_DISARM_AREA:
            reply(ack)
            if self.scripted:
                return
            for area in self._areas_in(args[0]):
                if timer := self._exit_timers.pop(area, None):
                    timer.cancel()
                self.set_area(0, area=area)
        elif cmd == P.CMD_RESET_AREA:
            reply(ack)
        elif cmd == P.CMD_GET_SYSTEM_FLAGS:
            reply(self.system_flags)
        elif cmd == P.CMD_GET_LOG_POINTER and self.stored_log:
            reply(self.log_pointer.to_bytes(2, "little"))
        elif cmd == P.CMD_GET_LOG_EVENTS and self.stored_log:
            index, count = int.from_bytes(args[:2], "little"), args[2]
            if index + count > self.log_layout[1] or any(index + n not in self.log for n in range(count)):
                reply(bytes([P.NAK]))
            else:
                reply(b"".join(self.log[index + n] for n in range(count)))
        elif cmd == P.CMD_GET_USER:
            number = args[0] if args else 0
            # A Premier Elite 24 refuses user 0 (the engineer code has no user record).
            reply(user_record(*self.users.get(number, ("", ""))) if 1 <= number <= USER_COUNT else bytes([P.NAK]))
        else:
            reply(bytes([P.NAK]))

    def _areas_in(self, bitmap: int) -> list[int]:
        return [area for area in self.area_states if bitmap & (1 << (area - 1))]

    def _area_flags(self) -> bytearray:
        """GET_AREA_FLAGS from flag 0: one byte per flag, a bit per area."""
        flags = bytearray(72)  # flags 0-71: a real Elite 24 NAKs 72 on (28 Oct 2026)
        now = asyncio.get_running_loop().time()
        for area, s in self.area_states.items():
            part_arm = self.part_arms[area]
            if (before := self._flags_before.get(area)) and now < before[2]:
                s, part_arm = before[0], before[1]  # the flags haven't caught up yet
            bit = 1 << (area - 1)
            open_zones = any(self.zone_state.get(z[0], 0) & 3 for z in self.zone_list if zone_areas(z) & bit)
            if self.ready if self.ready is not None else s == 0 and not open_zones:
                flags[P.FLAG_READY] |= bit
            if self.internal_alarm and area == 1:
                flags[P.FLAG_INTERNAL_ALARM] |= bit
                flags[62] |= bit  # Speaker Mimic
            on = {
                5: (P.SOUNDING_FLAGS if self.sounder_flags else (P.FLAG_ALARM,))
                + ((P.FLAG_ARMED,) if area in self._armed_alarms else ()),
                # In an exit delay part_arm is what it's arming to (0: a full
                # arm; None: the flags don't say, as on some panels).
                1: (P.FLAG_EXIT,)
                + (
                    (P.FLAG_PART_ARMING, P.FLAG_PART_ARM_1 + part_arm - 1)
                    if part_arm
                    else (P.FLAG_FULL_ARMED_EXIT,)
                    if part_arm == 0
                    else ()
                ),
                2: (P.FLAG_ARMED, P.FLAG_ENTRY),
                3: (P.FLAG_ARMED, P.FLAG_FULL_ARMED),
                4: (P.FLAG_ARMED, P.FLAG_PART_ARMED, P.FLAG_PART_ARM_1 + (part_arm or 1) - 1)
                + ((P.FLAG_PART_ARMING,) if self.sticky_part_arming else ()),
            }.get(s, ())
            if area in self._alarm_memory_areas:
                on += (P.FLAG_ALARM,)
            for flag in on:
                flags[flag] |= bit
            if area in self.flags_override:  # a recorded panel's own answer
                for flag in range(len(flags)):
                    flags[flag] &= ~bit
                for flag in self.flags_override[area]:
                    flags[flag] |= bit
        return flags


COMMANDS = """Commands, one per line:
  zone N open|closed|tamper|alarm    zone N changes (alarm: active and alarmed, and logged)
  area [A] off|exit|entry|armed|alarm  the area changes (area 1, or area A)
  area [A] part N                    the area is part armed with part arm N
  area [A] exit full|part N          an exit delay whose flags say it's arming to a full arm or part arm N
  user N                             user N enters a code at a keypad
  mains off|on                       mains fails (logged at once, and again after ac_fail_repeat, 301 s),
                                     or comes back (seen in the power readings)
  lid open|closed                    the panel's lid (Panel Box Tamper); while disarmed it sounds the
                                     internal alarm until a code is entered (user N)
  aux open|closed                    a detector's cover (Auxiliary Tamper, the shared circuit), the same
  lid|aux open unlogged              the same, but the panel doesn't log it (seen once on a real panel)
  memory on|off                      alarm memory: flag 0 (Alarm) stays set after an alarm is disarmed,
                                     (through later arms too) until a code is entered (an Elite 88 on
                                     V6.06.03, #63, #67)
  code                               a code is entered at a keypad: clears the alarm memory
  sounders on|off                    while an alarm sounds, flag 0 is clear and the sounder flags (28, 30,
                                     44, 62) are set instead (an Elite 48 on V4.02.01, #64)
  armfail N                          arming failed: zone N was active when the exit time ended
  drop [N]                           hang up, as when the panel reports an alarm (and turn logins away
                                     for N seconds: what's logged meanwhile is caught up after the login)
  busy N                             from now on, after an alarm is disarmed: hang up and turn logins
                                     away for N seconds, as a SmartCom reporting the alarm (about 120)
  refuse arm|disarm                  say no to the next arm or disarm from Home Assistant
  log TYPE GROUP PARAMETER [AREAS]   any event-log entry
  display TEXT                       the keypads show TEXT (up to 32 characters); display alone: the usual
  replay [SPEED]                     send the messages from --from's file again (SPEED times as fast;
                                     0: all at once; gaps over 5 s are cut to 5 s)"""

ZONE_BITS = {"open": 0x01, "closed": 0x00, "tamper": 0x02, "alarm": 0x11}
AREA_STATES = {"off": 0, "exit": 1, "entry": 2, "armed": 3, "alarm": 5}
TAMPER_LOGS = {"lid": 60, "aux": 62}


def run_command(panel: FakeConnectPanel, line: str) -> str:
    """Does one command from COMMANDS to the panel; returns what happened."""
    words = line.lower().split()
    try:
        match words:
            case ["zone", n, state] if state in ZONE_BITS:
                panel.set_zone(int(n), ZONE_BITS[state])
                if state == "alarm":
                    panel.send_zone_alarm(int(n))
            case ["area", "part", n]:
                panel.set_area(4, int(n))
            case ["area", "exit", "full"]:
                panel.set_area(1, 0)
            case ["area", "exit", "part", n]:
                panel.set_area(1, int(n))
            case ["area", a, "exit", "full"] if a.isdigit() and int(a) in panel.area_states:
                panel.set_area(1, 0, area=int(a))
            case ["area", a, "exit", "part", n] if a.isdigit() and int(a) in panel.area_states:
                panel.set_area(1, int(n), area=int(a))
            case ["area", state] if state in AREA_STATES:
                panel.set_area(AREA_STATES[state])
            case ["area", a, "part", n] if a.isdigit() and int(a) in panel.area_states:
                panel.set_area(4, int(n), area=int(a))
            case ["area", a, state] if a.isdigit() and int(a) in panel.area_states and state in AREA_STATES:
                panel.set_area(AREA_STATES[state], area=int(a))
            case ["user", n]:
                panel.send_user(int(n))
            case ["mains", "off"]:
                panel.on_battery = True
                panel.send_log(47, 9, 0, areas=0)  # AC Fail, as a real panel logs it
                if panel._ac_fail_timer:
                    panel._ac_fail_timer.cancel()
                if panel.ac_fail_repeat:
                    panel._ac_fail_timer = asyncio.get_running_loop().call_later(
                        panel.ac_fail_repeat, panel.send_log, 47, 9, 0, 0
                    )
            case ["mains", "on"]:
                panel.on_battery = False  # a real panel doesn't log the restore
                if panel._ac_fail_timer:
                    panel._ac_fail_timer.cancel()
                    panel._ac_fail_timer = None
            case [place, "open", *how] if place in TAMPER_LOGS and how in ([], ["unlogged"]):
                panel.open_tamper(TAMPER_LOGS[place], logged=not how)
            case [place, "closed"] if place in TAMPER_LOGS:
                panel.send_log(TAMPER_LOGS[place], 12, 0, areas=0)
            case ["memory", "on" | "off" as switch]:
                panel.alarm_memory = switch == "on"
                if not panel.alarm_memory:
                    panel._alarm_memory_areas.clear()
            case ["code"]:
                panel._alarm_memory_areas.clear()
            case ["sounders", "on" | "off" as switch]:
                panel.sounder_flags = switch == "on"
            case ["armfail", n]:
                panel.send_log(85, 0, int(n))
            case ["drop", *seconds] if len(seconds) <= 1:
                panel.busy_until = asyncio.get_running_loop().time() + float(seconds[0] if seconds else 0)
                panel.drop_all()
            case ["busy", seconds]:
                panel.busy_after_alarm = float(seconds)
            case ["refuse", "arm" | "disarm" as what]:
                panel.nak_next[P.CMD_ARM_AREA if what == "arm" else P.CMD_DISARM_AREA] = 1
            case ["display", *_]:
                panel.display = line.strip().split(maxsplit=1)[1] if len(words) > 1 else None
            case ["replay", *speed] if len(speed) <= 1:
                task = asyncio.get_running_loop().create_task(panel.replay(speed=float(speed[0]) if speed else 1))
                panel.tasks.add(task)
                task.add_done_callback(panel.tasks.discard)
                return f"ok: replaying {len(panel.recorded)} messages"
            case ["log", log_type, group, parameter, *areas] if len(areas) <= 1:
                panel.send_log(int(log_type), int(group), int(parameter), *(int(a) for a in areas))
            case _:
                return f"? {line.strip()!r}\n{COMMANDS}"
    except ValueError:
        return f"? numbers only: {line.strip()!r}"
    return f"ok: {line.strip()}"


async def _read_commands(panel: FakeConnectPanel) -> None:
    loop = asyncio.get_running_loop()
    print(COMMANDS, flush=True)
    while line := await loop.run_in_executor(None, sys.stdin.readline):
        if line.strip():
            print(run_command(panel, line), flush=True)


async def _main() -> None:
    port = int(next((a for a in sys.argv[1:] if a.isdigit()), "10001"))
    demo = "--demo" in sys.argv
    zones = DEMO_ZONES if demo else TEST_ZONES
    two = "--two-areas" in sys.argv
    if "--from" in sys.argv:
        panel = FakeConnectPanel.from_diagnostics(
            load_diagnostics(sys.argv[sys.argv.index("--from") + 1]), exit_delay=2
        )
    else:
        panel = FakeConnectPanel(
            zones=with_garage_area(zones) if two else zones,
            areas=TWO_AREAS if two else None,
            exit_delay=15 if demo else 2,
        )
    if "--clock-reset" in sys.argv:  # as after a full power-down: 31 Oct 2023
        panel.clock_offset = datetime(2023, 10, 31, 12, 0) - datetime.now()
    await panel.start(port, "0.0.0.0")
    print(f"Fake Texecom Connect panel on port {port} (UDL 1234)", flush=True)
    if "--commands" in sys.argv:
        reader = asyncio.create_task(_read_commands(panel))  # noqa: F841  (kept: asyncio holds tasks weakly)
    while True:
        await asyncio.sleep(random.uniform(8, 20) if demo else 3600)
        if demo:
            zone = random.choice([2, 3, 4, 7])
            panel.set_zone(zone, 1)
            await asyncio.sleep(random.uniform(2, 6))
            panel.set_zone(zone, 0)


if __name__ == "__main__":
    asyncio.run(_main())
