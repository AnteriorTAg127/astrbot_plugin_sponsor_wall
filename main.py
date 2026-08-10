"""赞助贡献榜插件主入口（模块 F）。

组装 core 各模块（db / nickname / renderer / webapi）：
- ``initialize()``：建数据目录、初始化数据库、启动昵称拉取服务、创建渲染器、
  注册 Web 后台 API；任一步失败只记日志，不让插件加载崩溃；
- ``terminate()``：依次停止昵称服务、关闭数据库（AstrBot 重载/停用插件时调用）；
- ``/贡献排行 [N]`` 指令：平台过滤 → 解析 N → 图片渲染 → 降级链
  （html_render 出图 → text_to_image 文本图 → 纯文本榜单），绝不向上抛异常。

本插件不使用 AstrBot 配置系统（无 ``_conf_schema.json``，``__init__`` 只接收
``context``），全部配置存于 ``data/plugin_data/astrbot_plugin_sponsor_wall/
sponsors.db`` 的 config 表。
"""

from datetime import datetime
from pathlib import Path

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star
from astrbot.core.utils.astrbot_path import get_astrbot_data_path

# 注意：插件以 data.plugins.<插件目录>.main 包方式导入，必须使用相对导入
# （顶层 `from core.xxx import ...` 会因插件目录不在 sys.path 而加载失败）
from .core.db import SponsorDB
from .core.nickname import NicknameService
from .core.renderer.t2i_render import SponsorWallRenderer
from .core.webapi import SponsorWebAPI

# ---- 常量（与 prd.md 及渲染器/WebAPI 的默认值保持一致）----

_PLUGIN_NAME = "astrbot_plugin_sponsor_wall"
_DEFAULT_TITLE = "赞助贡献榜"
_DEFAULT_SUBTITLE = "感谢每一位支持者"
_DEFAULT_LIMIT = 20
_MAX_LIMIT = 100
_TIME_FMT = "%Y-%m-%d %H:%M:%S"


# ---- 纯文本榜单工具（与渲染器保持同一套宽松转换/打码/排序逻辑）----


def _to_bool(value, default: bool = False) -> bool:
    """宽松布尔转换：兼容 bool / 数字 / 字符串。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return default


def _mask_qq(qq: str) -> str:
    """QQ 打码：长度 >= 7 保留前 3 后 4（如 123***4567），更短则全星号。"""
    if len(qq) >= 7:
        return f"{qq[:3]}***{qq[-4:]}"
    return "*" * len(qq)


def _parse_ts(ts: str) -> float:
    """解析赞助时间字符串；格式不符按 0（最早）处理。"""
    try:
        return datetime.strptime(ts, _TIME_FMT).timestamp()
    except (TypeError, ValueError):
        return 0.0


def _text_sort_key(row: dict, sort_rule: str) -> tuple:
    """文本榜排序键，与渲染器一致（任何规则下同金额按 last_time 倒序）。"""
    try:
        total = float(row.get("total") or 0)
    except (TypeError, ValueError):
        total = 0.0
    last_ts = _parse_ts(str(row.get("last_time") or ""))
    if sort_rule == "time_desc":
        return (-last_ts, -total)
    if sort_rule == "amount_asc":
        return (total, -last_ts)
    return (-total, -last_ts)  # amount_desc（默认）


def _display_name(row: dict, show_nickname: bool, show_qq: bool, mask_qq: bool) -> str:
    """文本榜显示名：昵称优先（开 show_qq 时附 QQ），无昵称时显示 QQ 号。"""
    nickname = str(row.get("nickname") or "")
    qq = str(row.get("qq") or "")
    qq_display = _mask_qq(qq) if mask_qq else qq
    if show_nickname and nickname:
        return f"{nickname}({qq_display})" if show_qq else nickname
    return qq_display


class SponsorWallPlugin(Star):
    """赞助贡献榜插件：/贡献排行 图片指令 + Web 后台管理。

    ``__init__`` 只接收 ``context``（不使用 AstrBot 配置系统，配置存 SQLite）。
    """

    def __init__(self, context: Context) -> None:
        super().__init__(context)
        self.db: SponsorDB | None = None
        self.nickname_service: NicknameService | None = None
        self.renderer: SponsorWallRenderer | None = None
        self.webapi: SponsorWebAPI | None = None
        self._db_ready = False  # db 初始化成功标志，供 handler 给出友好提示

    # ---------- 生命周期 ----------

    async def initialize(self) -> None:
        """初始化各模块并启动；失败只记日志，不让插件加载崩溃。"""
        try:
            db_dir = Path(get_astrbot_data_path()) / "plugin_data" / _PLUGIN_NAME
            db_dir.mkdir(parents=True, exist_ok=True)
            self.db = SponsorDB(str(db_dir / "sponsors.db"))
            await self.db.init()
            # db.init() 内部吞掉异常，这里显式探测连接是否就绪：
            # 未就绪时后续 /贡献排行 直接提示初始化失败而非静默空榜。
            self._db_ready = getattr(self.db, "_conn", None) is not None

            self.nickname_service = NicknameService(self.context, self.db)
            await self.nickname_service.start()

            self.renderer = SponsorWallRenderer(self, self.db)
            self.webapi = SponsorWebAPI(
                self.context, self.db, self.nickname_service, self.renderer
            )
            registered = self.webapi.register_all()
            logger.info(f"[{_PLUGIN_NAME}] 已注册 {registered} 条 Web API 路由")
            logger.info(f"[{_PLUGIN_NAME}] 插件初始化完成，数据目录: {db_dir}")
        except Exception as e:  # noqa: BLE001 - 初始化失败不阻断插件加载
            logger.error(f"[{_PLUGIN_NAME}] 插件初始化失败: {e}", exc_info=True)
            self._db_ready = False

    async def terminate(self) -> None:
        """依次停止昵称服务、关闭数据库（AstrBot 重载/停用插件时调用）。"""
        try:
            if self.nickname_service is not None:
                await self.nickname_service.stop()
        except Exception as e:  # noqa: BLE001
            logger.error(f"[{_PLUGIN_NAME}] 昵称服务停止失败: {e}", exc_info=True)
        try:
            if self.db is not None:
                await self.db.close()
        except Exception as e:  # noqa: BLE001
            logger.error(f"[{_PLUGIN_NAME}] 数据库关闭失败: {e}", exc_info=True)

    # ---------- 指令 ----------

    @filter.command("贡献排行")
    async def sponsor_ranking(self, event: AstrMessageEvent):
        """渲染赞助贡献榜图片；可选参数 N 只显示前 N 名。"""
        try:
            # 仅支持 QQ（aiocqhttp）平台
            if event.get_platform_name() != "aiocqhttp":
                yield event.plain_result("该功能仅支持 QQ 平台")
                return

            if not self._db_ready or self.db is None or self.renderer is None:
                yield event.plain_result("赞助榜初始化失败，请查看插件日志")
                return

            # 解析可选参数 N（指令名后第一个 token；非正整数忽略，>100 截断）
            limit = self._parse_limit(event.message_str)

            # 无数据时直接提示，避免无意义的空榜渲染
            if not await self.db.get_aggregated():
                yield event.plain_result("暂无赞助记录，快去成为第一个赞助者吧！")
                return

            # 第一级：HTML 渲染图片
            path = await self.renderer.render(limit, None)
            if path:
                yield event.image_result(path)
                return

            # 第二级：text_to_image 渲染纯文本榜单为图片
            text_board = await self._build_text_board(limit)
            if text_board:
                try:
                    text_img = await self.text_to_image(text_board, return_url=False)
                except Exception as e:  # noqa: BLE001
                    logger.error(f"[{_PLUGIN_NAME}] text_to_image 失败: {e!r}")
                    text_img = None
                if text_img:
                    yield event.image_result(text_img)
                    return
                # 第三级：直接发送纯文本榜单
                yield event.plain_result(text_board)
        except Exception as e:  # noqa: BLE001 - 指令处理绝不向上抛
            logger.error(f"[{_PLUGIN_NAME}] /贡献排行 处理异常: {e}", exc_info=True)
            yield event.plain_result("榜单生成失败，请稍后再试")

    # ---------- 内部工具 ----------

    @staticmethod
    def _parse_limit(message_str: str) -> int | None:
        """解析指令可选参数 N：正整数返回（>100 截断），无效返回 None。"""
        tokens = (message_str or "").split()
        if len(tokens) < 2:
            return None
        try:
            limit = int(tokens[1])
        except (TypeError, ValueError):
            return None
        if limit <= 0:
            return None
        return min(limit, _MAX_LIMIT)

    async def _build_text_board(self, limit: int | None) -> str:
        """组装纯文本榜单（图片渲染失败时的最终降级），无数据返回空串。"""
        if self.db is None:
            return ""
        config = await self.db.get_all_config()
        rows = await self.db.get_aggregated()
        if not rows:
            return ""

        sort_rule = str(config.get("sort_rule") or "amount_desc")
        if limit is None or limit <= 0:
            try:
                limit = int(config.get("default_limit") or _DEFAULT_LIMIT)
            except (TypeError, ValueError):
                limit = _DEFAULT_LIMIT
        limit = max(1, min(limit, _MAX_LIMIT))

        show_nickname = _to_bool(config.get("show_nickname"), True)
        show_qq = _to_bool(config.get("show_qq"), True)
        show_times = _to_bool(config.get("show_times"), False)
        mask_qq = _to_bool(config.get("mask_qq"), True)

        rows = sorted(rows, key=lambda r: _text_sort_key(r, sort_rule))[:limit]

        lines = [
            f"🏆 {str(config.get('title') or _DEFAULT_TITLE)}",
            str(config.get("subtitle") or _DEFAULT_SUBTITLE),
            "",
        ]
        for rank, row in enumerate(rows, start=1):
            name = _display_name(row, show_nickname, show_qq, mask_qq)
            amount = f"¥{float(row.get('total') or 0):,.2f}"
            suffix = f" ×{int(row.get('times') or 0)}" if show_times else ""
            lines.append(f"{rank}. {name}  {amount}{suffix}")
        return "\n".join(lines)
