"""TMS export logic (no Home Assistant needed): python3 -m pytest tests/test_tms_logic.py"""

from datetime import datetime
import os
import pathlib
import sys
import xml.etree.ElementTree as ET

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parents[1] / "custom_components" / "mars_kinokasse"))
import tms_logic as t  # noqa: E402

HERE = pathlib.Path(__file__).parent
MUSEUM = (HERE / "sample_export.xml").read_bytes()
ATELIER = (HERE / "sample_atelier.xml").read_bytes()


def test_parse_link():
    src = t.parse_link("http://192.168.61.120:3090/GetRoWo?GetRoWoID=abc&amp;GetRoWoPass=x%26y")
    assert src == t.Source("192.168.61.120", 3090, "abc", "x&y")
    assert t.parse_link("10.0.0.1:3080/GetRoWo?getrowoid=a&getrowopass=b").port == 3080
    for bad in ("", "http://h:1/GetRoWo?GetRoWoID=a", "http://h:x/GetRoWo?GetRoWoID=a&GetRoWoPass=b"):
        with pytest.raises(t.LinkError):
            t.parse_link(bad)


def test_fields():
    shows, names = t.parse_rowo(ATELIER)
    assert names == {1: "Kino ATELIER"}
    a, b = shows
    assert (a.film_id, a.depth, a.version, a.viewers) == ("292788", "2D", "D", 2)
    assert b.film_id.startswith("T") and b.film_id == t.film_id("0", "spät & spätér (omdu)")
    assert (b.depth, b.version, b.title) == ("3D", "OmU", "Spät & Spätér (OmdU)")
    assert b.end == datetime(2026, 11, 17, 1, 0)  # after midnight
    assert t.film_version("O") == "OV" and t.film_version("") == "" and t.film_depth("") == "unknown"


def test_numbering_and_xml():
    m_shows, m_names = t.parse_rowo(MUSEUM)
    a_shows, a_names = t.parse_rowo(ATELIER)
    auds = t.number_screens([t.screens_of(m_shows, m_names), t.screens_of(a_shows, a_names)])
    assert [(a.number, a.source, a.screen_nr) for a in auds] == [(1, 0, 1), (2, 0, 3), (3, 1, 1)]
    assert auds[2].capacity == 75 and auds[0].capacity == 381
    rows, unknown = t.combine({0: m_shows, 1: a_shows}, auds)
    assert not unknown and len(rows) == 6
    xml = t.build_xml(rows)
    assert xml.startswith(b'<?xml version="1.0" encoding="UTF-8"?>\n<Shows>')
    root = ET.fromstring(xml)
    first = root.find("Show")
    assert [c.tag for c in first] == list(t.FIELD_ORDER)
    assert first.findtext("ShowStart") == "2026-11-16T17:00:00"
    starts = [s.findtext("ShowStart") for s in root]
    assert starts == sorted(starts)
    atelier = [s for s in root if s.findtext("AuditoriumNumber") == "3"]
    assert len(atelier) == 2 and atelier[1].findtext("AuditoriumCapacity") == "75"
    assert "Spätér".encode() in xml


def test_unknown_screen():
    shows, _ = t.parse_rowo(ATELIER)
    rows, unknown = t.combine({0: shows}, [t.Auditorium(1, 0, 2, "x", 1)])
    assert rows == [] and unknown == {(0, 1)}


def test_xsd():
    """Validate against the Cine Digital XSD if available (not part of the repo)."""
    xsd = os.environ.get("TMS_XSD", "/mnt/project-files/tms-spielplan/TicketingStandardXSD.xsd")
    lxml = pytest.importorskip("lxml.etree")
    if not os.path.exists(xsd):
        pytest.skip("XSD nicht vorhanden")
    m_shows, m_names = t.parse_rowo(MUSEUM)
    a_shows, a_names = t.parse_rowo(ATELIER)
    auds = t.number_screens([t.screens_of(m_shows, m_names), t.screens_of(a_shows, a_names)])
    rows, _ = t.combine({0: m_shows, 1: a_shows}, auds)
    schema = lxml.XMLSchema(lxml.parse(xsd))
    assert schema.validate(lxml.fromstring(t.build_xml(rows))), schema.error_log
