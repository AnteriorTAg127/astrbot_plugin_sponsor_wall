"""Regression tests for sponsor wall core validation and nickname lifecycle."""

import asyncio
import importlib.util
import json
import os
import sys
import time
import types
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest

_PLUGIN_ROOT = Path(__file__).resolve().parents[1]
# Locate the AstrBot host root when tests run from a nested plugin layout;
# with ASTRBOT_ROOT (or an installed astrbot package) no parent walk is needed.
_host_root = os.environ.get("ASTRBOT_ROOT")
if _host_root and (Path(_host_root) / "astrbot" / "__init__.py").is_file():
    if _host_root not in sys.path:
        sys.path.insert(0, _host_root)
else:
    for _parent in _PLUGIN_ROOT.parents:
        if (_parent / "astrbot" / "__init__.py").is_file():
            if str(_parent) not in sys.path:
                sys.path.insert(0, str(_parent))
            break

# Load the plugin package from its own directory so tests work regardless of
# whether the checkout sits under <AstrBot>/data/plugins/, a worktree, or /tmp.
_PKG = "astrbot_plugin_sponsor_wall"
if _PKG not in sys.modules:
    _spec = importlib.util.spec_from_file_location(
        _PKG,
        _PLUGIN_ROOT / "__init__.py",
        submodule_search_locations=[str(_PLUGIN_ROOT)],
    )
    _module = importlib.util.module_from_spec(_spec)
    sys.modules[_PKG] = _module
    _spec.loader.exec_module(_module)

from astrbot_plugin_sponsor_wall.core.db import SponsorDB  # noqa: E402
from astrbot_plugin_sponsor_wall.core.nickname import NicknameService  # noqa: E402
from astrbot_plugin_sponsor_wall.core.renderer.t2i_render import (  # noqa: E402
    SponsorWallRenderer,
    normalize_hex_color,
)
from astrbot_plugin_sponsor_wall.core.webapi import (  # noqa: E402
    DEFAULT_CONFIG,
    SponsorWebAPI,
)

_OPENED_DBS: list[SponsorDB] = []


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

    async def request_fetch(self, qq: str, force: bool = False) -> None:
        self.fetched.append((qq, force))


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


@pytest.fixture
def opened_dbs():
    """Close tracked DB connections in teardown even when a test fails."""
    yield
    for database in _OPENED_DBS:
        asyncio.run(database.close())
    _OPENED_DBS.clear()


async def _open_db(path: str) -> SponsorDB:
    database = SponsorDB(path)
    await database.init()
    _OPENED_DBS.append(database)
    return database


@pytest.mark.asyncio
async def test_theme_color_normalization_matches_renderer(db_path: str, opened_dbs):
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
            "astrbot_plugin_sponsor_wall.core.webapi.request",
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
            "astrbot_plugin_sponsor_wall.core.webapi.request",
            FakeRequest({"theme_color": bad}),
        ):
            resp = await api._post_settings()
        assert resp.status_code != 200, bad


@pytest.mark.asyncio
async def test_update_nickname_and_bio_together_atomically(db_path: str, opened_dbs):
    """nickname + bio in one update persists both fields and propagates per QQ."""
    db = await _open_db(db_path)
    rid1 = await db.add_sponsor("12345", 10.0, "2026-01-01 10:00:00")
    rid2 = await db.add_sponsor("12345", 20.0, "2026-01-02 10:00:00")
    nickname_service = FakeNicknameService()
    api = _make_api(db, nickname_service)
    with patch(
        "astrbot_plugin_sponsor_wall.core.webapi.request",
        FakeRequest({"id": rid1, "nickname": "Alice", "bio": "VIP"}),
    ):
        resp = await api._post_update()
    assert resp.status_code == 200, resp.body
    records = await db.get_records("12345")
    assert {
        r["id"]: (r["nickname"], r["bio"], r["nickname_status"]) for r in records
    } == {
        rid1: ("Alice", "VIP", "manual"),
        rid2: ("Alice", "VIP", "manual"),
    }
    assert nickname_service.fetched == []
    await db.close()


@pytest.mark.asyncio
async def test_explicit_empty_nickname_blocks_async_fetch_overwrite(db_path: str, opened_dbs):
    """An explicitly cleared nickname is not restored by NicknameService."""
    db = await _open_db(db_path)
    rid = await db.add_sponsor("12345", 10.0, "2026-01-01 10:00:00")
    api = _make_api(db)
    with patch(
        "astrbot_plugin_sponsor_wall.core.webapi.request",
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
    await db.close()


@pytest.mark.asyncio
async def test_request_fetch_dedupes_inflight_qq(db_path: str, opened_dbs):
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
    await db.close()


@pytest.mark.asyncio
async def test_fetch_one_times_out_on_hanging_action(db_path: str, opened_dbs):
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
        "astrbot_plugin_sponsor_wall.core.nickname._FETCH_TIMEOUT", 0.01
    ):
        await asyncio.wait_for(service._fetch_one("12345", 0), timeout=1.0)
    assert (await db.get_records("12345")) == []
    await db.close()


@pytest.mark.asyncio
async def test_corrupted_db_is_not_ready(tmp_path: Path):
    """A corrupted SQLite file never leaves a usable _conn or _db_ready."""
    from astrbot_plugin_sponsor_wall.main import SponsorWallPlugin

    bad_path = tmp_path / "sponsors.db"
    bad_path.write_bytes(b"not a sqlite database" * 20)
    plugin = SponsorWallPlugin(context=object())
    db = SponsorDB(str(bad_path))
    await db.init()
    assert db._conn is None
    assert not await db.is_ready()
    await db.close()

    with patch(
        "astrbot_plugin_sponsor_wall.main.get_astrbot_plugin_data_path",
        return_value=str(tmp_path),
    ):
        await plugin.initialize()
    assert plugin._db_ready is False
    await plugin.terminate()


@pytest.mark.asyncio
async def test_settings_title_length_and_partial_update_keeps_existing(db_path: str, opened_dbs):
    """Titles are bounded, and partial settings POST preserves other keys."""
    db = await _open_db(db_path)
    api = _make_api(db)
    await db.set_all_config({"theme_color": "#112233", "title": "Keep"})
    with patch(
        "astrbot_plugin_sponsor_wall.core.webapi.request",
        FakeRequest({"title": "x" * 61}),
    ):
        resp = await api._post_settings()
    assert resp.status_code != 200
    with patch(
        "astrbot_plugin_sponsor_wall.core.webapi.request",
        FakeRequest({"subtitle": "New subtitle"}),
    ):
        resp = await api._post_settings()
    assert resp.status_code == 200
    assert await db.get_config("theme_color") == "#112233"
    assert await db.get_config("title") == "Keep"


class _FakeBot:
    """Minimal OneBot stub returning a configurable nickname."""

    def __init__(self, nickname: str) -> None:
        self.nickname = nickname
        self.calls: list[tuple[str, dict]] = []
        self.api = types.SimpleNamespace(call_action=self._call_action)

    async def _call_action(self, action, **kwargs):
        self.calls.append((action, kwargs))
        return {"nickname": self.nickname}


def _make_service(db: SponsorDB, bot: _FakeBot) -> NicknameService:
    return NicknameService(
        types.SimpleNamespace(
            platform_manager=types.SimpleNamespace(
                get_insts=lambda: [
                    types.SimpleNamespace(
                        metadata=types.SimpleNamespace(name="aiocqhttp"),
                        bot=bot,
                    )
                ]
            )
        ),
        db,
    )


@pytest.mark.asyncio
async def test_auto_fetched_success_nickname_stays_refreshable(db_path: str, opened_dbs):
    """Legacy success records are refreshed by _fetch_one, /refresh, and /refresh_all."""
    db = await _open_db(db_path)
    await db.add_sponsor("12345", 10.0, "2026-01-01 10:00:00")
    await db.set_nickname("12345", "OldName", "success")
    bot = _FakeBot("NewName")
    service = _make_service(db, bot)
    api = _make_api(db, service)

    # Direct fetch (covers _poll_once / request_fetch path)
    await service._fetch_one("12345", 0)
    assert (await db.get_records("12345"))[0]["nickname"] == "NewName"

    await db.set_nickname("12345", "OldName", "success")
    with patch(
        "astrbot_plugin_sponsor_wall.core.webapi.request",
        FakeRequest({"qq": "12345"}),
    ):
        resp = await api._post_refresh()
    assert resp.status_code == 200, resp.body
    await asyncio.gather(*service._fetch_tasks)
    assert (await db.get_records("12345"))[0]["nickname"] == "NewName"

    await db.set_nickname("12345", "OldName", "success")
    with patch(
        "astrbot_plugin_sponsor_wall.core.webapi.request",
        FakeRequest({}),
    ):
        resp = await api._post_refresh_all()
    assert resp.status_code == 200, resp.body
    assert json.loads(resp.body) == {"status": "ok", "data": {"count": 1}}
    await asyncio.gather(*service._fetch_tasks)
    records = await db.get_records("12345")
    assert records[0]["nickname"] == "NewName"
    assert records[0]["nickname_status"] == "success"
    assert len(bot.calls) == 3


@pytest.mark.asyncio
async def test_amount_update_refreshes_auto_fetched_nickname(db_path: str, opened_dbs):
    """Editing amount on a success record triggers an incremental nickname refresh."""
    db = await _open_db(db_path)
    rid = await db.add_sponsor("12345", 10.0, "2026-01-01 10:00:00")
    await db.set_nickname("12345", "OldName", "success")
    bot = _FakeBot("IncrementalName")
    service = _make_service(db, bot)
    api = _make_api(db, service)

    with patch(
        "astrbot_plugin_sponsor_wall.core.webapi.request",
        FakeRequest({"id": rid, "amount": 20.0}),
    ):
        resp = await api._post_update()
    assert resp.status_code == 200, resp.body
    await asyncio.gather(*service._fetch_tasks)
    records = await db.get_records("12345")
    assert records[0]["amount"] == 20.0
    assert records[0]["nickname"] == "IncrementalName"
    assert records[0]["nickname_status"] == "success"


@pytest.mark.asyncio
async def test_manual_nickname_survives_refresh_requests(db_path: str, opened_dbs):
    """Manually set nicknames stay untouched across background updates and polling."""
    db = await _open_db(db_path)
    rid = await db.add_sponsor("12345", 10.0, "2026-01-01 10:00:00")
    bot = _FakeBot("FetchedName")
    service = _make_service(db, bot)
    api = _make_api(db, service)

    with patch(
        "astrbot_plugin_sponsor_wall.core.webapi.request",
        FakeRequest({"id": rid, "nickname": "  ManualName  "}),
    ):
        resp = await api._post_update()
    assert resp.status_code == 200, resp.body
    records = await db.get_records("12345")
    assert records[0]["nickname"] == "ManualName"
    assert records[0]["nickname_status"] == "manual"

    # Background fetch on manual QQ returns "skipped" without calling OneBot.
    assert await service._fetch_one("12345", 0) == "skipped"
    assert bot.calls == []

    # Explicit /sponsor/refresh restores automatic fetching by overriding manual.
    with patch(
        "astrbot_plugin_sponsor_wall.core.webapi.request",
        FakeRequest({"qq": "12345"}),
    ):
        resp = await api._post_refresh()
    assert resp.status_code == 200, resp.body
    await asyncio.gather(*service._fetch_tasks)
    assert len(bot.calls) == 1
    records = await db.get_records("12345")
    assert records[0]["nickname"] == "FetchedName"
    assert records[0]["nickname_status"] == "success"
    bot.calls.clear()

    # Restore manual and verify background paths (add / update / poll) never overwrite.
    with patch(
        "astrbot_plugin_sponsor_wall.core.webapi.request",
        FakeRequest({"id": rid, "nickname": "ManualName"}),
    ):
        resp = await api._post_update()
    assert resp.status_code == 200, resp.body
    bot.calls.clear()
    with patch(
        "astrbot_plugin_sponsor_wall.core.webapi.request",
        FakeRequest({"id": rid, "amount": 30.0}),
    ):
        resp = await api._post_update()
    assert resp.status_code == 200, resp.body
    await asyncio.gather(*service._fetch_tasks)
    assert bot.calls == []

    with patch(
        "astrbot_plugin_sponsor_wall.core.webapi.request",
        FakeRequest({"qq": "12345", "amount": 5.0}),
    ):
        resp = await api._post_add()
    assert resp.status_code == 200, resp.body
    await asyncio.gather(*service._fetch_tasks)
    assert bot.calls == []

    records = await db.get_records("12345")
    assert {r["amount"] for r in records} == {30.0, 5.0}
    assert all(r["nickname"] == "ManualName" for r in records)
    assert all(r["nickname_status"] == "manual" for r in records)
    await db.mark_retry("12345", time.time() - 10, 1)
    assert await db.get_pending_nicknames(time.time()) == []
    await service._poll_once()
    assert bot.calls == []
    assert all(r["nickname"] == "ManualName" for r in await db.get_records("12345"))


@pytest.mark.asyncio
async def test_explicit_refresh_restores_auto_fetch_from_manual_and_empty(db_path: str, opened_dbs):
    """Explicit /refresh and /refresh_all clear manual/manual_empty and fetch again."""
    db = await _open_db(db_path)
    rid = await db.add_sponsor("12345", 10.0, "2026-01-01 10:00:00")
    rid2 = await db.add_sponsor("67890", 20.0, "2026-01-01 10:00:00")
    bot = _FakeBot("FetchedName")
    service = _make_service(db, bot)
    api = _make_api(db, service)

    with patch(
        "astrbot_plugin_sponsor_wall.core.webapi.request",
        FakeRequest({"id": rid, "nickname": "ManualName"}),
    ):
        assert (await api._post_update()).status_code == 200
    with patch(
        "astrbot_plugin_sponsor_wall.core.webapi.request",
        FakeRequest({"id": rid2, "nickname": "   "}),
    ):
        assert (await api._post_update()).status_code == 200
    assert {(await db.get_records(q))[0]["nickname_status"] for q in ("12345", "67890")} == {
        "manual",
        "manual_empty",
    }

    # Manual QQs are skipped before any OneBot action is attempted.
    assert await service._fetch_one("12345", 0) == "skipped"
    assert await service._fetch_one("67890", 0) == "skipped"
    assert bot.calls == []

    with patch(
        "astrbot_plugin_sponsor_wall.core.webapi.request",
        FakeRequest({"qq": "12345"}),
    ):
        resp = await api._post_refresh()
    assert resp.status_code == 200, resp.body
    await asyncio.gather(*service._fetch_tasks)
    assert (await db.get_records("12345"))[0]["nickname"] == "FetchedName"
    assert (await db.get_records("12345"))[0]["nickname_status"] == "success"
    assert (await db.get_records("67890"))[0]["nickname_status"] == "manual_empty"

    await db.set_nickname("12345", "ManualAgain", "manual")
    assert await service._fetch_one("12345", 0) == "skipped"
    assert len(bot.calls) == 1  # only the earlier explicit /refresh called OneBot
    bot.calls.clear()
    with patch(
        "astrbot_plugin_sponsor_wall.core.webapi.request",
        FakeRequest({}),
    ):
        resp = await api._post_refresh_all()
    assert resp.status_code == 200, resp.body
    assert json.loads(resp.body) == {"status": "ok", "data": {"count": 2}}
    await asyncio.gather(*service._fetch_tasks)
    for qq in ("12345", "67890"):
        records = await db.get_records(qq)
        assert records[0]["nickname"] == "FetchedName"
        assert records[0]["nickname_status"] == "success"
    assert len(bot.calls) == 2  # one explicit /refresh + two /refresh_all fetches


@pytest.mark.asyncio
async def test_poll_entry_filters_manual_qq_with_stale_pending_records(db_path: str, opened_dbs):
    """The 30s poll entry skips manual QQs even when a stale pending row exists."""
    db = await _open_db(db_path)
    rid = await db.add_sponsor("12345", 10.0, "2026-01-01 10:00:00")
    await db.add_sponsor("12345", 5.0, "2026-01-01 11:00:00")
    await db.set_nickname("12345", "ManualName", "manual")
    await db.update_sponsor(rid, nickname_status="pending", next_retry_at=time.time() - 10)

    # Simulate the queue returning a manual QQ (defense in depth at poll entry).
    bot = _FakeBot("FetchedName")
    service = _make_service(db, bot)
    with patch.object(
        db, "get_pending_nicknames", return_value=[{"qq": "12345", "retry_count": 0}]
    ):
        await service._poll_once()
    assert bot.calls == []
    assert (await db.get_records("12345"))[0]["nickname"] == "ManualName"


@pytest.mark.asyncio
async def test_refresh_on_manual_qq_does_not_call_onebot_and_restores_auto(
    db_path: str, opened_dbs
):
    """Explicit refresh skips OneBot only when manual status is still active."""
    db = await _open_db(db_path)
    rid = await db.add_sponsor("12345", 10.0, "2026-01-01 10:00:00")
    rid2 = await db.add_sponsor("67890", 20.0, "2026-01-01 10:00:00")
    bot = _FakeBot("FetchedName")
    service = _make_service(db, bot)
    api = _make_api(db, service)

    with patch(
        "astrbot_plugin_sponsor_wall.core.webapi.request",
        FakeRequest({"id": rid, "nickname": "ManualName"}),
    ):
        assert (await api._post_update()).status_code == 200
    with patch(
        "astrbot_plugin_sponsor_wall.core.webapi.request",
        FakeRequest({"id": rid2, "nickname": "   "}),
    ):
        assert (await api._post_update()).status_code == 200
    bot.calls.clear()

    # Direct _fetch_one on either manual/manual_empty status returns skipped
    # without touching the bot (the regression from c310f41:core/nickname.py:157).
    assert await service._fetch_one("12345", 0) == "skipped"
    assert await service._fetch_one("67890", 0) == "skipped"
    assert bot.calls == []

    # Explicit /refresh resets manual status first, then performs the OneBot fetch.
    with patch(
        "astrbot_plugin_sponsor_wall.core.webapi.request",
        FakeRequest({"qq": "12345"}),
    ):
        assert (await api._post_refresh()).status_code == 200
    await asyncio.gather(*service._fetch_tasks)
    assert len(bot.calls) == 1
    records = await db.get_records("12345")
    assert records[0]["nickname"] == "FetchedName"
    assert records[0]["nickname_status"] == "success"
    assert not await db.is_manual_nickname("12345")


@pytest.mark.asyncio
async def test_update_whitespace_and_null_nickname(db_path: str, opened_dbs):
    """Whitespace-only nickname clears it; null nickname is ignored without KeyError."""
    db = await _open_db(db_path)
    rid = await db.add_sponsor("12345", 10.0, "2026-01-01 10:00:00")
    api = _make_api(db)
    with patch(
        "astrbot_plugin_sponsor_wall.core.webapi.request",
        FakeRequest({"id": rid, "nickname": "   "}),
    ):
        resp = await api._post_update()
    assert resp.status_code == 200, resp.body
    records = await db.get_records("12345")
    assert records[0]["nickname"] == ""
    assert records[0]["nickname_status"] == "manual_empty"

    await db.set_nickname("12345", "KeptName", "success")
    with patch(
        "astrbot_plugin_sponsor_wall.core.webapi.request",
        FakeRequest({"id": rid, "nickname": None}),
    ):
        resp = await api._post_update()
    assert resp.status_code == 200, resp.body
    assert (await db.get_records("12345"))[0]["nickname"] == "KeptName"
