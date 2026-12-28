# Changelog

## Unreleased

### Fixed
- Restore automatic nickname refresh for `success` records: `/sponsor/refresh`, `/sponsor/refresh_all`, and amount-change incremental refresh now update previously auto-fetched nicknames instead of silently skipping them.
- Protect user-managed nicknames QQ-wide (`manual` / `manual_empty`) from background fetches, the 30s poll, retry queue, and new same-QQ sponsorships; explicit refresh restores automatic fetching.
- Skip manual QQs before calling OneBot when a background fetch is attempted, avoiding a wasted `get_stranger_info` call.
- Handle `nickname: null` and whitespace-only nicknames in `POST /sponsor/update` without internal errors or stray whitespace persistence.
- Add `.astrbot-plugin/i18n` page titles so AstrBot v4.29 displays a readable dashboard tab title instead of `dashboard`.
- Make regression tests independent of the `<AstrBot>/data/plugins/` directory layout and lower the minimum host version to 4.29.

### Upgrade notes
- **Old databases require re-setting manual nicknames**: legacy manual nicknames and auto-fetched nicknames were both stored with `nickname_status = success`, and the database has no nickname-source field. Automatically migrating all `success` rows to `manual` would permanently freeze auto-fetched nicknames, so no status-based migration is performed. After upgrading, old manual nicknames may be overwritten by OneBot results on amount edit, incremental refresh, or explicit refresh; re-edit each nickname you want to keep (writes `manual`), or click "刷新昵称" to restore automatic fetching.

## [v0.1.0] - 2026-08-10

### Added
- 初始版本
- `/贡献排行 [N]` 指令：渲染赞助贡献榜图片（仅 QQ 平台），三级降级链（HTML 图片 → 文本图 → 纯文本）
- Web 后台：赞助者管理（按人聚合 + 明细展开 + 增删改）、显示设置（字段开关/打码/排序/主题色/条数）、实时预览效果图
- 昵称自动拉取：OneBot `get_stranger_info` + 指数退避重试队列（持久化，重启不丢）
- 数据与配置全量存储于 SQLite（aiosqlite），不使用 AstrBot 原生配置系统
- 多笔赞助按 QQ 聚合为总额展示，备注仅后台可见
