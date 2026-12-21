"""Changes made outside audiobiblio (Cmdr haxny) arrive as a JSON-lines log."""
from __future__ import annotations

import json

import pytest
from mutagen.id3 import COMM, ID3, TXXX

from audiobiblio.core.db.models import AssetStatus, FieldOrigin, MetadataValue
from audiobiblio.library import changelog, pathfollow
from audiobiblio.tags.reader import read_tags
from audiobiblio.tags.writer import write_tags
from tests.library.test_pathfollow import _book


@pytest.fixture()
def share(tmp_path, monkeypatch):
    lib = tmp_path / "mujrozhlas"
    lib.mkdir()
    log = tmp_path / "log"
    log.mkdir()
    monkeypatch.setattr(changelog, "SHARE_ROOTS", {"mujrozhlas": str(lib)})
    return lib, log, tmp_path / "state.json"


def _write(log, *lines, name="2026-12-22-cmdr.jsonl", tail=""):
    with open(log / name, "a", encoding="utf-8") as f:
        for n, line in enumerate(lines):
            line = {"v": 1, "ts": f"2026-12-22T09:00:{n:02d}+01:00", "writer": "cmdr", **line}
            f.write(json.dumps(line) + "\n")
        f.write(tail)


def _values(db, entity, entity_id, field):
    return [(m.value, m.origin) for m in db.query(MetadataValue).filter_by(
        entity_type=entity, entity_id=entity_id, field=field)]


def test_move_then_tags_are_applied_once(db_session, silent_m4a_factory, share):
    lib, log, state = share
    old, new = silent_m4a_factory(lib / "a.m4a"), lib / "b.m4a"
    work, (asset,) = _book(db_session, [old])
    old.rename(new)
    _write(log,
           {"op": "move", "path": "mujrozhlas/a.m4a", "to": "mujrozhlas/b.m4a"},
           {"op": "tags", "path": "mujrozhlas/b.m4a", "before": {},
            "after": {"performer": "Ales Prochazka", "artist": "M M", "comment": ""}})
    rep = changelog.apply_log(db_session, log, state)
    assert (rep.applied, rep.unmatched) == (2, 0)
    assert asset.file_path == str(new)
    assert _values(db_session, "episode", asset.episode_id, "narrator") == [
        ("Ales Prochazka", FieldOrigin.MANUAL)]
    assert _values(db_session, "work", work.id, "author") == [("M M", FieldOrigin.MANUAL)]
    assert _values(db_session, "episode", asset.episode_id, "description") == [
        ("", FieldOrigin.MANUAL)]
    assert changelog.apply_log(db_session, log, state).applied == 0


def test_delete_is_skipped_not_missing_so_it_is_not_downloaded_again(
        db_session, silent_m4a_factory, share):
    lib, log, state = share
    f = silent_m4a_factory(lib / "a.m4a")
    _, (asset,) = _book(db_session, [f])
    f.unlink()
    _write(log, {"op": "delete", "path": "mujrozhlas/a.m4a"})
    changelog.apply_log(db_session, log, state)
    assert asset.status == AssetStatus.SKIPPED


def test_replace_points_the_asset_at_the_keeper(db_session, silent_m4a_factory, share):
    lib, log, state = share
    old = silent_m4a_factory(lib / "old.m4a")
    _, (asset,) = _book(db_session, [old])
    keeper = silent_m4a_factory(lib / "new.m4a")
    old.unlink()
    _write(log, {"op": "replace", "path": "mujrozhlas/old.m4a",
                 "replaced_by": "mujrozhlas/new.m4a"})
    changelog.apply_log(db_session, log, state)
    assert asset.file_path == str(keeper)
    assert asset.status == AssetStatus.COMPLETE
    assert asset.extra["fp"] == pathfollow.audio_fingerprint(keeper)


def test_unknown_bad_and_unfinished_lines(db_session, share):
    lib, log, state = share
    _write(log, {"op": "delete", "path": "mujrozhlas/nothing.m4a"},
           {"op": "delete", "path": "mujrozhlas/../../etc/passwd"},
           {"op": "delete", "path": "elsewhere/x.m4a"},
           tail='{"op": "delete", "pa')
    rep = changelog.apply_log(db_session, log, state)
    assert (rep.applied, rep.unmatched, rep.bad) == (0, 1, 2)
    assert json.loads(state.read_text()) == {"2026-12-22-cmdr.jsonl": 3}


def test_mp3_comment_is_one_comm_frame(tmp_path):
    f = tmp_path / "a.mp3"
    f.write_bytes((b"\xff\xfb\x90\x00" + b"\x00" * 413) * 20)
    id3 = ID3()
    id3.add(TXXX(encoding=1, desc="Comment", text="stary"))
    id3.save(f, v2_version=3)
    assert read_tags(str(f))["comment"] == "stary"
    write_tags(f, {"comment": "Nový komentář"}, {})
    frames = ID3(f)
    assert [c.text[0] for c in frames.getall("COMM")] == ["Nový komentář"]
    assert not frames.getall("TXXX:Comment")
    assert read_tags(str(f))["comment"] == "Nový komentář"


def test_mp3_comm_written_by_cmdr_wins(tmp_path):
    f = tmp_path / "a.mp3"
    f.write_bytes((b"\xff\xfb\x90\x00" + b"\x00" * 413) * 20)
    id3 = ID3()
    id3.add(TXXX(encoding=1, desc="Comment", text="stary"))
    id3.add(COMM(encoding=1, lang="eng", desc="", text="z cmdr"))
    id3.save(f, v2_version=3)
    assert read_tags(str(f))["comment"] == "z cmdr"


def test_replace_over_the_same_name_keeps_the_file(db_session, silent_m4a_factory, share):
    lib, log, state = share
    f = silent_m4a_factory(lib / "a.m4a")
    _, (asset,) = _book(db_session, [f])
    _write(log, {"op": "replace", "path": "mujrozhlas/a.m4a", "replaced_by": "mujrozhlas/a.m4a"})
    changelog.apply_log(db_session, log, state)
    assert (asset.status, asset.file_path) == (AssetStatus.COMPLETE, str(f))


def test_a_replaced_file_stays_dead_when_its_name_is_reused(
        db_session, silent_m4a_factory, share):
    lib, log, state = share
    old = silent_m4a_factory(lib / "old.m4a")
    new = silent_m4a_factory(lib / "new.m4a")
    _, (dead, keeper) = _book(db_session, [old, new])
    _write(log,
           {"op": "replace", "path": "mujrozhlas/old.m4a", "replaced_by": "mujrozhlas/new.m4a"},
           {"op": "move", "path": "mujrozhlas/new.m4a", "to": "mujrozhlas/old.m4a"},
           {"op": "tags", "path": "mujrozhlas/old.m4a", "after": {"title": "T"}},
           {"op": "move", "path": "mujrozhlas/old.m4a", "to": "mujrozhlas/c.m4a"})
    changelog.apply_log(db_session, log, state)
    assert (dead.status, dead.file_path) == (AssetStatus.SKIPPED, str(old))
    assert keeper.file_path == str(lib / "c.m4a")
    assert _values(db_session, "episode", dead.episode_id, "title") == []


def test_keeper_outside_the_library_still_retires_the_old_file(
        db_session, silent_m4a_factory, share):
    lib, log, state = share
    f = silent_m4a_factory(lib / "a.m4a")
    _, (asset,) = _book(db_session, [f])
    _write(log, {"op": "replace", "path": "mujrozhlas/a.m4a", "replaced_by": "download/b.m4a"})
    rep = changelog.apply_log(db_session, log, state)
    assert (rep.applied, asset.status) == (1, AssetStatus.SKIPPED)


def test_one_failing_line_does_not_block_the_rest(
        db_session, silent_m4a_factory, share, monkeypatch):
    lib, log, state = share
    a = silent_m4a_factory(lib / "a.m4a")
    b = silent_m4a_factory(lib / "b.m4a")
    _, (first, second) = _book(db_session, [a, b])
    db_session.commit()

    def boom(session, assets, line, touched):
        assets[0].file_path = "half-done"
        session.flush()
        raise RuntimeError("boom")

    monkeypatch.setitem(changelog._APPLY, "move", boom)
    _write(log, {"op": "move", "path": "mujrozhlas/a.m4a", "to": "mujrozhlas/z.m4a"},
           {"op": "delete", "path": "mujrozhlas/b.m4a"})
    rep = changelog.apply_log(db_session, log, state)
    assert (rep.applied, rep.bad) == (1, 1)
    assert first.file_path == str(a)
    assert second.status == AssetStatus.SKIPPED


def test_value_is_dated_by_the_edit_not_by_the_import(db_session, silent_m4a_factory, share):
    lib, log, state = share
    f = silent_m4a_factory(lib / "a.m4a")
    work, _ = _book(db_session, [f])
    _write(log, {"op": "tags", "path": "mujrozhlas/a.m4a", "after": {"artist": "Z"}})
    changelog.apply_log(db_session, log, state)
    row = db_session.query(MetadataValue).filter_by(
        entity_type="work", entity_id=work.id, field="author").one()
    assert row.observed_at.isoformat() == "2026-12-22T08:00:00"
