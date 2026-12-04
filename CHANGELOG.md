# Changelog

本项目采用 [Semantic Versioning](https://semver.org/lang/zh-CN/)（`vMAJOR.MINOR.PATCH`）。

## [1.0.0] - 2026-12-04

### Added
- **Telegram 单向通知接入（与 PushDeer 并存）**：新增纯标准库 `core/notifier.py`（凭据从本地 `secrets.toml` / `.json` 热读取、UI 绝不暴露明文 Token，支持可选代理、日志脱敏、`sendMessage` 及 `multipart/form-data` `sendPhoto` 失败自动降级纯文本）；支持验证码告警附带当前页面 CDP 截图、出货通知独立 Telegram 开关、圣遗物远程推送以及全局设定一键「测试 Telegram」。
- **曜石纯黑现代 UI 全面重构（零第三方依赖）**：
  - 全面切换为曜石纯黑多层级碳灰表面（`#050608` / `#090a0d` / `#111318` + `1px` 边框）与贴合纹章主色的薄荷青点缀色（`#4ec7a5`）；
  - 通过 Win32 `DwmSetWindowAttribute` 启用 Win10/11 原生深黑标题栏与深色窗口边框；
  - 新增圆角拟态按钮 `ModernButton`、现代药丸滑动拨动开关 `ToggleButton`、聚焦高亮边框输入框，以及统一深色 `ttk.Combobox`（含下拉列表）与极简深色滚动条；
  - 侧边栏升级为横向「图标 + 标题」现代布局并展示顶部品牌纹章，悬浮条与肝度统计月历同步重构。
- **专属多尺寸图标与零黑框启动体系**：
  - 生成含 8 档清晰度（`16~256px`）的微圆角纹章图标 `assets/app.ico`、`assets/app_icon.png` 与 `assets/app_brand.png`，托盘按当前系统 DPI 自适应加载原生尺寸，主窗设置独立 `AppUserModelID` 确保任务栏显示专属图标；
  - 新增零黑框静默启动入口 `HitosiCDP.pyw`、快捷方式生成工具 `create_shortcut.cmd` / `tools/create_shortcut.ps1` 以及 Windows 单实例互斥与托盘窗口自动唤醒。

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
