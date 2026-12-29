"""Data update coordinator for the Mitsubishi Air Conditioner integration."""

from __future__ import annotations

import logging
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from pymitsubishi import MitsubishiController, ParsedDeviceState

from .const import (
    CONF_EXPERIMENTAL_FEATURES,
    CONF_EXTERNAL_TEMP_ENTITY,
    CONF_REMOTE_TEMP_MODE,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

# The payload groups pymitsubishi parses into a ParsedDeviceState. Each is
# optional: pymitsubishi leaves it as None when the group was absent from the
# status response or failed to parse. None is also a legitimate value for some
# fields (e.g. outside temperature while the unit is off), so the parsed state
# alone cannot tell a missing group from a group with no reading.
STATE_GROUPS = ("general", "sensors", "errors", "energy", "auto_state")


class MitsubishiDataUpdateCoordinator(DataUpdateCoordinator[ParsedDeviceState]):
    """Class to manage fetching data from the Mitsubishi Air Conditioner."""

    def __init__(
        self,
        hass: HomeAssistant,
        controller: MitsubishiController,
        config_entry: ConfigEntry,
        scan_interval: int = DEFAULT_SCAN_INTERVAL,
    ) -> None:
        """Initialize."""
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            config_entry=config_entry,
            update_interval=timedelta(seconds=scan_interval),
        )
        self.controller = controller
        self._config_entry: ConfigEntry = config_entry
        self.unit_info = None  # Will be populated on first update or by config flow
        # Load persisted remote temperature mode (AC doesn't report it, so we track it)
        self._remote_temp_mode = config_entry.options.get(CONF_REMOTE_TEMP_MODE, False)
        self._startup_mode_applied = False
        # Groups missing from the last status response; None before the first poll
        self._missing_status_groups: frozenset[str] | None = None

        # Log the loaded state for debugging persistence issues
        _LOGGER.info(
            "Coordinator for `%s` initialized: remote_temp_mode=%s (from options: %s)",
            self._config_entry.title,
            self._remote_temp_mode,
            dict(config_entry.options),
        )

    async def set_remote_temp_mode(self, enabled: bool) -> None:
        """Set whether remote temperature mode is enabled and persist to storage.

        When disabling remote mode, this also tells the AC to use its internal sensor.
        """
        self._remote_temp_mode = enabled
        _LOGGER.info("[%s] Remote temperature mode set to: %s", self._config_entry.title, enabled)

        # When disabling remote mode, tell the AC to use internal sensor
        if not enabled:
            await self.hass.async_add_executor_job(self.controller.set_current_temperature, None)

        # Persist to config entry options
        if self.config_entry is not None:
            new_options = dict(self.config_entry.options)
            new_options[CONF_REMOTE_TEMP_MODE] = enabled
            self.hass.config_entries.async_update_entry(
                self.config_entry,
                options=new_options,
            )

    @property
    def remote_temp_mode(self) -> bool:
        """Return whether remote temperature mode is enabled."""
        return self._remote_temp_mode

    @property
    def experimental_features_enabled(self) -> bool:
        """Return whether experimental features are enabled."""
        if self.config_entry is None:
            return False
        return self.config_entry.options.get(CONF_EXPERIMENTAL_FEATURES, False)

    async def get_unit_info(self) -> dict:
        """Fetch unit information once for device info."""
        unit_info = await self.hass.async_add_executor_job(self.controller.get_unit_info)
        return unit_info

    async def _async_update_data(self) -> ParsedDeviceState:
        """Update data via library."""
        _LOGGER.debug("[%s] Coordinator fetching device status", self._config_entry.title)

        # Only process remote temperature if experimental features are enabled
        if self.experimental_features_enabled:
            # On first update after startup, restore the persisted mode to the AC
            if not self._startup_mode_applied:
                self._startup_mode_applied = True
                if self._remote_temp_mode:
                    _LOGGER.info(
                        "[%s] Restoring remote temperature mode from persisted state",
                        self._config_entry.title,
                    )
                    await self._send_remote_temperature()
                else:
                    _LOGGER.debug(
                        "[%s] Starting with internal temperature mode", self._config_entry.title
                    )
            elif self._remote_temp_mode:
                # Regular update - send remote temperature if enabled
                await self._send_remote_temperature()
        else:
            self._startup_mode_applied = True

        # Fetch status from device
        state = await self.hass.async_add_executor_job(
            self.controller.fetch_status,
        )
        self._log_status_groups(state)
        return state

    def _log_status_groups(self, state: ParsedDeviceState) -> None:
        """Log which payload groups the status response contained.

        pymitsubishi leaves a group as None when it was absent from the
        response or failed to parse, and None is also a legitimate value for
        some fields, so the parsed state on its own cannot tell the two apart.
        Logging each group's presence on every poll makes a short response
        visible: it is what turns the climate entity to `unknown` for a single
        poll.
        """
        missing = frozenset(name for name in STATE_GROUPS if getattr(state, name, None) is None)
        present = [name for name in STATE_GROUPS if name not in missing]

        _LOGGER.debug(
            "[%s] Status groups present: %s; missing: %s",
            self._config_entry.title,
            ", ".join(present) or "none",
            ", ".join(sorted(missing)) or "none",
        )

        if self._missing_status_groups is None:
            # First poll: record the baseline, so a group this unit never
            # reports does not read as a fault.
            self._missing_status_groups = missing
            return

        newly_missing = missing - self._missing_status_groups
        recovered = self._missing_status_groups - missing
        if newly_missing:
            _LOGGER.warning(
                "[%s] Status response is missing %s; groups present: %s",
                self._config_entry.title,
                ", ".join(sorted(newly_missing)),
                ", ".join(present) or "none",
            )
        elif recovered:
            _LOGGER.info(
                "[%s] Status groups back: %s",
                self._config_entry.title,
                ", ".join(sorted(recovered)),
            )
        if newly_missing or recovered:
            self._missing_status_groups = missing

    async def _send_remote_temperature(self) -> None:
        """Send remote temperature to AC if configured and available.

        If the external temperature entity is unavailable, the AC is temporarily
        switched to use its internal sensor, but remote mode remains enabled so
        we automatically resume sending remote temperatures when the entity
        becomes available again.
        """
        if self.config_entry is None:
            return
        external_entity_id = self.config_entry.options.get(CONF_EXTERNAL_TEMP_ENTITY)

        if not external_entity_id:
            _LOGGER.warning(
                "[%s] Remote temperature mode enabled but no external entity configured, "
                "falling back to internal sensor",
                self.config_entry.title,
            )
            await self.set_remote_temp_mode(False)
            return

        state = self.hass.states.get(external_entity_id)

        if state is None:
            _LOGGER.warning(
                "[%s External temperature entity %s not found, "
                "temporarily using internal sensor (will retry)",
                self.config_entry.title,
                external_entity_id,
            )
            # Tell AC to use internal sensor temporarily, but don't disable remote mode
            # so we automatically resume when the entity becomes available
            await self.hass.async_add_executor_job(self.controller.set_current_temperature, None)
            return

        if state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            _LOGGER.warning(
                "[%s] External temperature entity %s is %s, "
                "temporarily using internal sensor (will retry)",
                self.config_entry.title,
                external_entity_id,
                state.state,
            )
            # Tell AC to use internal sensor temporarily, but don't disable remote mode
            # so we automatically resume when the entity becomes available
            await self.hass.async_add_executor_job(self.controller.set_current_temperature, None)
            return

        try:
            temperature = float(state.state)
            _LOGGER.debug(
                "[%s] Sending remote temperature %.1f from %s to AC",
                self.config_entry.title,
                temperature,
                external_entity_id,
            )
            await self.hass.async_add_executor_job(
                self.controller.set_current_temperature, temperature
            )
        except (ValueError, TypeError) as e:
            _LOGGER.error(
                "[%s] Invalid temperature value '%s' from %s: %s, "
                "temporarily using internal sensor (will retry)",
                self.config_entry.title,
                state.state,
                external_entity_id,
                e,
            )
            # Tell AC to use internal sensor temporarily, but don't disable remote mode
            # Invalid values might be transient (e.g., during sensor reconfiguration)
            await self.hass.async_add_executor_job(self.controller.set_current_temperature, None)
