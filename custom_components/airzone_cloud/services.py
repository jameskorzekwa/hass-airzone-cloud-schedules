import logging
from datetime import datetime

import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er

_LOGGER = logging.getLogger(__name__)

DOMAIN = "airzone_cloud"


def _get_setpoint_celsius(schedule: dict) -> float | None:
    """Extract setpoint in Celsius from a schedule, checking top-level and start_conf."""
    top = schedule.get("setpoint")
    if top is not None:
        return top["celsius"] if isinstance(top, dict) else top
    conf = (schedule.get("start_conf") or {}).get("setpoint")
    if conf is not None:
        return conf["celsius"] if isinstance(conf, dict) else conf
    return None


# Airzone schedule mode number → HA HVAC mode string
SCHEDULE_MODE_TO_HVAC: dict[int, str] = {
    1: "heat_cool",
    2: "cool",
    3: "heat",
    4: "fan_only",
    5: "dry",
    7: "heat",
}

ATTR_CONFIG_ENTRY = "config_entry"
ATTR_SCHEDULE_ID = "schedule_id"
ATTR_SCHEDULE_DATA = "schedule_data"
ATTR_SCHEDULE_NAME = "schedule_name"
ATTR_ACTIVE = "active"
ATTR_ENABLED = "enabled"
ATTR_SEASON = "season"
ATTR_AWAY = "away"
ATTR_ALL = "all"

GET_SCHEDULES_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY): cv.string,
    }
)

DELETE_SCHEDULE_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY): cv.string,
        vol.Required(ATTR_SCHEDULE_ID): cv.string,
    }
)

POST_SCHEDULE_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY): cv.string,
        vol.Required(ATTR_SCHEDULE_DATA): dict,
    }
)

PATCH_SCHEDULE_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY): cv.string,
        vol.Required(ATTR_SCHEDULE_ID): cv.string,
        vol.Required(ATTR_SCHEDULE_DATA): dict,
    }
)

PATCH_SCHEDULES_ACTIVATE_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY): cv.string,
        vol.Required(ATTR_ACTIVE): cv.boolean,
    }
)

GET_SCHEDULE_TAGS_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY): cv.string,
    }
)

ATTR_SETPOINT_HEAT = "setpoint_heat"

SET_SCHEDULE_TAGS_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY): cv.string,
        vol.Required(ATTR_SCHEDULE_ID): cv.string,
        vol.Optional(ATTR_SEASON): vol.Any("winter", "summer", None),
        vol.Optional(ATTR_AWAY): cv.boolean,
        vol.Optional(ATTR_SETPOINT_HEAT): vol.Any(vol.Coerce(float), None),
    }
)

TOGGLE_SCHEDULE_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY): cv.string,
        vol.Optional(ATTR_SCHEDULE_NAME): vol.All(cv.ensure_list, [cv.string]),
        vol.Optional(ATTR_SEASON): vol.Any("winter", "summer"),
        vol.Optional(ATTR_AWAY): cv.boolean,
        vol.Optional(ATTR_ALL): cv.boolean,
        vol.Required(ATTR_ENABLED): cv.boolean,
    }
)


async def async_setup_services(hass: HomeAssistant) -> None:
    """Set up the Airzone Cloud Schedules services."""

    def _get_api_and_installation(hass: HomeAssistant, entry_id: str | None = None):
        if entry_id is None:
            # If no config entry is provided, just use the first one found
            entries = hass.config_entries.async_entries(DOMAIN)
            if not entries:
                raise HomeAssistantError("No Airzone Cloud config entries found")
            entry = entries[0]
        else:
            entry = hass.config_entries.async_get_entry(entry_id)
            if not entry:
                raise HomeAssistantError(f"Config entry {entry_id} not found")

        coordinator = entry.runtime_data
        airzone = coordinator.airzone
        installation = airzone.get_installation_id(entry.data["id"])

        if not installation:
            raise HomeAssistantError("Installation not found")

        return airzone, installation

    async def async_get_installation_schedules(call: ServiceCall) -> dict:
        """Get all schedules for the installation (read-only)."""
        _LOGGER.debug("get_installation_schedules called")
        airzone, installation = _get_api_and_installation(hass, call.data.get(ATTR_CONFIG_ENTRY))
        res = await airzone.api_get_installation_schedules(installation)
        return {"schedules": res}

    async def async_delete_installation_schedule(call: ServiceCall) -> None:
        """Delete a single schedule by ID."""
        schedule_id = call.data[ATTR_SCHEDULE_ID]
        _LOGGER.warning("delete_installation_schedule called for schedule_id=%s", schedule_id)
        airzone, installation = _get_api_and_installation(hass, call.data.get(ATTR_CONFIG_ENTRY))
        await airzone.api_delete_installation_schedule(installation, schedule_id)
        tag_store = hass.data.get(DOMAIN, {}).get("tag_store")
        if tag_store:
            await tag_store.remove_tags(schedule_id)

    async def async_post_installation_schedule(call: ServiceCall) -> dict:
        """Create a new schedule."""
        _LOGGER.debug("post_installation_schedule called")
        airzone, installation = _get_api_and_installation(hass, call.data.get(ATTR_CONFIG_ENTRY))
        schedule_data = dict(call.data[ATTR_SCHEDULE_DATA])
        # Extract opts (units) if present — must be at the top level alongside "schedule"
        opts = schedule_data.pop("opts", None)
        wrapped = {"schedule": schedule_data}
        if opts:
            wrapped["opts"] = opts
        res = await airzone.api_post_installation_schedule(installation, wrapped)
        return {"response": res}

    async def async_patch_installation_schedule(call: ServiceCall) -> dict:
        """Update an existing schedule."""
        schedule_id = call.data[ATTR_SCHEDULE_ID]
        schedule_data = call.data[ATTR_SCHEDULE_DATA]
        # Strip any keys with None/undefined values to avoid sending nulls to the API
        if "start_conf" in schedule_data and isinstance(schedule_data["start_conf"], dict):
            schedule_data["start_conf"] = {k: v for k, v in schedule_data["start_conf"].items() if v is not None}
        # Extract opts (units) if present — must be at the top level alongside "schedule"
        opts = schedule_data.pop("opts", None)
        # The Airzone Cloud API expects PATCH payloads wrapped in a "schedule" key
        wrapped = {"schedule": schedule_data}
        if opts:
            wrapped["opts"] = opts
        _LOGGER.warning("patch_installation_schedule: id=%s data=%s", schedule_id, wrapped)
        airzone, installation = _get_api_and_installation(hass, call.data.get(ATTR_CONFIG_ENTRY))
        res = await airzone.api_patch_installation_schedule(installation, schedule_id, wrapped)
        return {"response": res}

    async def async_patch_installation_schedules_activate(call: ServiceCall) -> dict:
        """Activate or deactivate all schedules globally."""
        _LOGGER.debug("patch_installation_schedules_activate called with active=%s", call.data[ATTR_ACTIVE])
        airzone, installation = _get_api_and_installation(hass, call.data.get(ATTR_CONFIG_ENTRY))
        res = await airzone.api_patch_installation_schedules_activate(installation, call.data[ATTR_ACTIVE])
        return {"response": res}

    async def async_toggle_schedule(call: ServiceCall) -> None:
        """Enable or disable schedules by name and/or tag filters."""
        schedule_names = call.data.get(ATTR_SCHEDULE_NAME)
        filter_season = call.data.get(ATTR_SEASON)
        filter_away = call.data.get(ATTR_AWAY)
        toggle_all = call.data.get(ATTR_ALL, False)
        enabled = call.data[ATTR_ENABLED]

        if not toggle_all and not schedule_names and filter_season is None and filter_away is None:
            raise HomeAssistantError("Provide schedule_name, season, away, all, or a combination to select schedules")

        airzone, installation = _get_api_and_installation(hass, call.data.get(ATTR_CONFIG_ENTRY))

        # Fetch all schedules
        schedules = await airzone.api_get_installation_schedules(installation)
        if not isinstance(schedules, list):
            raise HomeAssistantError("Unexpected response from Airzone API")

        # Get tag store for tag-based filtering
        tag_store = hass.data.get(DOMAIN, {}).get("tag_store")
        all_tags = tag_store.get_all_tags() if tag_store else {}

        # Find matching schedules
        matched = []
        not_found = []

        if schedule_names:
            # Filter by name(s)
            by_name = {}
            for s in schedules:
                by_name[s.get("name", "").lower()] = s
            for name in schedule_names:
                match = by_name.get(name.lower())
                if match:
                    matched.append(match)
                else:
                    not_found.append(name)
        else:
            # Start with all schedules when filtering by tags only
            matched = list(schedules)

        # Apply tag filters
        if filter_season is not None:
            matched = [s for s in matched if all_tags.get(s.get("_id"), {}).get("season") == filter_season]
        if filter_away is not None:
            matched = [s for s in matched if bool(all_tags.get(s.get("_id"), {}).get("away", False)) == filter_away]

        if not matched:
            filters = []
            if schedule_names:
                filters.append(f"names={schedule_names}")
            if filter_season is not None:
                filters.append(f"season={filter_season}")
            if filter_away is not None:
                filters.append(f"away={filter_away}")
            raise HomeAssistantError(f"No schedules matched filters: {', '.join(filters)}")

        for match in matched:
            schedule_id = match["_id"]
            sc = match.get("start_conf", {})
            sp_celsius = _get_setpoint_celsius(match)

            start_conf = {
                k: v
                for k, v in {
                    "mode": sc.get("mode"),
                    "pspeed": sc.get("pspeed"),
                    "days": sc.get("days"),
                    "hour": sc.get("hour"),
                    "minutes": sc.get("minutes"),
                    "setpoint": sp_celsius,
                }.items()
                if v is not None
            }

            schedule_body = {
                "name": match.get("name"),
                "type": match.get("type", "week"),
                "prog_enabled": enabled,
                "start_conf": start_conf,
                "device_ids": match.get("device_ids", []),
            }
            payload = {"schedule": schedule_body}
            if sp_celsius is not None:
                payload["opts"] = {"units": 0}

            _LOGGER.info(
                "toggle_schedule: %s schedule '%s' (id=%s)",
                "Enabling" if enabled else "Disabling",
                match.get("name"),
                schedule_id,
            )
            await airzone.api_patch_installation_schedule(installation, schedule_id, payload)

        if not_found:
            _LOGGER.warning("toggle_schedule: schedules not found: %s", ", ".join(not_found))

        # Apply active schedule settings to zones
        try:
            await _apply_active_schedules(hass, airzone, installation, call.data.get(ATTR_CONFIG_ENTRY))
        except Exception:
            _LOGGER.exception("Failed to apply active schedule settings to zones")

    async def _apply_active_schedules(hass: HomeAssistant, airzone, installation, config_entry_id: str | None) -> None:
        """Set zone mode & setpoint based on the most recently fired enabled schedule."""
        # Re-fetch schedules to get updated enabled states
        all_schedules = await airzone.api_get_installation_schedules(installation)
        if not isinstance(all_schedules, list):
            return
        enabled_schedules = [s for s in all_schedules if s.get("prog_enabled") is not False]
        if not enabled_schedules:
            return

        # Build device_id → entity_id map from the entity registry
        registry = er.async_get(hass)
        device_map: dict[str, str] = {}
        for entry in registry.entities.values():
            if entry.platform == DOMAIN and entry.entity_id.startswith("climate."):
                device_map[entry.unique_id] = entry.entity_id

        if not device_map:
            return

        now = datetime.now()
        # API schedule days: 0=Mon..6=Sun — same as Python weekday()
        today = now.weekday()

        def _get_last_fired(schedule):
            sc = schedule.get("start_conf") or {}
            days = sc.get("days") or []
            hour = sc.get("hour")
            if not days or hour is None:
                return None
            minutes = sc.get("minutes") or 0
            now_mins = now.hour * 60 + now.minute
            sched_mins = hour * 60 + minutes
            for offset in range(7):
                check_day = (today - offset) % 7
                if check_day not in days:
                    continue
                if offset == 0 and now_mins >= sched_mins:
                    return now.replace(hour=hour, minute=minutes, second=0, microsecond=0)
                elif offset > 0:
                    from datetime import timedelta

                    d = now - timedelta(days=offset)
                    return d.replace(hour=hour, minute=minutes, second=0, microsecond=0)
            return None

        # Determine if HA uses Fahrenheit
        ha_fahrenheit = hass.config.units.temperature_unit == "°F"

        # Get tag store for cool setpoint lookup (auto mode dual setpoints)
        tag_store = hass.data.get(DOMAIN, {}).get("tag_store")

        # For each device, find the most recently fired enabled schedule
        actions: dict[str, dict] = {}
        for device_id, entity_id in device_map.items():
            matching = [s for s in enabled_schedules if device_id in (s.get("device_ids") or [])]
            if not matching:
                continue
            best = None
            best_time = None
            for s in matching:
                t = _get_last_fired(s)
                if t and (best_time is None or t > best_time):
                    best_time = t
                    best = s
            if not best:
                continue
            sc = best.get("start_conf") or {}
            # Native schedule setpoint: the single value for non-auto modes; for
            # auto (heat_cool) it carries the COOL/high value. The HEAT/low value
            # for auto lives in the local tag (the mode-1 schedule API limits the
            # native setpoint to the auto range 19.5-28.5C, too high for heating).
            sp_schedule_celsius = _get_setpoint_celsius(best)
            sp_heat_celsius = None
            if tag_store and sc.get("mode") == 1:
                tags = tag_store.get_tags(best.get("_id", ""))
                sp_heat_celsius = tags.get("setpoint_heat")
            actions[entity_id] = {
                "mode": SCHEDULE_MODE_TO_HVAC.get(sc.get("mode")),
                "setpoint_celsius": sp_schedule_celsius,
                "setpoint_heat_celsius": sp_heat_celsius,
                "schedule_name": best.get("name"),
            }

        if not actions:
            return

        def _to_ha_temp(celsius):
            return round(celsius * 9 / 5 + 32) if ha_fahrenheit else celsius

        for entity_id, action in actions.items():
            sp_celsius = action["setpoint_celsius"]
            sp_heat_celsius = action["setpoint_heat_celsius"]

            _LOGGER.info(
                "apply_active_schedules: %s → schedule '%s', mode=%s, setpoint(cool/single)=%s°C, setpoint_heat=%s°C",
                entity_id,
                action["schedule_name"],
                action["mode"],
                sp_celsius,
                sp_heat_celsius,
            )

            if action["mode"]:
                try:
                    await hass.services.async_call(
                        "climate",
                        "set_hvac_mode",
                        {"entity_id": entity_id, "hvac_mode": action["mode"]},
                        blocking=True,
                    )
                except Exception:
                    _LOGGER.exception("Failed to set HVAC mode for %s", entity_id)
            if action["mode"] == "heat_cool" and sp_celsius is not None and sp_heat_celsius is not None:
                try:
                    await hass.services.async_call(
                        "climate",
                        "set_temperature",
                        {
                            "entity_id": entity_id,
                            # heat/low from the local tag; cool/high from the
                            # native schedule setpoint
                            "target_temp_low": _to_ha_temp(sp_heat_celsius),
                            "target_temp_high": _to_ha_temp(sp_celsius),
                        },
                        blocking=True,
                    )
                except Exception:
                    _LOGGER.exception("Failed to set dual temperature for %s", entity_id)
            elif sp_celsius is not None:
                temp = _to_ha_temp(sp_celsius)
                try:
                    await hass.services.async_call(
                        "climate",
                        "set_temperature",
                        {"entity_id": entity_id, "temperature": temp},
                        blocking=True,
                    )
                except Exception:
                    _LOGGER.exception("Failed to set temperature for %s", entity_id)

        _LOGGER.info(
            "Applied active schedule settings to %d zone(s): %s",
            len(actions),
            ", ".join(actions.keys()),
        )

    hass.services.async_register(
        DOMAIN,
        "get_installation_schedules",
        async_get_installation_schedules,
        schema=GET_SCHEDULES_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )

    hass.services.async_register(
        DOMAIN,
        "delete_installation_schedule",
        async_delete_installation_schedule,
        schema=DELETE_SCHEDULE_SCHEMA,
    )

    # NOTE: "delete_installation_schedules" (delete ALL) has been intentionally
    # removed. It is far too dangerous to expose as a service with no
    # confirmation mechanism. Use single-delete instead.

    hass.services.async_register(
        DOMAIN,
        "post_installation_schedule",
        async_post_installation_schedule,
        schema=POST_SCHEDULE_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )

    hass.services.async_register(
        DOMAIN,
        "patch_installation_schedule",
        async_patch_installation_schedule,
        schema=PATCH_SCHEDULE_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )

    hass.services.async_register(
        DOMAIN,
        "patch_installation_schedules_activate",
        async_patch_installation_schedules_activate,
        schema=PATCH_SCHEDULES_ACTIVATE_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )

    hass.services.async_register(
        DOMAIN,
        "toggle_schedule",
        async_toggle_schedule,
        schema=TOGGLE_SCHEDULE_SCHEMA,
    )

    async def async_get_schedule_tags(call: ServiceCall) -> dict:
        """Get all schedule tags."""
        tag_store = hass.data.get(DOMAIN, {}).get("tag_store")
        if not tag_store:
            return {"tags": {}}
        return {"tags": tag_store.get_all_tags()}

    async def async_set_schedule_tags(call: ServiceCall) -> None:
        """Set tags for a schedule."""
        tag_store = hass.data.get(DOMAIN, {}).get("tag_store")
        if not tag_store:
            raise HomeAssistantError("Tag store not initialized")
        schedule_id = call.data[ATTR_SCHEDULE_ID]
        current = tag_store.get_tags(schedule_id)
        season = call.data.get(ATTR_SEASON, current["season"])
        away = call.data.get(ATTR_AWAY, current["away"])
        setpoint_heat = call.data.get(ATTR_SETPOINT_HEAT, current.get("setpoint_heat"))
        await tag_store.set_tags(schedule_id, season, away, setpoint_heat)

    hass.services.async_register(
        DOMAIN,
        "get_schedule_tags",
        async_get_schedule_tags,
        schema=GET_SCHEDULE_TAGS_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )

    hass.services.async_register(
        DOMAIN,
        "set_schedule_tags",
        async_set_schedule_tags,
        schema=SET_SCHEDULE_TAGS_SCHEMA,
    )
