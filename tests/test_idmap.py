import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from kbridge import config as config_mod
from kbridge import idmap
from kbridge.config import ConfigError
from kbridge.db import DB

ANIBRIDGE = os.environ.get("KB_ANIBRIDGE_DB", "")
URL = "https://example.invalid/mappings.min.json"
NOW = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)

# Made-up IDs in anibridge-mappings' v3 shape; the tests never download.
SAMPLE = {
    "$meta": {"schema_version": "3.0.3", "generated_on": "2026-11-22T09:11:00Z"},
    "anidb:90017:R": {"anilist:900017": {"1-11": "1-11"}, "tvdb_show:900069:s1": {"1-11": "1-11"}},
    "anidb:90017:S": {"anilist:999": {"1": "1"}, "mal:39333": None},       # null ranges: an entry, no row
    "anidb:500:R": {"anilist:502": {"13-24": "1-12"}, "anilist:501": {"1-12": "1-12"}},
    "anilist:21": {"tvdb_show:81797:s1": {"1-": "1-"}, "anidb:69:R": {"1-2": "1,3"}},
    "anilist:3508": {"anidb:2972:R": {"1-7": "1|7"}},
    "tvdb_show:72025:s1": {"anidb:1:R": {"1-13": "1-13", "14": None}},    # null target range: no row
    # Skipped like anibridge skips them:
    "not a descriptor": {"anidb:1:R": {"1": "1"}},
    "anilist:9": {"anidb:9:R": {"2-1": "1", "x": "1", "1": "a", "": "1", "1-4": "1-3|2"}, "bad": {"1": "1"}},
    "anilist:10": ["not", "an", "object"],
}
SAMPLE_ROWS = 9


def payload(data):
    return json.dumps(data).encode()


def make_cfg(**idm):
    return config_mod.parse({"idmap": {"url": URL, **idm}}, env={})


def make_anibridge(path):
    c = sqlite3.connect(path)
    c.executescript("""
    CREATE TABLE animap_entry (id INTEGER PRIMARY KEY, provider TEXT, entry_id TEXT, entry_scope TEXT);
    CREATE TABLE animap_mapping (id INTEGER PRIMARY KEY, source_entry_id INT, destination_entry_id INT,
        source_range TEXT, destination_range TEXT);
    INSERT INTO animap_entry VALUES (1,'anidb','90017','R'),(2,'anilist','900017',NULL),
        (3,'anidb','90017','S'),(4,'anilist','999',NULL),(5,'tvdb_show','900069','s1'),
        (6,'anidb','500','R'),(7,'anilist','501',NULL),(8,'anilist','502',NULL);
    INSERT INTO animap_mapping VALUES (1,1,2,'1-11','1-11'),(2,3,4,'1','1'),(3,1,5,'1-11','1-11'),
        (4,6,8,'13-24','1-12'),(5,6,7,'1-12','1-12');
    """)
    c.commit()
    c.close()


@pytest.fixture
def small(monkeypatch):
    monkeypatch.setattr(idmap, "MIN_BYTES", 10)
    monkeypatch.setattr(idmap, "MIN_ROWS", 5)


class Server:
    def __init__(self, body):
        self.body, self.asked = body, []

    def __call__(self, url):
        self.asked.append(url)
        if isinstance(self.body, Exception):
            raise self.body
        return self.body


def cursor(db, key):
    return db.get_cursor("idmap", key)


# --- parsing and the file checks ---------------------------------------------------------------------------------
def test_parse_follows_anibridges_rules():
    entries, rows, invalid = idmap.parse(SAMPLE)
    assert ("mal", "39333", None) in entries
    assert ("anidb", "90017", "S") in entries
    flat = set(rows)
    assert (("anilist", "21", None), ("anidb", "69", "R"), "1-2", "1,3") in flat
    assert (("anilist", "21", None), ("tvdb_show", "81797", "s1"), "1-", "1-") in flat      # open range
    assert (("anilist", "3508", None), ("anidb", "2972", "R"), "1-7", "1|7") in flat        # ratio 7:1
    assert not [r for r in rows if r[0] == ("anilist", "9", None)]      # all of its ranges are invalid
    assert not [r for r in rows if r[2] == "14"]
    assert invalid == 8          # descriptor, 2-1, x, a, '', ratio, bad target, non-object targets
    assert len(rows) == SAMPLE_ROWS
    assert idmap.counts_of(entries, rows)["anidb_anilist"] == 4


def test_range_checks():
    idmap.check_range("1-4", "1-2|2")
    idmap.check_range("1", "1-7|-7")
    with pytest.raises(ValueError):
        idmap.check_range("1-4", "1-3|2")
    with pytest.raises(ValueError):
        idmap.check_range("3-1", "1")
    with pytest.raises(ValueError):
        idmap.descriptor("anidb")


def test_decode_checks_the_shape():
    for bad in (b"[1, 2]", payload({"anidb:1:R": {}}), payload({"$meta": {"schema_version": "2.0"}}),
                payload({"$meta": {"schema_version": "3.0"}, "$includes": ["x.json"]}), b"not json"):
        with pytest.raises(ValueError):
            idmap.decode(bad)
    assert idmap.decode(payload(SAMPLE))["$meta"]["schema_version"] == "3.0.3"


def test_count_checks():
    with pytest.raises(ValueError, match="rows"):
        idmap.check_counts({"rows": 10}, None)
    idmap.check_counts({"rows": 100_000, "entries": 91}, {"rows": 100_000, "entries": 100})
    with pytest.raises(ValueError, match="fewer"):
        idmap.check_counts({"rows": 100_000, "entries": 89}, {"rows": 100_000, "entries": 100})


# --- refresh from the release ------------------------------------------------------------------------------------
def test_release_import_and_lookup(small):
    db, cfg, get = DB(":memory:"), make_cfg(), Server(payload(SAMPLE))
    assert idmap.refresh(db, cfg, get=get, now=NOW) == SAMPLE_ROWS
    assert get.asked == [URL]
    assert idmap.lookup(db, "anidb", 90017) == {"anilist": "900017", "tvdb_show": "900069:s1"}
    assert idmap.lookup(db, "anidb", "90017", scope="S") == {"anilist": "999"}
    assert idmap.anilist_id(db, "anidb", 500) == "501"               # earliest range wins over 2nd cour
    assert db.one("SELECT count(*) n FROM idmap WHERE src_scope IS NULL")["n"] == 3   # no scope -> NULL
    # Once per refresh_hours; same bytes after that keep the rows and count as a good download.
    assert idmap.refresh(db, cfg, get=get, now=NOW + timedelta(hours=23)) is None
    assert len(get.asked) == 1
    assert idmap.refresh(db, cfg, get=get, now=NOW + timedelta(hours=25)) is None
    assert len(get.asked) == 2 and cursor(db, "release_ok_at").startswith("2026-11-29T13")
    info = idmap.info(db, cfg, now=NOW + timedelta(hours=26))
    assert (info["setting"], info["source"], info["rows"], info["age_hours"], info["generated_on"]) == \
        ("release", "release", SAMPLE_ROWS, 26.0, "2026-11-22T09:11:00Z")
    assert info["last_attempt"]["status"] == "ok"


def test_bad_download_keeps_the_last_good_rows(small, monkeypatch):
    db, cfg, get = DB(":memory:"), make_cfg(), Server(payload(SAMPLE))
    idmap.refresh(db, cfg, get=get, now=NOW)
    later = NOW + timedelta(days=1)
    # Far fewer rows than last time.
    get.body = payload({"$meta": SAMPLE["$meta"], "anilist:3508": SAMPLE["anilist:3508"]})
    monkeypatch.setattr(idmap, "MIN_ROWS", 1)
    assert idmap.refresh(db, cfg, get=get, now=later) is None
    assert "fewer" in cursor(db, "error")
    assert db.one("SELECT count(*) n FROM idmap")["n"] == SAMPLE_ROWS
    assert db.all("SELECT message FROM events")[-1]["message"].startswith("ID map: release download failed")
    # Retried after RETRY_HOURS, not at once; one feed entry per outage.
    get.body = b"<html>rate limited</html>"
    assert idmap.refresh(db, cfg, get=get, now=later + timedelta(hours=1)) is None
    assert len(get.asked) == 2
    assert idmap.refresh(db, cfg, get=get, now=later + timedelta(hours=4)) is None
    assert "JSONDecodeError" in cursor(db, "error")
    get.body = OSError("network down")
    assert idmap.refresh(db, cfg, get=get, now=later + timedelta(hours=8)) is None
    assert len(db.all("SELECT * FROM events")) == 1
    assert idmap.anilist_id(db, "anidb", 90017) == "900017"
    info = idmap.info(db, cfg, now=later + timedelta(hours=8))
    assert (info["source"], info["rows"], info["last_attempt"]["status"]) == ("release", SAMPLE_ROWS, "failed")
    # A good one again.
    get.body = payload(SAMPLE)
    assert idmap.refresh(db, cfg, get=get, now=later + timedelta(hours=12), force=True) is None   # same bytes
    assert cursor(db, "status") == "ok"


def test_too_small_never_replaces_rows(small):
    db, cfg, get = DB(":memory:"), make_cfg(), Server(b"{}")
    assert idmap.refresh(db, cfg, get=get, now=NOW) is None
    assert "bytes" in cursor(db, "error")
    assert idmap.info(db, cfg, now=NOW)["rows"] == 0


def test_growth_is_fine(small):
    db, cfg, get = DB(":memory:"), make_cfg(), Server(payload(SAMPLE))
    idmap.refresh(db, cfg, get=get, now=NOW)
    get.body = payload({**SAMPLE, **{f"anidb:{n}:R": {f"anilist:{n}": {"1": "1"}} for n in range(1000, 1100)}})
    assert idmap.refresh(db, cfg, get=get, now=NOW + timedelta(days=1)) == SAMPLE_ROWS + 100


# --- the anibridge DB: as the source, and as the release's first-run fallback ---------------------------------------
def test_anibridge_source(tmp_path):
    src = tmp_path / "anibridge.db"
    make_anibridge(src)
    db, cfg = DB(":memory:"), make_cfg(source="anibridge", anibridge_db=str(src))
    get = Server(AssertionError("must not download"))
    assert idmap.refresh(db, cfg, get=get, now=NOW) == 5
    assert idmap.refresh(db, cfg, get=get, now=NOW + timedelta(hours=1)) is None     # fresh enough, skipped
    assert idmap.lookup(db, "anidb", 90017) == {"anilist": "900017", "tvdb_show": "900069:s1"}
    assert idmap.anilist_id(db, "anidb", 500) == "501"
    # Missing later: the previous rows stay.
    cfg = make_cfg(source="anibridge", anibridge_db=str(tmp_path / "gone.db"))
    assert idmap.refresh(db, cfg, get=get, force=True) is None
    assert idmap.anilist_id(db, "anidb", 90017) == "900017"
    assert idmap.info(db, cfg)["source"] == "anibridge" and "last_attempt" not in idmap.info(db, cfg)
    assert get.asked == []


def test_release_falls_back_until_a_download_succeeds(small, tmp_path):
    src = tmp_path / "anibridge.db"
    make_anibridge(src)
    db, cfg, get = DB(":memory:"), make_cfg(anibridge_db=str(src)), Server(OSError("offline"))
    assert idmap.refresh(db, cfg, get=get, now=NOW) == 5
    assert idmap.info(db, cfg, now=NOW)["source"] == "anibridge_fallback"
    assert idmap.anilist_id(db, "anidb", 90017) == "900017"
    # The release wins as soon as it downloads...
    get.body = payload(SAMPLE)
    assert idmap.refresh(db, cfg, get=get, now=NOW + timedelta(hours=4)) == SAMPLE_ROWS
    assert idmap.info(db, cfg)["source"] == "release"
    # ...and after that a failed download keeps the release rows instead of falling back.
    get.body = OSError("offline")
    assert idmap.refresh(db, cfg, get=get, now=NOW + timedelta(days=2)) is None
    assert idmap.info(db, cfg)["source"] == "release"
    assert idmap.anilist_id(db, "anidb", 90017) == "900017"
    assert db.one("SELECT count(*) n FROM idmap")["n"] == SAMPLE_ROWS


def test_no_fallback_without_the_db(small, tmp_path):
    db, cfg = DB(":memory:"), make_cfg(anibridge_db=str(tmp_path / "missing.db"))
    assert idmap.refresh(db, cfg, get=Server(OSError("offline")), now=NOW) is None
    assert idmap.info(db, cfg, now=NOW)["source"] is None


async def test_refresh_async_downloads_in_a_thread(small):
    db, cfg, get = DB(":memory:"), make_cfg(), Server(payload(SAMPLE))
    assert await idmap.refresh_async(db, cfg, get=get) == SAMPLE_ROWS
    assert await idmap.refresh_async(db, cfg, get=get) is None
    assert len(get.asked) == 1


def test_copy_from_another_bridge_db(small, tmp_path):
    live = DB(tmp_path / "bridge.sqlite")
    idmap.refresh(live, make_cfg(), get=Server(payload(SAMPLE)), now=NOW)
    preview = DB(":memory:")
    assert idmap.copy_from(preview, tmp_path / "bridge.sqlite") == SAMPLE_ROWS
    assert idmap.info(preview, make_cfg())["source"] == "release"
    assert idmap.copy_from(preview, tmp_path / "none.sqlite") is None


# --- config -------------------------------------------------------------------------------------------------------
def test_config():
    cfg = config_mod.parse({}, env={})
    assert (cfg.idmap_source, cfg.idmap_url, cfg.idmap_db) == ("release", idmap.URL, None)
    cfg = config_mod.parse({"idmap": {"source": "AniBridge", "anibridge_db": "/x/anibridge.db"}}, env={})
    assert (cfg.idmap_source, cfg.idmap_db) == ("anibridge", "/x/anibridge.db")
    assert make_cfg().idmap_url == URL
    with pytest.raises(ConfigError, match="idmap.source"):
        config_mod.parse({"idmap": {"source": "github"}}, env={})
    with pytest.raises(ConfigError, match="anibridge_db"):
        config_mod.parse({"idmap": {"source": "anibridge"}}, env={})


@pytest.mark.skipif(not os.path.exists(ANIBRIDGE), reason="anibridge DB not mounted")
def test_real_anibridge_db_readonly():
    before = {p: os.stat(p).st_mtime_ns for p in (ANIBRIDGE, ANIBRIDGE + "-wal") if os.path.exists(p)}
    db = DB(":memory:")
    assert idmap.refresh(db, make_cfg(source="anibridge", anibridge_db=ANIBRIDGE), force=True) > 100_000
    assert idmap.anilist_id(db, "anidb", 23) == "1"                 # a well-known public mapping (AniDB 23 = AniList 1)
    after = {p: os.stat(p).st_mtime_ns for p in before}
    assert before == after
