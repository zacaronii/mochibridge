"""What the outbox does when something goes wrong half way: a cover that won't load, changes that arrive while a
request is out, and creates whose answer never came."""
import sqlite3
from datetime import datetime, timezone

import httpx
import pytest

from fakes import FakeKechimochi, entry
from kbridge import db as db_mod
from kbridge.db import DB, parse_iso, utcnow
from kbridge.kechimochi import KechimochiError
from kbridge.service import Bridge, PollStats
from test_resolver_sync import FakeSource, bridge, cfg, meta, polled


class Killed(BaseException):
    """The process dies here."""


def stats():
    return PollStats("abs", datetime.now(timezone.utc))


def due(b):
    b.db.execute("UPDATE logs SET next_attempt_at=NULL")
    b.db.execute("UPDATE series_map SET next_attempt_at=NULL")


def minutes(km):
    return sorted(l["duration_minutes"] for l in km.logs.values())


def answer_lost(km, error=KechimochiError(None, "ReadTimeout"), saved=True):
    """The next create is saved in kechimochi (or isn't), and its answer never arrives."""
    real = km.create_log

    async def lost(log):
        km.create_log = real
        if saved:
            await real(log)
        raise error
    km.create_log = lost


# ------------------------------------------------------------------ covers
@pytest.mark.parametrize("error", [
    httpx.ConnectTimeout("timed out"), ValueError("odd answer"),
    httpx.HTTPStatusError("500", request=httpx.Request("GET", "http://x"), response=httpx.Response(500))])
async def test_failing_cover_waits_longer_each_time_and_holds_up_nothing_else(error):
    km = FakeKechimochi()
    b = bridge(km)
    good = b.syncer.covers["abs"]

    async def cover(ref):
        if ref == "broken":
            raise error
        return await good(ref)
    b.syncer.covers["abs"] = cover
    bad = meta()
    bad.cover_ref = "broken"
    await b.ingest(polled(bad), stats())
    await b.ingest(polled(meta("podcast:2", "別の番組"), session="s2"), stats())
    waits = []
    for _ in range(3):
        s = await b.sync()
        row = b.db.one("SELECT * FROM series_map WHERE series_key='podcast:1'")
        waits.append((parse_iso(row["next_attempt_at"]) - utcnow()).total_seconds())
        assert s.errors == 1 and row["last_error"] and not row["cover_done"]
        assert (await b.sync()).errors == 0                     # not due yet
        due(b)
    assert len(km.logs) == 2 and len(km.covers) == 1            # both logs and the other entry's cover went out
    assert waits == pytest.approx([30, 60, 120], abs=5)
    b.syncer.covers["abs"] = good
    await b.sync()
    assert len(km.covers) == 2
    assert b.db.one("SELECT attempts FROM series_map WHERE series_key='podcast:1'")["attempts"] == 0


async def test_logs_go_out_even_if_the_series_step_fails():
    km = FakeKechimochi([entry(7, "おしゃべり72%")])
    b = bridge(km)
    await b.ingest(polled(meta()), stats())

    async def broken(stats):
        raise RuntimeError("series step")
    b.syncer.sync_series = broken
    with pytest.raises(RuntimeError):                           # still reported on Status
        await b.sync()
    assert minutes(km) == [25]


# ------------------------------------------------------------------ changes while a request is out
@pytest.mark.parametrize("call", ["create_log", "put_log"])
async def test_update_during_a_send_goes_out_next_time(call):
    km = FakeKechimochi()
    b = bridge(km)
    await b.ingest(polled(meta(), minutes=10, final=False), stats())
    if call == "put_log":
        await b.sync()
        await b.ingest(polled(meta(), minutes=15, final=False), stats())
    real = getattr(km, call)

    async def slow(*args):
        answer = await real(*args)
        await b.ingest(polled(meta(), minutes=25, final=True), stats())      # the poll loop, meanwhile
        return answer
    setattr(km, call, slow)
    await b.sync()
    setattr(km, call, real)
    await b.sync()
    assert minutes(km) == [25]
    calls = len(km.calls)
    await b.sync()
    assert km.calls[calls:] == []                               # and then it is done


async def test_mapping_change_during_a_log_send_goes_out_next_time():
    km = FakeKechimochi([entry(7, "おしゃべり72%"), entry(9, "Another")])
    b = bridge(km)
    await b.ingest(polled(meta()), stats())
    real = km.create_log

    async def slow(log):
        answer = await real(log)
        b.remap("abs", "podcast:1", 9)
        return answer
    km.create_log = slow
    await b.sync()
    km.create_log = real
    await b.sync()
    assert [l["media_id"] for l in km.logs.values()] == [9]


async def test_mapping_change_while_the_entry_is_created_stands():
    km = FakeKechimochi([entry(9, "Another")])
    b = bridge(km)
    await b.ingest(polled(meta()), stats())
    real = km.create_media

    async def slow(media):
        answer = await real(media)
        b.remap("abs", "podcast:1", 9)
        return answer
    km.create_media = slow
    await b.sync()
    await b.sync()
    assert b.db.one("SELECT media_id FROM series_map")["media_id"] == 9
    assert [l["media_id"] for l in km.logs.values()] == [9] and 9 in km.covers


async def test_mapping_change_during_a_cover_upload_still_fills_the_new_entry():
    km = FakeKechimochi([entry(7, "おしゃべり72%"), entry(9, "Another")])
    b = bridge(km)
    await b.ingest(polled(meta()), stats())
    real = km.upload_cover

    async def slow(media_id, *cover):
        await real(media_id, *cover)
        if media_id == 7:
            b.remap("abs", "podcast:1", 9)
    km.upload_cover = slow
    await b.sync()
    await b.sync()
    assert 9 in km.covers and km.media[9]["description"] == "説明"


# ------------------------------------------------------------------ creates without an answer
async def test_lost_answer_is_found_again_and_grows_on():
    km = FakeKechimochi()
    b = bridge(km)
    await b.ingest(polled(meta(), minutes=10, final=False), stats())
    answer_lost(km)
    assert (await b.sync()).errors == 1
    await b.ingest(polled(meta(), minutes=25), stats())         # the session grew before the retry
    due(b)
    await b.sync()
    assert minutes(km) == [25]
    row = b.db.one("SELECT * FROM logs")
    assert row["log_id"] in km.logs and row["create_sent"] is None and row["synced_hash"] == row["desired_json"]


async def test_create_that_never_arrived_is_sent_again():
    km = FakeKechimochi()
    b = bridge(km)
    await b.ingest(polled(meta()), stats())
    answer_lost(km, saved=False)
    await b.sync()
    due(b)
    await b.sync()
    assert minutes(km) == [25]


async def test_killed_while_the_create_was_out(tmp_path):
    km = FakeKechimochi()
    b = Bridge(cfg(), DB(tmp_path / "b.sqlite"), km, {"abs": FakeSource()})
    await b.ingest(polled(meta()), stats())
    answer_lost(km, Killed())
    with pytest.raises(Killed):
        await b.sync()
    assert len(km.logs) == 1
    again = Bridge(cfg(), DB(tmp_path / "b.sqlite"), km, {"abs": FakeSource()})
    await again.sync()
    assert len(km.logs) == 1


async def test_identical_log_from_before_is_somebody_elses():
    """You logged the same thing by hand, then the bridge's create didn't arrive: both belong there."""
    km = FakeKechimochi([entry(7, "おしゃべり72%")])
    b = bridge(km)
    await b.ingest(polled(meta()), stats())
    mine = await km.create_log({"media_id": 7, "duration_minutes": 25, "characters": 0, "date": "2026-10-31",
                                "date_precision": "day", "activity_type": "Listening", "notes": "#12 · 回"})
    answer_lost(km, saved=False)
    await b.sync()
    due(b)
    await b.sync()
    assert minutes(km) == [25, 25]
    assert b.db.one("SELECT log_id FROM logs")["log_id"] != mine


@pytest.mark.parametrize("first_saved", [True, False])
async def test_two_identical_sessions_stay_two_logs(first_saved):
    """The same episode twice on one day, equally long, both creates unanswered."""
    km = FakeKechimochi([entry(7, "おしゃべり72%")])
    b = bridge(km)
    for session, saved in (("s1", first_saved), ("s2", True)):
        await b.ingest(polled(meta(), session=session), stats())
        answer_lost(km, saved=saved)
        await b.sync()
    due(b)
    await b.sync()
    assert minutes(km) == [25, 25]
    assert {r["log_id"] for r in b.db.all("SELECT log_id FROM logs")} == set(km.logs)


async def test_superseded_log_whose_answer_was_lost_is_removed():
    km = FakeKechimochi()
    b = bridge(km)
    await b.ingest(polled(meta()), stats())
    answer_lost(km)
    await b.sync()
    b.db.execute("UPDATE logs SET retracted=1")
    await b.sync()
    assert not km.logs and not b.db.all("SELECT * FROM logs")


# ------------------------------------------------------------------ upgrade
async def test_version_10_database_upgrades_by_itself(tmp_path, monkeypatch):
    path = tmp_path / "b.sqlite"
    with monkeypatch.context() as m:
        m.setattr(db_mod, "SCHEMA", db_mod.SCHEMA[:10])
        DB(path).conn.close()
    old = sqlite3.connect(path)
    old.execute("INSERT INTO series_map(source, series_key, media_id, status, title, desired_json, updated_at)"
                " VALUES ('abs', 'podcast:1', 7, 'linked', 't', '{\"fields\": {}}', 'now')")
    for sid, log_id in (("done", 70), ("waiting", None)):
        desired = '{"date": "2026-10-31", "duration_minutes": 5, "characters": 0, "activity_type": "Listening", "notes": ""}'
        old.execute("INSERT INTO logs(source, session_id, item_key, series_key, desired_json, log_id, synced_hash, updated_at)"
                    " VALUES ('abs', ?, 'ep', 'podcast:1', ?, ?, ?, 'now')", (sid, desired, log_id, log_id and desired))
    old.commit()
    old.close()
    km = FakeKechimochi([entry(7, "t")])
    b = Bridge(cfg(), DB(path), km, {"abs": FakeSource()})
    await b.sync()
    assert len(km.logs) == 1                                    # only the waiting one
    assert b.db.one("PRAGMA user_version")[0] == len(db_mod.SCHEMA)
