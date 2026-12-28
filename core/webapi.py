"""Web 后台 API（模块 D）。

注册 ``/astrbot_plugin_sponsor_wall/*`` 后台管理路由：配置读写、赞助者增删改查、
预览渲染。所有 handler 统一由 ``_wrap`` 包装 try/except，异常记日志并返回
结构化错误，绝不向上抛。

依赖契约（见 开发/v0.1/分工.md「模块间接口契约」）：
- core/db.py: SponsorDB（get_all_config / set_all_config / get_aggregated /
  get_records / add_sponsor / update_sponsor / delete_sponsors /
  delete_by_qq / set_nickname）
- core/nickname.py: NicknameService.request_fetch(qq)
- core/renderer/t2i_render.py: SponsorWallRenderer.render_preview()

响应约定：成功 ``json_response({"status": "ok", "data": value})``，
错误 ``error_response(msg)``；POST 请求体平铺（``await request.json(default={})``）。
"""

from __future__ import annotations

import base64
import math
import re
from datetime import datetime
from typing import TYPE_CHECKING

from astrbot.api import logger
from astrbot.api.star import Context
from astrbot.api.web import error_response, json_response, request

from .renderer.t2i_render import normalize_hex_color

if TYPE_CHECKING:  # 仅类型检查使用，运行时按契约鸭子调用
    from .db import SponsorDB
    from .nickname import NicknameService
    from .renderer.t2i_render import SponsorWallRenderer

# ---- 常量 ----

PLUGIN_NAME = "astrbot_plugin_sponsor_wall"

# 配置默认值（与 prd.md 第 3 节一致；GET settings 缺失键用默认值补齐）
DEFAULT_CONFIG: dict = {
    "title": "赞助贡献榜",
    "subtitle": "感谢每一位支持者",
    "show_nickname": True,
    "show_qq": True,
    "show_amount": True,
    "show_times": False,
    "mask_qq": True,
    "show_bio": True,
    "sort_rule": "amount_desc",
    "default_limit": 20,
    "theme_color": "#3B82F6",
    "nickname_retry_max_interval": 86400,
    "theme_mode": "auto",
    "dark_start": "22:00",
    "light_start": "08:00",
}

# 布尔开关配置键（宽松转换）
_BOOL_KEYS = frozenset(
    {
        "show_nickname",
        "show_qq",
        "show_amount",
        "show_times",
        "show_bio",
        "mask_qq",
    }
)
# 合法排序规则
_VALID_SORT_RULES = frozenset({"amount_desc", "time_desc", "amount_asc"})
# 标题/副标题最大长度（避免超长文本撑破渲染布局）
_MAX_TITLE_LEN = 60
_MAX_SUBTITLE_LEN = 120
# 主题时间点：HH:MM（24 小时制）
_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
# 合法主题模式
_VALID_THEME_MODES = frozenset({"auto", "light", "dark"})
# 赞助时间格式
_TIME_FMT = "%Y-%m-%d %H:%M:%S"
# 宽松布尔转换可识别的字符串
_BOOL_TRUE = frozenset({"1", "true", "yes", "on"})
_BOOL_FALSE = frozenset({"0", "false", "no", "off", ""})


class SponsorWebAPI:
    """赞助贡献榜 Web 后台 API。

    构造注入 context（注册路由用）与 db / nickname_service / renderer
    （按契约调用，不依赖具体实现）。
    """

    def __init__(
        self,
        context: Context,
        db: SponsorDB,
        nickname_service: NicknameService,
        renderer: SponsorWallRenderer,
    ) -> None:
        self.context = context
        self.db = db
        self.nickname_service = nickname_service
        self.renderer = renderer

    # ---------- 路由注册 ----------

    def register_all(self) -> int:
        """注册全部 Web API 路由（handler 统一包装 try/except），返回注册数量。"""
        routes = [
            (
                f"/{PLUGIN_NAME}/sponsor/settings",
                self._get_settings,
                ["GET"],
                "获取赞助榜配置",
            ),
            (
                f"/{PLUGIN_NAME}/sponsor/settings",
                self._post_settings,
                ["POST"],
                "保存赞助榜配置",
            ),
            (
                f"/{PLUGIN_NAME}/sponsor/list",
                self._get_list,
                ["GET"],
                "获取赞助者聚合列表",
            ),
            (
                f"/{PLUGIN_NAME}/sponsor/detail",
                self._get_detail,
                ["GET"],
                "获取某 QQ 的赞助明细",
            ),
            (
                f"/{PLUGIN_NAME}/sponsor/add",
                self._post_add,
                ["POST"],
                "添加赞助记录",
            ),
            (
                f"/{PLUGIN_NAME}/sponsor/update",
                self._post_update,
                ["POST"],
                "更新赞助记录",
            ),
            (
                f"/{PLUGIN_NAME}/sponsor/delete",
                self._post_delete,
                ["POST"],
                "删除赞助记录",
            ),
            (
                f"/{PLUGIN_NAME}/sponsor/delete_qq",
                self._post_delete_qq,
                ["POST"],
                "删除某 QQ 的全部赞助记录",
            ),
            (
                f"/{PLUGIN_NAME}/sponsor/preview",
                self._post_preview,
                ["POST"],
                "预览赞助榜渲染效果",
            ),
            (
                f"/{PLUGIN_NAME}/sponsor/refresh",
                self._post_refresh,
                ["POST"],
                "立即刷新单个 QQ 的昵称",
            ),
            (
                f"/{PLUGIN_NAME}/sponsor/refresh_all",
                self._post_refresh_all,
                ["POST"],
                "立即刷新全部赞助者昵称",
            ),
        ]
        for route, handler, methods, desc in routes:
            self.context.register_web_api(route, self._wrap(handler), methods, desc)
        return len(routes)

    @staticmethod
    def _wrap(handler):
        """包装 handler：整体 try/except，异常记日志 + error_response，绝不向上抛。"""

        async def wrapper():
            try:
                return await handler()
            except Exception as e:  # noqa: BLE001 - 契约要求绝不向上抛
                logger.error(
                    f"[sponsor_wall] WebAPI {handler.__name__} 内部错误: {e!r}",
                    exc_info=True,
                )
                return error_response("内部错误")

        return wrapper

    # ---------- 配置 ----------

    async def _get_settings(self):
        """GET settings：返回配置全量 dict，缺失键用默认值补齐。"""
        config = await self.db.get_all_config()
        data = {
            key: config.get(key, default) for key, default in DEFAULT_CONFIG.items()
        }
        return json_response({"status": "ok", "data": data})

    async def _post_settings(self):
        """POST settings：校验字段类型后全量写入配置。"""
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须为 JSON 对象")
        validated: dict = {}
        for key, value in payload.items():
            if key not in DEFAULT_CONFIG:
                continue  # 忽略未知键，避免污染配置表
            if key in _BOOL_KEYS:
                parsed = self._loose_bool(value)
                if parsed is None:
                    return error_response(f"字段 {key} 必须为布尔值")
                validated[key] = parsed
            elif key in {"title", "subtitle"}:
                if not isinstance(value, str):
                    return error_response(f"字段 {key} 必须为字符串")
                max_len = _MAX_TITLE_LEN if key == "title" else _MAX_SUBTITLE_LEN
                if len(value) > max_len:
                    return error_response(f"字段 {key} 长度不能超过 {max_len} 个字符")
                validated[key] = value
            elif key == "sort_rule":
                if value not in _VALID_SORT_RULES:
                    return error_response(
                        "sort_rule 仅允许 amount_desc / time_desc / amount_asc"
                    )
                validated[key] = value
            elif key == "default_limit":
                if isinstance(value, bool):
                    return error_response("字段 default_limit 必须为整数")
                try:
                    limit = int(value)
                except (TypeError, ValueError):
                    return error_response("字段 default_limit 必须为整数")
                if not 1 <= limit <= 100:
                    return error_response("default_limit 必须在 1-100 之间")
                validated[key] = limit
            elif key == "theme_color":
                color = normalize_hex_color(value)
                if color is None:
                    return error_response(
                        "theme_color 必须为 #RGB / #RGBA / #RRGGBB / #RRGGBBAA 格式"
                    )
                validated[key] = color
            elif key == "nickname_retry_max_interval":
                if isinstance(value, bool):
                    return error_response("字段 nickname_retry_max_interval 必须为整数")
                try:
                    interval = int(value)
                except (TypeError, ValueError):
                    return error_response("字段 nickname_retry_max_interval 必须为整数")
                if interval < 1:
                    return error_response("nickname_retry_max_interval 必须为正整数")
                validated[key] = interval
            elif key == "theme_mode":
                if value not in _VALID_THEME_MODES:
                    return error_response("theme_mode 仅允许 auto / light / dark")
                validated[key] = value
            elif key in {"dark_start", "light_start"}:
                if not isinstance(value, str):
                    return error_response(f"字段 {key} 必须为 HH:MM 格式")
                time_str = value.strip()
                if not _HHMM_RE.fullmatch(time_str):
                    return error_response(f"字段 {key} 必须为 HH:MM 格式（24 小时制）")
                validated[key] = time_str
        await self.db.set_all_config(validated)
        return json_response({"status": "ok", "data": {}})

    # ---------- 查询 ----------

    async def _get_list(self):
        """GET list：返回赞助者聚合列表。"""
        items = await self.db.get_aggregated()
        return json_response({"status": "ok", "data": {"items": items}})

    async def _get_detail(self):
        """GET detail?qq=xxx：返回某 QQ 的全部赞助记录。"""
        qq = request.query.get("qq")
        if qq is None or str(qq).strip() == "":
            return error_response("缺少 qq 参数")
        qq = str(qq).strip()
        if not re.fullmatch(r"\d{5,12}", qq):
            return error_response("qq 必须为 5-12 位纯数字")
        items = await self.db.get_records(qq)
        return json_response({"status": "ok", "data": {"items": items}})

    # ---------- 增删改 ----------

    async def _post_add(self):
        """POST add：新增一笔赞助，保存后异步触发昵称拉取（不阻塞响应）。"""
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须为 JSON 对象")
        qq = self._parse_qq(payload.get("qq"))
        if qq is None:
            return error_response("qq 必须为 5-12 位纯数字")
        amount = self._parse_amount(payload.get("amount"))
        if amount is None:
            return error_response("amount 必须为大于 0 的数字")
        time_str = payload.get("time")
        if time_str is None or str(time_str).strip() == "":
            # 缺省用当前时间
            time_str = datetime.now().strftime(_TIME_FMT)
        else:
            time_str = str(time_str).strip()
            if not self._validate_time(time_str):
                return error_response("time 格式必须为 YYYY-MM-DD HH:MM:SS")
        remark = payload.get("remark", "")
        if remark is None:
            remark = ""
        if not isinstance(remark, str):
            return error_response("remark 必须为字符串")
        record_id = await self.db.add_sponsor(qq, amount, time_str, remark)
        if not record_id:
            return error_response("保存失败")
        # 触发异步昵称拉取：request_fetch 内部创建后台任务并立即返回，不等待
        # 拉取完成；单独 try/except 保证拉取失败不影响本次响应。
        # 已有手动管理昵称的 QQ 不触发（_fetch_one 与轮询入口也会按 QQ 粒度跳过）
        try:
            if not await self.db.is_manual_nickname(qq):
                await self.nickname_service.request_fetch(qq)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[sponsor_wall] 触发昵称拉取失败: {e!r}")
        return json_response({"status": "ok", "data": {"id": record_id}})

    async def _post_update(self):
        """POST update：更新一笔赞助（可选 amount/time/remark/nickname）。"""
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须为 JSON 对象")
        record_id = payload.get("id")
        if not isinstance(record_id, str) or not record_id.strip():
            return error_response("缺少 id 参数")
        record_id = record_id.strip()
        # 存在性校验：全量查询定位记录（同时取 qq 供 set_nickname 使用）
        records = await self.db.get_records()
        target = next((r for r in records if r.get("id") == record_id), None)
        if target is None:
            return error_response("记录不存在")
        fields: dict = {}
        explicit_nickname = "nickname" in payload and payload["nickname"] is not None
        nickname = payload.get("nickname")
        if explicit_nickname:
            if not isinstance(nickname, str):
                return error_response("nickname 必须为字符串")
            nickname = nickname.strip()
            if nickname:
                fields["nickname"] = nickname
                fields["nickname_status"] = "manual"
            else:
                # 显式清空：同时阻止后台异步拉取写回旧昵称
                fields["nickname"] = ""
                fields["nickname_status"] = "manual_empty"
        if "amount" in payload:
            amount = self._parse_amount(payload["amount"])
            if amount is None:
                return error_response("amount 必须为大于 0 的数字")
            fields["amount"] = amount
        if "time" in payload:
            time_str = payload["time"]
            if time_str is None or str(time_str).strip() == "":
                return error_response("time 不能为空")
            time_str = str(time_str).strip()
            if not self._validate_time(time_str):
                return error_response("time 格式必须为 YYYY-MM-DD HH:MM:SS")
            fields["time"] = time_str
        if "remark" in payload:
            remark = payload["remark"]
            if remark is None:
                remark = ""
            if not isinstance(remark, str):
                return error_response("remark 必须为字符串")
            fields["remark"] = remark
        bio = payload.get("bio")
        if bio is not None:
            if not isinstance(bio, str):
                return error_response("bio 必须为字符串")
            fields["bio"] = bio
        if fields:
            await self.db.update_sponsor(record_id, **fields)
        # 昵称与简介均按人级别持久化，互不覆盖；同一请求可同时更新两个字段。
        if explicit_nickname:
            await self.db.set_nickname(
                target["qq"], nickname, fields["nickname_status"]
            )
        if bio is not None:
            await self.db.set_bio(target["qq"], bio)
        if not explicit_nickname and bio is None and fields:
            # 仅修改金额/时间/备注：增量更新该 QQ 昵称（异步拉取，不阻塞响应）。
            # 手动管理状态由 NicknameService 按 QQ 粒度过滤。
            try:
                await self.nickname_service.request_fetch(target["qq"])
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[sponsor_wall] 修改后触发昵称刷新失败: {e!r}")
        return json_response({"status": "ok", "data": {}})

    async def _post_delete(self):
        """POST delete：按 id 批量删除赞助记录。"""
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须为 JSON 对象")
        ids = payload.get("ids")
        if not isinstance(ids, list) or not ids:
            return error_response("ids 必须为非空数组")
        clean_ids = [str(i).strip() for i in ids if str(i).strip()]
        if not clean_ids:
            return error_response("ids 必须为非空数组")
        await self.db.delete_sponsors(clean_ids)
        return json_response({"status": "ok", "data": {}})

    async def _post_delete_qq(self):
        """POST delete_qq：删除某 QQ 的全部赞助记录。"""
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须为 JSON 对象")
        qq = self._parse_qq(payload.get("qq"))
        if qq is None:
            return error_response("qq 必须为 5-12 位纯数字")
        await self.db.delete_by_qq(qq)
        return json_response({"status": "ok", "data": {}})

    async def _post_refresh(self):
        """POST refresh：立即刷新单个 QQ 的昵称（显式操作，可覆盖手动状态）。

        先拉取成功再清除手动状态；OneBot 不可用或返回空昵称时保留原昵称并报错。
        """
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须为 JSON 对象")
        qq = self._parse_qq(payload.get("qq"))
        if qq is None:
            return error_response("qq 必须为 5-12 位纯数字")
        try:
            nickname = await self.nickname_service.fetch_now(qq, force=True)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[sponsor_wall] 刷新昵称失败: {e!r}")
            return error_response("昵称刷新失败")
        if nickname in ("skipped", "error"):
            return error_response("昵称刷新失败，已保留原昵称")
        records = await self.db.get_records(qq)
        if not records:
            return error_response("未找到该 QQ 的赞助记录")
        if not (records[0]["nickname"] or "").strip():
            return error_response("昵称刷新失败，已保留原昵称")
        return json_response({"status": "ok", "data": {}})

    async def _post_refresh_all(self):
        """POST refresh_all：立即刷新全部赞助者的昵称，返回成功数量（含手动管理）。

        逐个 QQ 同步等待拉取结果：仅对成功拉到昵称的 QQ 清除手动状态，
        离线或失败的 QQ 保留原昵称，并在全部失败时返回错误。
        """
        try:
            aggregated = await self.db.get_aggregated()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[sponsor_wall] 获取聚合列表失败: {e!r}")
            return error_response("刷新失败")
        qqs = [str(item["qq"]) for item in aggregated if item.get("qq")]
        refreshed = 0
        for qq in qqs:
            try:
                nickname = await self.nickname_service.fetch_now(qq, force=True)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[sponsor_wall] 刷新 QQ {qq} 昵称失败: {e!r}")
                continue
            if nickname in ("skipped", "error"):
                continue
            records = await self.db.get_records(qq)
            if not records or not (records[0]["nickname"] or "").strip():
                continue
            refreshed += 1
        if qqs and refreshed == 0:
            return error_response("全部昵称刷新失败，已保留原昵称")
        return json_response({"status": "ok", "data": {"count": refreshed}})

    # ---------- 预览 ----------

    async def _post_preview(self):
        """POST preview：用当前配置 + 真实数据渲染，返回 base64 图片。"""
        img = await self.renderer.render_preview()
        if not img:
            return error_response("渲染失败")
        # 按魔数判断图片类型：PNG 头 \\x89PNG，否则按 JPEG 处理
        mime = "image/png" if img.startswith(b"\x89PNG") else "image/jpeg"
        encoded = base64.b64encode(img).decode("ascii")
        return json_response(
            {"status": "ok", "data": {"image": f"data:{mime};base64,{encoded}"}}
        )

    # ---------- 校验工具 ----------

    @staticmethod
    def _parse_qq(value) -> str | None:
        """解析并校验 QQ：5-12 位纯数字（str 或数字类型），非法返回 None。"""
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            if isinstance(value, float) and not value.is_integer():
                return None
            qq = str(int(value))
        elif isinstance(value, str):
            qq = value.strip()
        else:
            return None
        if re.fullmatch(r"\d{5,12}", qq):
            return qq
        return None

    @staticmethod
    def _parse_amount(value) -> float | None:
        """解析并校验金额：可转 float、有限且 > 0；非法返回 None。"""
        if isinstance(value, bool):
            return None
        try:
            amount = float(value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(amount) or amount <= 0:
            return None
        return amount

    @staticmethod
    def _validate_time(value: str) -> bool:
        """校验赞助时间字符串格式 %Y-%m-%d %H:%M:%S。"""
        try:
            datetime.strptime(value, _TIME_FMT)
            return True
        except (TypeError, ValueError):
            return False

    @staticmethod
    def _loose_bool(value) -> bool | None:
        """宽松布尔转换：bool/数字直接转换，字符串识别常见写法；无法识别返回 None。"""
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(value)
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered in _BOOL_TRUE:
                return True
            if lowered in _BOOL_FALSE:
                return False
        return None
