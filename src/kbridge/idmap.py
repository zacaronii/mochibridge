"""Cross-database anime IDs (AniDB/TVDB/TMDB/IMDB/MAL -> AniList, …) for series matching.

Two sources, chosen by `idmap.source`:

- `release` (default): the anibridge-mappings project's release file (schema v3, plain JSON), downloaded at most
  once per `refresh_hours` and checked before it replaces the rows in use: the size, `$meta.schema_version` 3.x,
  no `$includes`, at least MIN_ROWS rows, and no count more than MAX_DROP below the last good download's. A
  download that fails a check is retried after RETRY_HOURS and the last good rows stay in use. Until a download
  has ever succeeded, the anibridge app's database (`idmap.anibridge_db`) is read instead when it is there.
- `anibridge`: copy the rows from the anibridge app's `anibridge.db` (`animap_entry`/`animap_mapping`), read-only.

Either way the rows land in our own `idmap` table, so lookups keep working when the source is down. The release is
parsed with anibridge's own rules (anibridge.app.core.animap and anibridge.utils.mappings): the same descriptor
rule, the same range checks (an invalid range is skipped, a null target range is no row), one row per distinct
(source, target, source range, target range); that gives the same rows the anibridge app keeps in its database.
State (what the rows came from, when, counts, the last attempt) is in the `cursors` table under source "idmap".
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import sqlite3
import urllib.request
from datetime import datetime, timedelta
from fractions import Fraction
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from .db import DB, iso, parse_iso, utcnow

if TYPE_CHECKING:
    from .config import Config

log = logging.getLogger(__name__)

URL = "https://github.com/anibridge/anibridge-mappings/releases/download/v3/mappings.min.json"
SOURCES = ("release", "anibridge")
RETRY_HOURS = 3
MIN_BYTES = 1_000_000
MAX_BYTES = 256 * 1024 * 1024
MIN_ROWS = 50_000
MAX_DROP = 0.10
USER_AGENT = "mochibridge (self-hosted; daily anibridge-mappings download)"
_C = "idmap"           # cursors source

Entry = tuple[str, str, "str | None"]
Row = tuple[Entry, Entry, str, str]


# --- the release file: parsing (anibridge's rules) ------------------------------------------------------------------
_RANGE = r"\d+(?:-\d*)?"
RANGE_RE = re.compile(rf"^{_RANGE}$")
TARGET_RE = re.compile(rf"^{_RANGE}(?:,{_RANGE})*(?:\|-?\d+)?$")
DESCRIPTOR_RE = re.compile(r"^(?P<provider>\w+):(?P<entry_id>[^:]+)(?::(?P<scope>[^:]+))?$")


def descriptor(value: Any) -> Entry:
    """(provider, id, scope or None); ValueError like anibridge's parse_mapping_descriptor."""
    m = DESCRIPTOR_RE.match(str(value).strip())
    if m is None:
        raise ValueError(f"invalid descriptor {str(value)[:60]!r}")
    return m["provider"], m["entry_id"], m["scope"]


def _segment(text: str) -> tuple[int, int | None]:
    raw = text.strip()
    if not RANGE_RE.match(raw):
        raise ValueError(f"invalid range {raw!r}")
    if "-" in raw:
        a, b = raw.split("-", 1)
        start, end = int(a), (int(b) if b else None)
    else:
        start = end = int(raw)
    if end is not None and end < start:
        raise ValueError("end must be >= start")
    return start, end


def check_range(source_range: str, target_range: str) -> None:
    """Raise ValueError when anibridge would skip this pair (AnibridgeMapping.parse)."""
    raw = target_range.strip()
    if TARGET_RE.fullmatch(raw) is None:
        raise ValueError(f"invalid target range {target_range!r}")
    part, sep, ratio_s = raw.partition("|")
    targets = [_segment(x) for x in part.split(",")]
    ratio = int(ratio_s) if sep else None
    start, end = _segment(source_range)
    if not ratio or end is None or any(e is None for _, e in targets):
        return
    length = end - start + 1
    total = sum(e - s + 1 for s, e in targets)   # type: ignore[operator]
    expected = Fraction(length, ratio) if ratio > 0 else Fraction(length * abs(ratio), 1)
    if expected.denominator != 1 or total != expected.numerator:
        raise ValueError("ratio does not align with the source/target lengths")


def parse(data: Any) -> tuple[set[Entry], list[Row], int]:
    """(entries, rows, invalid) from the decoded release object; rows are sorted and distinct."""
    if not isinstance(data, dict):
        raise ValueError("the mappings file is not a JSON object")
    entries: set[Entry] = set()
    rows: set[Row] = set()
    invalid = 0
    for raw_source, targets in data.items():
        if str(raw_source).startswith("$"):
            continue
        try:
            src = descriptor(raw_source)
        except ValueError:
            invalid += 1
            continue
        entries.add(src)
        if not isinstance(targets, dict):
            invalid += 1
            continue
        for raw_target, ranges in targets.items():
            try:
                dst = descriptor(raw_target)
            except ValueError:
                invalid += 1
                continue
            entries.add(dst)
            if ranges is None:
                continue
            if not isinstance(ranges, dict):
                invalid += 1
                continue
            for a, b in ranges.items():
                a = str(a)
                if not a:
                    invalid += 1
                    continue
                if b is None:
                    continue
                b = str(b)
                if not b:
                    invalid += 1
                    continue
                try:
                    check_range(a, b)
                except ValueError:
                    invalid += 1
                    continue
                rows.add((src, dst, a, b))

    def key(e: Entry) -> tuple[str, str, str]:
        return e[0], e[1], e[2] or ""
    return entries, sorted(rows, key=lambda r: (key(r[0]), key(r[1]), r[2], r[3])), invalid


def decode(payload: bytes) -> dict[str, Any]:
    """The release object from downloaded bytes; ValueError unless it is one anibridge-mappings v3 file."""
    data = json.loads(payload)
    meta = data.get("$meta") if isinstance(data, dict) else None
    if not isinstance(meta, dict) or not str(meta.get("schema_version", "")).startswith("3."):
        raise ValueError("not an anibridge-mappings v3 file ($meta.schema_version 3.x missing)")
    if data.get("$includes"):
        raise ValueError("the file includes other files ($includes); only one file is read")
    return data


def counts_of(entries: set[Entry], rows: list[Row]) -> dict[str, int]:
    return {"entries": len(entries), "rows": len(rows),
            "anidb_anilist": sum(1 for s, d, _, _ in rows if s[0] == "anidb" and d[0] == "anilist")}


def check_counts(new: dict[str, int], last: dict[str, Any] | None) -> None:
    """Raise ValueError when the new counts are too low, alone or against the last good download's."""
    if new["rows"] < MIN_ROWS:
        raise ValueError(f"only {new['rows']} rows (at least {MIN_ROWS} expected)")
    for k, v in (last or {}).items():
        if isinstance(v, int) and v and new.get(k, 0) < v * (1 - MAX_DROP):
            raise ValueError(f"{k}: {new.get(k, 0)} against {v} last time (more than {int(MAX_DROP * 100)}% fewer)")


def http_get(url: str, timeout: float = 120) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("mappings file larger than expected")
    return data


def download(url: str, get: Callable[[str], bytes] = http_get, known_sha: str | None = None) -> dict[str, Any]:
    """Download and parse (no database access, so it can run in a worker thread). {"unchanged": True, …} when the
    bytes match known_sha; raises on a bad file."""
    payload = get(url)
    if len(payload) < MIN_BYTES:
        raise ValueError(f"only {len(payload)} bytes (at least {MIN_BYTES} expected)")
    sha = hashlib.sha256(payload).hexdigest()
    if sha == known_sha:
        return {"unchanged": True, "sha256": sha, "bytes": len(payload)}
    data = decode(payload)
    meta = data["$meta"]
    entries, rows, invalid = parse(data)
    return {"unchanged": False, "sha256": sha, "bytes": len(payload), "rows": rows,
            "counts": counts_of(entries, rows), "invalid": invalid, "generated_on": meta.get("generated_on"),
            "schema_version": str(meta.get("schema_version"))}


# --- the anibridge app's database ------------------------------------------------------------------------------------
_EXPORT_SQL = """
SELECT s.provider, s.entry_id, s.entry_scope, d.provider, d.entry_id, d.entry_scope,
       m.source_range, m.destination_range
FROM animap_mapping m
JOIN animap_entry s ON s.id = m.source_entry_id
JOIN animap_entry d ON d.id = m.destination_entry_id
"""


def _open_readonly(path: str) -> sqlite3.Connection:
    """Never write to anibridge's files: plain read-only first (sees the WAL), immutable as a fallback
    for read-only mounts where SQLite can't use the -shm file."""
    uri = Path(path).resolve().as_uri()
    try:
        conn = sqlite3.connect(f"{uri}?mode=ro", uri=True)
        conn.execute("SELECT count(*) FROM animap_entry").fetchone()
        return conn
    except sqlite3.Error:
        return sqlite3.connect(f"{uri}?immutable=1", uri=True)


def _import_anibridge(db: DB, path: str | None, label: str, now: datetime) -> int | None:
    if not path or not Path(path).exists():
        if path:
            log.warning("anibridge DB %s not found; keeping previous ID mappings", path)
        return None
    src = _open_readonly(path)
    try:
        rows = src.execute(_EXPORT_SQL).fetchall()
    finally:
        src.close()
    if not rows:
        log.warning("anibridge DB has no mappings; keeping previous ones")
        return 0
    with db.tx():
        db.execute("DELETE FROM idmap")
        db.conn.executemany(_INSERT, rows)
        db.set_cursor(_C, "imported_at", iso(now))
        db.set_cursor(_C, "source", label)
    log.info("imported %d ID mappings from the anibridge DB", len(rows))
    return len(rows)


# --- refresh ----------------------------------------------------------------------------------------------------------
_INSERT = ("INSERT INTO idmap(src_provider, src_id, src_scope, dst_provider, dst_id, dst_scope, src_range, dst_range)"
           " VALUES (?,?,?,?,?,?,?,?)")


def _older(db: DB, key: str, hours: float, now: datetime) -> bool:
    t = parse_iso(db.get_cursor(_C, key))
    return t is None or now - t >= timedelta(hours=hours)


def _plan(db: DB, cfg: Config, force: bool, now: datetime) -> str | None:
    """'release', 'anibridge' or None (nothing due)."""
    current = db.get_cursor(_C, "source")
    if cfg.idmap_source == "anibridge":
        due = force or current != "anibridge" or _older(db, "imported_at", cfg.idmap_refresh_hours, now)
        return "anibridge" if due else None
    if force or current != "release":
        if not force and db.get_cursor(_C, "status") == "failed" \
                and not _older(db, "attempted_at", RETRY_HOURS, now):
            return None
        return "release"
    if not _older(db, "release_ok_at", cfg.idmap_refresh_hours, now):
        return None
    if db.get_cursor(_C, "status") == "failed" and not _older(db, "attempted_at", RETRY_HOURS, now):
        return None
    return "release"


def _known_sha(db: DB) -> str | None:
    if db.get_cursor(_C, "source") != "release" or not db.one("SELECT 1 FROM idmap LIMIT 1"):
        return None
    return db.get_cursor(_C, "sha256")


def _last_counts(db: DB) -> dict[str, Any] | None:
    if db.get_cursor(_C, "source") != "release":
        return None
    try:
        return json.loads(db.get_cursor(_C, "counts") or "null")
    except ValueError:
        return None


def _finish(db: DB, cfg: Config, result: dict[str, Any] | BaseException, now: datetime) -> int | None:
    """Check and store a download (or record its failure, falling back to the anibridge DB if no download has
    ever succeeded). Returns rows imported, or None when the rows in use did not change."""
    at = iso(now)
    db.set_cursor(_C, "attempted_at", at)
    if not isinstance(result, BaseException) and not result["unchanged"]:
        try:
            check_counts(result["counts"], _last_counts(db))
        except ValueError as e:
            result = e
    if isinstance(result, BaseException):
        error = f"{type(result).__name__}: {str(result)[:200]}"
        was_failing = db.get_cursor(_C, "status") == "failed"
        db.set_cursor(_C, "status", "failed")
        db.set_cursor(_C, "error", error)
        ever = db.get_cursor(_C, "release_ok_at") is not None
        log.warning("idmap: release download failed (%s); %s", error,
                    "the last good rows stay in use" if ever else "no download has succeeded yet")
        if not was_failing:
            db.event("warn", None, f"ID map: release download failed ({error}); "
                     + ("keeping the last good mappings" if ever else "no good download yet"))
        if not ever and cfg.idmap_db:
            if db.get_cursor(_C, "source") != "anibridge_fallback" \
                    or _older(db, "imported_at", cfg.idmap_refresh_hours, now):
                return _import_anibridge(db, cfg.idmap_db, "anibridge_fallback", now)
        return None
    if result["unchanged"]:
        db.set_cursor(_C, "release_ok_at", at)
        db.set_cursor(_C, "status", "ok")
        db.set_cursor(_C, "error", None)
        log.info("idmap: release unchanged; keeping %s rows", (_last_counts(db) or {}).get("rows"))
        return None
    rows: list[Row] = result["rows"]
    with db.tx():
        db.execute("DELETE FROM idmap")
        db.conn.executemany(_INSERT, ((s[0], s[1], s[2], d[0], d[1], d[2], a, b) for s, d, a, b in rows))
        for k, v in {"source": "release", "imported_at": at, "release_ok_at": at, "status": "ok", "error": None,
                     "url": cfg.idmap_url, "sha256": result["sha256"], "bytes": str(result["bytes"]),
                     "generated_on": result["generated_on"], "schema_version": result["schema_version"],
                     "invalid": str(result["invalid"]), "counts": json.dumps(result["counts"])}.items():
            db.set_cursor(_C, k, v)
    log.info("imported %d ID mappings from the anibridge-mappings release (generated %s, %d invalid skipped)",
             len(rows), result["generated_on"], result["invalid"])
    return len(rows)


def refresh(db: DB, cfg: Config, force: bool = False, get: Callable[[str], bytes] = http_get,
            now: datetime | None = None) -> int | None:
    """Re-import when due (or forced). Returns rows imported, or None if skipped or nothing changed."""
    now = now or utcnow()
    step = _plan(db, cfg, force, now)
    if step == "anibridge":
        return _import_anibridge(db, cfg.idmap_db, "anibridge", now)
    if step != "release":
        return None
    try:
        result: dict[str, Any] | BaseException = download(cfg.idmap_url, get, _known_sha(db))
    except Exception as e:
        result = e
    return _finish(db, cfg, result, now)


async def refresh_async(db: DB, cfg: Config, force: bool = False,
                        get: Callable[[str], bytes] = http_get) -> int | None:
    """refresh() for the service loop: the download and parse run in a worker thread, the database stays here."""
    now = utcnow()
    step = _plan(db, cfg, force, now)
    if step != "release":
        return refresh(db, cfg, force=force, get=get, now=now)
    try:
        result: dict[str, Any] | BaseException = await asyncio.to_thread(download, cfg.idmap_url, get, _known_sha(db))
    except Exception as e:
        result = e
    return _finish(db, cfg, result, now)


def copy_from(db: DB, other_path: str | Path) -> int | None:
    """Copy the idmap rows (and their state) from another bridge database, read-only; for the backfill preview,
    so it doesn't download the release again. None when that database has no rows."""
    p = Path(other_path)
    if not p.exists():
        return None
    try:
        src = sqlite3.connect(f"{p.resolve().as_uri()}?mode=ro", uri=True)
        try:
            rows = src.execute("SELECT src_provider, src_id, src_scope, dst_provider, dst_id, dst_scope,"
                               " src_range, dst_range FROM idmap").fetchall()
            state = src.execute("SELECT key, value FROM cursors WHERE source=?", (_C,)).fetchall()
        finally:
            src.close()
    except sqlite3.Error:
        return None
    if not rows:
        return None
    with db.tx():
        db.execute("DELETE FROM idmap")
        db.conn.executemany(_INSERT, rows)
        for k, v in state:
            db.set_cursor(_C, k, v)
    return len(rows)


def info(db: DB, cfg: Config, now: datetime | None = None) -> dict[str, Any]:
    """What the Status page and `idmap-refresh` show: the setting, where the rows came from, their age and count,
    and the last release attempt."""
    now = now or utcnow()
    g = lambda k: db.get_cursor(_C, k)   # noqa: E731
    imported = parse_iso(g("imported_at"))
    out: dict[str, Any] = {
        "setting": cfg.idmap_source, "source": g("source"),
        "rows": db.one("SELECT count(*) n FROM idmap")["n"],
        "imported_at": g("imported_at"),
        "age_hours": round((now - imported).total_seconds() / 3600, 1) if imported else None,
    }
    if out["source"] == "release":
        out["generated_on"] = g("generated_on")
    if cfg.idmap_source == "release":
        out["last_attempt"] = {k: g(k) for k in ("attempted_at", "status", "error") if g(k) is not None}
    return out


# --- lookups -----------------------------------------------------------------------------------------------------
def _range_start(r: str | None) -> int:
    try:
        return int(str(r).split(",")[0].split("-")[0])
    except (TypeError, ValueError):
        return 10**9


def lookup(db: DB, provider: str, entry_id: str | int, scope: str | None = None) -> dict[str, str]:
    """IDs for the same work in other databases, e.g. lookup(db, "anidb", 23) -> {"anilist": "1", …}.

    AniDB entries have scopes R (regular episodes), S (specials) and O (other); TVDB/TMDB shows use
    season scopes ("s1"). With scope=None we prefer R, then the mapping that starts earliest, so a
    series resolves to its main entry rather than a special or a later split cour."""
    rows = db.all("SELECT * FROM idmap WHERE src_provider=? AND src_id=?", (provider, str(entry_id)))
    if scope is not None:
        rows = [r for r in rows if r["src_scope"] == scope]
    elif any(r["src_scope"] == "R" for r in rows):
        rows = [r for r in rows if r["src_scope"] == "R"]
    best: dict[str, tuple[tuple[int, int], str]] = {}
    for r in rows:
        dst = r["dst_provider"]
        rank = (_range_start(r["src_range"]), _range_start(r["dst_range"]))
        if dst not in best or rank < best[dst][0]:
            best[dst] = (rank, r["dst_id"] if not r["dst_scope"] else f"{r['dst_id']}:{r['dst_scope']}")
    return {dst: v for dst, (_, v) in best.items()}


def anilist_id(db: DB, provider: str, entry_id: str | int) -> str | None:
    return lookup(db, provider, entry_id).get("anilist")
