"""TMS export of a Kasse entry: own Kasse + up to 2 more -> one Cine Digital XML over HTTP.

Configured in the options of the Kasse entry ('Kassen zusammenführen'), stored in
entry.options[CONF_TMS] = {sources: [...extra Kassen], auditoriums: [...], token: ...}.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
import hmac
import logging
from typing import Any

from aiohttp import web

from homeassistant.components.http import HomeAssistantView
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.network import NoURLAvailableError, get_url
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import CoordinatorEntity, DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .const import (
    CONF_AUDITORIUMS,
    CONF_SOURCES,
    CONF_TMS,
    CONF_TOKEN,
    DEFAULT_SCAN_MINUTES,
    DOMAIN,
    STORE_VERSION,
    TICK_SECONDS,
    TMS_PATH,
    TMS_PATH_TOKEN,
)
from .coordinator import MarsCoordinator, MarsError, fetch_export
from .tms_logic import (
    Auditorium,
    ExportParseError,
    Source,
    TmsShow,
    build_xml,
    combine,
    parse_rowo,
)

_LOGGER = logging.getLogger(__name__)

KEEP_PAST = timedelta(days=1)  # cached shows older than this are not exported any more


def tms_config(entry: ConfigEntry) -> dict[str, Any] | None:
    """The TMS export settings of a Kasse entry, None if 'Kassen zusammenführen' is off."""
    cfg = entry.options.get(CONF_TMS)
    return cfg if isinstance(cfg, dict) and cfg.get(CONF_AUDITORIUMS) else None


def own_source(entry: ConfigEntry) -> Source:
    d = entry.data
    return Source(str(d["host"]), int(d["port"]), d["user_id"], d["password"])


PENDING = "pending"


def kasse_coordinator(
    hass: HomeAssistant, src: Source
) -> tuple[MarsCoordinator, ConfigEntry] | str | None:
    """A 'Kasse MARS' entry that already reads this Kasse.

    PENDING: such an entry exists but is still starting (do not poll the Kasse twice).
    None: there is none (or it is disabled / failed) -> own fetch.
    """
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.disabled_by is not None:
            continue
        d = entry.data
        if not (
            str(d.get("host")) == src.host
            and int(d.get("port", 0)) == src.port
            and d.get("user_id") == src.user
        ):
            continue
        if entry.state is ConfigEntryState.LOADED and isinstance(
            getattr(entry, "runtime_data", None), MarsCoordinator
        ):
            return entry.runtime_data, entry
        if entry.state in (ConfigEntryState.NOT_LOADED, ConfigEntryState.SETUP_IN_PROGRESS):
            return PENDING
    return None


def export_url(hass: HomeAssistant, token: str) -> str:
    path = f"{TMS_PATH}?token={token}"
    try:
        return get_url(hass, allow_external=False, prefer_external=False) + path
    except NoURLAvailableError:
        return path


@dataclass
class SourceState:
    ok: bool = False
    error: str | None = None
    updated: datetime | None = None
    via: str = "eigener Abruf"
    shows: list[TmsShow] = field(default_factory=list)


@dataclass
class TmsData:
    sources: list[SourceState]
    xml: bytes = b""
    rows_per_auditorium: dict[int, int] = field(default_factory=dict)
    unknown: list[str] = field(default_factory=list)
    last_request: datetime | None = None
    last_request_from: str | None = None


class TmsCoordinator(DataUpdateCoordinator[TmsData]):
    config_entry: ConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, cfg: dict[str, Any], own: MarsCoordinator
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {entry.title} TMS",
            update_interval=timedelta(seconds=TICK_SECONDS),
        )
        self.own = own
        self.sources = [own_source(entry)] + [Source.from_dict(s) for s in cfg[CONF_SOURCES]]
        self.auditoriums = [Auditorium.from_dict(a) for a in cfg[CONF_AUDITORIUMS]]
        self.token: str = cfg[CONF_TOKEN]
        self.scan = timedelta(minutes=DEFAULT_SCAN_MINUTES)
        self._session = async_get_clientsession(hass)
        self._store: Store[dict[str, Any]] = Store(
            hass, STORE_VERSION, f"{DOMAIN}_tms_{entry.entry_id}"
        )
        self._last_try: list[datetime | None] = [None] * len(self.sources)
        self._state = TmsData(sources=[SourceState() for _ in self.sources])

    async def async_load(self) -> None:
        stored = await self._store.async_load() or {}
        for idx, raw in enumerate(stored.get("sources", [])[: len(self.sources)]):
            st = self._state.sources[idx]
            try:
                st.shows = [TmsShow.from_store(s) for s in raw.get("shows", [])]
            except (KeyError, ValueError, TypeError):
                st.shows = []
            if raw.get("updated"):
                st.updated = dt_util.parse_datetime(raw["updated"])
        self._build()

    def _save(self) -> None:
        self._store.async_delay_save(
            lambda: {
                "sources": [
                    {
                        "updated": st.updated.isoformat() if st.updated else None,
                        "shows": [s.to_store() for s in st.shows],
                    }
                    for st in self._state.sources
                ]
            },
            10,
        )

    def _accept(self, idx: int, raw: bytes, when: datetime) -> bool:
        st = self._state.sources[idx]
        try:
            shows, _names = parse_rowo(raw)
        except ExportParseError as err:
            self._fail(idx, str(err))
            return False
        st.shows = shows
        st.updated = when
        if not st.ok and st.error:
            _LOGGER.info("TMS-Export: Kasse %s wieder lesbar", idx + 1)
        st.ok = True
        st.error = None
        return True

    def _fail(self, idx: int, error: str) -> None:
        st = self._state.sources[idx]
        if st.ok or st.error is None:
            _LOGGER.warning(
                "TMS-Export: Kasse %s (%s) nicht lesbar: %s (letzter Stand bleibt)",
                idx + 1, self.sources[idx].label, error,
            )
        st.ok = False
        st.error = error

    async def _update_source(self, idx: int, now: datetime) -> bool:
        src = self.sources[idx]
        st = self._state.sources[idx]
        shared = (self.own, self.config_entry) if idx == 0 else kasse_coordinator(self.hass, src)
        if shared == PENDING:
            return False
        if shared is not None:
            kasse, kentry = shared  # type: ignore[misc]
            st.via = f"Eintrag „{kentry.title}“"
            if kasse.last_raw is not None and kasse.last_raw_time is not None and (
                st.updated is None or kasse.last_raw_time > st.updated
            ):
                return self._accept(idx, kasse.last_raw, kasse.last_raw_time)
            kd = kasse.data
            if kd is not None and not kd.mars_ok and kd.mars_error:
                st.ok = False
                st.error = kd.mars_error
            elif kasse.last_raw is not None:
                st.ok, st.error = True, None
            return False
        st.via = "eigener Abruf"
        last = self._last_try[idx]
        if last is not None and now - last < self.scan:
            return False
        self._last_try[idx] = now
        try:
            raw = await fetch_export(self._session, src.host, src.port, src.user, src.password)
        except MarsError as err:
            self._fail(idx, str(err))
            return False
        return self._accept(idx, raw, now)

    def _build(self) -> None:
        cutoff = dt_util.now().replace(tzinfo=None) - KEEP_PAST
        per_source = {
            idx: [s for s in st.shows if s.end >= cutoff]
            for idx, st in enumerate(self._state.sources)
        }
        rows, unknown = combine(per_source, self.auditoriums)
        self._state.xml = build_xml(rows)
        counts = {a.number: 0 for a in self.auditoriums}
        for aud, _s in rows:
            counts[aud.number] += 1
        self._state.rows_per_auditorium = counts
        self._state.unknown = [f"Kasse {i + 1}, Saal {nr}" for i, nr in sorted(unknown)]
        issue_id = f"unknown_screens_{self.config_entry.entry_id}"
        if self._state.unknown:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="unknown_screens",
                translation_placeholders={
                    "title": self.config_entry.title,
                    "screens": ", ".join(self._state.unknown),
                },
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    async def _async_update_data(self) -> TmsData:
        now = dt_util.now()
        changed = False
        for idx in range(len(self.sources)):
            changed |= await self._update_source(idx, now)
        if changed:
            self._save()
        self._build()
        return self._state

    @callback
    def note_request(self, remote: str | None) -> None:
        self._state.last_request = dt_util.now()
        self._state.last_request_from = remote
        self.async_update_listeners()


# ---------------------------------------------------------------- HTTP


def _find(hass: HomeAssistant, token: str | None) -> TmsCoordinator | None:
    if not token:
        return None
    for entry in hass.config_entries.async_entries(DOMAIN):
        coord = getattr(getattr(entry, "runtime_data", None), "tms", None)
        if isinstance(coord, TmsCoordinator) and hmac.compare_digest(coord.token, token):
            return coord
    return None


def _respond(request: web.Request, token: str | None) -> web.Response:
    hass: HomeAssistant = request.app["hass"]
    coord = _find(hass, token)
    if coord is None:
        return web.Response(status=403, text="Forbidden")
    coord.note_request(request.remote)
    data = coord.data
    if data is None or not data.xml:
        return web.Response(status=503, text="Noch keine Daten")
    return web.Response(
        body=data.xml,
        content_type="application/xml",
        charset="utf-8",
        headers={"Cache-Control": "no-store"},
    )


class TmsExportView(HomeAssistantView):
    """GET /api/mars_kinokasse/tms.xml?token=..."""

    url = TMS_PATH
    name = "api:mars_kinokasse:tms"
    requires_auth = False

    async def get(self, request: web.Request) -> web.Response:
        return _respond(request, request.query.get("token"))


class TmsExportTokenView(HomeAssistantView):
    """GET /api/mars_kinokasse/tms/<token>.xml (for systems that do not keep URL parameters)."""

    url = TMS_PATH_TOKEN
    name = "api:mars_kinokasse:tms_token"
    requires_auth = False

    async def get(self, request: web.Request, token: str) -> web.Response:
        return _respond(request, token)


def register_views(hass: HomeAssistant) -> None:
    flags = hass.data.setdefault(DOMAIN, {})
    if flags.get("views"):
        return
    hass.http.register_view(TmsExportView())
    hass.http.register_view(TmsExportTokenView())
    flags["views"] = True


# ---------------------------------------------------------------- entities


class TmsEntity(CoordinatorEntity[TmsCoordinator]):
    _attr_has_entity_name = True

    def __init__(self, coordinator: TmsCoordinator, key: str) -> None:
        super().__init__(coordinator)
        entry = coordinator.config_entry
        self._attr_unique_id = f"{entry.entry_id}_tms_{key}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)})
