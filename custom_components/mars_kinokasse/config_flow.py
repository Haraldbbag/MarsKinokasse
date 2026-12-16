"""Config flow of the MARS Kinokasse.

Options of a Kasse entry: a menu with
- 'settings': screens, scan interval, tolerance, calendars (as before),
- 'merge': 'Kassen zusammenführen (TMS-Export)': this Kasse = Kasse 1, plus up to 2 more Kassen,
  their screens are numbered one after the other and exported as one Cine Digital XML.
"""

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
    CONF_DAY_START,
    CONF_KEEP_DAYS,
    CONF_LINK,
    CONF_MERGE,
    CONF_SCAN_MINUTES,
    CONF_SCREENS,
    CONF_SOURCES,
    CONF_TMS,
    CONF_TOKEN,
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
    MAX_EXTRA_SOURCES,
)
from .coordinator import MarsError, fetch_export
from .logic import MarsParseError, parse_export
from .tms import export_url, kasse_coordinator, own_source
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


async def _raw_for(hass, src: Source) -> bytes:
    """Export of one Kasse: from a running Kasse entry if there is one, else fetched."""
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


class MarsConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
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
            step_id="user", data_schema=self.add_suggested_values_to_schema(schema, user_input or {}),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(entry: ConfigEntry) -> OptionsFlow:
        return MarsOptionsFlow()


class MarsOptionsFlow(OptionsFlow):
    def __init__(self) -> None:
        self._sources: list[Source] = []  # all Kassen, [0] = this one
        self._auditoriums: list[Auditorium] = []

    def _save(self, **changes: Any) -> ConfigFlowResult:
        """Keep the other options (settings vs. TMS) when one part is changed."""
        options = {**self.config_entry.options, **changes}
        return self.async_create_entry(data={k: v for k, v in options.items() if v is not None})

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(step_id="init", menu_options=["settings", "merge"])

    # ------------------------------------------------------------ settings

    async def async_step_settings(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        o = self.config_entry.options
        if user_input is not None:
            # calendars left empty are removed
            cleared = {
                CONF_CALENDAR.format(n): None
                for n in range(1, 10)
                if CONF_CALENDAR.format(n) not in user_input
            }
            return self._save(**cleared, **user_input)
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
        return self.async_show_form(step_id="settings", data_schema=vol.Schema(fields))

    # ------------------------------------------------------------ Kassen zusammenführen

    def _tms(self) -> dict[str, Any]:
        cfg = self.config_entry.options.get(CONF_TMS)
        return cfg if isinstance(cfg, dict) else {}

    async def async_step_merge(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        cfg = self._tms()
        if user_input is not None:
            if not user_input[CONF_MERGE]:
                return self._save(**{CONF_TMS: None})
            return await self.async_step_links()
        link = export_url(self.hass, cfg[CONF_TOKEN]) if cfg.get(CONF_TOKEN) else "–"
        schema = vol.Schema({vol.Required(CONF_MERGE, default=bool(cfg)): bool})
        return self.async_show_form(
            step_id="merge", data_schema=schema, description_placeholders={"link": link}
        )

    async def async_step_links(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        placeholders = {"kasse": "", "own": own_source(self.config_entry).label}
        if user_input is not None:
            errors, kasse = await self._read_links(user_input)
            placeholders["kasse"] = kasse
            if not errors:
                return await self.async_step_screens()
        defaults = user_input or {
            CONF_LINK.format(i + 2): _link(src)
            for i, src in enumerate(self._tms().get(CONF_SOURCES, []))
        }
        fields: dict[Any, Any] = {
            vol.Optional(
                CONF_LINK.format(n), description={"suggested_value": defaults.get(CONF_LINK.format(n))}
            ): str
            for n in range(2, MAX_EXTRA_SOURCES + 2)
        }
        return self.async_show_form(
            step_id="links", data_schema=vol.Schema(fields), errors=errors,
            description_placeholders=placeholders,
        )

    async def _read_links(self, user_input: dict[str, Any]) -> tuple[dict[str, str], str]:
        errors: dict[str, str] = {}
        info = ""
        sources = [own_source(self.config_entry)]
        links = [(CONF_LINK.format(n), (user_input.get(CONF_LINK.format(n)) or "").strip())
                 for n in range(2, MAX_EXTRA_SOURCES + 2)]
        for key, link in links:
            if not link:
                continue
            try:
                src = parse_link(link)
            except LinkError:
                errors[key] = "invalid_link"
                continue
            if any(s.host == src.host and s.port == src.port for s in sources):
                errors[key] = "duplicate_link"
                continue
            sources.append(src)
        if not errors and len(sources) < 2:
            errors["base"] = "no_link"
        if errors:
            return errors, info
        per_source = []
        for n, src in enumerate(sources, start=1):
            try:
                shows, names = parse_rowo(await _raw_for(self.hass, src))
            except MarsError as err:
                return {"base": "cannot_connect_kasse"}, f"Kasse {n} ({src.label}): {err}"
            except ExportParseError:
                return {"base": "invalid_answer_kasse"}, f"Kasse {n} ({src.label})"
            per_source.append(screens_of(shows, names))
        self._sources = sources
        # keep capacities set before for the same Kasse + Saal
        old_sources = [own_source(self.config_entry)] + [
            Source.from_dict(s) for s in self._tms().get(CONF_SOURCES, [])
        ]
        old = {
            (old_sources[a["source"]].label, a["screen_nr"]): a["capacity"]
            for a in self._tms().get(CONF_AUDITORIUMS, [])
            if a["source"] < len(old_sources)
        }
        self._auditoriums = [
            Auditorium(a.number, a.source, a.screen_nr, a.name,
                       old.get((sources[a.source].label, a.screen_nr), a.capacity))
            for a in number_screens(per_source)
        ]
        return {}, info

    async def async_step_screens(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            self._auditoriums = [
                Auditorium(a.number, a.source, a.screen_nr, a.name,
                           int(user_input.get(CONF_CAPACITY.format(a.number), a.capacity)))
                for a in self._auditoriums
            ]
            token = self._tms().get(CONF_TOKEN) or secrets.token_urlsafe(18)
            return self._save(
                **{
                    CONF_TMS: {
                        CONF_SOURCES: [s.as_dict() for s in self._sources[1:]],
                        CONF_AUDITORIUMS: [a.as_dict() for a in self._auditoriums],
                        CONF_TOKEN: token,
                    }
                }
            )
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
        return self.async_show_form(
            step_id="screens",
            data_schema=vol.Schema(fields),
            description_placeholders={"table": "\n".join(lines)},
        )
