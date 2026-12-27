"""昵称自动拉取服务（模块 B）。

从 aiocqhttp 平台实例调用 OneBot 协议端 `get_stranger_info` 拉取 QQ 昵称；
失败时按指数退避（最小 60s，上限可配置，默认 86400s）写入持久化重试队列，
由后台轮询任务（每 30s 一次）持续处理，重启不丢队列。

依赖契约（core/db.py 的 SponsorDB，见 开发/v0.1/分工.md「数据库契约」）：
- get_config(key, default)
- get_pending_nicknames(now_ts) -> list[dict]（含 qq / retry_count）
- get_records(qq) -> list[dict]（含 retry_count）
- set_nickname(qq, nickname, status)
- mark_retry(qq, next_retry_at, retry_count)
- _MANUAL_NICKNAME_STATUSES: user-managed statuses that must not be overwritten
"""

import asyncio
import time

from astrbot.api import logger

from .db import _MANUAL_NICKNAME_STATUSES

# 轮询周期（秒）
_POLL_INTERVAL = 30
# 指数退避基数（秒）
_BASE_INTERVAL = 60
# 重试最大间隔默认值（秒，24h）
_DEFAULT_MAX_INTERVAL = 86400
# 目标平台名
_TARGET_PLATFORM = "aiocqhttp"
# 单次 get_stranger_info 调用超时（秒），防止慢响应长期占用后台任务
_FETCH_TIMEOUT = 10.0


class NicknameService:
    """昵称自动拉取服务。

    context: astrbot.api.star.Context（用于经 platform_manager 获取平台实例）
    db: SponsorDB（模块 A 契约，本类只按契约调用，不依赖其实现）
    """

    def __init__(self, context, db) -> None:
        self.context = context
        self.db = db
        self._poll_task: asyncio.Task | None = None
        self._fetch_tasks: set[asyncio.Task] = set()
        self._stop_event = asyncio.Event()

    async def start(self) -> None:
        """启动后台轮询任务（幂等，重复调用不重复创建）。"""
        if self._poll_task is None or self._poll_task.done():
            self._stop_event.clear()
            self._poll_task = asyncio.create_task(
                self._poll_loop(), name="sponsor-wall-nickname-poll"
            )

    async def stop(self) -> None:
        """停止后台任务并等待其退出，避免竞态（见 rules.md）。"""
        self._stop_event.set()
        if self._poll_task is not None:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass
            self._poll_task = None
        if self._fetch_tasks:
            for task in list(self._fetch_tasks):
                task.cancel()
            await asyncio.gather(*self._fetch_tasks, return_exceptions=True)
            self._fetch_tasks.clear()

    async def request_fetch(self, qq: str) -> None:
        """立即异步拉取一次昵称；失败按退避排入重试队列，不阻塞调用方。"""
        # 去重：同一 QQ 已有未完成的拉取任务时不重复创建
        task_name = f"sponsor-wall-nickname-fetch-{qq}"
        for existing in self._fetch_tasks:
            if existing.get_name() == task_name and not existing.done():
                return
        task = asyncio.create_task(self._request_fetch_task(qq), name=task_name)
        self._fetch_tasks.add(task)
        task.add_done_callback(self._fetch_tasks.discard)

    async def refresh_all(self) -> int:
        """立即刷新全部赞助者的昵称（逐个异步拉取），返回触发数量。

        每个 QQ 独立后台任务，不阻塞调用方；失败自动进入指数退避队列。
        """
        count = 0
        try:
            aggregated = await self.db.get_aggregated()
        except Exception as e:
            logger.warning(f"refresh_all 获取聚合列表失败: {e}")
            return 0
        for item in aggregated:
            qq = item.get("qq")
            if qq:
                await self.request_fetch(str(qq))
                count += 1
        return count

    async def _request_fetch_task(self, qq: str) -> None:
        """request_fetch 的后台任务：读取当前重试次数后执行一次拉取。"""
        retry_count = 0
        try:
            records = await self.db.get_records(qq)
            if records:
                retry_count = int(records[-1].get("retry_count") or 0)
        except Exception as e:
            logger.warning(f"读取 QQ {qq} 的重试次数失败，按 0 处理: {e}")
        await self._fetch_one(qq, retry_count)

    async def _poll_loop(self) -> None:
        """后台轮询循环：每 30s 取一次待重试队列并逐个拉取。"""
        logger.info("昵称拉取服务已启动（轮询周期 30s）")
        while not self._stop_event.is_set():
            try:
                await self._poll_once()
            except Exception as e:
                logger.warning(f"昵称轮询异常: {e}")
            # 可中断的等待：stop() 置位事件后立即退出循环
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=_POLL_INTERVAL)
            except TimeoutError:
                pass

    async def _poll_once(self) -> None:
        """处理一轮待重试队列。"""
        pending = await self.db.get_pending_nicknames(time.time())
        for item in pending:
            qq = item.get("qq")
            if not qq:
                continue
            retry_count = int(item.get("retry_count") or 0)
            await self._fetch_one(str(qq), retry_count)

    async def _fetch_one(self, qq: str, retry_count: int = 0) -> None:
        """拉取单个 QQ 的昵称；成功写入库，失败按指数退避排入重试队列。

        任何异常都不会向外抛出（保证不中断轮询）。
        """
        try:
            bot = self._get_aiocqhttp_bot()
            if bot is None:
                # 无目标平台实例：本轮跳过，下一轮轮询再试（不推进退避）
                logger.warning("未找到 aiocqhttp 平台实例，昵称拉取本轮跳过")
                return
            info = await asyncio.wait_for(
                bot.api.call_action("get_stranger_info", user_id=int(qq)),
                timeout=_FETCH_TIMEOUT,
            )
            nickname = (info or {}).get("nickname")
            if not nickname:
                logger.warning(f"get_stranger_info 未返回昵称: qq={qq}")
                await self._schedule_retry(qq, retry_count)
                return
            records = await self.db.get_records(qq)
            if records and all(
                str(r.get("nickname_status") or "pending") in _MANUAL_NICKNAME_STATUSES
                for r in records
            ):
                # 用户已手动设置或显式清空昵称，后台拉取不得覆盖
                logger.info(f"昵称由用户手动管理，跳过后台覆盖: qq={qq}")
                return
            await self.db.set_nickname(qq, str(nickname), "success")
            logger.info(f"昵称拉取成功: {qq} -> {nickname}")
        except Exception as e:
            logger.warning(f"昵称拉取失败: qq={qq}, err={e}")
            await self._schedule_retry(qq, retry_count)

    async def _schedule_retry(self, qq: str, retry_count: int) -> None:
        """按指数退避计算下次重试时间并持久化（重启不丢队列）。"""
        try:
            configured = await self.db.get_config(
                "nickname_retry_max_interval", _DEFAULT_MAX_INTERVAL
            )
            max_interval = int(configured or _DEFAULT_MAX_INTERVAL)
            interval = min(_BASE_INTERVAL * 2**retry_count, max_interval)
            # 防御：配置值过小时至少等待 60s，避免高频空转
            interval = max(interval, _BASE_INTERVAL)
            next_retry_at = time.time() + interval
            await self.db.mark_retry(qq, next_retry_at, retry_count + 1)
        except Exception as e:
            logger.warning(f"昵称重试队列写入失败: qq={qq}, err={e}")

    def _get_aiocqhttp_bot(self):
        """从平台管理器中查找 aiocqhttp 实例，返回其 CQHttp 客户端；未找到返回 None。"""
        try:
            insts = self.context.platform_manager.get_insts()
        except Exception as e:
            logger.warning(f"获取平台实例列表失败: {e}")
            return None
        for inst in insts:
            metadata = getattr(inst, "metadata", None)
            if getattr(metadata, "name", None) == _TARGET_PLATFORM:
                return getattr(inst, "bot", None)
        return None
