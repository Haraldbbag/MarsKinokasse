"""TMS export: several MARS GetRoWo exports -> one Cine Digital "Ticketing Standard" XML.

Pure Python (no Home Assistant imports), so it can be tested on its own.

Cine Digital schema (TicketingStandardXSD):
    <Shows><Show>
      AuditoriumNumber (int), ShowStart (dateTime), ShowEnd (dateTime), FilmId, FilmTitle,
      FilmDepth ("2D"/"3D"/"unknown"), FilmVersion, AuditoriumCapacity (int), SpectatorsNumber (int)
    </Show>...</Shows>
Times are local wall-clock times without zone, e.g. 2016-03-11T16:00:00.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlsplit
import xml.etree.ElementTree as ET
import zlib

FIELD_ORDER = (
    "AuditoriumNumber",
    "ShowStart",
    "ShowEnd",
    "FilmId",
    "FilmTitle",
    "FilmDepth",
    "FilmVersion",
    "AuditoriumCapacity",
    "SpectatorsNumber",
)

VERSION_MAP = {"D": "D", "U": "OmU", "O": "OV"}


class LinkError(ValueError):
    """The link is not a GetRoWo link."""


class ExportParseError(ValueError):
    """The answer is no GetRoWo export."""


@dataclass(frozen=True)
class Source:
    host: str
    port: int
    user: str
    password: str

    @property
    def label(self) -> str:
        return f"{self.host}:{self.port}"

    def as_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> Source:
        return cls(d["host"], int(d["port"]), d["user"], d["password"])


def parse_link(link: str) -> Source:
    """'http://192.168.61.120:3090/GetRoWo?GetRoWoID=x&GetRoWoPass=y' -> Source."""
    link = (link or "").strip().replace("&amp;", "&")
    if "://" not in link:
        link = "http://" + link
    parts = urlsplit(link)
    query = {k.lower(): v[0] for k, v in parse_qs(parts.query).items() if v}
    user = query.get("getrowoid")
    password = query.get("getrowopass")
    if not parts.hostname or not user or not password:
        raise LinkError(link)
    try:
        port = parts.port or 80
    except ValueError as err:
        raise LinkError(link) from err
    return Source(parts.hostname, port, user, password)


@dataclass(frozen=True)
class TmsShow:
    screen_nr: int
    start: datetime  # naive local time
    end: datetime
    film_id: str
    title: str
    depth: str
    version: str
    viewers: int
    available: int | None

    def to_store(self) -> dict:
        d = asdict(self)
        d["start"] = self.start.isoformat()
        d["end"] = self.end.isoformat()
        return d

    @classmethod
    def from_store(cls, d: dict) -> TmsShow:
        return cls(
            screen_nr=int(d["screen_nr"]),
            start=datetime.fromisoformat(d["start"]),
            end=datetime.fromisoformat(d["end"]),
            film_id=str(d["film_id"]),
            title=str(d["title"]),
            depth=str(d["depth"]),
            version=str(d["version"]),
            viewers=int(d["viewers"]),
            available=None if d.get("available") is None else int(d["available"]),
        )


@dataclass(frozen=True)
class ScreenInfo:
    screen_nr: int
    name: str
    capacity: int | None  # most frequent Viewer + still_available
    shows: int


def _int(text: str | None) -> int | None:
    try:
        return int(text) if text not in (None, "") else None
    except ValueError:
        return None


def film_id(edi: str, title: str) -> str:
    """EDI film number; if missing ('' or '0') a stable id derived from the title."""
    edi = (edi or "").strip()
    if edi and edi != "0":
        return edi
    return f"T{zlib.crc32(title.strip().casefold().encode('utf-8')):08X}"


def film_depth(show3d: str) -> str:
    v = (show3d or "").strip().lower()
    if v == "true":
        return "3D"
    if v == "false":
        return "2D"
    return "unknown"


def film_version(deovomu: str) -> str:
    v = (deovomu or "").strip()
    return VERSION_MAP.get(v.upper(), v)


def _local(text: str) -> datetime:
    return datetime.strptime(text.strip(), "%Y-%m-%d %H:%M")


def parse_rowo(data: bytes) -> tuple[list[TmsShow], dict[int, str]]:
    """Shows and screen names (ScreenNr -> ScreenName) of a GetRoWo export."""
    try:
        root = ET.fromstring(data)
    except ET.ParseError as err:
        raise ExportParseError(f"Kein gültiges XML: {err}") from err
    if root.tag != "ROWO_Export":
        raise ExportParseError(f"Unerwartete Antwort ({root.tag})")
    shows: list[TmsShow] = []
    names: dict[int, str] = {}
    for el in root.findall("Show"):
        g = lambda tag: (el.findtext(tag) or "").strip()  # noqa: E731
        screen = _int(g("ScreenNr"))
        if screen is None or not g("ShowTime"):
            continue
        try:
            start = _local(g("ShowTime"))
            end = _local(g("ShowEndTime")) if g("ShowEndTime") else start
        except ValueError:
            continue
        if end < start:  # ends after midnight
            end += timedelta(days=1)
        names.setdefault(screen, g("ScreenName") or g("Screen") or f"Saal {screen}")
        title = g("Title")
        shows.append(
            TmsShow(
                screen_nr=screen,
                start=start,
                end=end,
                film_id=film_id(g("EDIFilmNumber"), title),
                title=title,
                depth=film_depth(g("Show3d")),
                version=film_version(g("deovomu")),
                viewers=_int(g("Viewer")) or 0,
                available=_int(g("still_available")),
            )
        )
    return shows, names


def screens_of(shows: list[TmsShow], names: dict[int, str]) -> list[ScreenInfo]:
    """Screens found in one export, sorted by ScreenNr, with the usual capacity."""
    result: list[ScreenInfo] = []
    for nr in sorted(names):
        own = [s for s in shows if s.screen_nr == nr]
        caps = Counter(s.viewers + s.available for s in own if s.available is not None)
        result.append(
            ScreenInfo(nr, names[nr], caps.most_common(1)[0][0] if caps else None, len(own))
        )
    return result


@dataclass(frozen=True)
class Auditorium:
    number: int  # number in the TMS
    source: int  # index of the source (0 = Kasse 1)
    screen_nr: int  # ScreenNr in that source
    name: str
    capacity: int

    def as_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> Auditorium:
        return cls(int(d["number"]), int(d["source"]), int(d["screen_nr"]), str(d["name"]),
                   int(d["capacity"]))


def number_screens(per_source: list[list[ScreenInfo]]) -> list[Auditorium]:
    """Number the screens one after the other: all of Kasse 1, then Kasse 2, ..."""
    result: list[Auditorium] = []
    n = 0
    for idx, screens in enumerate(per_source):
        for sc in screens:
            n += 1
            result.append(Auditorium(n, idx, sc.screen_nr, sc.name, sc.capacity or 0))
    return result


def combine(
    per_source: dict[int, list[TmsShow]], auditoriums: list[Auditorium]
) -> tuple[list[tuple[Auditorium, TmsShow]], set[tuple[int, int]]]:
    """Map the shows to the TMS auditoriums. Returns (rows sorted by start, unknown screens)."""
    lookup = {(a.source, a.screen_nr): a for a in auditoriums}
    rows: list[tuple[Auditorium, TmsShow]] = []
    unknown: set[tuple[int, int]] = set()
    for idx, shows in per_source.items():
        for s in shows:
            aud = lookup.get((idx, s.screen_nr))
            if aud is None:
                unknown.add((idx, s.screen_nr))
                continue
            rows.append((aud, s))
    rows.sort(key=lambda r: (r[1].start, r[0].number))
    return rows, unknown


def build_xml(rows: list[tuple[Auditorium, TmsShow]]) -> bytes:
    root = ET.Element("Shows")
    for aud, s in rows:
        el = ET.SubElement(root, "Show")
        values = {
            "AuditoriumNumber": aud.number,
            "ShowStart": s.start.strftime("%Y-%m-%dT%H:%M:%S"),
            "ShowEnd": s.end.strftime("%Y-%m-%dT%H:%M:%S"),
            "FilmId": s.film_id,
            "FilmTitle": s.title,
            "FilmDepth": s.depth,
            "FilmVersion": s.version,
            "AuditoriumCapacity": aud.capacity,
            "SpectatorsNumber": s.viewers,
        }
        for key in FIELD_ORDER:
            ET.SubElement(el, key).text = str(values[key])
    ET.indent(root, space="  ")
    return b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="utf-8") + b"\n"
