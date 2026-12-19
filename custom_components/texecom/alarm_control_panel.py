"""An alarm control panel for each Texecom area."""

from __future__ import annotations

from typing import Any

from homeassistant.components.alarm_control_panel import (
    AlarmControlPanelEntity,
    AlarmControlPanelEntityFeature,
    AlarmControlPanelState,
    CodeFormat,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import TexecomConfigEntry
from .const import CONF_ALARM_CODE, CONF_CODE_ARM_REQUIRED, CONF_REFUSE_ARM_ZONE_ACTIVE, DOMAIN
from .entity import TexecomEntity, child_device_info, nice_name
from .notifications import notify_arm_refused, zones_phrase
from .panel import PanelError, PanelNotConnected, PanelRefused, TexecomPanel
from .users import with_user_name

FEATURE_FOR_MODE = {
    "away": AlarmControlPanelEntityFeature.ARM_AWAY,
    "home": AlarmControlPanelEntityFeature.ARM_HOME,
    "night": AlarmControlPanelEntityFeature.ARM_NIGHT,
    "vacation": AlarmControlPanelEntityFeature.ARM_VACATION,
    "custom_bypass": AlarmControlPanelEntityFeature.ARM_CUSTOM_BYPASS,
}


async def async_setup_entry(
    hass: HomeAssistant, entry: TexecomConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    panel = entry.runtime_data
    async_add_entities(TexecomAreaPanel(hass, entry, panel, number) for number in panel.areas)


class TexecomAreaPanel(TexecomEntity, AlarmControlPanelEntity):
    _attr_name = None  # the area's device name, e.g. "House Alarm"
    _attr_translation_key = "area"  # state names, e.g. "Armed night"
    _entity_domain = "alarm_control_panel"

    def __init__(self, hass: HomeAssistant, entry: TexecomConfigEntry, panel: TexecomPanel, number: int) -> None:
        name = panel.areas[number].name
        device = child_device_info(hass, entry, f"area_{number}", f"{nice_name(name)} Alarm", f"Alarm area {number}")
        super().__init__(entry, panel, f"area_{number}", device, name)
        self.number = number
        self._entry = entry
        features = AlarmControlPanelEntityFeature(0)
        if panel.can_control:  # without the UDL code (Crestron), state only
            for mode in panel.offered_modes:
                features |= FEATURE_FOR_MODE[mode]
        self._attr_supported_features = features

    # The code options are read each time, so changing them in Options takes
    # effect without reconnecting to the panel.
    @property
    def _code(self) -> str | None:
        return self._entry.options.get(CONF_ALARM_CODE) or None

    @property
    def code_format(self) -> CodeFormat | None:
        return CodeFormat.NUMBER if self._code else None

    @property
    def code_arm_required(self) -> bool:
        return bool(self._code) and self._entry.options.get(CONF_CODE_ARM_REQUIRED, False)

    @property
    def available(self) -> bool:
        # Unavailable rather than "unknown" until the panel says what state
        # the area is in (a moment after connecting), so the activity list
        # doesn't show "Unknown" each time Home Assistant starts.
        return super().available and self.panel.areas[self.number].known

    @property
    def alarm_state(self) -> AlarmControlPanelState | None:
        area = self.panel.areas[self.number]
        return AlarmControlPanelState(area.state) if area.known else None

    @property
    def changed_by(self) -> str | None:
        return with_user_name(self._entry.options, self.panel.areas[self.number].changed_by)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        area = self.panel.areas[self.number]
        return {
            "area_number": self.number,
            "part_arm": area.part_arm,
            "arming_to": area.arming_to,
            "alarm_memory": area.alarm_memory,
        }

    def _check_code(self, code: str | None, arming: bool) -> None:
        if not self._code or (arming and not self.code_arm_required):
            return
        if code != self._code:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="invalid_code")

    def _check_zones(self) -> None:
        """Refuses an Away arm while a room sensor is active (or was a moment
        ago): the panel would take it and the alarm would go off. Part arms
        aren't checked: we can't tell which zones they leave out."""
        if not self._entry.options.get(CONF_REFUSE_ARM_ZONE_ACTIVE, True):
            return
        zones = [nice_name(zone.name) for zone in self.panel.zones_stopping_away(self.number)]
        if not zones:
            return
        notify_arm_refused(self.hass, self._entry, zones)
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="zone_active",
            translation_placeholders={"zones": zones_phrase(zones)},
        )

    async def _run(self, request) -> None:
        try:
            await request
        except PanelNotConnected as err:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="not_connected") from err
        except PanelRefused as err:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="refused") from err
        except PanelError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={"error": str(err)},
            ) from err

    async def async_alarm_disarm(self, code: str | None = None) -> None:
        self._check_code(code, arming=False)
        await self._run(self.panel.disarm(self.number))

    async def async_alarm_arm_away(self, code: str | None = None) -> None:
        self._check_code(code, arming=True)
        self._check_zones()
        await self._run(self.panel.arm(self.number, "away"))

    async def async_alarm_arm_home(self, code: str | None = None) -> None:
        self._check_code(code, arming=True)
        await self._run(self.panel.arm(self.number, "home"))

    async def async_alarm_arm_night(self, code: str | None = None) -> None:
        self._check_code(code, arming=True)
        await self._run(self.panel.arm(self.number, "night"))

    async def async_alarm_arm_vacation(self, code: str | None = None) -> None:
        self._check_code(code, arming=True)
        await self._run(self.panel.arm(self.number, "vacation"))

    async def async_alarm_arm_custom_bypass(self, code: str | None = None) -> None:
        self._check_code(code, arming=True)
        await self._run(self.panel.arm(self.number, "custom_bypass"))
