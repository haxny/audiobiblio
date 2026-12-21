"""Take over changes made outside audiobiblio (Cmdr haxny tag editor, file panes).

Writers append JSON lines to ``<share>/_audiobiblio-log/<date>-<writer>.jsonl``:
move, tags, replace, delete. Paths are relative to the eBOOKs share. Tag values
count as set by the user (MANUAL). The log format is described in
~/projects/cmdr/research/audiobiblio/change-log.md.
"""
from __future__ import annotations

import json
import os
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

import structlog
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from audiobiblio.core.db.models import Asset, AssetStatus, AssetType, Episode, FieldOrigin
from audiobiblio.core.provenance import record_value
from audiobiblio.library import pathfollow

log = structlog.get_logger()

LOG_DIR = os.environ.get("AUDIOBIBLIO_CHANGELOG_DIR", "/media/ebooks/_audiobiblio-log")
# first part of a logged path -> where this process sees that folder
SHARE_ROOTS = {
    "mujrozhlas": "/media/mujrozhlas",
    "eBOOKs.fiction": "/media/fiction",
    "eBOOKs.nonfiction": "/media/nonfiction",
    "audiobooks": "/media/audiobooks",
}
_SOURCE = "cmdr-log"
# tag name in the log -> (entity, DB field, key in the tag snapshot)
_TAGS = {
    "title": ("episode", "title", "title"),
    "artist": ("work", "author", "author"),
    "album": ("work", "title", None),
    "performer": ("episode", "narrator", "narrator"),
    "genre": ("episode", "genre", "genre"),
    "comment": ("episode", "description", "description"),
    "date": ("work", "year", "year"),
    "publisher": ("work", "publisher", "publisher"),
    "www": ("work", "www", "www"),
}
_OPS = {"move", "tags", "replace", "delete"}


@dataclass
class Report:
    applied: int = 0
    unmatched: int = 0
    bad: int = 0
    problems: list[str] = field(default_factory=list)


def _local(rel: str) -> str | None:
    """The path as this process sees it; None for anything outside the roots."""
    parts = PurePosixPath(rel).parts
    if len(parts) < 2 or ".." in parts or parts[0] not in SHARE_ROOTS:
        return None
    return str(Path(SHARE_ROOTS[parts[0]], *parts[1:]))


def _parse(raw: str) -> dict | None:
    try:
        line = json.loads(raw)
        if line["v"] != 1 or line["op"] not in _OPS:
            return None
        line["src"] = _local(line["path"])
        key = {"move": "to", "replace": "replaced_by"}.get(line["op"])
        line["dst"] = _local(line[key]) if key else None
        # a keeper kept elsewhere still retires the old file
        if line["src"] is None or (line["op"] == "move" and line["dst"] is None):
            return None
        if line["op"] == "tags" and not isinstance(line["after"], dict):
            return None
        return line
    except (ValueError, KeyError, TypeError):
        return None


def _move(session: Session, assets: list[Asset], line: dict, touched: dict) -> None:
    for asset in assets:
        if asset.type == AssetType.AUDIO:
            pathfollow._apply_move(session, asset, Path(line["dst"]), touched)
        else:
            asset.file_path = line["dst"]


def _when(line: dict) -> datetime | None:
    """The time of the edit as the database stores times (naive UTC)."""
    try:
        ts = datetime.fromisoformat(line["ts"])
    except (KeyError, TypeError, ValueError):
        return None
    return ts.astimezone(timezone.utc).replace(tzinfo=None) if ts.tzinfo else ts


def _tags(session: Session, assets: list[Asset], line: dict, touched: dict) -> None:
    for asset in assets:
        if asset.type != AssetType.AUDIO:
            continue
        ep = session.get(Episode, asset.episode_id)
        seen = {}
        for name, value in line["after"].items():
            if name not in _TAGS:
                continue
            entity, db_field, snap = _TAGS[name]
            value = "" if value is None else str(value)
            row = record_value(session, entity, ep.work_id if entity == "work" else ep.id,
                               db_field, value, FieldOrigin.MANUAL, _SOURCE)
            if _when(line):
                row.observed_at = _when(line)
            if snap:
                seen[snap] = value
        snapshot = (asset.extra or {}).get("tag_snapshot")
        if snapshot is not None and seen:
            asset.extra = {**asset.extra, "tag_snapshot": {**snapshot, **seen}}


def _gone(asset: Asset) -> None:
    # SKIPPED, never MISSING or STALE: those are downloaded again
    asset.status = AssetStatus.SKIPPED


def _delete(session: Session, assets: list[Asset], line: dict, touched: dict) -> None:
    for asset in assets:
        _gone(asset)


def _new_content(session: Session, asset: Asset, new: str, touched: dict) -> None:
    """The asset lives on at *new* with other audio in it."""
    asset.extra = {k: v for k, v in (asset.extra or {}).items()
                   if k not in ("fp", "tag_snapshot")}
    pathfollow._apply_move(session, asset, Path(new), touched)
    pathfollow.fingerprint_asset(asset)


def _replace(session: Session, assets: list[Asset], line: dict, touched: dict) -> None:
    keeper = line["dst"]
    keeper_known = keeper != line["src"] and session.query(Asset.id).filter(
        Asset.file_path == keeper, Asset.status != AssetStatus.SKIPPED).first()
    for asset in assets:
        if keeper is None or keeper_known:
            _gone(asset)
            asset.extra = {**(asset.extra or {}), "replaced_by": line["replaced_by"]}
        elif asset.type == AssetType.AUDIO:
            _new_content(session, asset, keeper, touched)
        else:
            asset.file_path = keeper


_APPLY = {"move": _move, "tags": _tags, "delete": _delete, "replace": _replace}


def _read_state(state_path: Path) -> dict[str, int]:
    try:
        return json.loads(state_path.read_text())
    except (OSError, ValueError):
        return {}


def apply_log(session: Session, log_dir: Path, state_path: Path) -> Report:
    """Apply the lines not applied yet, oldest first across all writers, and
    commit. A line still being written (no newline yet) waits for next time."""
    report = Report()
    if not log_dir.is_dir():
        return report
    state = _read_state(state_path)
    pending: list[dict] = []
    for path in sorted(log_dir.glob("*.jsonl")):
        lines = path.read_text(encoding="utf-8", errors="replace").split("\n")[:-1]
        for number, raw in enumerate(lines[state.get(path.name, 0):], state.get(path.name, 0) + 1):
            if not raw.strip():
                continue
            line = _parse(raw)
            if line is None:
                report.bad += 1
                report.problems.append(f"{path.name}:{number} unreadable")
            else:
                pending.append(line)
        state[path.name] = len(lines)

    touched: dict[int, set[str]] = defaultdict(set)
    for line in sorted(pending, key=lambda x: str(x.get("ts", ""))):
        # a retired asset keeps its old path: a later file of that name is not it
        assets = session.query(Asset).filter(Asset.file_path == line["src"],
                                             Asset.status != AssetStatus.SKIPPED).all()
        if not assets:
            report.unmatched += 1
            report.problems.append(f"{line['op']} {line['path']}: no such file in the database")
            continue
        try:
            with session.begin_nested():
                _APPLY[line["op"]](session, assets, line, touched)
                session.flush()
        except OperationalError:
            raise               # a locked database: keep the state, retry tonight
        except Exception as exc:
            report.bad += 1
            report.problems.append(f"{line['op']} {line['path']}: {exc}")
            continue
        report.applied += 1
    followed = pathfollow.FollowReport()
    for work_id, old_dirs in touched.items():
        pathfollow._update_work_folder(session, work_id, old_dirs, followed)
    session.commit()
    tmp = state_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    os.replace(tmp, state_path)
    for problem in report.problems[:50]:
        log.warning("changelog_line", problem=problem)
    return report
