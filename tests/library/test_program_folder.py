"""One folder per program: 'Program (station)' with the station's real code."""
from __future__ import annotations

from types import SimpleNamespace as NS

import pytest

from audiobiblio.library.pipelines import library as lib


def _folder(name, code):
    program = NS(name=name, station=NS(code=code))
    return lib.build_program_folder(NS(), NS(series=NS(program=program)))


@pytest.fixture(autouse=True)
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(lib, "_default_library_root", lambda: tmp_path, raising=False)
    monkeypatch.setattr(lib, "default_library_root", lambda: tmp_path)
    return tmp_path


@pytest.mark.parametrize("name,code,expected", [
    ("Archiv Plus", "CRoPlus", "Archiv Plus (CRo+)"),
    ("Radiokniha (CRo+)", "mujrozhlas", "Radiokniha (CRo+)"),
    ("Radiokniha", "CRo2", "Radiokniha (CRo+)"),
    ("Radiokniha", "mujrozhlas", "Radiokniha (CRo+)"),
    ("Mozaika", "CRo3", "Mozaika (CRo3)"),
    ("Darkeri", "mujrozhlas", "Darkeri"),
    ("Studio Leonardo", "CRo-portal", "Studio Leonardo"),
    ("Karbon (CZ)", "CRoRPI", "Karbon (CZ) (CRoRPI)"),
])
def test_folder_name(name, code, expected):
    assert _folder(name, code) == expected


def test_unknown_station_reuses_the_only_existing_folder(root):
    (root / "Mozaika (CRo3)").mkdir()
    assert _folder("Mozaika", "mujrozhlas") == "Mozaika (CRo3)"


def test_unknown_station_with_two_candidates_stays_plain(root):
    (root / "Hajaja (CRo2)").mkdir()
    (root / "Hajaja (CRoJun)").mkdir()
    assert _folder("Hajaja", "mujrozhlas") == "Hajaja"
