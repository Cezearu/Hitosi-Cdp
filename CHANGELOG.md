# Changelog

本项目采用 [Semantic Versioning](https://semver.org/lang/zh-CN/)（`vMAJOR.MINOR.PATCH`）。

## [1.0.1] - 2026-12-06

### Added
- **SuperKey 定时结束本场收尾兜底**（`modules/superkey.py`、`ui/hub_window.py`、`core/engine.py`）：倒计时归零时若仍在战斗页（含 READY 加载态）或刚点完选人页 OK 正在进本，自动进入「收尾中」状态，继续完成当前战斗的仅Auto / FullAuto 触发并禁止再次点击选人页 OK，待通过胜利/团灭/结算跳转/弹窗/路由离开或后台自动收菜确认结束后再彻底停止（Chrome 断连超时 5 秒自动兜底停止）；界面状态同步显示「超级按键 · 收尾中（仅Auto / FullAuto）」与「定时到 · 等待本场结束」。
- **锁定副本元数据采集能力**（`core/engine.py`、`core/network_bus.py`、`modules/farm_stats.py`、`core/config.py`）：锁定选人页 URL 时汇总选人页 DOM、`/quest/quest_data`、`/quest/content/supporter`、`start.json` 与肝度历史库元数据并缓存。

### Changed
- **品牌名称与标题统一**（`core/version.py`、`ui/hub_window.py`、`ui/floating_panel.py`、`core/tray.py`、`main.py`、`core/logger.py`）：程序名改为 `ウインザート`，小标题改为 `Hitosi CDP GBF Assist Tool`；左上角仅展示程序名与版本号（加宽侧栏防片假名截断），窗口标题展示小标题与版本号，悬浮条、托盘、CLI 与日志启动横幅同步更新。
- **超级按键面板精简与定时开关改造**（`ui/hub_window.py`、`core/config.py`）：按钮改为 `F10（仅Auto）`、`F9（FullAuto）`、`F8（停止）`，状态栏与托盘/悬浮条模式文案同步；移除「当前页面」行与统计卡片；定时结束改为与三按钮同行的胶囊开关（去掉「定时结束」四字及多余括号说明，保留 `1~360` 分钟实时校验与配置钳制）；「自动胜利信」移除绿色标签并将描述精简为「多人本团灭时刷新并自动发送胜利信后回归河道。」
- **周回助手面板精简与双列紧凑网格**（`ui/hub_window.py`）：标题精简为「周回助手」，移除锁定目标操作、结算跳转模式下拉与统计行；「进场 Boss 识别刷新」与「特定技能刷新」均移除绿色标签、精简描述，Boss 清单与已登记技能重构为等宽双列紧凑网格。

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
