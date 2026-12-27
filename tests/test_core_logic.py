"""Regression tests for sponsor wall core validation and nickname lifecycle."""

import asyncio
import sys
import types
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest

_PLUGIN_ROOT = Path(__file__).resolve().parents[1]
_HOST_ROOT = _PLUGIN_ROOT.parents[2]
if str(_HOST_ROOT) not in sys.path:
    sys.path.insert(0, str(_HOST_ROOT))

from data.plugins.astrbot_plugin_sponsor_wall.core.db import SponsorDB  # noqa: E402
from data.plugins.astrbot_plugin_sponsor_wall.core.nickname import (  # noqa: E402
    NicknameService,
)
from data.plugins.astrbot_plugin_sponsor_wall.core.renderer.t2i_render import (  # noqa: E402
    SponsorWallRenderer,
    normalize_hex_color,
)
from data.plugins.astrbot_plugin_sponsor_wall.core.webapi import (  # noqa: E402
    DEFAULT_CONFIG,
    SponsorWebAPI,
)


class FakeRequest:
    """Minimal stand-in for astrbot.api.web.request."""

    def __init__(self, payload: dict | None = None, query: dict | None = None) -> None:
        self._payload = payload if payload is not None else {}
        self.query = query or {}

    async def json(self, default=None):
        return self._payload


class FakeNicknameService:
    """Records request_fetch calls instead of hitting a platform."""

    def __init__(self) -> None:
        self.fetched: list[str] = []

    async def request_fetch(self, qq: str) -> None:
        self.fetched.append(qq)


def _make_api(db: SponsorDB, nickname_service=None) -> SponsorWebAPI:
    return SponsorWebAPI(
        context=object(),
        db=db,
        nickname_service=nickname_service or FakeNicknameService(),
        renderer=object(),
    )


@pytest.fixture
def db_path(tmp_path: Path) -> str:
    return str(tmp_path / "sponsors.db")


_OPENED_DBS: list[SponsorDB] = []


_OPENED_DBS: list[SponsorDB] = []


@pytest.fixture
def close_dbs():
    """Return an async closer to call at the end of each async test."""

    async def _close() -> None:
        for database in _OPENED_DBS:
            await database.close()
        _OPENED_DBS.clear()

    return _close


async def _open_db(path: str) -> SponsorDB:
    database = SponsorDB(path)
    await database.init()
    _OPENED_DBS.append(database)
    return database


@pytest.mark.asyncio
async def test_theme_color_normalization_matches_renderer(db_path: str, close_dbs):
    """Saved colors normalize to #RRGGBB and match renderer CSS output."""
    db = await _open_db(db_path)
    api = _make_api(db)
    renderer = SponsorWallRenderer(None, db)
    for raw, expected in [
        ("#abcd", "#AABBCC"),
        ("#f00", "#FF0000"),
        ("#f00f", "#FF0000"),
        ("#3b82f6ff", "#3B82F6"),
        ("#AbCdEf", "#ABCDEF"),
    ]:
        with patch(
            "data.plugins.astrbot_plugin_sponsor_wall.core.webapi.request",
            FakeRequest({"theme_color": raw}),
        ):
            resp = await api._post_settings()
        assert resp.status_code == 200, resp.body
        assert await db.get_config("theme_color") == expected
        data = renderer._build_data(
            {**DEFAULT_CONFIG, "theme_color": expected}, [], None, None
        )
        assert data["theme_color"] == expected

    for bad in ["#12", "#12345", "#1234567", "#123456789", "red", "#ggg", 123, ""]:
        assert normalize_hex_color(bad) is None
        with patch(
            "data.plugins.astrbot_plugin_sponsor_wall.core.webapi.request",
            FakeRequest({"theme_color": bad}),
        ):
            resp = await api._post_settings()
        assert resp.status_code != 200, bad
    await close_dbs()


@pytest.mark.asyncio
async def test_update_nickname_and_bio_together_atomically(db_path: str, close_dbs):
    """nickname + bio in one update persists both fields and propagates per QQ."""
    db = await _open_db(db_path)
    rid1 = await db.add_sponsor("12345", 10.0, "2026-01-01 10:00:00")
    rid2 = await db.add_sponsor("12345", 20.0, "2026-01-02 10:00:00")
    nickname_service = FakeNicknameService()
    api = _make_api(db, nickname_service)
    with patch(
        "data.plugins.astrbot_plugin_sponsor_wall.core.webapi.request",
        FakeRequest({"id": rid1, "nickname": "Alice", "bio": "VIP"}),
    ):
        resp = await api._post_update()
    assert resp.status_code == 200, resp.body
    records = await db.get_records("12345")
    assert {
        r["id"]: (r["nickname"], r["bio"], r["nickname_status"]) for r in records
    } == {
        rid1: ("Alice", "VIP", "success"),
        rid2: ("Alice", "VIP", "success"),
    }
    assert nickname_service.fetched == []
    await close_dbs()
    await db.close()


@pytest.mark.asyncio
async def test_explicit_empty_nickname_blocks_async_fetch_overwrite(db_path: str, close_dbs):
    """An explicitly cleared nickname is not restored by NicknameService."""
    db = await _open_db(db_path)
    rid = await db.add_sponsor("12345", 10.0, "2026-01-01 10:00:00")
    api = _make_api(db)
    with patch(
        "data.plugins.astrbot_plugin_sponsor_wall.core.webapi.request",
        FakeRequest({"id": rid, "nickname": ""}),
    ):
        resp = await api._post_update()
    assert resp.status_code == 200, resp.body
    records = await db.get_records("12345")
    assert records[0]["nickname"] == ""
    assert records[0]["nickname_status"] == "manual_empty"

    pending = await db.get_pending_nicknames(datetime.now().timestamp() + 100000)
    assert pending == []

    class FakeBot:
        def __init__(self):
            self.api = types.SimpleNamespace(call_action=self._call_action)

        async def _call_action(self, action, **kwargs):
            return {"nickname": "FetchedName"}

    service = NicknameService(
        types.SimpleNamespace(
            platform_manager=types.SimpleNamespace(
                get_insts=lambda: [
                    types.SimpleNamespace(
                        metadata=types.SimpleNamespace(name="aiocqhttp"),
                        bot=FakeBot(),
                    )
                ]
            )
        ),
        db,
    )
    await service._fetch_one("12345", 0)
    assert (await db.get_records("12345"))[0]["nickname"] == ""
    await close_dbs()
    await db.close()


@pytest.mark.asyncio
async def test_request_fetch_dedupes_inflight_qq(db_path: str, close_dbs):
    """Concurrent request_fetch calls for the same QQ create one task."""
    db = await _open_db(db_path)
    gate = asyncio.Event()
    calls = 0

    class SlowBot:
        def __init__(self):
            self.api = types.SimpleNamespace(call_action=self._call_action)

        async def _call_action(self, action, **kwargs):
            nonlocal calls
            calls += 1
            await gate.wait()
            return {"nickname": "SlowName"}

    service = NicknameService(
        types.SimpleNamespace(
            platform_manager=types.SimpleNamespace(
                get_insts=lambda: [
                    types.SimpleNamespace(
                        metadata=types.SimpleNamespace(name="aiocqhttp"),
                        bot=SlowBot(),
                    )
                ]
            )
        ),
        db,
    )
    await service.request_fetch("12345")
    await service.request_fetch("12345")
    assert len(service._fetch_tasks) == 1
    await asyncio.sleep(0)
    gate.set()
    await asyncio.gather(*service._fetch_tasks)
    assert calls == 1
    await close_dbs()
    await db.close()


@pytest.mark.asyncio
async def test_fetch_one_times_out_on_hanging_action(db_path: str, close_dbs):
    """A hanging get_stranger_info call is bounded by _FETCH_TIMEOUT."""
    db = await _open_db(db_path)

    class HangBot:
        def __init__(self):
            self.api = types.SimpleNamespace(call_action=self._call_action)

        async def _call_action(self, action, **kwargs):
            await asyncio.sleep(60)
            return {}

    service = NicknameService(
        types.SimpleNamespace(
            platform_manager=types.SimpleNamespace(
                get_insts=lambda: [
                    types.SimpleNamespace(
                        metadata=types.SimpleNamespace(name="aiocqhttp"),
                        bot=HangBot(),
                    )
                ]
            )
        ),
        db,
    )
    with patch(
        "data.plugins.astrbot_plugin_sponsor_wall.core.nickname._FETCH_TIMEOUT", 0.01
    ):
        await asyncio.wait_for(service._fetch_one("12345", 0), timeout=1.0)
    assert (await db.get_records("12345")) == []
    await close_dbs()
    await db.close()


@pytest.mark.asyncio
async def test_corrupted_db_is_not_ready(tmp_path: Path):
    """A corrupted SQLite file never leaves a usable _conn or _db_ready."""
    from data.plugins.astrbot_plugin_sponsor_wall.main import SponsorWallPlugin

    bad_path = tmp_path / "sponsors.db"
    bad_path.write_bytes(b"not a sqlite database" * 20)
    plugin = SponsorWallPlugin(context=object())
    db = SponsorDB(str(bad_path))
    await db.init()
    assert db._conn is None
    assert not await db.is_ready()
    await db.close()

    with patch(
        "data.plugins.astrbot_plugin_sponsor_wall.main.get_astrbot_plugin_data_path",
        return_value=str(tmp_path),
    ):
        await plugin.initialize()
    assert plugin._db_ready is False
    await plugin.terminate()


@pytest.mark.asyncio
async def test_settings_title_length_and_partial_update_keeps_existing(db_path: str, close_dbs):
    """Titles are bounded, and partial settings POST preserves other keys."""
    db = await _open_db(db_path)
    api = _make_api(db)
    await db.set_all_config({"theme_color": "#112233", "title": "Keep"})
    with patch(
        "data.plugins.astrbot_plugin_sponsor_wall.core.webapi.request",
        FakeRequest({"title": "x" * 61}),
    ):
        resp = await api._post_settings()
    assert resp.status_code != 200
    with patch(
        "data.plugins.astrbot_plugin_sponsor_wall.core.webapi.request",
        FakeRequest({"subtitle": "New subtitle"}),
    ):
        resp = await api._post_settings()
    assert resp.status_code == 200
    assert await db.get_config("theme_color") == "#112233"
    assert await db.get_config("title") == "Keep"
    await close_dbs()
    await db.close()
