"""赞助贡献榜图片渲染器（模块 C）。

职责：
1. 读取数据库配置（``get_all_config``）与聚合数据（``get_aggregated``）；
2. 排序（amount_desc / time_desc / amount_asc，同金额按 last_time 倒序）；
3. 格式化（金额 ¥、QQ 打码、头像 URL、字段开关）；
4. 注入 Jinja2 模板渲染 HTML；
5. 两轮出图：R1 PNG（30s 超时）→ 失败 R2 JPEG（60s 超时）；
6. 魔数校验（PNG/JPEG 文件头）。

任何异常均返回 None，绝不向上抛（降级链由 main.py 负责）。
"""

from __future__ import annotations

import asyncio
import re
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from astrbot.api import logger

if TYPE_CHECKING:  # 仅类型检查使用，避免运行时依赖 core.db（模块 A 产出）
    from ..db import SponsorDB

# ---- 常量 ----

_TEMPLATE_PATH = Path(__file__).parent / "templates" / "report.html"

_DEFAULT_TITLE = "赞助贡献榜"
_DEFAULT_SUBTITLE = "感谢每一位支持者"
_DEFAULT_THEME_COLOR = "#3B82F6"
_DEFAULT_LIMIT = 20
_MAX_LIMIT = 100

# 两轮渲染超时（秒）
_HTML_TIMEOUT_PNG = 30.0
_HTML_TIMEOUT_JPEG = 60.0

# 图片魔数
_PNG_MAGIC = b"\x89PNG"
_JPEG_MAGIC = b"\xff\xd8"

# 主题色允许 #RGB / #RGBA / #RRGGBB / #RRGGBBAA，统一规范化为 #RRGGBB 供 CSS 使用
_HEX_COLOR_RE = re.compile(
    r"^#([0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$"
)


def normalize_hex_color(value: Any) -> str | None:
    """Normalize a hex color string to ``#RRGGBB``; return None if invalid.

    Accepts #RGB, #RGBA, #RRGGBB and #RRGGBBAA. Alpha channels are ignored
    because the report template appends its own opacity suffix to the color.
    """
    if not isinstance(value, str):
        return None
    match = _HEX_COLOR_RE.fullmatch(value.strip())
    if not match:
        return None
    digits = match.group(1)
    if len(digits) in (3, 4):
        return "#" + "".join(ch * 2 for ch in digits[:3]).upper()
    return "#" + digits[:6].upper()


_TIME_FMT = "%Y-%m-%d %H:%M:%S"

# 主题模式（与群聊记录存储插件的 T2I 主题规范一致）
_DEFAULT_THEME_MODE = "auto"  # auto / light / dark
_DEFAULT_DARK_START = "22:00"  # 暗系开始时间（HH:MM，服务器本地时间）
_DEFAULT_LIGHT_START = "08:00"  # 亮系开始时间（HH:MM）
_THEME_MODES = frozenset({"auto", "light", "dark"})
_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def _parse_hhmm(value: str) -> int | None:
    """解析 HH:MM 为当日分钟数；非法返回 None。"""
    if not isinstance(value, str):
        return None
    m = _HHMM_RE.match(value.strip())
    if not m:
        return None
    return int(m.group(1)) * 60 + int(m.group(2))


def _resolve_theme(config: dict, now: datetime | None = None) -> str:
    """按配置判定主题：light / dark。

    - theme_mode = light/dark → 强制对应主题；
    - theme_mode = auto → 按服务器本地时间 + dark_start/light_start 判定：
      默认 dark_start=22:00 > light_start=08:00（跨天），now >= dark_start
      或 now < light_start 时为暗系；若配置成非跨天（dark_start < light_start），
      则 dark_start <= now < light_start 为暗系。非法时间值回退默认。
    """
    mode = str(config.get("theme_mode") or _DEFAULT_THEME_MODE)
    if mode == "light":
        return "light"
    if mode == "dark":
        return "dark"
    # auto：按本地时间判定
    now = now or datetime.now()
    now_min = now.hour * 60 + now.minute
    dark_start = _parse_hhmm(str(config.get("dark_start") or _DEFAULT_DARK_START))
    light_start = _parse_hhmm(str(config.get("light_start") or _DEFAULT_LIGHT_START))
    if dark_start is None:
        dark_start = _parse_hhmm(_DEFAULT_DARK_START)
    if light_start is None:
        light_start = _parse_hhmm(_DEFAULT_LIGHT_START)
    if dark_start <= light_start:
        return "dark" if dark_start <= now_min < light_start else "light"
    # 跨天（晚上 → 次日早上）
    return "dark" if now_min >= dark_start or now_min < light_start else "light"


# ---- 纯函数工具 ----


def _to_bool(value: Any, default: bool = False) -> bool:
    """宽松布尔转换：兼容 bool / 数字 / 字符串。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return default


def _to_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _to_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _mask_qq(qq: str) -> str:
    """QQ 打码：长度 >= 7 保留前 3 后 4（如 123***4567），更短则全星号。"""
    if len(qq) >= 7:
        return f"{qq[:3]}***{qq[-4:]}"
    return "*" * len(qq)


def _parse_time(ts: str) -> float:
    """解析赞助时间字符串；格式不符按 0（最早）处理。"""
    try:
        return datetime.strptime(ts, _TIME_FMT).timestamp()
    except (TypeError, ValueError):
        return 0.0


class SponsorWallRenderer:
    """赞助贡献榜图片渲染器。

    构造注入插件 Star 实例（提供 ``html_render``）与 SponsorDB 实例
    （提供配置与聚合数据读取）。相对分工.md 契约的小补充：除 star 外显式
    注入 db，便于独立测试与模块解耦。
    """

    def __init__(self, star, db: SponsorDB):
        self._star = star
        self._db = db

    # ---- 对外契约 ----

    async def render(
        self, limit: int | None = None, sort_rule: str | None = None
    ) -> str | None:
        """渲染榜单图片，返回本地图片路径；任何异常返回 None，绝不向上抛。

        - ``limit`` / ``sort_rule`` 为 None 时使用数据库当前配置；
        - ``limit`` 截取前 N 条（N <= 0 时回退配置默认值）。
        """
        try:
            config = await self._db.get_all_config()
            aggregated = await self._db.get_aggregated()
            data = self._build_data(config, aggregated, limit, sort_rule)
            template = self._load_template()
            return await self._render_image(template, data)
        except Exception as e:  # noqa: BLE001 - 契约要求绝不向上抛
            logger.error(f"[SponsorWallRenderer] render 失败: {e!r}")
            return None

    async def render_preview(self) -> bytes | None:
        """使用当前配置 + 真实数据渲染，返回图片 bytes（PNG/JPEG 原样）；失败返回 None。"""
        try:
            path = await self.render()
            if not path:
                return None
            return Path(path).read_bytes()
        except Exception as e:  # noqa: BLE001 - 契约要求绝不向上抛
            logger.error(f"[SponsorWallRenderer] render_preview 失败: {e!r}")
            return None

    # ---- 数据构建 ----

    def _build_data(
        self,
        config: dict,
        aggregated: list[dict],
        limit: int | None,
        sort_rule: str | None,
    ) -> dict:
        """按配置组装模板数据（键名与模板数据契约一一对应，禁改）。"""
        show_nickname = _to_bool(config.get("show_nickname"), True)
        show_qq = _to_bool(config.get("show_qq"), True)
        show_amount = _to_bool(config.get("show_amount"), True)
        show_times = _to_bool(config.get("show_times"), False)
        show_bio = _to_bool(config.get("show_bio"), True)
        mask_qq = _to_bool(config.get("mask_qq"), True)

        theme_color = normalize_hex_color(config.get("theme_color"))
        if theme_color is None:
            theme_color = _DEFAULT_THEME_COLOR

        sort = sort_rule or str(config.get("sort_rule") or "amount_desc")

        if limit is None or limit <= 0:
            limit = _to_int(config.get("default_limit"), _DEFAULT_LIMIT)
        limit = max(1, min(limit, _MAX_LIMIT))

        rows = sorted(aggregated, key=lambda r: self._sort_key(r, sort))
        rows = rows[:limit]

        items = []
        for rank, row in enumerate(rows, start=1):
            qq = str(row.get("qq") or "")
            nickname = str(row.get("nickname") or "")
            total = _to_float(row.get("total"))
            times = _to_int(row.get("times"), 0)
            items.append(
                {
                    "rank": rank,
                    "avatar_url": f"https://q1.qlogo.cn/g?b=qq&nk={qq}&s=640",
                    "nickname": nickname,
                    "qq": qq,
                    "qq_display": _mask_qq(qq) if mask_qq else qq,
                    "amount": f"¥{total:,.2f}",
                    "times": times,
                    "bio": str(row.get("bio") or ""),
                }
            )

        return {
            "theme": _resolve_theme(config),
            "theme_color": theme_color,
            "title": str(config.get("title") or _DEFAULT_TITLE),
            "subtitle": str(config.get("subtitle") or _DEFAULT_SUBTITLE),
            "show_nickname": show_nickname,
            "show_qq": show_qq,
            "show_amount": show_amount,
            "show_times": show_times,
            "show_bio": show_bio,
            "mask_qq": mask_qq,
            "items": items,
        }

    @staticmethod
    def _sort_key(row: dict, sort_rule: str) -> tuple:
        """生成排序键；任何规则下同金额均按 last_time 倒序（次级键 -last_ts）。"""
        total = _to_float(row.get("total"))
        last_ts = _parse_time(str(row.get("last_time") or ""))
        if sort_rule == "time_desc":
            return (-last_ts, -total)
        if sort_rule == "amount_asc":
            return (total, -last_ts)
        return (-total, -last_ts)  # amount_desc（默认）

    # ---- 模板与渲染 ----

    def _load_template(self) -> str:
        """读取 Jinja2 模板（文件小，每次直接读取）。"""
        return _TEMPLATE_PATH.read_text(encoding="utf-8")

    async def _render_image(self, template: str, data: dict) -> str | None:
        """两轮渲染：R1 PNG（30s）→ 失败 R2 JPEG（60s）；魔数校验失败视为失败。"""
        # R1：PNG
        path = await self._try_render(
            template, data, {"type": "png", "full_page": True}, _HTML_TIMEOUT_PNG
        )
        if path and self._check_magic(path, _PNG_MAGIC):
            return path

        # R2：JPEG（quality 80）
        path = await self._try_render(
            template,
            data,
            {"type": "jpeg", "quality": 80, "full_page": True},
            _HTML_TIMEOUT_JPEG,
        )
        if path and self._check_magic(path, _JPEG_MAGIC):
            return path
        return None

    async def _try_render(
        self, template: str, data: dict, options: dict, timeout: float
    ) -> str | None:
        """单轮 html_render，asyncio.wait_for 限时；异常/超时返回 None。"""
        try:
            path = await asyncio.wait_for(
                self._star.html_render(
                    template, data, return_url=False, options=options
                ),
                timeout=timeout,
            )
            if isinstance(path, str) and path:
                return path
        except TimeoutError:
            logger.warning(
                f"[SponsorWallRenderer] html_render 超时（{timeout}s），"
                f"type={options.get('type')}"
            )
        except Exception as e:  # noqa: BLE001 - 单轮失败走降级轮
            logger.warning(
                f"[SponsorWallRenderer] html_render 失败"
                f"（type={options.get('type')}）: {e!r}"
            )
        return None

    @staticmethod
    def _check_magic(path: str, magic: bytes) -> bool:
        """读取文件头校验魔数；读取失败返回 False。"""
        try:
            with open(path, "rb") as f:
                head = f.read(len(magic))
            return head.startswith(magic)
        except OSError:
            return False
