"""SQLite 数据访问层（模块 A）。

存储配置 KV（config 表）与赞助记录（sponsors 表），供昵称服务、
渲染器、Web API 等模块使用。使用 aiosqlite 单连接；所有写操作通过
类内 asyncio.Lock 串行化，避免「读-改-写」竞态。

约定：time 字符串格式为 "%Y-%m-%d %H:%M:%S"；config.value 为 JSON 序列化文本。
"""

import asyncio
import json
import os
import sqlite3
import uuid
from typing import Any

import aiosqlite

from astrbot.api import logger

# get_records 返回字段（与 sponsors 表列一一对应）
_RECORD_COLUMNS = (
    "id",
    "qq",
    "amount",
    "time",
    "remark",
    "nickname",
    "bio",
    "nickname_status",
    "retry_count",
    "next_retry_at",
)

# nickname_status values that are terminal for the retry queue:
# - success: auto-fetched (still refreshable by explicit user requests)
# - manual: user-set nickname (never overwritten by background fetches)
# - manual_empty: user explicitly cleared the nickname, keeping auto-fetch disabled
# - pending: reset when the user restores automatic nickname fetching
_TERMINAL_NICKNAME_STATUSES = frozenset({"success", "manual", "manual_empty"})
# Statuses managed by the user; background fetches must not overwrite them
_MANUAL_NICKNAME_STATUSES = frozenset({"manual", "manual_empty"})

# update_sponsor 允许更新的白名单字段（白名单外的键被忽略）
_UPDATE_WHITELIST = frozenset(
    {
        "amount",
        "time",
        "remark",
        "nickname",
        "bio",
        "nickname_status",
        "retry_count",
        "next_retry_at",
    }
)


class SponsorDB:
    """赞助贡献榜 SQLite 数据访问层（单连接 + 写互斥）。"""

    def __init__(self, db_path: str) -> None:
        """初始化数据访问层（不建表，建表在 async init()）。

        Args:
            db_path: 数据库文件绝对路径。
        """
        self._db_path = db_path
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()  # 所有写操作共用一把互斥锁

    # ---------- 生命周期 ----------

    async def init(self) -> None:
        """建表 + 建索引，幂等，可安全重复调用。"""
        try:
            os.makedirs(os.path.dirname(self._db_path), exist_ok=True)
            if self._conn is None:
                self._conn = await aiosqlite.connect(self._db_path)
            async with self._lock:
                # Open alone does not validate the file; a corrupted DB yields a
                # live Connection object. Probe it before trusting _conn.
                cur = await self._conn.execute("PRAGMA quick_check")
                check = await cur.fetchone()
                await cur.close()
                if check != ("ok",):
                    raise sqlite3.DatabaseError(f"quick_check failed: {check}")
                await self._conn.execute(
                    "CREATE TABLE IF NOT EXISTS config ("
                    "key TEXT PRIMARY KEY, value TEXT)"
                )
                await self._conn.execute(
                    "CREATE TABLE IF NOT EXISTS sponsors ("
                    "id TEXT PRIMARY KEY,"
                    "qq TEXT NOT NULL,"
                    "amount REAL NOT NULL,"
                    "time TEXT NOT NULL,"
                    "remark TEXT DEFAULT '',"
                    "nickname TEXT,"
                    "bio TEXT DEFAULT '',"
                    "nickname_status TEXT DEFAULT 'pending',"
                    "retry_count INTEGER DEFAULT 0,"
                    "next_retry_at REAL DEFAULT 0)"
                )
                # 老库迁移：sponsors 表补充 bio 列（幂等）
                cur = await self._conn.execute("PRAGMA table_info(sponsors)")
                cols = {row[1] for row in await cur.fetchall()}
                await cur.close()
                if "bio" not in cols:
                    await self._conn.execute(
                        "ALTER TABLE sponsors ADD COLUMN bio TEXT DEFAULT ''"
                    )
                await self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_sponsors_qq ON sponsors(qq)"
                )
                await self._conn.commit()
        except Exception as e:
            logger.error(f"[sponsor_wall] db.init 失败: {e}", exc_info=True)
            await self.close()

    async def close(self) -> None:
        """关闭数据库连接（幂等）。"""
        try:
            if self._conn is not None:
                await self._conn.close()
                self._conn = None
        except Exception as e:
            logger.error(f"[sponsor_wall] db.close 失败: {e}", exc_info=True)

    async def is_ready(self) -> bool:
        """Return True only when the connection is open and passes quick_check."""
        if self._conn is None:
            return False
        try:
            cur = await self._conn.execute("PRAGMA quick_check")
            check = await cur.fetchone()
            await cur.close()
            return check == ("ok",)
        except Exception as e:
            logger.error(f"[sponsor_wall] db.is_ready 失败: {e}", exc_info=True)
            return False

    # ---------- 内部工具 ----------

    async def _write(self, statements: list[tuple[str, tuple]]) -> None:
        """在互斥锁内顺序执行一组写语句并提交；失败回滚后向上抛出。

        Args:
            statements: [(sql, params), ...]，同一事务内执行。
        """
        async with self._lock:
            try:
                for sql, params in statements:
                    await self._conn.execute(sql, params)
                await self._conn.commit()
            except Exception:
                try:
                    await self._conn.rollback()
                except Exception:
                    pass
                raise

    # ---------- config KV（value 为 JSON 序列化文本） ----------

    async def get_config(self, key: str, default: Any = None) -> Any:
        """读取一条配置（反序列化）；键不存在或解析失败时返回 default。"""
        try:
            if self._conn is None:
                return default
            cur = await self._conn.execute(
                "SELECT value FROM config WHERE key = ?", (key,)
            )
            row = await cur.fetchone()
            await cur.close()
            if row is None:
                return default
            return json.loads(row[0])
        except Exception as e:
            logger.error(
                f"[sponsor_wall] db.get_config({key!r}) 失败: {e}", exc_info=True
            )
            return default

    async def set_config(self, key: str, value: Any) -> None:
        """写入（覆盖）一条配置；value 会被 JSON 序列化后存储。"""
        try:
            await self._write(
                [
                    (
                        "INSERT OR REPLACE INTO config(key, value) VALUES(?, ?)",
                        (key, json.dumps(value, ensure_ascii=False)),
                    )
                ]
            )
        except Exception as e:
            logger.error(
                f"[sponsor_wall] db.set_config({key!r}) 失败: {e}", exc_info=True
            )

    async def get_all_config(self) -> dict:
        """读取全部配置并反序列化为 dict；单条解析失败时跳过并记日志。"""
        result: dict = {}
        try:
            if self._conn is None:
                return result
            cur = await self._conn.execute("SELECT key, value FROM config")
            rows = await cur.fetchall()
            await cur.close()
            for key, raw in rows:
                try:
                    result[key] = json.loads(raw)
                except Exception as e:
                    logger.error(
                        f"[sponsor_wall] db 配置 {key!r} 反序列化失败: {e}",
                        exc_info=True,
                    )
        except Exception as e:
            logger.error(f"[sponsor_wall] db.get_all_config 失败: {e}", exc_info=True)
        return result

    async def set_all_config(self, cfg: dict) -> None:
        """全量覆盖配置（逐键 INSERT OR REPLACE，幂等）。"""
        if not cfg:
            return
        statements = [
            (
                "INSERT OR REPLACE INTO config(key, value) VALUES(?, ?)",
                (k, json.dumps(v, ensure_ascii=False)),
            )
            for k, v in cfg.items()
        ]
        try:
            await self._write(statements)
        except Exception as e:
            logger.error(f"[sponsor_wall] db.set_all_config 失败: {e}", exc_info=True)

    # ---------- sponsors 表 ----------

    async def add_sponsor(
        self, qq: str, amount: float, time: str, remark: str = ""
    ) -> str:
        """新增一笔赞助记录，返回新记录 id（uuid4）；失败时返回空串。

        若该 QQ 已有任一手动管理（manual / manual_empty）记录，新记录直接继承该
        手动状态（manual 时同时继承当前昵称），避免 30s 轮询或重试队列覆盖已有
        手动昵称。旧库中的历史手动昵称若已写成 success，无法从数据库区分，
        详见 README 的已知限制。
        """
        record_id = str(uuid.uuid4())
        statuses: list[str] = []
        try:
            if self._conn is not None:
                cur = await self._conn.execute(
                    "SELECT DISTINCT nickname_status FROM sponsors WHERE qq = ?", (qq,)
                )
                statuses = [str(row[0] or "pending") for row in await cur.fetchall()]
                await cur.close()
        except Exception as e:
            logger.error(
                f"[sponsor_wall] db.add_sponsor 读取 QQ {qq} 状态失败: {e}",
                exc_info=True,
            )
        manual_status = next(
            (s for s in statuses if s in _MANUAL_NICKNAME_STATUSES), None
        )
        nickname = None
        if manual_status == "manual":
            cur = await self._conn.execute(
                "SELECT nickname FROM sponsors WHERE qq = ? AND nickname_status = 'manual' LIMIT 1",
                (qq,),
            )
            row = await cur.fetchone()
            await cur.close()
            nickname = row[0] if row else None
        sql = (
            "INSERT INTO sponsors(id, qq, amount, time, remark, nickname, nickname_status)"
            " VALUES(?, ?, ?, ?, ?, ?, ?)"
        )
        params = (
            record_id,
            qq,
            amount,
            time,
            remark,
            nickname,
            manual_status or "pending",
        )
        try:
            await self._write([(sql, params)])
            return record_id
        except Exception as e:
            logger.error(
                f"[sponsor_wall] db.add_sponsor(qq={qq}) 失败: {e}", exc_info=True
            )
            return ""

    async def is_manual_nickname(self, qq: str) -> bool:
        """Return True when any record for this QQ is user-managed."""
        try:
            if self._conn is None:
                return False
            cur = await self._conn.execute(
                "SELECT 1 FROM sponsors WHERE qq = ? AND nickname_status IN (?, ?) LIMIT 1",
                (qq, *_MANUAL_NICKNAME_STATUSES),
            )
            found = await cur.fetchone()
            await cur.close()
            return found is not None
        except Exception as e:
            logger.error(
                f"[sponsor_wall] db.is_manual_nickname(qq={qq}) 失败: {e}",
                exc_info=True,
            )
            return False

    async def reset_manual_nicknames(self) -> int:
        """Restore automatic nickname fetching for all user-managed records.

        Returns:
            Number of affected records.
        """
        placeholders = ", ".join("?" for _ in _MANUAL_NICKNAME_STATUSES)
        sql = (
            "UPDATE sponsors SET nickname_status = 'pending', nickname = '',"
            " retry_count = 0, next_retry_at = 0"
            f" WHERE nickname_status IN ({placeholders})"
        )
        try:
            if self._conn is None:
                return 0
            async with self._lock:
                cur = await self._conn.execute(sql, (*_MANUAL_NICKNAME_STATUSES,))
                changed = cur.rowcount
                await cur.close()
                await self._conn.commit()
            return changed
        except Exception as e:
            logger.error(
                f"[sponsor_wall] db.reset_manual_nicknames 失败: {e}",
                exc_info=True,
            )
            return 0

    async def update_sponsor(self, record_id: str, **fields: Any) -> None:
        """按白名单字段更新一条记录；白名单外的键被忽略。"""
        allowed = {k: v for k, v in fields.items() if k in _UPDATE_WHITELIST}
        if not allowed:
            logger.warning(f"[sponsor_wall] db.update_sponsor 无可更新字段: {fields}")
            return
        assignments = ", ".join(f"{k} = ?" for k in allowed)
        params = tuple(allowed.values()) + (record_id,)
        try:
            await self._write(
                [(f"UPDATE sponsors SET {assignments} WHERE id = ?", params)]
            )
        except Exception as e:
            logger.error(
                f"[sponsor_wall] db.update_sponsor({record_id}) 失败: {e}",
                exc_info=True,
            )

    async def delete_sponsors(self, ids: list[str]) -> None:
        """按 id 批量删除记录。"""
        if not ids:
            return
        statements = [("DELETE FROM sponsors WHERE id = ?", (rid,)) for rid in ids]
        try:
            await self._write(statements)
        except Exception as e:
            logger.error(f"[sponsor_wall] db.delete_sponsors 失败: {e}", exc_info=True)

    async def delete_by_qq(self, qq: str) -> None:
        """删除某 QQ 的全部记录。"""
        try:
            await self._write([("DELETE FROM sponsors WHERE qq = ?", (qq,))])
        except Exception as e:
            logger.error(
                f"[sponsor_wall] db.delete_by_qq({qq}) 失败: {e}", exc_info=True
            )

    async def get_records(self, qq: str | None = None) -> list[dict]:
        """查询原始记录（按 time 升序）；qq 为 None 时返回全部。

        返回字段：id/qq/amount/time/remark/nickname/nickname_status/
        retry_count/next_retry_at；nickname 为 NULL 时归一为空串。
        """
        rows: list[dict] = []
        try:
            if self._conn is None:
                return rows
            if qq is None:
                sql = (
                    "SELECT id, qq, amount, time, remark, nickname, bio, nickname_status,"
                    " retry_count, next_retry_at FROM sponsors"
                    " ORDER BY time ASC, id ASC"
                )
                params: tuple = ()
            else:
                sql = (
                    "SELECT id, qq, amount, time, remark, nickname, bio, nickname_status,"
                    " retry_count, next_retry_at FROM sponsors WHERE qq = ?"
                    " ORDER BY time ASC, id ASC"
                )
                params = (qq,)
            cur = await self._conn.execute(sql, params)
            fetched = await cur.fetchall()
            await cur.close()
            for row in fetched:
                record = dict(zip(_RECORD_COLUMNS, row))
                record["nickname"] = record["nickname"] or ""
                rows.append(record)
        except Exception as e:
            logger.error(
                f"[sponsor_wall] db.get_records(qq={qq}) 失败: {e}", exc_info=True
            )
        return rows

    # ---------- 聚合 ----------

    async def get_aggregated(self) -> list[dict]:
        """按 QQ 聚合赞助数据，返回 [{qq, nickname, total, times, last_time}]。

        nickname 取该 QQ 最近一笔（time 倒序）的非空昵称（子查询）；
        total=SUM(amount)；times=COUNT(*)；last_time=MAX(time)。
        """
        rows: list[dict] = []
        sql = (
            "SELECT s.qq AS qq,"
            " COALESCE((SELECT s2.nickname FROM sponsors s2"
            "   WHERE s2.qq = s.qq AND s2.nickname IS NOT NULL AND s2.nickname != ''"
            "   ORDER BY s2.time DESC, s2.rowid DESC LIMIT 1), '') AS nickname,"
            " COALESCE((SELECT s4.bio FROM sponsors s4"
            "   WHERE s4.qq = s.qq AND s4.bio IS NOT NULL AND s4.bio != ''"
            "   ORDER BY s4.time DESC, s4.rowid DESC LIMIT 1), '') AS bio,"
            " SUM(s.amount) AS total, COUNT(*) AS times, MAX(s.time) AS last_time"
            " FROM sponsors s GROUP BY s.qq ORDER BY total DESC, last_time DESC"
        )
        try:
            if self._conn is None:
                return rows
            cur = await self._conn.execute(sql)
            fetched = await cur.fetchall()
            await cur.close()
            for qq, nickname, bio, total, times, last_time in fetched:
                rows.append(
                    {
                        "qq": qq,
                        "nickname": nickname or "",
                        "bio": bio or "",
                        "total": total,
                        "times": times,
                        "last_time": last_time,
                    }
                )
        except Exception as e:
            logger.error(f"[sponsor_wall] db.get_aggregated 失败: {e}", exc_info=True)
        return rows

    # ---------- 昵称重试队列 ----------

    async def get_pending_nicknames(self, now_ts: float) -> list[dict]:
        """查询待拉取昵称的 QQ（按 qq 去重，避免同 QQ 多笔重复拉取）。

        条件：该 QQ 无任何手动管理（manual / manual_empty）记录，存在 nickname_status
        不在终态集合（success / manual / manual_empty）且 next_retry_at <= now_ts
        的记录；按 next_retry_at 升序返回
        [{"qq", "retry_count", "next_retry_at"}]。
        """
        rows: list[dict] = []
        placeholders = ", ".join("?" for _ in _TERMINAL_NICKNAME_STATUSES)
        manual_placeholders = ", ".join("?" for _ in _MANUAL_NICKNAME_STATUSES)
        sql = (
            "SELECT qq, MAX(retry_count) AS retry_count,"
            " MIN(next_retry_at) AS next_retry_at FROM sponsors"
            f" WHERE COALESCE(nickname_status, '') NOT IN ({placeholders})"
            " AND next_retry_at <= ?"
            " AND NOT EXISTS ("
            "   SELECT 1 FROM sponsors AS m"
            "   WHERE m.qq = sponsors.qq"
            f"     AND m.nickname_status IN ({manual_placeholders})"
            " )"
            " GROUP BY qq ORDER BY next_retry_at ASC"
        )
        params = (
            *_TERMINAL_NICKNAME_STATUSES,
            now_ts,
            *_MANUAL_NICKNAME_STATUSES,
        )
        try:
            if self._conn is None:
                return rows
            cur = await self._conn.execute(sql, params)
            fetched = await cur.fetchall()
            await cur.close()
            for qq, retry_count, next_retry_at in fetched:
                rows.append(
                    {
                        "qq": qq,
                        "retry_count": retry_count,
                        "next_retry_at": next_retry_at,
                    }
                )
        except Exception as e:
            logger.error(
                f"[sponsor_wall] db.get_pending_nicknames 失败: {e}", exc_info=True
            )
        return rows

    async def set_nickname(self, qq: str, nickname: str, status: str) -> None:
        """更新某 QQ 所有记录的昵称与状态（如成功缓存 / 手动覆盖后停止重试）。"""
        try:
            await self._write(
                [
                    (
                        "UPDATE sponsors SET nickname = ?, nickname_status = ?"
                        " WHERE qq = ?",
                        (nickname, status, qq),
                    )
                ]
            )
        except Exception as e:
            logger.error(
                f"[sponsor_wall] db.set_nickname(qq={qq}) 失败: {e}", exc_info=True
            )

    async def set_bio(self, qq: str, bio: str) -> None:
        """更新某 QQ 全部记录的简介文本（按人级别设置）。"""
        try:
            await self._write([("UPDATE sponsors SET bio = ? WHERE qq = ?", (bio, qq))])
        except Exception as e:
            logger.error(f"[sponsor_wall] db.set_bio(qq={qq}) 失败: {e}", exc_info=True)

    async def mark_retry(self, qq: str, next_retry_at: float, retry_count: int) -> None:
        """更新某 QQ 所有记录的退避参数（下次重试时间戳与已重试次数）。"""
        try:
            await self._write(
                [
                    (
                        "UPDATE sponsors SET next_retry_at = ?, retry_count = ?"
                        " WHERE qq = ?",
                        (next_retry_at, retry_count, qq),
                    )
                ]
            )
        except Exception as e:
            logger.error(
                f"[sponsor_wall] db.mark_retry(qq={qq}) 失败: {e}", exc_info=True
            )
