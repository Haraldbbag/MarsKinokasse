"""Config flow of the MARS Kinokasse."""

from __future__ import annotations

import secrets
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_HOST, CONF_NAME, CONF_PASSWORD, CONF_PORT
from homeassistant.core import callback
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util

from .const import (
    CONF_AUDITORIUMS,
    CONF_CALENDAR,
    CONF_CAPACITY,
    CONF_KIND,
    CONF_LINK,
    CONF_MERGE,
    CONF_SOURCES,
    CONF_TOKEN,
    KIND_TMS,
    MAX_SOURCES,
    CONF_DAY_START,
    CONF_KEEP_DAYS,
    CONF_SCAN_MINUTES,
    CONF_SCREENS,
    CONF_TOLERANCE,
    CONF_USER,
    DEFAULT_CALENDAR,
    DEFAULT_DAY_START,
    DEFAULT_KEEP_DAYS,
    DEFAULT_PORT,
    DEFAULT_SCAN_MINUTES,
    DEFAULT_SCREENS,
    DEFAULT_TOLERANCE,
    DOMAIN,
)
from .coordinator import MarsError, fetch_export
from .logic import MarsParseError, parse_export
from .tms import export_url, is_tms, kasse_coordinator
from .tms_logic import (
    Auditorium,
    ExportParseError,
    LinkError,
    Source,
    number_screens,
    parse_link,
    parse_rowo,
    screens_of,
)


async def _validate(hass, data: dict[str, Any]) -> int:
    raw = await fetch_export(
        async_get_clientsession(hass), data[CONF_HOST], int(data[CONF_PORT]),
        data[CONF_USER], data[CONF_PASSWORD],
    )
    return len(parse_export(raw, dt_util.get_default_time_zone()))


class TmsSteps:
    """Shared steps of the TMS export (setup and options): links -> screens."""

    hass: Any
    _merge: bool
    _sources: list[Source]
    _auditoriums: list[Auditorium]

    def _links_schema(self, defaults: dict[str, Any]) -> vol.Schema:
        count = MAX_SOURCES if self._merge else 1
        fields: dict[Any, Any] = {}
        for n in range(1, count + 1):
            key = CONF_LINK.format(n)
            marker = vol.Required if n == 1 else vol.Optional
            fields[marker(key, description={"suggested_value": defaults.get(key)})] = str
        return vol.Schema(fields)

    async def _read_links(self, user_input: dict[str, Any]) -> tuple[dict[str, str], dict[str, str]]:
        errors: dict[str, str] = {}
        placeholders: dict[str, str] = {"kasse": ""}
        count = MAX_SOURCES if self._merge else 1
        sources: list[Source] = []
        per_source = []
        for n in range(1, count + 1):
            link = (user_input.get(CONF_LINK.format(n)) or "").strip()
            if not link:
                continue
            try:
                src = parse_link(link)
            except LinkError:
                errors[CONF_LINK.format(n)] = "invalid_link"
                continue
            if any(s.host == src.host and s.port == src.port for s in sources):
                errors[CONF_LINK.format(n)] = "duplicate_link"
                continue
            try:
                raw = await _raw_for(self.hass, src)
                shows, names = parse_rowo(raw)
            except MarsError as err:
                errors["base"] = "cannot_connect_kasse"
                placeholders["kasse"] = f"Kasse {len(sources) + 1} ({src.label}): {err}"
                continue
            except ExportParseError:
                errors["base"] = "invalid_answer_kasse"
                placeholders["kasse"] = f"Kasse {len(sources) + 1} ({src.label})"
                continue
            sources.append(src)
            per_source.append(screens_of(shows, names))
        if not errors and not sources:
            errors["base"] = "no_link"
        if not errors:
            self._sources = sources
            self._auditoriums = number_screens(per_source)
        return errors, placeholders

    def _screens_form(self, step_id: str, errors: dict[str, str] | None = None):
        lines = ["| TMS-Saal | Kasse | Saal in der Kasse |", "|---|---|---|"]
        for a in self._auditoriums:
            lines.append(
                f"| **{a.number}** | Kasse {a.source + 1} ({self._sources[a.source].label}) "
                f"| {a.screen_nr} · {a.name} |"
            )
        fields: dict[Any, Any] = {
            vol.Required(CONF_CAPACITY.format(a.number), default=a.capacity or 0): vol.All(
                vol.Coerce(int), vol.Range(0, 5000)
            )
            for a in self._auditoriums
        }
        return self.async_show_form(  # type: ignore[attr-defined]
            step_id=step_id,
            data_schema=vol.Schema(fields),
            errors=errors or {},
            description_placeholders={"table": "\n".join(lines)},
        )

    def _apply_capacities(self, user_input: dict[str, Any]) -> None:
        self._auditoriums = [
            Auditorium(a.number, a.source, a.screen_nr, a.name,
                       int(user_input.get(CONF_CAPACITY.format(a.number), a.capacity)))
            for a in self._auditoriums
        ]

    def _tms_data(self, token: str) -> dict[str, Any]:
        return {
            CONF_KIND: KIND_TMS,
            CONF_MERGE: self._merge,
            CONF_SOURCES: [s.as_dict() for s in self._sources],
            CONF_AUDITORIUMS: [a.as_dict() for a in self._auditoriums],
            CONF_TOKEN: token,
        }


async def _raw_for(hass, src: Source) -> bytes:
    """Export of one Kasse: from a running 'Kasse MARS' entry if there is one, else fetched."""
    shared = kasse_coordinator(hass, src)
    if isinstance(shared, tuple) and shared[0].last_raw is not None:
        return shared[0].last_raw
    return await fetch_export(
        async_get_clientsession(hass), src.host, src.port, src.user, src.password
    )


def _link(src: dict[str, Any]) -> str:
    return (
        f"http://{src['host']}:{src['port']}/GetRoWo?GetRoWoID={src['user']}"
        f"&GetRoWoPass={src['password']}"
    )


class MarsConfigFlow(TmsSteps, ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._name = "TMS-Export"
        self._merge = True
        self._sources = []
        self._auditoriums = []

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(step_id="user", menu_options=["kasse", "tms"])

    async def async_step_tms(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            self._name = user_input[CONF_NAME]
            self._merge = bool(user_input[CONF_MERGE])
            return await self.async_step_tms_links()
        schema = vol.Schema(
            {
                vol.Required(CONF_NAME, default=self._name): str,
                vol.Required(CONF_MERGE, default=self._merge): bool,
            }
        )
        return self.async_show_form(step_id="tms", data_schema=schema)

    async def async_step_tms_links(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        placeholders = {"kasse": ""}
        if user_input is not None:
            errors, placeholders = await self._read_links(user_input)
            if not errors:
                return await self.async_step_tms_screens()
        return self.async_show_form(
            step_id="tms_links",
            data_schema=self._links_schema(user_input or {}),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_tms_screens(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            self._apply_capacities(user_input)
            token = secrets.token_urlsafe(18)
            return self.async_create_entry(
                title=self._name,
                data=self._tms_data(token),
                description="tms_created",
                description_placeholders={"link": export_url(self.hass, token)},
            )
        return self._screens_form("tms_screens")

    async def async_step_kasse(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            await self.async_set_unique_id(f"{user_input[CONF_HOST]}:{user_input[CONF_PORT]}")
            self._abort_if_unique_id_configured()
            try:
                await _validate(self.hass, user_input)
            except MarsError:
                errors["base"] = "cannot_connect"
            except MarsParseError:
                errors["base"] = "invalid_answer"
            else:
                name = user_input.pop(CONF_NAME)
                return self.async_create_entry(title=name, data=user_input)
        schema = vol.Schema(
            {
                vol.Required(CONF_NAME, default="Kasse MARS"): str,
                vol.Required(CONF_HOST): str,
                vol.Required(CONF_PORT, default=DEFAULT_PORT): vol.Coerce(int),
                vol.Required(CONF_USER): str,
                vol.Required(CONF_PASSWORD): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                ),
            }
        )
        return self.async_show_form(
            step_id="kasse", data_schema=self.add_suggested_values_to_schema(schema, user_input or {}),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(entry: ConfigEntry) -> OptionsFlow:
        if is_tms(entry):
            return TmsOptionsFlow()
        return MarsOptionsFlow()


class TmsOptionsFlow(TmsSteps, OptionsFlow):
    """Change links / order, read the screens again, change capacities."""

    def __init__(self) -> None:
        self._merge = True
        self._sources = []
        self._auditoriums = []

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self.async_step_tms_merge()

    async def async_step_tms_merge(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        d = self.config_entry.data
        if user_input is not None:
            self._merge = bool(user_input[CONF_MERGE])
            return await self.async_step_links()
        schema = vol.Schema({vol.Required(CONF_MERGE, default=bool(d.get(CONF_MERGE, True))): bool})
        return self.async_show_form(
            step_id="tms_merge",
            data_schema=schema,
            description_placeholders={"link": export_url(self.hass, d[CONF_TOKEN])},
        )

    async def async_step_links(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        placeholders = {"kasse": ""}
        if user_input is not None:
            errors, placeholders = await self._read_links(user_input)
            if not errors:
                # keep capacities the user set before for the same Kasse + Saal
                old = {
                    (Source.from_dict(self.config_entry.data[CONF_SOURCES][a["source"]]).label,
                     a["screen_nr"]): a["capacity"]
                    for a in self.config_entry.data.get(CONF_AUDITORIUMS, [])
                    if a["source"] < len(self.config_entry.data[CONF_SOURCES])
                }
                self._auditoriums = [
                    Auditorium(a.number, a.source, a.screen_nr, a.name,
                               old.get((self._sources[a.source].label, a.screen_nr), a.capacity))
                    for a in self._auditoriums
                ]
                return await self.async_step_screens()
        defaults = user_input or {
            CONF_LINK.format(i + 1): _link(src)
            for i, src in enumerate(self.config_entry.data.get(CONF_SOURCES, []))
        }
        return self.async_show_form(
            step_id="links",
            data_schema=self._links_schema(defaults),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_screens(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            self._apply_capacities(user_input)
            self.hass.config_entries.async_update_entry(
                self.config_entry, data=self._tms_data(self.config_entry.data[CONF_TOKEN])
            )
            return self.async_create_entry(data={})
        return self._screens_form("screens")


class MarsOptionsFlow(OptionsFlow):
    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        o = self.config_entry.options
        screens = int(o.get(CONF_SCREENS, DEFAULT_SCREENS))
        fields: dict[Any, Any] = {
            vol.Required(CONF_SCREENS, default=screens): vol.All(vol.Coerce(int), vol.Range(1, 9)),
            vol.Required(
                CONF_SCAN_MINUTES, default=o.get(CONF_SCAN_MINUTES, DEFAULT_SCAN_MINUTES)
            ): vol.All(vol.Coerce(int), vol.Range(1, 120)),
            vol.Required(
                CONF_TOLERANCE, default=o.get(CONF_TOLERANCE, DEFAULT_TOLERANCE)
            ): vol.All(vol.Coerce(int), vol.Range(0, 60)),
            vol.Required(
                CONF_DAY_START, default=o.get(CONF_DAY_START, DEFAULT_DAY_START)
            ): selector.TimeSelector(),
            vol.Required(
                CONF_KEEP_DAYS, default=o.get(CONF_KEEP_DAYS, DEFAULT_KEEP_DAYS)
            ): vol.All(vol.Coerce(int), vol.Range(1, 730)),
        }
        for n in range(1, screens + 1):
            key = CONF_CALENDAR.format(n)
            default = o.get(key, DEFAULT_CALENDAR.format(n))
            if default and self.hass.states.get(default) is None and key not in o:
                default = None
            marker = vol.Optional(key, description={"suggested_value": default}) if default else vol.Optional(key)
            fields[marker] = selector.EntitySelector(selector.EntitySelectorConfig(domain="calendar"))
        return self.async_show_form(step_id="init", data_schema=vol.Schema(fields))
