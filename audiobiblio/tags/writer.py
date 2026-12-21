"""
writer — Tag writing for all audio formats (MP3, M4A/M4B, FLAC, Ogg).

Single write_tags() entry point used by tag_fixer CLI, audioloader, and postprocess pipeline.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, Optional
import structlog

from mutagen.easyid3 import EasyID3
from mutagen.id3 import ID3, ID3NoHeaderError, TXXX, APIC, TPUB, TPE2, TCOM, COMM
from mutagen.mp4 import MP4, MP4Cover
from mutagen.flac import FLAC
from mutagen.oggvorbis import OggVorbis
from mutagen.oggopus import OggOpus

log = structlog.get_logger()

_COVER_FILENAMES = ("cover.jpg", "cover.png", "folder.jpg", "folder.png")


def find_cover_image(folder: str | Path) -> Optional[Path]:
    """Find a cover image in the given folder."""
    folder = Path(folder)
    for name in _COVER_FILENAMES:
        p = folder / name
        if p.exists():
            return p
    return None


def _set_txxx(id3: ID3, desc: str, value: str | None):
    """Set a TXXX frame (skip if empty/n/a)."""
    if not value or value == "n/a" or str(value).strip() == "":
        return
    keep = [f for f in id3.getall("TXXX") if getattr(f, "desc", "") != desc]
    id3.delall("TXXX")
    for f in keep:
        id3.add(f)
    id3.add(TXXX(encoding=1, desc=desc, text=str(value)))


def _set_comment(id3: ID3, value: str | None):
    """The comment is the standard COMM frame (as Cmdr writes it); the old
    TXXX:Comment copy goes, so a file never carries two."""
    if not value or str(value).strip() in ("", "n/a"):
        return
    for key, frame in list(id3.items()):
        if (isinstance(frame, COMM) and not frame.desc and frame.lang == "eng") \
                or (isinstance(frame, TXXX) and frame.desc == "Comment"):
            del id3[key]
    id3.add(COMM(encoding=1, lang="eng", desc="", text=str(value)))


def _write_mp3(
    path: str,
    album_tags: Dict[str, Any],
    track_tags: Dict[str, Any],
    cover_path: Optional[Path],
) -> None:
    """Write tags to MP3 (EasyID3 + raw ID3 for custom frames and cover)."""
    try:
        easy = EasyID3(path)
    except ID3NoHeaderError:
        easy = EasyID3()

    def _set(key: str, value: Any):
        if value not in (None, "", "n/a"):
            easy[key] = [str(value)]

    _set("album", album_tags.get("album"))
    _set("albumartist", album_tags.get("albumartist"))
    _set("artist", album_tags.get("artist"))
    _set("title", track_tags.get("title"))
    _set("genre", album_tags.get("genre") or "audiokniha")
    _set("date", album_tags.get("date"))
    _set("tracknumber", track_tags.get("tracknumber"))
    # filename is required: an EasyID3() built for a header-less file has none
    easy.save(path, v2_version=3, v1=0)

    # Custom frames
    try:
        id3 = ID3(path)
    except ID3NoHeaderError:
        id3 = ID3()

    id3.delall("TPUB")
    if album_tags.get("publisher") not in (None, "", "n/a"):
        id3.add(TPUB(encoding=3, text=str(album_tags["publisher"])))

    id3.delall("TCOM")  # audiobooks don't have composers…
    if album_tags.get("composer") not in (None, "", "n/a"):
        # …music recordings do (live recorder: D-dur composer blocks)
        id3.add(TCOM(encoding=3, text=str(album_tags["composer"])))
    id3.delall("TPE3")  # wrong field for narrator

    id3.delall("TPE2")
    if album_tags.get("albumartist") not in (None, "", "n/a"):
        id3.add(TPE2(encoding=3, text=str(album_tags["albumartist"])))

    _set_txxx(id3, "Performer", album_tags.get("performer"))
    _set_txxx(id3, "Translator", album_tags.get("translator"))
    _set_txxx(id3, "DiscNumber", album_tags.get("discnumber"))
    _set_txxx(id3, "Description", album_tags.get("description"))
    _set_comment(id3, album_tags.get("comment"))
    _set_txxx(id3, "www", album_tags.get("www"))

    if cover_path and cover_path.exists():
        mime = "image/jpeg" if cover_path.suffix.lower() == ".jpg" else "image/png"
        id3.delall("APIC")
        id3.add(APIC(encoding=3, mime=mime, type=3, desc="Cover", data=cover_path.read_bytes()))

    id3.save(v2_version=3, v1=0)


def _write_mp4(
    path: str,
    album_tags: Dict[str, Any],
    track_tags: Dict[str, Any],
    cover_path: Optional[Path],
) -> None:
    """Write tags to MP4/M4A/M4B."""
    mp4 = MP4(path)

    def _set(key: str, value: Any):
        if value not in (None, "", "n/a"):
            mp4[key] = [str(value)]
        elif key in mp4:
            del mp4[key]  # Clear existing value if new value is empty

    _set("\xa9alb", album_tags.get("album"))
    _set("\xa9ART", album_tags.get("artist"))
    _set("aART", album_tags.get("albumartist"))
    _set("\xa9nam", track_tags.get("title"))
    _set("\xa9day", album_tags.get("date"))
    # Genre: write ONLY to iTunes freeform atom as multi-value entries.
    # Do NOT also write ©gen — players concatenate both, causing duplicates.
    genre_str = album_tags.get("genre") or "audiokniha"
    # Clear standard atom if present
    if "\xa9gen" in mp4:
        del mp4["\xa9gen"]
    genre_parts = [g.strip() for g in genre_str.split(";") if g.strip()]
    if genre_parts:
        from mutagen.mp4 import MP4FreeForm, AtomDataType
        mp4["----:com.apple.iTunes:GENRE"] = [
            MP4FreeForm(g.encode("utf-8"), AtomDataType.UTF8) for g in genre_parts
        ]

    _set("\xa9cmt", album_tags.get("comment"))  # Standard iTunes comment atom
    if "composer" in album_tags:  # only when the caller knows it (music)
        _set("\xa9wrt", album_tags.get("composer"))

    tn = track_tags.get("tracknumber")
    if tn not in (None, "", "n/a"):
        try:
            tn_str = str(tn)
            # Parse "N of Total" or "N/Total" or plain "N" (legacy CLI callers only;
            # the postprocess pipeline now sends only plain integers)
            if " of " in tn_str:
                parts = tn_str.split(" of ")
                mp4["trkn"] = [(int(parts[0].strip()), int(parts[1].strip()))]
            elif "/" in tn_str:
                parts = tn_str.split("/")
                mp4["trkn"] = [(int(parts[0].strip()), int(parts[1].strip()))]
            else:
                mp4["trkn"] = [(int(tn_str.strip()), 0)]
        except (ValueError, TypeError):
            pass

    # iTunes freeform atoms (com.apple.iTunes namespace for compatibility)
    from mutagen.mp4 import MP4FreeForm, AtomDataType
    _itunes_fields = {
        "publisher": "publisher",
        "performer": "PERFORMER",
        "www": "www",
        "translator": "translator",
        "description": "description",
    }
    for tag_key, atom_name in _itunes_fields.items():
        v = album_tags.get(tag_key)
        if v not in (None, "", "n/a"):
            mp4[f"----:com.apple.iTunes:{atom_name}"] = [
                MP4FreeForm(str(v).encode("utf-8"), AtomDataType.UTF8)
            ]

    if cover_path and cover_path.exists():
        data = cover_path.read_bytes()
        fmt = MP4Cover.FORMAT_PNG if cover_path.suffix.lower() == ".png" else MP4Cover.FORMAT_JPEG
        mp4["covr"] = [MP4Cover(data, imageformat=fmt)]

    mp4.save()


def _write_vorbis(audio, album_tags: Dict[str, Any], track_tags: Dict[str, Any]) -> None:
    """Write Vorbis-style tags (FLAC/Ogg Vorbis/Opus)."""
    def _set(key: str, value: Any):
        if value not in (None, "", "n/a"):
            audio[key] = [str(value)]
        elif key in audio:
            del audio[key]

    _set("album", album_tags.get("album"))
    _set("albumartist", album_tags.get("albumartist"))
    _set("artist", album_tags.get("artist"))
    _set("title", track_tags.get("title"))
    _set("tracknumber", track_tags.get("tracknumber"))
    _set("date", album_tags.get("date"))
    _set("genre", album_tags.get("genre") or "audiokniha")
    _set("publisher", album_tags.get("publisher"))
    _set("performer", album_tags.get("performer"))
    _set("translator", album_tags.get("translator"))
    _set("discnumber", album_tags.get("discnumber"))
    _set("comment", album_tags.get("comment"))
    _set("description", album_tags.get("description"))
    _set("www", album_tags.get("www"))
    if "composer" in album_tags:
        _set("composer", album_tags.get("composer"))
    audio.save()


def _norm_title(s: Any) -> str:
    from unidecode import unidecode
    return " ".join(re.sub(r"[^a-z0-9]+", " ", unidecode(str(s or "")).lower()).split())


def title_is_redundant(title: Any, album: Any) -> bool:
    """A chapter title that only repeats the album title."""
    t = _norm_title(title)
    return bool(t) and t == _norm_title(album)


def write_tags(
    path: str | Path,
    album_tags: Dict[str, Any],
    track_tags: Dict[str, Any],
    cover_path: str | Path | None = None,
) -> None:
    """
    Write tags to any supported audio file.

    This is the single entry point for all tag writing in the project.
    Dispatches to format-specific writers based on file extension.
    """
    path = str(path)
    ext = Path(path).suffix.lower()
    cp = Path(cover_path) if cover_path else None
    if title_is_redundant(track_tags.get("title"), album_tags.get("album")):
        # every chapter called like the book says nothing (user rule 2026-10-09)
        track_tags = {**track_tags, "title": ""}

    if ext == ".mp3":
        _write_mp3(path, album_tags, track_tags, cp)
    elif ext in (".m4a", ".m4b", ".mp4", ".aac"):
        _write_mp4(path, album_tags, track_tags, cp)
    elif ext == ".flac":
        audio = FLAC(path)
        _write_vorbis(audio, album_tags, track_tags)
    elif ext in (".ogg", ".opus"):
        try:
            audio = OggVorbis(path)
        except Exception:
            audio = OggOpus(path)
        _write_vorbis(audio, album_tags, track_tags)
    else:
        log.warning("write_tags_unsupported", ext=ext, path=path)


_MP4_GENRE = "----:com.apple.iTunes:GENRE"
_MP4_EXT = (".m4a", ".m4b", ".mp4", ".aac")


class GenreWriteError(RuntimeError):
    """The file did not read back as expected after a genre write."""


def read_genre(path: str | Path) -> list[str]:
    """Genres stored in the file, split into single values."""
    from .genre_canon import split_genres

    path = Path(path)
    ext = path.suffix.lower()
    if ext == ".mp3":
        try:
            id3 = ID3(path)
        except ID3NoHeaderError:
            return []
        return split_genres(id3["TCON"].text) if "TCON" in id3 else []
    if ext in _MP4_EXT:
        mp4 = MP4(path)
        vals = [bytes(v).decode("utf-8", "replace") for v in mp4.get(_MP4_GENRE, [])]
        return split_genres(vals + list(mp4.get("\xa9gen", [])))
    audio = _open_vorbis(path)
    return split_genres(audio.get("genre", [])) if audio is not None else []


def _open_vorbis(path: Path):
    ext = path.suffix.lower()
    if ext == ".flac":
        return FLAC(path)
    if ext in (".ogg", ".opus"):
        try:
            return OggVorbis(path)
        except Exception:
            return OggOpus(path)
    return None


def write_genre(path: str | Path, genres: list[str]) -> None:
    """
    Replace ONLY the genre of one file, then read it back to verify.

    MP3: one TCON "a; b" (ID3v2.3). M4A: freeform GENRE multi-value, no ©gen.
    FLAC/Ogg: one GENRE "a; b". An empty list removes the genre.
    """
    import mutagen

    path = Path(path)
    ext = path.suffix.lower()
    joined = "; ".join(genres)
    length_before = getattr(mutagen.File(path).info, "length", None)
    if ext == ".mp3":
        try:
            id3 = ID3(path)
        except ID3NoHeaderError:
            id3 = ID3()
        id3.delall("TCON")
        if genres:
            from mutagen.id3 import TCON
            id3.add(TCON(encoding=1, text=joined))
        id3.save(path, v2_version=3, v1=0)
    elif ext in _MP4_EXT:
        from mutagen.mp4 import AtomDataType, MP4FreeForm
        mp4 = MP4(path)
        mp4.pop("\xa9gen", None)
        mp4.pop(_MP4_GENRE, None)
        if genres:
            mp4[_MP4_GENRE] = [MP4FreeForm(g.encode("utf-8"), AtomDataType.UTF8) for g in genres]
        mp4.save()
    else:
        audio = _open_vorbis(path)
        if audio is None:
            raise GenreWriteError(f"unsupported format: {path}")
        audio.pop("genre", None)
        if genres:
            audio["genre"] = [joined]
        audio.save()
    _verify_genre(path, genres, length_before)


def _verify_genre(path: Path, genres: list[str], length_before: Optional[float]) -> None:
    import mutagen

    after = mutagen.File(path)
    if after is None:
        raise GenreWriteError(f"file no longer parses: {path}")
    length = getattr(after.info, "length", None)
    if length_before is not None and (length is None or abs(length - length_before) > 0.5):
        raise GenreWriteError(f"duration changed {length_before} -> {length}: {path}")
    if read_genre(path) != list(genres):
        raise GenreWriteError(f"genre did not read back: {path}")


def write_comment_mp3(path: str, text: str, lang: str = "eng", desc: str = "") -> None:
    """Write ID3v2.3 Comment frame (UTF-16 for mp3tag/foobar2000 compatibility)."""
    try:
        id3 = ID3(path)
    except ID3NoHeaderError:
        id3 = ID3()

    for frame in list(id3.getall("COMM")):
        if getattr(frame, "lang", None) == lang and getattr(frame, "desc", None) == desc:
            id3.delall("COMM")
            break

    id3.add(COMM(encoding=1, lang=lang, desc=desc, text=text))
    id3.save(v2_version=3)
