# Written by Claude, guided by Chris.
"""Sensor platform for the Main Panel integration.

Event-driven, not polled: each sensor tracks one or more existing Shelly
Pro 3EM entities via async_track_state_change_event and recomputes its own
value whenever a source entity updates. There is nothing to poll -- the
source data is already live in HA's own state machine, published by the
native `shelly` integration. The formulas match the "Main Panel *" template
sensors this replaced.
"""

from __future__ import annotations

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    UnitOfApparentPower,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfTemperature,
)
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_state_change_event

from .const import (
    CT_CLAMP_CORRECTION_FACTOR,
    SRC_L1_APPARENT_POWER,
    SRC_L1_ENERGY,
    SRC_L1_POWER_FACTOR,
    SRC_L1_POWER_RAW,
    SRC_L2_APPARENT_POWER,
    SRC_L2_ENERGY,
    SRC_L2_POWER_FACTOR,
    SRC_L2_POWER_RAW,
    SRC_TEMPERATURE,
)
from .entity import MainPanelEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    async_add_entities(
        [
            TotalPowerSensor(entry),
            PhaseAPowerSensor(entry),
            PhaseBPowerSensor(entry),
            _PassthroughSensor(
                entry,
                "phase_a_apparent_power",
                SRC_L1_APPARENT_POWER,
                SensorDeviceClass.APPARENT_POWER,
                UnitOfApparentPower.VOLT_AMPERE,
                scale=CT_CLAMP_CORRECTION_FACTOR,
            ),
            _PassthroughSensor(
                entry,
                "phase_b_apparent_power",
                SRC_L2_APPARENT_POWER,
                SensorDeviceClass.APPARENT_POWER,
                UnitOfApparentPower.VOLT_AMPERE,
                scale=CT_CLAMP_CORRECTION_FACTOR,
            ),
            _PassthroughSensor(
                entry,
                "phase_a_power_factor",
                SRC_L1_POWER_FACTOR,
                SensorDeviceClass.POWER_FACTOR,
                None,
            ),
            _PassthroughSensor(
                entry,
                "phase_b_power_factor",
                SRC_L2_POWER_FACTOR,
                SensorDeviceClass.POWER_FACTOR,
                None,
            ),
            _PassthroughSensor(
                entry,
                "temperature",
                SRC_TEMPERATURE,
                SensorDeviceClass.TEMPERATURE,
                UnitOfTemperature.FAHRENHEIT,
            ),
            _PassthroughSensor(
                entry,
                "phase_a_energy",
                SRC_L1_ENERGY,
                SensorDeviceClass.ENERGY,
                UnitOfEnergy.KILO_WATT_HOUR,
                state_class=SensorStateClass.TOTAL_INCREASING,
                scale=CT_CLAMP_CORRECTION_FACTOR,
            ),
            _PassthroughSensor(
                entry,
                "phase_b_energy",
                SRC_L2_ENERGY,
                SensorDeviceClass.ENERGY,
                UnitOfEnergy.KILO_WATT_HOUR,
                state_class=SensorStateClass.TOTAL_INCREASING,
                scale=CT_CLAMP_CORRECTION_FACTOR,
            ),
            TotalApparentPowerSensor(entry),
            TotalPowerFactorSensor(entry),
            TotalEnergySensor(entry),
        ]
    )


def _float_state(hass: HomeAssistant, entity_id: str) -> float | None:
    """A source entity's numeric state, or None if it is missing,
    unavailable, unknown or not a number.

    None, never 0: a source that drops out (meter offline, the shelly
    integration not loaded yet at startup, the entity removed) must make the
    computed sensor unavailable rather than report a false zero.
    """
    state = hass.states.get(entity_id)
    if state is None:
        return None
    try:
        return float(state.state)
    except (TypeError, ValueError):
        return None


class _ComputedSensor(MainPanelEntity, SensorEntity):
    """Base for sensors that track one or more source entities and
    recompute their value via `_compute` whenever any of them change."""

    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, entry: ConfigEntry, key: str, sources: list[str]) -> None:
        super().__init__(entry)
        self._sources = sources
        self._attr_translation_key = key
        self._attr_unique_id = f"{entry.entry_id}_{key}"

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._recompute()
        self.async_on_remove(
            async_track_state_change_event(
                self.hass, self._sources, self._handle_source_change
            )
        )

    @callback
    def _handle_source_change(self, event: Event[EventStateChangedData]) -> None:
        # @callback marks this as safe to run on the event loop. Without it,
        # HA may call it from a worker thread, and async_write_ha_state()
        # then trips HA's thread-safety check.
        self._recompute()
        self.async_write_ha_state()

    def _recompute(self) -> None:
        value = self._compute()
        self._attr_available = value is not None
        self._attr_native_value = value

    def _compute(self) -> float | None:
        """The sensor's value, or None when any source it needs is
        unavailable (the sensor then goes unavailable too)."""
        raise NotImplementedError


class _PassthroughSensor(_ComputedSensor):
    """Mirrors one source entity's numeric state, with corrected
    unit/device_class, optionally multiplied by `scale`."""

    def __init__(
        self,
        entry: ConfigEntry,
        key: str,
        source: str,
        device_class: SensorDeviceClass,
        unit: str,
        state_class: SensorStateClass = SensorStateClass.MEASUREMENT,
        scale: float = 1,
    ) -> None:
        super().__init__(entry, key, [source])
        self._source = source
        self._scale = scale
        self._attr_device_class = device_class
        self._attr_native_unit_of_measurement = unit
        # Override the base class's MEASUREMENT default -- required for
        # cumulative sources like the phase energy counters, which need
        # TOTAL_INCREASING so long-term statistics sum instead of average.
        self._attr_state_class = state_class

    def _compute(self) -> float | None:
        value = _float_state(self.hass, self._source)
        return None if value is None else value * self._scale


def _scaled_sum(hass: HomeAssistant, sources: list[str]) -> float | None:
    """Sum of the sources times CT_CLAMP_CORRECTION_FACTOR, or None if any
    source is unavailable."""
    values = [_float_state(hass, source) for source in sources]
    if any(value is None for value in values):
        return None
    return sum(values) * CT_CLAMP_CORRECTION_FACTOR


class _CorrectedPowerSensor(_ComputedSensor):
    """Applies CT_CLAMP_CORRECTION_FACTOR (see const.py) to one or both raw
    Shelly phase power readings."""

    def _compute(self) -> float | None:
        return _scaled_sum(self.hass, self._sources)

    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.WATT


class TotalPowerSensor(_CorrectedPowerSensor):
    def __init__(self, entry: ConfigEntry) -> None:
        super().__init__(entry, "total_power", [SRC_L1_POWER_RAW, SRC_L2_POWER_RAW])


class PhaseAPowerSensor(_CorrectedPowerSensor):
    def __init__(self, entry: ConfigEntry) -> None:
        super().__init__(entry, "phase_a_power", [SRC_L1_POWER_RAW])


class PhaseBPowerSensor(_CorrectedPowerSensor):
    def __init__(self, entry: ConfigEntry) -> None:
        super().__init__(entry, "phase_b_power", [SRC_L2_POWER_RAW])


class TotalApparentPowerSensor(_ComputedSensor):
    """Sum of both phases' apparent power, CT-corrected like real power."""

    _attr_device_class = SensorDeviceClass.APPARENT_POWER
    _attr_native_unit_of_measurement = UnitOfApparentPower.VOLT_AMPERE

    def __init__(self, entry: ConfigEntry) -> None:
        super().__init__(
            entry,
            "total_apparent_power",
            [SRC_L1_APPARENT_POWER, SRC_L2_APPARENT_POWER],
        )

    def _compute(self) -> float | None:
        return _scaled_sum(self.hass, self._sources)


class TotalPowerFactorSensor(_ComputedSensor):
    """Power-weighted average of both phases' power factor.

    Matches templates.yaml exactly: (l1_w*l1_pf + l2_w*l2_pf) / (l1_w+l2_w),
    using real-power values as weights, or 0 if both phases read zero
    power. Uses raw (uncorrected) power as the weight, not the ×12
    CT-clamp-corrected value: multiplying both weights by the same
    constant factor doesn't change a weighted-average ratio, so the raw
    values give the identical result without the dependency.
    """

    _attr_device_class = SensorDeviceClass.POWER_FACTOR
    _attr_native_unit_of_measurement = None

    def __init__(self, entry: ConfigEntry) -> None:
        super().__init__(
            entry,
            "total_power_factor",
            [
                SRC_L1_POWER_RAW,
                SRC_L2_POWER_RAW,
                SRC_L1_POWER_FACTOR,
                SRC_L2_POWER_FACTOR,
            ],
        )

    def _compute(self) -> float | None:
        l1_w = _float_state(self.hass, SRC_L1_POWER_RAW)
        l2_w = _float_state(self.hass, SRC_L2_POWER_RAW)
        l1_pf = _float_state(self.hass, SRC_L1_POWER_FACTOR)
        l2_pf = _float_state(self.hass, SRC_L2_POWER_FACTOR)
        if l1_w is None or l2_w is None or l1_pf is None or l2_pf is None:
            return None
        total_w = l1_w + l2_w
        if total_w <= 0:
            return 0.0
        return (l1_w * l1_pf + l2_w * l2_pf) / total_w


class TotalEnergySensor(_ComputedSensor):
    """Both phases' hardware energy counters, summed and CT-corrected.

    The meter's counters run from install and survive restarts, so the total
    is computed from them directly: no restored state, no offset. Earlier
    versions kept an offset fixed at startup; if the shelly entities weren't
    loaded yet, the offset swallowed the whole counter and the total jumped
    by it later, and the counters weren't CT-corrected.
    """

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR

    def __init__(self, entry: ConfigEntry) -> None:
        super().__init__(entry, "total_energy", [SRC_L1_ENERGY, SRC_L2_ENERGY])

    def _compute(self) -> float | None:
        return _scaled_sum(self.hass, self._sources)
