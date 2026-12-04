# Changelog

本项目采用 [Semantic Versioning](https://semver.org/lang/zh-CN/)（`vMAJOR.MINOR.PATCH`）。

## [0.9.0] - 2026-12-04

### Added
- **一体化核心架构**：纯 Python 3 标准库 + Win32 `ctypes` + Chrome CDP（零第三方依赖、零 DOM/XHR 注入）。
- **超级按键（SuperKey）**：选召页 OK、READY 连点、攻击/FULL 兜底、BP 自动补豆、大红续关弹窗（`コンティニュー`）禁点保护、**自动胜利信**（独立开关，无需按 F8/F9/F10 或开启河道总开关，多人本团灭自动 F5 弹应援、点 `btn-cheer`、确认后回河道并按 `raid_id` 防重复）。
- **周回助手（Loop）**：选人页自动联动开关、进场 Boss 刷新、结算跳回、**特定技能刷新**（单次录制 `ability_id` + 图标备注 + 周回/河道作用域控制）。
- **河道自动加入（AutoJoin）**：多 Boss 血量/人数闭区间筛选、**定制化刷新**（Q 召刷 + 技能前 X 次刷 + 撤退回合 + 最低贡献）、极速刷新与回河道仲裁、堵车等待（后台收菜满 3 场提前回河道）。
- **后台自动收菜（AutoCollect）**：独立收菜标签页轮询未领取列表并跨标签页联动通知主战斗页。
- **肝度统计（FarmStats）**：AP/BP 消耗（`start.json` 实账确认）、击杀数、掉落宝箱/金箱统计、历史趋势可视化与 Windows 通知。
- **圣遗物强化（Artifact）**：两阶段自动强化/Lv 重置、按 `artifact_id` 持久化消耗统计。
- **弹窗策略文档**：沉淀实机 `[Popup]` 汇总文档 `docs/POPUPS.md`。
- **版本号体系**：引入 `core/version.py` 单一真相源，并在窗口标题、托盘提示、日志启动横幅及 `--version` 中统一展示。

### Fixed
- 修复肝度统计 BP 误统计与漏统计口径问题。
- 修复 SuperKey 倒计时 UI 在 `pythonw` 下偶发卡死的问题。
- 补齐河道选人页 `終了している` 弹窗关键词，避免误判为堵车。
