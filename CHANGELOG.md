# Changelog

本项目采用 [Semantic Versioning](https://semver.org/lang/zh-CN/)（`vMAJOR.MINOR.PATCH`）。

## [1.3.3] - 2027-01-02

### Added
- **天元たる六色の理（暗书起源法师 Solo）Phase 3 全自动执行器与确定性规划器**（`core/tengen_actions.py`、`core/tengen_planner.py`、`modules/tengen_auto.py`、`core/tengen_advisor.py`、`ui/battle_record_panel.py`、`tools/probe_tengen_dom.py`、`tests/test_tengen_planner.py`、`tests/test_tengen_auto.py`）：
  - 新增 `core/tengen_actions.py`、`core/tengen_planner.py` 与 `modules/tengen_auto.py`，打通共斗练习房建房/连打/未结算自动收菜回房、正式日常自发献祭素材与上限停机、250 哈迪斯友召与暗书编成锚定硬门控、纯 CDP 拟人键鼠原子动作执行与撤退收尾全闭环；
  - 完善全阶段天元规则与保命精算：T1–T4 黄金轴、6 路线追踪与 5000w 取余模型（`acc % 50M`）、动态 10DB 预算与主角 4/主角 2 兜底、40% 真玉试炼防提前偷跑与空闲垫 FC、40% 后 `1524` 蓝药 35% 估算与 Guard 45% 减伤校准、光轮活性 4/6→5/6→6/6 `barrier` / `0妈1` 优先换绑 / `1111` vs `7643` 封技区分、15% 斩杀段喝药优先与 `时龙3-2 + 0妈1转时龙` 爆发轴；
  - 加固执行层容错：`_wait_advice_advance` 精准匹配 `pkt_kind` 与 `last_pkt_ability_id`、主角 1 变身 DOM 名称等待、蓝药确认窗正文兜底与防误吃大红、队列重置弹窗（`rail_reset`）自动消警重试，以及全量历史天元录像硬不变量回归测试（自动跳过非天元录像兼容极法扩展）。
- **特定技能快捷刷新增强**（`modules/skill_refresh.py`、`tests/test_custom_skill_refresh.py`）：新增 FC、暗书 3 技（`カイロクメタ`）与暗牛 1 偷跑（第 3 次起）快捷自动刷新开关。
- **手机端 WebUI/PWA 远程控制台**（`core/remote_control.py`、`core/mobile_sync_server.py`、`web/remote/index.html`、`core/engine.py`、`tests/test_remote_control.py`、`tests/test_mobile_sync_server.py`）：支持移动端聚合态势监控、远程调度周回/自发/SuperKey 定时与按需 CDP 零注入远程看屏/点屏控制。
- **GBF 官方公告日程同步与空闲零点击减半巡检**（`core/official_schedule.py`、`core/news_scanner.py`、`tools/official_news_sync.py`、`core/raid_db.py`、`ui/raid_catalog_panel.py`、`tests/test_official_schedule_and_scanner.py`、`tests/test_raid_catalog_and_campaign.py`、`tests/test_event_expiry.py`）：支持 Kuroco 官网公告抓取、副本库活动期次自动匹配/过期治理，以及游戏空闲超时后的零点击官方减半公告自动巡检。

### Fixed
- **修复多起天元高难实包同步边界问题**（`core/tengen_advisor.py`、`core/battle_telemetry.py`、`modules/battle_recorder.py`）：修复 `cmd=resurrection` `to=None` 导致 `渇望` 复活误报阵亡、单人 `guard_setting` 局部回包与 F5 `is_guard_status` 回填、`cmd=damage` 回合中白字扣血实时同步、`rei_linked` 与 `6107` 冲突乒乓及 15% 顺序 1 持有 `1540` 误判硬吃问题。
- **修复日志保留期单元测试跨年时间腐化**（`tests/test_phase1.py`）：改用相对当日日期生成测试日志文件，避免跨年或超过 7 天后测试失效。

## [1.3.2] - 2026-12-29

### Added
- **页面崩溃、浏览器错页与 GBF 版本更新弹窗自动自愈**（`core/recovery.py`、`core/session.py`、`core/engine.py`、`modules/autocollect.py`、`modules/superkey.py`、`core/config.py`、`tests/test_page_recovery.py`）：
  - 新增统一恢复判定模块 `core/recovery.py`（`classify_gbf_popup`、`is_browser_error_url`、`is_crash_cdp_error`、`ReloadBackoff` 指数退避 `4s → 10s → 20s → 40s → 60s` 与 20s 稳定自动归零）及全局配置项 `auto_page_recovery`（默认开启）；
  - `GbfSession` 启用 `Inspector.enable` 并监听 `Inspector.targetCrashed`，新增 `recover_crashed_page()` 通过 Browser 进程托管的 `Page.reload` / `Page.navigate` 复活已崩溃（Aw, Snap!）或断网错页目标，且在 `_pick_target` 中对落入 `chrome-error://` 的已钉住标签页保持绑定不误解绑；
  - 主战页（`UnifiedEngine`）与后台收菜页（`AutoCollectModule`）统一识别 `chrome-error://`、502/503/504 错页与 GBF 版本更新弹窗（`アップデート` / `最新バージョン` / `ゲームの更新` / `データの更新` / `Version Update` 等，兼容无 `.prt-popup-header` 的弹窗容器），自动执行 `Page.reload(ignoreCache=True)` 或拉回原页面恢复运行；
  - 严守安全边界：`画像認証` 弹窗最高优先级冻结绝不刷新，`メンテナンス` 维护弹窗降频记录绝不硬刷，正常手动切页仍保持静默待机。
- **河道修车模式与堵车自发「时长继承」**（`modules/autojoin.py`、`modules/autohost.py`、`modules/superkey.py`、`ui/autohost_panel.py`、`ui/hub_window.py`、`tests/test_repair_and_timer_inherit.py`）：
  - 新增河道堵车修车模式（与堵车自动自发严格互斥）：遇到 3 本上限先缓冲等待后台收菜腾位，仍堵车则切入最早在途本修车，后台腾位即中止修车回河道，团灭自动跳过已死本；
  - 自动自发新增「时长继承」开关，堵车插播期间保持 SuperKey 定时倒计时连续走表并在定时到时平滑收尾当前场次。
- **手机 SkyLeap 录像同步与天元六色之理战术顾问**（`core/mobile_sync_server.py`、`core/tengen_advisor.py`、`core/battle_telemetry.py`、`modules/battle_recorder.py`、`ui/battle_record_panel.py`、`android_skyleap/`、`start_mobile_sync.cmd`、`tools/mobile_sync_daemon.py`、`tests/test_mobile_sync_server.py`、`tests/test_battle_recorder.py`）：
  - 新增 HTTPS 手机录像接收服务与 Android SkyLeap Xposed 伴侣模块源码，支持局域网/公网转发同步高难录像并自动生成战报；
  - 深化高难战斗遥测解析与 `tengen_advisor` 规则回测，升级战斗录制面板展示；新增 `tools/net_bench*` 网络基准探测脚本。

### Fixed
- **修复后台收菜页遭遇网络波动后静默卡死不恢复与未就绪误校准问题**（`modules/autocollect.py`、`core/session.py`）：
  - 自动检测浏览器错页（`chrome-error://chromewebdata/`）与 `通信エラー`（如 `F-001`）并退避拉回 `#quest/assist/unclaimed`，自愈后若短暂重定向至 `#top` / `#mypage` 自动归位，同时保留正常手动浏览静默待机；
  - 新增 `listReady` 判定，避免未领取页尚未完成 AJAX 渲染时误判为空列表。
- **加固 Telegram 通知、技能刷新与 Chrome 启动器**（`core/notifier.py`、`modules/skill_refresh.py`、`core/chrome_launcher.py`、`tests/test_telegram_notify.py`、`tests/test_custom_skill_refresh.py`）。

## [1.3.1] - 2026-12-27

### Added
- **主窗口自由缩放与一键紧凑模式**（`ui/hub_window.py`、`core/config.py`、`ui/autohost_panel.py`、`ui/farm_panel.py`、`ui/special_drops_panel.py`、`ui/battle_record_panel.py`）：
  - 主窗口最小尺寸放宽至 `480×460`，顶栏新增一键「紧凑 / 展开」切换（默认紧凑宽 `580dp`，贴近 Chrome 游戏窗宽度并持久化常规宽窗尺寸）；
  - 窗口缩窄至 `680dp` 以下时左侧导航自动收起为 `54dp` 图标轨（悬停气泡展示页签名称，底部按钮竖排保活）；全应用各 Tab 与列表行完成防裁剪响应式重排（紧凑态 KPI 2×2、特殊掉落单列、自动自发两行卡片与工具栏自动折行）。
- **肝度统计 AP / AAP 追加小红换算展示**（`ui/farm_panel.py`）：新增 `format_ap_with_elixirs()`，在 `AP 消耗` 与 `AAP 消耗` 数值后追加按 75 AP/瓶向上取整的 `（XX瓶小红）`（如 `23,765（317瓶小红）`）。
- **全局多屏弹窗居中定位工具**（`ui/theme.py`）：新增零依赖 `place_window_near_parent()`，通过 Win32 `MonitorFromWindow` / `GetMonitorInfoW` 将弹窗居中定位在主窗口附近并钳制于对应显示器工作区。

### Changed
- **全程序副本/Boss 图片统一优先使用 Quest 图**（`core/image_cache.py`、`ui/hub_window.py`、`ui/farm_panel.py`、`ui/autohost_panel.py`、`ui/raid_catalog_panel.py`、`ui/raid_picker.py`）：
  - `ImageCache.get_quest_png()` 新增 `on_fail` 回退回调；
  - 全面统一周回「进场 Boss 识别刷新」、河道加入、肝度统计击杀格、自动自发、副本库与副本选择器：一律优先展示 `quest_thumb` 副本图，仅在无 quest banner 或拉取失败时自动回退 Boss 头像。
- **自动自发清单极简化与副本名称直跳**（`modules/autohost.py`、`ui/autohost_panel.py`）：
  - 移除清单行多余的小字注释（`#questId` / 放野描述 / 选召 URL），仅保留高价值的 `F9` / `F10` 标签与进度状态；
  - 移除「单发」按钮，新增 `AutoHostModule.jump_to_host_url()` 并将直跳链接直接做到副本名称上（悬停高亮下划线，点击名称即直跳对应选召页）；
  - 「查Wiki」「试跳验证」与低存在感的「已验证」文案共用同一槽位，验证完成后自动隐藏「查Wiki」按钮。
- **界面文案去冗余优化**（全 UI 面板）：遵循「避免不必要的二级标签与说明文字，让布局本身说明意图」原则，精简超级按键、自动自发、肝度统计、河道加入、自动收菜、副本库与高难录像的冗余副标题与大段提示文案。

### Fixed
- **修复各类编辑弹窗固定出现在屏幕左上角的问题**（`ui/raid_catalog_panel.py`、`ui/raid_picker.py`、`ui/autohost_panel.py`、`ui/special_drops_panel.py`、`ui/farm_panel.py`、`ui/hub_window.py`）：统一为分区备注、副本编辑、合集/期次/归档弹窗、副本选择器、自发配置弹窗、重绑确认窗及全部 `messagebox`/`filedialog` 绑定主窗口居中定位并避免首帧闪现左上角。
- **修复窄窗缩放时右侧操作按钮消失的问题**（`ui/autohost_panel.py`、`ui/hub_window.py`、`ui/raid_catalog_panel.py`）：调整 Tkinter `pack` 顺序优先保留 `side="right"` 操作区，确保窗口缩窄时开关、配置与删除按钮绝不截断消失。

## [1.3.0] - 2026-12-26

### Added
- **启动自动拉起 Chrome 调试实例与双标签页初始化**（`core/chrome_launcher.py`、`core/config.py`、`core/engine.py`、`core/session.py`）：
  - 启动时若未检测到已绑定的主战页，自动按配置拉起远程调试 Chrome（默认沿用 `--remote-debugging-port=9222`、`--user-data-dir=%USERPROFILE%\GBFAgent`、`--profile-directory=Default` 打开 `https://game.granbluefantasy.jp/`），待主战页就绪后自动锁定绑定，并顺带在后台新建/绑定收菜标签页（`#quest/assist/unclaimed`）；
  - 在「连接与调试」中新增自动启动开关、自动新建收菜页开关、Chrome 路径、用户数据目录、配置文件名与启动首页等可配项；同时加固 `GbfSession._pick_target` 对新建 `about:blank` 标签页的保活，避免重连竞态清掉已绑定目标。
- **高难战斗全量录制与独立「战斗录制」导航页**（`modules/battle_recorder.py`、`core/battle_telemetry.py`、`ui/battle_record_panel.py`、`tools/analyze_battle_record.py`、`core/network_bus.py`）：
  - 默认针对天元 / 极法自动全量录制 REST 与 WebSocket 战斗数据包（支持按需勾选或开启调试全录），同一 `raid_id` 多次 F5 无缝续录；全天候被动运行 `DeckCache` 沉淀武器盘、召唤与角色技能；
  - 支持「拿完数据后自动 F5」（确保响应体拉取与落盘 flush 后再刷新，WIN/LOSE/验证码绝不误刷），战斗结束或手动一键生成 `battle_report.json` 与 `battle_summary.md` 并支持联动编辑 `strategy_notes.md`。
- **自动自发无限周回模式与粘贴链接快速添加**（`modules/autohost.py`、`ui/autohost_panel.py`）：
  - 取消自发每日 20 次上限并新增「无限」开关（不限次数、默认排到队列末尾，专为河道堵车期间连续插播星本等速刷本设计）；
  - 新增 `AutoHostAddUrlDialog`，支持直接粘贴选召页完整 URL 或 `#quest/supporter/...` 片段添加自发副本，不再强依赖副本库已有记录。
- **跨平台（macOS）适配、原生 Windows 启动器与托盘一键重启**（`docs/MACOS_MIGRATION.md`、`HitosiCDP.command`、`tools/build_macos_app.sh`、`tools/launcher_win.cs`、`tools/build_win_launcher.cmd`、`core/hotkeys.py`、`core/tray.py`、`core/image_cache.py`、`main.py`）：
  - 为非 Windows 平台补齐热键/托盘安全降级、macOS `sips` 本地图片缩放与 `open` 打开目录，新增 `HitosiCDP.command` 与 `Hitosi CDP.app` 打包脚本；
  - 新增 Windows 原生零黑框 `.exe` 启动器（保留热改源码能力）及托盘「重启程序」菜单（通过 `--wait-restart` 平滑交接单实例互斥锁），并将根目录启动脚本统一收纳至 `tools/`。
- **日志按天自动切分与过期清理**（`core/logger.py`）：跨午夜自动轮转至新日期日志文件，启动及切日时默认保留最近 7 天日志并自动清理旧文件。
- **副本目录新增「Extra / 特殊本」扁平合集**（`core/raid_db.py`）：自动识别 `#quest/extra` 上下文及 `/22` 特殊本并修正历史误归入活动期的条目。

### Changed
- **自动自发执行层重构为「调度发射器 + 周回助手委托内核」**（`modules/autohost.py`、`modules/loop.py`、`core/navigator.py`、`core/engine.py`）：
  - 自动自发专注于队列调度、选召校验、团灭保护、自动放野与每日记账，进战后以运行时委托方式复用 `LoopModule` 执行内核（不修改用户保存的手动周回锁定目标与开关状态）；
  - 进本后自动具备 `ターン処理待機 / 処理待機中` 直前弹窗 F5 重试、A 出去未胜单次刷新、多 Wave 切场、事件驱动结算跳与三阶段滞留兜底；Step#2 支持动态目标解析，河道堵车插播期间一旦腾出空位，本场结算直接跳回 `#quest/assist`。
- **「河道加入」副本清单改用副本缩略图**（`ui/hub_window.py`）：清单统一使用 `quest_thumb` 副本图（48×34 比例），不再拉取实际 Boss 头像，并从展示签名移除 `boss_img_id` 避免多阶段 Boss 切换触发行重绘。

### Fixed
- **修复河道堵车幽灵占坑与高速插播打断后台收菜渲染**（`modules/autojoin.py`、`modules/autocollect.py`、`core/engine.py`）：
  - 修复主战斗页直达 `#result_multi/<id>` 时因正则未匹配结算页 ID 导致该场滞留活跃参战池（90 分钟幽灵占坑、误判 4/3 已满而迟迟不回河道）的问题；
  - 新增后台收菜空列表校准回调 `reconcile_empty_unclaimed()`：确认 `#quest/assist/unclaimed` 稳定为空时自动收紧超限幽灵记录；
  - 为 `AutoCollect` 增加 4 秒最小 `Page.reload` 间距保护与 3 秒空列表稳定窗口，防止 6~7 秒一把的高速自发反复唤醒打断后台收菜页 SPA 渲染。
- **修复试炼模式（Trial）误计入肝度与特殊掉落统计**（`modules/farm_stats.py`、`modules/special_drops.py`、`core/network_bus.py`）：通过 `payload_has_trial_flag` 识别试炼战并跳过 AP、击杀与掉落记账。
- **加固自动放野应援遮挡弹窗重试**（`modules/superkey.py`）：等待救援弹窗期间若出现迟到应援弹窗，自动关闭并重试 1 次，同时持续严守大红续关禁点保护。

## [1.2.0] - 2026-12-24

### Added
- **自动自发模块与独立「自动自发」导航页**（`modules/autohost.py`、`ui/autohost_panel.py`、`core/wiki_host_lookup.py`、`modules/superkey.py`）：
  - 按 GBF 游戏日（北京时间 04:00）自动重置并持久化每日自发进度；支持单本每日次数上限（1~20）、F9 FullAuto / F10 仅Auto 独立配置、回合/贡献触发自动放野（纯 CDP 键鼠两步点击 + 越界按钮自动滚入视口）与自发期间「特定技能刷新」作用域开关；
  - 实行自发链接严格准入：实机访问选召页自动捕获验证，`gbf.wiki` 预填候选链接需经「试跳验证」无报错加载后方可参与自动队列；
  - **河道堵车联动插播**：滑动时间窗堵车达标自动插播 1 场自发并冻结/恢复 SuperKey 定时倒计时（保留堵车计数）；选召异常暂停支持「继续本场插播（打完回河道）」与「放弃插播回河道」；插播团灭先返回河道继续抢本，下次满足插播时优先回访原房检查结局并尝试补点 1 次救援（兼容关闭应援遮挡弹窗、严禁碰大红续关、识别救援冷却），接受副本失败/超时结局并计入今日自发次数。
- **特殊掉落统计模块与独立「特殊掉落」导航页**（`modules/special_drops.py`、`ui/special_drops_panel.py`、`assets/*_chest*.png` / `gold_brick.png` / `eternity_sand.png`）：
  - 双路纯 JSON 采集（主战斗 + 后台收菜），按 `raid_id` 去重追踪金本/沙漏本蓝箱率、出金/出沙率（区分大巴自发红箱不污染蓝箱口径）与垫刀计数，记录 UTC+8 出货日期并支持手动基数迁入（如 Tarou 数据）、自定义副本与 JSON 备份导入导出；
  - 出货通知升级为紧凑文案（如 `26.12.6，大巴蓝箱出金，42蓝箱`）。
- **河道直前缓冲（Lockout 估算）**（`core/battle_tracker.py`、`core/network_bus.py`、`modules/autojoin.py`、`core/config.py`）：基于攻击回包动态估算普攻/奥义/Chain 直前耗时，新增 `aj_lockout_transition_sec` / `aj_lockout_allow_sec` 参数优化回河道时机。
- **肝度统计掉落物默认折叠与外层固定**（`modules/farm_stats.py`、`ui/farm_panel.py`、`core/config.py`）：掉落物默认仅展示出货登记项与右键固定项，提供「展开全部 / 收起」开关；左键切换出货通知（`★`）、右键切换外层默认显示（`◆`）。
- **跨端进战未领取元数据反查补录**（`modules/autocollect.py`、`modules/farm_stats.py`、`modules/special_drops.py`、`core/raid_db.py`）：利用后台收菜未领取列表元数据自动补全跨端战斗的副本/Boss 归属，并忽略 `#result_multi/detail/` 历史详情页。

### Changed
- **副本目录全面升级至 RaidCatalog v2**（`core/raid_db.py`、`ui/raid_catalog_panel.py`、`ui/raid_picker.py`、`data_seed/raid_seed.json`）：
  - 切换为纯被动游戏捕获与三大作用域（`multi` / `event` / `unclassified`），采用仿游戏三色分区瓷砖 + 行内抽屉展开、统一活动与合集（支持期次三级下钻、扁平合集、Banner 嗅探、一键隐藏/恢复与 v1→v2 迁移备份）；
  - 新增神灭战自动识别与 Banner 捕获：兼容无期号路由 `#event/godslayer`、`/rest/<event>/top/quest_list`、选召页参数反推以及模糊前缀/内存缓存请求 Banner 嗅探。
- **全界面防闪烁重构**（`ui/raid_catalog_panel.py`、`ui/hub_window.py`、`ui/autohost_panel.py`、`ui/special_drops_panel.py`、`ui/farm_panel.py`、`ui/theme.py`）：
  - 副本库改为持久容器 + 行内抽屉槽位 + 单格缩略图异步回填；河道加入、自动自发、特殊掉落与技能清单全部拆分展示签名、原地高亮与图标异步回填，消除周期刷新导致的整表闪烁；
  - 重写 `HoverBubble` 延迟隐藏与指针祖先校验，消除卡片内移动鼠标时的悬浮气泡闪烁及屏顶遮挡。
- **PNG 局部矩形增量解码优化**（`core/pngmini.py`）：新增 `png_rect_average_rgb()`，无 clip 截图回退时仅增量解压并反滤波到目标矩形区域，进一步降低 GIL 卡顿。

### Fixed
- **主循环与网络 Worker 容灾自愈**（`core/engine.py`、`core/network_bus.py`）：为轮询主循环与网络解析 Worker 补齐未预期异常兜底，防止挂机静默停摆；主循环连续 5 次致命异常自动熔断停止并推送告警。
- **运行数据损坏自动隔离备份**（`core/config.py` 及各持久化模块）：配置/统计/目录 JSON 解析失败前自动备份为 `.corrupt-<ts>`，防止回退默认后下次落盘覆盖原始历史数据。
- **验证码冻结补漏与导航前二次复查**（`core/captcha.py`、`modules/superkey.py`、`core/navigator.py`）：不限 `supporter` 路由全页面检测验证码、READY 连点期间同步检测、`fetch_hash` 后发出跳转前复查冻结态，并校验 `Page.navigate` 返回的 `errorText`。
- **CDP 传输层、Win32 句柄与启动报错兜底**（`core/cdp.py`、`core/tray.py`、`main.py`）：修复关闭后 `_write_frame` 抛 `AssertionError`、握手失败 socket 泄漏、64 位 `GetModuleHandleW` `HMODULE` 截断，并补充启动致命错误弹窗提示。
- **业务边界与保护修复**（`modules/artifact.py`、`modules/superkey.py`、`modules/autojoin.py`、`modules/loop.py`、`modules/autohost.py`）：
  - 圣遗物强化新增等级上限校验与 fail-closed 防误消耗；
  - 修复 SuperKey 补豆期间忽略手动停止/导航中断、河道堵车遇空 hash 与撤退回滚、周回结算滞留超时遵循 `result_wait_timeout_ms`；
  - 修复自动自发跳转偏离 `#quest/index` 乱飞、`between` 阶段虚假 35s 超时及主角单人阵亡误判全队团灭。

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
