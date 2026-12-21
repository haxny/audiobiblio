"""Narrator from the station's book page ('Čte:' / 'Účinkují:'), and one
work per book when headings differ only by a non-breaking space."""
from __future__ import annotations

from audiobiblio.core.db.models import (
    Asset, AssetStatus, AssetType, Episode, MetadataValue, Program, Series,
    Station, Work,
)
from audiobiblio.library.pipelines.ingest import upsert_from_item
from audiobiblio.library.station_credits import fill_station_credits, parse_book_page

UUID = "c9bd5b0a-662d-3b98-a286-ca9505628652"
ROOT = "https://plus.rozhlas.cz/radiokniha-6483132"
BOOK = "https://plus.rozhlas.cz/radek-galas-otilie-vranska-9659017"


def _page(heading, label="Účinkují", names="Michal Bumbálek, Martin Sláma a Štěpánka Romová"):
    return (f'<h1 class="page-type--serial">{heading}</h1>'
            f'<div data-player=\'{{"uuid":"{UUID}"}}\'></div>'
            f'<div class="a-002__row">\n <strong>{label}:</strong>\n {names}  </div>')


def _book(db, title, author=None, ext_id=UUID, narrator=None):
    st = Station(code="CRoPlus", name="Plus"); db.add(st); db.flush()
    prog = Program(station_id=st.id, name="Radiokniha", url=ROOT); db.add(prog); db.flush()
    ser = Series(program_id=prog.id, name="Radiokniha"); db.add(ser); db.flush()
    w = Work(series_id=ser.id, title=title, author=author); db.add(w); db.flush()
    ep = Episode(work_id=w.id, title="Díl", episode_number=1, ext_id=ext_id,
                 url="https://croaod.cz/x.mp3")
    db.add(ep); db.flush()
    db.add(Asset(episode_id=ep.id, type=AssetType.AUDIO, status=AssetStatus.COMPLETE,
                 file_path="/x.m4a")); db.flush()
    if narrator:
        db.add(MetadataValue(entity_type="episode", entity_id=ep.id, field="narrator",
                             value=narrator, origin="MANUAL", source="t")); db.flush()
    return w, ep


def _fetch(pages):
    def fetch(url):
        return pages[url]
    return fetch


def _listing():
    return '<a href="/radek-galas-otilie-vranska-9659017">kniha</a>'


def _narrators(db, ep):
    return [r.value for r in db.query(MetadataValue).filter_by(
        entity_type="episode", entity_id=ep.id, field="narrator")]


def test_parse_book_page():
    page = parse_book_page(_page("Radek Galaš: Otilie Vranská. Jak s&nbsp;vraždou?"))
    assert page.heading == "Radek Galaš: Otilie Vranská. Jak s vraždou?"
    assert page.narrator == "Michal Bumbalek, Martin Slama, Stepanka Romova"
    assert UUID in page.audio_ids


def test_parse_single_reader():
    assert parse_book_page(_page("X", "Čte", "Věra Kubánková")).narrator == "Vera Kubankova"


def test_parse_credit_in_article_text():
    html = "<h1>X</h1><p>Účinkuje: </strong>Zbyšek Horák<strong><br />Režie: </strong>Jan</p>"
    assert parse_book_page(html).narrator == "Zbysek Horak"


def test_fills_narrator_and_author_matched_by_audio_id(db_session):
    w, ep = _book(db_session, "„Jiný název“")
    pages = {ROOT: _listing(), BOOK: _page("Radek Galaš: Otilie Vranská")}
    assert fill_station_credits(db_session, fetch=_fetch(pages)) == [w.id]
    assert _narrators(db_session, ep) == ["Michal Bumbalek, Martin Slama, Stepanka Romova"]
    assert w.author == "Radek Galas"


def test_fills_narrator_matched_by_title(db_session):
    w, ep = _book(db_session, "Radek Galaš: Otilie Vranská", ext_id="other")
    pages = {ROOT: _listing(), BOOK: _page("Radek Galaš: Otilie Vranská")}
    assert fill_station_credits(db_session, fetch=_fetch(pages)) == [w.id]
    assert _narrators(db_session, ep)


def test_known_narrator_is_left_alone(db_session):
    _book(db_session, "Radek Galaš: Otilie Vranská", narrator="Hand Made")

    def boom(url):
        raise AssertionError("nothing to fetch")
    assert fill_station_credits(db_session, fetch=boom) == []


def test_unrelated_book_gets_nothing(db_session):
    _w, ep = _book(db_session, "Jina kniha", ext_id="other")
    pages = {ROOT: _listing(), BOOK: _page("Radek Galaš: Otilie Vranská")}
    assert fill_station_credits(db_session, fetch=_fetch(pages)) == []
    assert not _narrators(db_session, ep)


def test_headings_differing_by_nbsp_are_one_work(db_session):
    def add(title, n, ext):
        return upsert_from_item(
            db_session, url=f"{BOOK}#{n}", item_title=f"Díl {n}", series_name="Radiokniha",
            author=None, uploader="Radiokniha", program_name="Radiokniha",
            work_title=title, episode_number=n, ext_id=ext)[1]
    first = add("Gustáv Husák. Z chudého venkova", 1, "a1")
    second = add("Gustáv Husák. Z\xa0chudého venkova", 2, "a2")
    assert first.id == second.id
