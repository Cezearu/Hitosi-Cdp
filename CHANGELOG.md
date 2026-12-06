# Changelog

本项目采用 [Semantic Versioning](https://semver.org/lang/zh-CN/)（`vMAJOR.MINOR.PATCH`）。

## [1.1.1] - 2026-12-06

### Added
- **SuperKey 主战页「取消并重新绑定」与 10 秒截图确认弹窗**（`core/engine.py`、`ui/hub_window.py`）：
  - 在「超级按键」面板新增「主战页绑定」状态卡与「取消并重新绑定」按钮；
  - 仅允许绑定当前前台可见（`visibilityState === 'visible'`，同级优先聚焦页与最近激活页）且位于选召页（`#quest/supporter…`）的标签页，避开圣遗物与收菜专用页并在收菜页误占时自动礼貌让出，防止多标签页场景误连后台旧页面；
  - 手动重绑成功后自动抓取 CDP 截图并弹出置顶深色确认窗，10 秒倒计时后自动销毁（同时清理临时图文件）；自动连接/重连不弹窗。
- **GBF 副本与 Boss 数据库（RaidCatalog）及目录检索面板**（`core/raid_db.py`、`data_seed/raid_seed.json`、`ui/raid_catalog_panel.py`、`ui/raid_picker.py`、`core/image_cache.py`、`modules/boss_refresh.py`、`modules/autojoin.py`、`core/battle_tracker.py`、`ui/farm_panel.py`）：
  - 以 `quest_id` 为主键融合静态基线、纯被动游戏网络监听、历史肝度导入与 `gbf.wiki` 在线补全，支持 NFKC 全半角与中文俗称检索、用户编辑锁定保护及统一副本选择器；
  - 新增独立「副本目录」导航页与肝度统计只读悬停气泡。

### Fixed
- **修复后台自动收菜跨标签页联动回调签名不匹配**（`core/engine.py`）：修复 `_on_external_raid_finished(raid_id, stage="unclaimed")` 缺少 `stage` 参数导致的 `takes 1 positional argument but 2 were given` 异常，确保河道堵车提前回河道与 SuperKey 定时收尾均能正常接收后台收菜完成通知。

## [1.1.0] - 2026-12-06

### Added
- **纯矢量图标体系与 8 页独立导航**（`ui/theme.py`、`ui/hub_window.py`）：引入自绘 `VectorIcon` 矢量图标全面替代 Emoji；将「圣遗物自动强化」独立为专属导航页（共 8 个 Tab），侧边栏新增活跃模块实时指示点。
- **全局设定检索与运行日志高级筛选**（`ui/hub_window.py`）：全局设定新增关键字检索与分类过滤；运行日志新增日志级别（`ALL` / `INFO` / `WARN` / `ERROR` / `DEBUG`）快捷筛选与关键字搜索。
- **迟到 WIN 接管机制**（`core/navigator.py`、`modules/loop.py`）：新增 `Navigator.arm_after_reload_win()`，当「A 出去」刚发出单次 F5 刷新后迟到 `WIN` 到达时直接接管结算二段跳，避免重复刷新或滞留结算页。

### Changed
- **悬浮条紧凑重构**（`ui/floating_panel.py`）：宽度压缩至约 75%，顶栏仅保留程序名，关闭态改用中性灰、FullAuto 改用天青蓝。
- **信息层级与动态过滤优化**（`ui/farm_panel.py`、`ui/hub_window.py`）：肝度统计四项概览 KPI 卡置顶至月历卡片之前；SuperKey 面板「实时动态」改为仅展示 `SuperKey` 相关日志（完整日志页保留全量）。
- **稳健周回时序默认值**（`core/config.py`、`core/navigator.py`、`modules/loop.py`）：针对网络波动调优默认时序（`jump_delay` `200~380ms`、`after_result` `120~260ms`、`result_wait_timeout` `6000ms`、`attack_win_wait` `850~1350ms`、结算滞留兜底宽限 `3.0s`）。

### Fixed
- **消除 FULL 亮度检测引起的 GIL 卡顿**（`modules/superkey.py`）：`full_button_score()` 改用 CDP `Page.captureScreenshot` 的 `clip` 局部截图仅截取按钮内部区域（含页面滚动偏移），并跳过已 A 出去阶段的检测；确认 FULL 亮起后探测间隔从 `0.45s` 降频至 `2.0s`。
- **根治正常二段跳掉落漏统计**（`core/network_bus.py`、`core/navigator.py`、`modules/loop.py`）：结算 200 放行信号从 `Network.responseReceived` 后移至 `loadingFinished` + `getResponseBody` 解析并派发完 `api_json`（肝度统计与出货通知入账）后触发；意外落入结算页时亦等待响应体入账后再补跳。
- **修复 READY 连点误触左侧 Mobage 侧边栏与底部导航栏**（`modules/superkey.py`）：`_phase2()` 落点由 `scale_x=1.0, scale_y=3.0` 收紧至 `.main-tap-area` 中央安全区 `scale_x=0.72, scale_y=0.75`，补齐 `.main-tap-area` 高度校验，并将 FULL 兜底点击内缩 `inset=0.10`。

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
