# Hitosi CDP · GBF 一体化桌面助手 — 开发交接文档

> 最后更新：2026-12-04  
> 用途：供新对话快速接手本项目的架构、约束、已完成模块与后续开发计划。

---

## 1. 项目概览与硬性约束

- **项目路径**：`e:\DSH\default_workplace\app\hitosi_cdp\`
- **GitHub 仓库**：`https://github.com/Cezearu/Hitosi-Cdp.git`
- **启动入口**：`Hitosi CDP.lnk`（由 `create_shortcut.cmd` 生成，带图标零黑框）/ `HitosiCDP.pyw` / `main.py` / `run.cmd` / `debug.cmd`（只读战斗探针：`probe.cmd` / `tools/probe_battle_cdp.py`）
- **Chrome CDP 端点**：`http://127.0.0.1:9222`
- **持久化用户数据**（全部位于 `.gitignore` 排除的 `data/` 目录；单元测试务必使用 `tempfile.TemporaryDirectory()` 隔离，严禁污染）：
  - `data/config.json`（用户配置，含敏感 `pushdeer_key`）
  - `data/farm_stats.json`（肝度统计与已结算 `raid_id` 去重表）
  - `data/img_cache/`（物品、Boss 与技能本地 PNG 缩略图缓存）
  - `data/logs/hitosi_YYYYMMDD.log`（按日滚动 UTF-8 磁盘日志，单文件 5MB 轮转）
- **绝对约束**：
  1. **零第三方依赖**：仅用 Python 3 标准库 + `tkinter` + Win32 `ctypes`。
  2. **零 DOM / XHR 注入**：严禁向 GBF 页面注入 UI 节点或 Hook XHR/fetch；仅允许只读 `Runtime.evaluate` 探测 DOM，以及纯 CDP `Input.*` / `Page.*` / `Network.*`。
  3. **保留原目录不动**：严禁修改或删除 `e:\DSH\default_workplace\app\HitosiScript` 与 `app\superkey`。
  4. **验证码最高优先级**：检测到 `画像認証` 时，全局冻结所有自动化并（在非纯手动归属下）通过 PushDeer 推送。
  5. **协作习惯**：涉及新大模块或非直观业务逻辑前，先梳理方案与关键细节，**等用户确认后再开工写代码**。
- **测试基线**：
  ```powershell
  python -m unittest discover -s e:\DSH\default_workplace\app\hitosi_cdp\tests -v
  ```
  当前 **72/72 OK**（含全 Tab UI、新主题控件与多尺寸图标烟雾测试）。

---

## 2. 关键领域知识与避坑备忘

1. **GBF 回合「A 出去」判定**：战斗页中 `.btn-attack-start` 和 `.btn-attack-cancel` **同时带有 `.display-off`** 即表示已提交回合（A 出去）。
2. **`GbfSession` 与 `CdpClient` 接口区分**：
   - `GbfSession`（`core/session.py`）对外提供：`ensure_connected() -> CdpClient`、`eval_json(expr)`、`fetch_hash()`、`fetch_url()`、`pin_target(tid)`、`pinned_target_id`、`target_id`；
   - 原生输入与 JS 执行在 `CdpClient`（`core/cdp.py`）上：`client.send(...)`、`client.call(...)`、`client.evaluate(...)`。
3. **前后台窗口限制**：
   - **纯导航/API 结算**（自动收菜 `#quest/assist/unclaimed` → `#result_multi/`）可在 Chrome **后台标签页**运行；
   - **含 Canvas / CreateJS 动画与 CDP 模拟点击**的页面（主战斗页、圣遗物强化页）需要所在 Chrome 窗口保持**未最小化**（不需要系统焦点，不抢占物理鼠标）。
4. **多标签页角色严格隔离**：
   - `UnifiedEngine._select_main_target`（主战 `role="main"`）自动避开 `autocollect`（`#quest/assist/unclaimed`）与 `artifact`（`#artifact/detail/`）的标签页（含 `pinned_target_id` 重连期）；
   - `AutoCollectModule`（`role="collect"`）仅绑定 `#quest/assist/unclaimed` / `#result_multi/`；
   - `ArtifactEnhanceModule`（`role="artifact"`）仅绑定 `#artifact/detail/`（由用户约束仅开 1 个圣遗物窗口，且不与副本周回同时运行）。
5. **参战 BP 统计坑点（已修复）**：
   - 点 OK 参战成功时 GBF 会立刻整页重载切去 `#raid_multi/<id>`，导致 Chrome 清空旧文档响应缓存使 `/quest/raid_deck_data_create` 的 `getResponseBody` 失效；而堵车/满员弹窗留在选人页反而能拿到响应。
   - 现改为在 `requestWillBeSent`（`select_bp`）与 `#quest/supporter_raid/.../<bp>/...` 路由双源预登记待扣 BP，**仅在该 `raid_id` 首次收到真实进战 `start.json` 时入账**。
6. **Tkinter `pythonw` 主循环防卡死（已加固）**：
   - `HubApp._pump()` 已包裹 `try / except / finally` 确保 100ms 轮询永不中断，并接管 `root.report_callback_exception` 将所有 UI 异常落盘至磁盘日志。

---

## 3. 目录结构与已完成模块

### 3.1 公共底座 (`core/`)
| 文件 | 职责 |
|---|---|
| `core/cdp.py` | 零依赖纯 stdlib WebSocket CDP 客户端、`list_targets()`、`create_target()` |
| `core/session.py` | `GbfSession` 多角色连接管理、重连、事件转发、`pin_target` |
| `core/network_bus.py` | 订阅 CDP `Network.*`，解析 `start.json`（含技能表/开幕贡献）/ 战斗动作（`ability_id`、`summon_id`、`contribution`、`claimed` 防双刷）/ `request_sent` / 结算 `content/index` 200 |
| `core/battle_tracker.py` | 按 `raid_id` 持久追踪实时贡献累加、已打回合数与动态技能字典（中途 F5 绝不清零），维护河道 `raid_id`/`quest_id` → `chapterName` 双级映射 |
| `core/navigator.py` | 统一导航调度（单跳、方案 R / A / B、F5 刷新、挂起取消、验证码拦截） |
| `core/captcha.py` | `CaptchaGuard` 全局验证码冻结 + PushDeer / Telegram 异步推送（支持验证码 CDP 截图与自定义通知 `push_async(..., force=True)`） |
| `core/notifier.py` | 纯标准库 PushDeer / Telegram 通知通道（本地 `secrets.toml` 热读取、日志脱敏、截图 `sendPhoto` 自动降级纯文本） |
| `core/config.py` | `ConfigStore` 强 Schema 校验配置中心（`PARAM_DEFS` + `EXTRA_DEFAULTS`） |
| `core/logger.py` | `LogBus` 内存缓冲 + Debug 门控 + 按日 5MB 滚动落盘 |
| `core/tray.py` | Win32 系统托盘图标 + `show_notification(title, message)` 原生气泡通知 |
| `core/hotkeys.py` | Win32 全局热键（F10 攻擊 / F9 FULL / F8 停止） |
| `core/image_cache.py` | 零依赖异步图片缓存（Windows `gdiplus.dll` 解码物品、Boss 与技能图标并缩放为 PNG） |
| `core/engine.py` | `UnifiedEngine` 总控编排 + 全局 `[Popup]` 可见弹窗收集日志 |

### 3.2 业务模块 (`modules/`)
- **`modules/superkey.py`（超级按键）**：
  - 选召页 OK 极速连点、READY 高频点按、兜底攻擊/FULL（含亮度检测）、自动补豆 `refill_bp()`（兼容 `#quest/assist` 原地补豆与 `#quest/extra`）、基于 `monotonic` 的定时结束。
- **`modules/artifact.py`（圣遗物自动强化，嵌在「⚡ 超级按键」Tab 下方）**：
  - 独立标签页绑定 `#artifact/detail/<id>`，实时读取名称、Lv、武器杯余量与 4 条词条全文/等级；
  - 默认 **第 4 词条冲 Lv 5，两段式 `1 → 3 → 5`**（支持自由选词条 1~4、目标 Lv 2~5、以及 `逐级省杯` / `一步到位`）；
  - 数学提前剪枝、纯 CDP `mouseWheel` 滚入安全视口、武器杯/重置石保留下限保护、达标/缺料 Windows + PushDeer 通知；
  - **按 `artifact_id` 绑定累计消耗记录**（持久化至 `artifact_stats_cache`，同一件圣遗物达标前刷新/暂停重启均保留累计消耗，切换另一件圣遗物自动重置），并在界面醒目提醒勿与副本周回同时运行。
- **`modules/loop.py`、`modules/boss_refresh.py` & `modules/skill_refresh.py`（周回助手 / 进场 Boss 刷新 / 特定技能刷新）**：
  - 默认方案 R（WIN → F5 → 等 `/result.../content/index` 200 → 跳锁定选人页）、多 Wave 支持、非 Wave A 出去无 WIN 刷新、异常弹窗重试兜底；
  - 全局进场 Boss 识别刷新（基于 `start.json`，周回关闭也生效，同 `raid_id` 仅刷一次，支持一键抓取当前 Boss 名）；
  - **特定技能刷新**：单次录制抓取精确 `ability_id` + 官方技能图标 + 日文原名备注，支持每条独立 ON/OFF，总开关默认周回生效、副开关可同步开启于河道加入（默认延迟 `50~150ms`）。
- **`modules/autojoin.py`（河道自动加入 & 定制化刷新）**：
  - `#quest/assist` 扫描匹配（闭区间 HP / 人数过滤）、BP ≤ 阈值优先**原地补豆**；
  - **河道定制化刷新（方案 B）**：按 Boss 配置 `Q召刷 [ON/OFF]` + `技能前 X 次刷新` + `撤退回合数 T` + `最低贡献（单位：万）`，严格执行 **P0 验证码 > P1 WIN > P2 达标撤退 > P3 动作刷新（与特定技能刷新去重防双刷）> P4 未达标快速 F5 补刀**，并在面板顶部展示实时回合/贡献/刷新进度；
  - 严格按 `raidId` 归属判断 `#result_multi`（含 15s `#result_multi/empty` 弹回兜底）、接收后台收菜 `on_external_raid_finished` 跨标签页联动；
  - **堵车提前结束联动**：触发 180s 堵车倒计时后，后台收菜累计结算满 **3 场**（按 `raid_id` 去重，仅计 `stage == "result"`）立即提前回河道继续刷；
  - 选人页已结束关键词已收录实测弹窗 `終了している`。
- **`modules/autocollect.py`（后台自动收菜）**：
  - 单 Chrome 独立后台标签页 `#quest/assist/unclaimed` 自动领取结算，冲突弹窗 `処理待機中` 自动刷新恢复，同时为肝度统计与河道联动提供 `Network:collect` 数据源。
- **`modules/farm_stats.py`（肝度统计 & 出货通知）**：
  - 同时订阅 `Network:main` 与 `Network:collect`，持久化 `settledRaidIds` / `countedStartRaidIds` 严格按 `raid_id` 去重（上限 5000）；
  - 精准 BP 入账（`requestWillBeSent` + `supporter_raid` 路由预登记，`start.json` 首次进战确认扣豆）；
  - **UTC+8** 时区、月历汇总、100% 兼容旧版 `HitosiScript` JSON 导入导出、统一出货通知。

### 3.3 界面与文档 (`ui/` & `docs/`)
- **`ui/hub_window.py`**：曜石纯黑现代主题 + 左侧品牌纹章横向导航（7 个 Tab），高 DPI 适配、Win10/11 原生深黑标题栏、点空白失焦自动保存、关闭缩至托盘，`_pump()` 异常自愈与 Tk 异常落盘。
- **`ui/farm_panel.py`**：暗黑月历 + 静态增量刷新不闪烁 + Boss 56×56 头像 + 掉落 66×66 图标 + `HoverBubble`。
- **`ui/floating_panel.py`** & **`ui/theme.py`**：曜石黑置顶迷你悬浮条、`ModernButton` 圆角拟态按钮、`ToggleButton` 现代滑动拨动开关、`HoverBubble`、`ScrollableFrame` 与深色 `ttk` 主题。
- **`docs/POPUPS.md`**：基于实机日志整理的 GBF 全量弹窗清单与响应策略汇总。

---

## 4. 后续维护与优化方向

1. **持续弹窗与实测微调**（按需）
   - 后续如在 `[Popup]` 日志中采集到新的异常弹窗，补充至 `docs/POPUPS.md` 并细化对应策略。
