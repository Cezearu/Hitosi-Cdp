# Hitosi CDP — GBF 一体化桌面助手

基于 Chrome DevTools Protocol（CDP）实现的 Granblue Fantasy（碧蓝幻想）一体化桌面助手。

## 核心特点

- **零第三方依赖**：仅使用 Python 3 标准库 + `tkinter` + Win32 `ctypes`（含 GDI+ 本地图片解码与全局热键/托盘通知）。
- **零页面注入**：严禁向 GBF 页面注入 DOM 或 Hook `XMLHttpRequest`/`fetch`；仅使用只读 `Runtime.evaluate` 与原生 CDP `Network.*` / `Page.*` / `Input.*`。
- **多标签页角色隔离**：单 Chrome 窗口内严格隔离「主战斗页」「后台自动收菜页」「圣遗物强化页」，互不抢占。
- **验证码最高优先级守护**：检测到 `画像認証` 立即全局冻结所有自动化动作，并支持 PushDeer 异步提醒。

## 功能模块

1. **超级按键（SuperKey）**：选召页 OK 极速连点、READY 高频点按、攻擊 / FULL 像素亮度兜底、自动补豆、定时停止（支持 `F10` / `F9` / `F8` 全局热键）。
2. **圣遗物自动强化**：独立绑定 `#artifact/detail/`，支持自由选词条 1~4 / 目标 Lv 2~5 / 分段策略（默认 `1 → 3 → 5`）、数学提前剪枝、武器杯与重置石保留下限保护，以及按圣遗物 ID 绑定的累计消耗记录。
3. **周回助手 & 进场 Boss 刷新 & 特定技能刷新**：
   - 事件驱动结算跳（默认方案 R：`WIN → F5 → 等结算 200 → 跳锁定选人页`）、多 Wave 支持与三阶段超时兜底；
   - 基于 `start.json` 的全局进场 Boss 毫秒级识别刷新；
   - 特定技能刷新：单次录制精确 `ability_id` + 自动拉取官方技能图标与日文原名，支持单技能独立开关及周回/河道作用域控制。
4. **河道自动加入 & 定制化刷新**：
   - 闭区间 HP/人数筛选、Slot 1~4 相关性门控刷新、河道顶部原地自动补豆；
   - 河道定制化刷新（按 Boss 配置 `Q召刷` + `技能前 X 次刷新` + `撤退回合数` + `最低贡献(万)`），实时累加全包贡献，达标秒撤、未达标自动 F5 补刀；
   - 堵车 180s 倒计时联动后台收菜：堵车期间后台累计结算满 3 场即提前结束等待回河道。
5. **后台自动收菜（AutoCollect）**：独立后台标签页自动领取 `#quest/assist/unclaimed`，`処理待機中` 自动刷新恢复，并与主战斗页跨标签页联动。
6. **肝度统计 & 统一出货通知**：双标签页汇总 AP / AAP / BP / 击杀 / 掉落（按 `raid_id` 严格去重，兼容旧版 HitosiScript JSON 导入导出），支持 Windows 系统通知 + PushDeer 出货提醒。

## 快速开始

1. 使用远程调试端口启动 Chrome：
   ```powershell
   chrome.exe --remote-debugging-port=9222
   ```
2. 启动助手：
   - **Windows 推荐（原生 `.exe`，带专属图标、零黑框、支持热改源码）**：直接双击根目录 `HitosiCDP.exe`（可右键固定到任务栏/开始菜单，或运行 `tools\create_shortcut.cmd desktop` 生成桌面快捷方式；重编启动器运行 `tools\build_win_launcher.cmd`）
   - **调试参数启动**：命令行运行 `HitosiCDP.exe --debug` 或 `tools\debug.cmd`（也可在程序内「运行日志」页随时热切换 Debug；日常配置中的 `debug_mode` 会被持久化）
   - **macOS 启动**：执行 `chmod +x HitosiCDP.command tools/build_macos_app.sh` 后双击 `HitosiCDP.command`，或运行 `./tools/build_macos_app.sh` 生成可拖进 Dock 的 `Hitosi CDP.app`（详看 [docs/MACOS_MIGRATION.md](docs/MACOS_MIGRATION.md)）

> 所有本地配置、日志（默认自动按天切分并保留最近 7 天）、统计和图片缓存均保存在 `data/` 目录（已在 `.gitignore` 中排除）。

## 运行测试

```powershell
python -m unittest discover -s tests -v
```

## 文档

- macOS 迁移与跨平台说明：[docs/MACOS_MIGRATION.md](docs/MACOS_MIGRATION.md)
- 开发交接与架构备忘：[HANDOFF.md](HANDOFF.md)
- 已实测 GBF 弹窗汇总：[docs/POPUPS.md](docs/POPUPS.md)
