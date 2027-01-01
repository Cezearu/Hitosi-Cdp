"""本地 JSON 配置中心 — 所有参数均有 Schema 定义、合法范围校验与真实接线。"""

from __future__ import annotations

import json
import os
import shutil
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

__all__ = [
    "ParamDef",
    "PARAM_DEFS",
    "PARAM_MAP",
    "DEFAULT_BOSS_LIST",
    "DEFAULT_AJ_RAIDS",
    "LOOP_JUMP_MODES",
    "ARTIFACT_STRATEGIES",
    "backup_corrupt_file",
    "ConfigStore",
]


def backup_corrupt_file(path: Path) -> Path | None:
    """将解析失败的数据/配置文件隔离备份为 .corrupt-<ts>，防止下次写入覆盖原始数据。"""
    try:
        if not path.exists() or not path.is_file():
            return None
        ts = time.strftime("%Y%m%d_%H%M%S")
        suffix = path.suffix or ".json"
        cand = path.with_name(f"{path.stem}.corrupt-{ts}{suffix}")
        idx = 1
        while cand.exists():
            cand = path.with_name(f"{path.stem}.corrupt-{ts}_{idx}{suffix}")
            idx += 1
        shutil.copy2(path, cand)
        return cand
    except OSError:
        return None

DEFAULT_BOSS_LIST: list[str] = [
    "Lv200 マクタンマカル",
    "Lv200 ニフイヴィンテ",
    "Lv200 ベルメルヴォルク",
    "Lv200 ナロフィルミダス",
    "Lv200 パパルクルヴァ",
    "Lv200 ザマルヴォッチ",
    "Lv325 天元たる六色の理",
    "Lv325 ダーク・ラプチャー・ゼロ",
]

# 闭区间默认副本配置（兼容旧版 101 写法，自动归一化为 100；支持河道定制化刷新字段）
DEFAULT_AJ_RAIDS: list[dict[str, Any]] = [
    {
        "name": "邂逅、黒銀の翼ＨＬ", "hpMin": 75, "hpMax": 100, "maxPlayers": 7, "enabled": True,
        "questId": "", "summonRefresh": False, "skillRefreshCount": 0, "retreatTurns": 0, "minHonor": 0,
    },
    {
        "name": "ダーク・ラプチャー・ゼロ", "hpMin": 0, "hpMax": 20, "maxPlayers": 5, "enabled": True,
        "questId": "", "summonRefresh": False, "skillRefreshCount": 0, "retreatTurns": 0, "minHonor": 0,
    },
    {
        "name": "天元たる六色の理", "hpMin": 0, "hpMax": 40, "maxPlayers": 5, "enabled": True,
        "questId": "", "summonRefresh": False, "skillRefreshCount": 0, "retreatTurns": 0, "minHonor": 0,
    },
    {
        "name": "降臨、調停の翼ＨＬ", "hpMin": 30, "hpMax": 100, "maxPlayers": 7, "enabled": True,
        "questId": "", "summonRefresh": False, "skillRefreshCount": 0, "retreatTurns": 0, "minHonor": 0,
    },
]

# (配置值, UI 展示标签)
LOOP_JUMP_MODES: list[tuple[str, str]] = [
    ("reload_event", "方案R：F5刷新 → 等结算200 → 跳目标页（默认）"),
    ("supporter_event", "方案A：跳目标页 → 等结算200 → 跳目标页"),
    ("direct_result_event", "方案B：直奔结算页 → 等结算200 → 跳目标页"),
    ("fixed_double", "传统固定二段跳（固定间隔）"),
]
_JUMP_MODE_KEYS = {k for k, _ in LOOP_JUMP_MODES}

ARTIFACT_STRATEGIES: list[tuple[str, str]] = [
    ("two_stage", "两段式 1 → 3 → 5（默认）"),
    ("step_by_step", "逐级省杯 1 → 2 → 3 → 4 → 5"),
    ("one_shot", "一步到位 1 → 5"),
]


@dataclass(frozen=True)
class ParamDef:
    key: str
    group: str
    label: str
    kind: str  # "int" | "float" | "str" | "bool" | "choice"
    default: Any
    min_val: float | None = None
    max_val: float | None = None
    unit: str = ""
    desc: str = ""
    choices: tuple[tuple[str, str], ...] = ()


PARAM_DEFS: list[ParamDef] = [
    # ---- CDP 连接 ----
    ParamDef("cdp_endpoint", "连接与调试", "CDP 调试端点", "str", "http://127.0.0.1:9222",
             desc="Chrome 远程调试端口地址（需 --remote-debugging-port 启动）"),
    ParamDef("url_match", "连接与调试", "目标页面匹配串", "str", "granbluefantasy",
             desc="从 Chrome 标签页中筛选包含该子串的 GBF 页面"),
    ParamDef("auto_launch_chrome", "连接与调试", "启动无主战页时自动启动 Chrome", "bool", True,
             desc="启动时若未检测到可用 GBF 主战页，自动拉起带调试端口的 Chrome 实例并绑定主战页"),
    ParamDef("auto_open_collect_tab", "连接与调试", "自动启动后顺便新建收菜页", "bool", True,
             desc="自动启动并绑定主战页后，在后台新建并绑定收菜页（#quest/assist/unclaimed）"),
    ParamDef("auto_page_recovery", "连接与调试", "崩溃/错页/版本更新自动刷新恢复", "bool", True,
             desc="检测到页面渲染崩溃、浏览器断网错页或 GBF 版本更新弹窗时自动刷新恢复（验证码与维护页绝不误刷）"),
    ParamDef("auto_campaign_news_scan", "连接与调试", "空闲自动零点击巡检游戏公告", "bool", True,
             desc="游戏连续空闲达到设定时长且存在待查减半日程时，自动跳 #news/1/1 与对应详情页抽取减半表并跳回原页"),
    ParamDef("campaign_news_idle_min", "连接与调试", "公告巡检空闲等待时长", "int", 60, 1, 720, "分",
             desc="触发自动公告巡检前游戏需连续空闲的最短分钟数（默认 60 分钟 = 1 小时）"),
    ParamDef("chrome_exe_path", "连接与调试", "Chrome 可执行文件路径", "str", "",
             desc="留空自动检测系统 Chrome（如 C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe）"),
    ParamDef("chrome_user_data_dir", "连接与调试", "Chrome 用户数据目录", "str", str(Path.home() / "GBFAgent"),
             desc="对应 --user-data-dir 参数（留空默认使用当前用户目录下的 GBFAgent）"),
    ParamDef("chrome_profile_dir", "连接与调试", "Chrome 配置文件目录名", "str", "Default",
             desc="对应 --profile-directory 参数（默认 Default）"),
    ParamDef("chrome_start_url", "连接与调试", "Chrome 启动目标地址", "str", "https://game.granbluefantasy.jp/",
             desc="自动启动 Chrome 时默认打开的 GBF 入口地址"),
    ParamDef("debug_mode", "连接与调试", "Debug 日志模式", "bool", False,
             desc="开启后在运行日志区输出详细事件与调试信息；关闭仅输出关键状态"),

    # ---- 远程通知（PushDeer / Telegram） ----
    ParamDef("pushdeer_key", "远程通知（PushDeer / Telegram）", "PushDeer Key", "str", "",
             desc="画像認証弹窗出现时推送提醒（留空不推送）"),
    ParamDef("pushdeer_enabled", "远程通知（PushDeer / Telegram）", "PushDeer 通知", "bool", False,
             desc="启用 PushDeer 推送（可与 Telegram 同时开启并存）"),
    ParamDef("tg_enabled", "远程通知（PushDeer / Telegram）", "Telegram 通知", "bool", False,
             desc="启用 Telegram 单向通知推送（Token 从本地 secrets.toml 读取，与 PushDeer 并存）"),
    ParamDef("tg_secrets_path", "远程通知（PushDeer / Telegram）", "Telegram 凭据文件路径", "str", "",
             desc="留空自动查找 data/secrets.toml 或工作区 secrets.toml（支持 .toml / .json，改文件热生效）"),
    ParamDef("tg_proxy", "远程通知（PushDeer / Telegram）", "Telegram 代理地址", "str", "",
             desc="例如 http://127.0.0.1:7890；留空则使用凭据文件 proxy 或系统代理 / TUN"),
    ParamDef("tg_captcha_screenshot", "远程通知（PushDeer / Telegram）", "验证码推送附带截图", "bool", True,
             desc="检测到画像認証时截取当前页面随 Telegram 发送（截屏失败自动降级纯文本）"),
    ParamDef("captcha_repush_min", "远程通知（PushDeer / Telegram）", "验证码重复推送间隔", "int", 30, 1, 180, "分",
             desc="弹窗未消失且页面 URL 未变时，每隔多少分钟重复提醒一次"),

    # ---- 导航与周回时序（全部真接线至 Navigator & LoopModule） ----
    ParamDef("loop_jump_mode", "导航与周回时序", "周回结算跳转模式", "choice", "reload_event",
             desc="收到战斗胜利信号后，消费结算并回到锁定选人页的策略",
             choices=tuple(LOOP_JUMP_MODES)),
    ParamDef("jump_delay_min", "导航与周回时序", "第一步触发延迟下限", "int", 200, 0, 2000, "ms",
             desc="单跳 / 结算跳第一步（F5 或首跳）的最小随机等待时间"),
    ParamDef("jump_delay_max", "导航与周回时序", "第一步触发延迟上限", "int", 380, 0, 3000, "ms",
             desc="单跳 / 结算跳第一步（F5 或首跳）的最大随机等待时间"),
    ParamDef("after_result_min", "导航与周回时序", "结算200后跳回延迟下限", "int", 120, 0, 1000, "ms",
             desc="事件驱动模式收到 /result.../content/index 200 且结算响应体入账后的最小随机停顿"),
    ParamDef("after_result_max", "导航与周回时序", "结算200后跳回延迟上限", "int", 260, 0, 2000, "ms",
             desc="事件驱动模式收到 /result.../content/index 200 且结算响应体入账后的最大随机停顿"),
    ParamDef("result_wait_timeout_ms", "导航与周回时序", "等待结算200超时兜底", "int", 6000, 1000, 15000, "ms",
             desc="代理极慢时等待结算 API 200 的最长等待上限，超时后直接补跳目标页"),
    ParamDef("double_jump_min", "导航与周回时序", "固定二段跳间隔下限", "int", 777, 100, 3000, "ms",
             desc="仅传统固定二段跳模式生效：两跳之间的最小随机间隔"),
    ParamDef("double_jump_max", "导航与周回时序", "固定二段跳间隔上限", "int", 888, 100, 5000, "ms",
             desc="仅传统固定二段跳模式生效：两跳之间的最大随机间隔"),
    ParamDef("attack_win_wait_min", "导航与周回时序", "A出去后判胜等待下限", "int", 850, 100, 3000, "ms",
             desc="非 Wave 本检测到已 A 出去后，等待 WIN 信号的最小延时（未胜则 F5 刷新）"),
    ParamDef("attack_win_wait_max", "导航与周回时序", "A出去后判胜等待上限", "int", 1350, 100, 5000, "ms",
             desc="非 Wave 本检测到已 A 出去后，等待 WIN 信号的最大延时"),
    ParamDef("boss_refresh_min", "导航与周回时序", "Boss 进场刷新延迟下限", "int", 150, 0, 2000, "ms",
             desc="start.json 识别到目标 Boss 后触发刷新的最小延迟"),
    ParamDef("boss_refresh_max", "导航与周回时序", "Boss 进场刷新延迟上限", "int", 350, 0, 3000, "ms",
             desc="start.json 识别到目标 Boss 后触发刷新的最大延迟"),
    ParamDef("rescue_max_retries", "导航与周回时序", "异常弹窗重试上限", "int", 3, 1, 10, "次",
             desc="処理待機中等弹窗连续 F5 刷新重试的最大次数，耗尽后硬跳目标页"),

    # ---- 特定技能刷新 & 河道定制化刷新参数 ----
    ParamDef("skill_refresh_delay_min", "技能与定制刷新参数", "技能刷新延迟下限", "int", 50, 0, 2000, "ms",
             desc="收到技能 200 响应且无 WIN 后，触发 F5 刷新的最小随机延迟"),
    ParamDef("skill_refresh_delay_max", "技能与定制刷新参数", "技能刷新延迟上限", "int", 150, 0, 3000, "ms",
             desc="收到技能 200 响应且无 WIN 后，触发 F5 刷新的最大随机延迟"),
    ParamDef("summon_refresh_delay_min", "技能与定制刷新参数", "召唤刷新延迟下限", "int", 150, 0, 2000, "ms",
             desc="收到召唤 200 响应且无 WIN 后，触发 F5 刷新的最小随机延迟（预留召唤直前缓冲）"),
    ParamDef("summon_refresh_delay_max", "技能与定制刷新参数", "召唤刷新延迟上限", "int", 300, 0, 3000, "ms",
             desc="收到召唤 200 响应且无 WIN 后，触发 F5 刷新的最大随机延迟"),
    ParamDef("custom_retreat_delay_min", "技能与定制刷新参数", "定制撤退回河道延迟下限", "int", 150, 0, 3000, "ms",
             desc="河道定制化刷新达到目标回合/最低贡献后，跳回 #quest/assist 前的最小缓冲"),
    ParamDef("custom_retreat_delay_max", "技能与定制刷新参数", "定制撤退回河道延迟上限", "int", 350, 0, 5000, "ms",
             desc="河道定制化刷新达到目标回合/最低贡献后，跳回 #quest/assist 前的最大缓冲"),

    # ---- SuperKey 核心可调参数（全部真接线至 SuperKeyModule） ----
    ParamDef("sk_ok_delay_min", "超级按键参数", "OK 点击前延迟下限", "int", 100, 0, 2000, "ms",
             desc="选召页检测到蓝色 OK 后，首次点击前的最小延迟"),
    ParamDef("sk_ok_delay_max", "超级按键参数", "OK 点击前延迟上限", "int", 200, 0, 3000, "ms",
             desc="选召页检测到蓝色 OK 后，首次点击前的最大延迟"),
    ParamDef("sk_ok_retry_s", "超级按键参数", "OK 未跳转重试间隔", "float", 3.0, 0.0, 30.0, "s",
             desc="点完 OK 后超过此秒数仍停在选召页则自动重试（0=关闭）"),
    ParamDef("sk_phase1_min", "超级按键参数", "OK 连击次数下限", "int", 1, 1, 5, "次"),
    ParamDef("sk_phase1_max", "超级按键参数", "OK 连击次数上限", "int", 3, 1, 6, "次"),
    ParamDef("sk_phase1_interval", "超级按键参数", "OK 连击间隔", "int", 200, 20, 1000, "ms"),
    ParamDef("sk_phase1_jitter", "超级按键参数", "OK 连击抖动", "int", 25, 0, 200, "ms"),
    ParamDef("sk_phase2_interval", "超级按键参数", "READY 连点间隔", "int", 20, 5, 200, "ms"),
    ParamDef("sk_phase2_jitter", "超级按键参数", "READY 连点抖动", "int", 5, 0, 50, "ms"),
    ParamDef("sk_ready_tap_timeout", "超级按键参数", "READY 连点超时", "float", 120.0, 5.0, 300.0, "s"),
    ParamDef("sk_attack_cooldown_ms", "超级按键参数", "兜底点攻击冷却", "int", 1200, 200, 10000, "ms"),
    ParamDef("sk_full_bright", "超级按键参数", "FULL 像素亮度阈值", "int", 100, 0, 255, "",
             desc="OFF≈46~72 / ON≈118~197，0=关闭像素检测"),
    ParamDef("sk_full_cooldown_ms", "超级按键参数", "兜底点 FULL 冷却", "int", 2000, 500, 10000, "ms"),
    ParamDef("sk_bp_target", "超级按键参数", "自动补豆目标 BP", "int", 99, 5, 99, "",
             desc="从 supporter_raid 进入 extra 后 BP 低于此值即吃豆补满"),
    ParamDef("sk_bp_interval", "超级按键参数", "补豆操作间隔", "int", 700, 100, 3000, "ms"),
    ParamDef("sk_bp_jitter", "超级按键参数", "补豆操作抖动", "int", 555, 0, 1500, "ms"),
    ParamDef("sk_poll_ms", "超级按键参数", "常规探测间隔", "int", 100, 30, 1000, "ms"),

    # ---- 河道自动加入定时参数（全部真接线至 AutoJoinModule） ----
    ParamDef("aj_scan_min", "河道自动加入参数", "河道扫描间隔下限", "int", 500, 150, 3000, "ms",
             desc="在 #quest/assist 页扫描符合条件副本的最小随机间隔"),
    ParamDef("aj_scan_max", "河道自动加入参数", "河道扫描间隔上限", "int", 800, 150, 5000, "ms",
             desc="在 #quest/assist 页扫描符合条件副本的最大随机间隔"),
    ParamDef("aj_jump_delay_min", "河道自动加入参数", "进本跳转延迟下限", "int", 5, 0, 200, "ms",
             desc="发现目标副本后跳转到选人页的最小延迟"),
    ParamDef("aj_jump_delay_max", "河道自动加入参数", "进本跳转延迟上限", "int", 10, 0, 300, "ms",
             desc="发现目标副本后跳转到选人页的最大延迟"),
    ParamDef("aj_refresh_base", "河道自动加入参数", "河道刷新基础延迟", "int", 1000, 300, 5000, "ms",
             desc="列表空或有相关副本但不达标时，触发 F5 刷新的基础等待时间"),
    ParamDef("aj_refresh_random_min", "河道自动加入参数", "河道刷新随机偏移下限", "int", -300, -1000, 0, "ms",
             desc="实际刷新延迟 = 基础延迟 + 随机偏移（强制下限 200ms）"),
    ParamDef("aj_refresh_random_max", "河道自动加入参数", "河道刷新随机偏移上限", "int", 500, 0, 2000, "ms"),
    ParamDef("aj_supporter_popup_delay_min", "河道自动加入参数", "选人页弹窗处理延迟下限", "int", 150, 0, 2000, "ms",
             desc="检测到满员/已结束等弹窗后，回河道前的最小稳定延时"),
    ParamDef("aj_supporter_popup_delay_max", "河道自动加入参数", "选人页弹窗处理延迟上限", "int", 280, 0, 3000, "ms"),
    ParamDef("aj_traffic_jam_timeout_s", "河道自动加入参数", "堵车(3本上限)超时", "int", 180, 10, 600, "s",
             desc="同时参战 3 本上限弹窗出现后，等待此秒数仍未进本则自动回河道"),
    ParamDef("aj_repair_jam_delay_s", "河道自动加入参数", "堵车修车前缓冲等待", "int", 8, 0, 60, "s",
             desc="修车模式遇到 3 本上限弹窗后，先等待此秒数给后台收菜自然腾位，仍堵车再切入最早在途本修车"),
    ParamDef("aj_cycle_raid_timeout", "河道自动加入参数", "战斗页无心跳/团灭超时", "int", 120, 5, 1800, "s",
             desc="战斗页无真实活动（回合/Boss血量/角色HP均不变）或1号位HP=0持续超此时长则回河道"),
    ParamDef("aj_bp_refill_threshold", "河道自动加入参数", "河道原地补豆 BP 阈值", "int", 2, 0, 99, "",
             desc="河道自动加入开启时，#quest/assist 顶部 BP ≤ 此值即优先原地补豆（0=仅在选人页不足时触发）"),
    ParamDef("aj_win_return_delay_min", "河道自动加入参数", "战后回河道缓冲下限", "int", 350, 0, 5000, "ms",
             desc="战斗结束或落入结算页后返回河道前的最小缓冲延时（宽松缓冲避免与在途请求撞车）"),
    ParamDef("aj_win_return_delay_max", "河道自动加入参数", "战后回河道缓冲上限", "int", 750, 0, 8000, "ms",
             desc="战斗结束或落入结算页后返回河道前的最大缓冲延时"),
    ParamDef("aj_fast_refresh_wait_min", "河道自动加入参数", "速刷 A 出去判胜等待下限", "int", 500, 100, 3000, "ms",
             desc="河道速刷模式开启时，A 出去后等待 WIN/结束信号的最小延时（无结束信号即 F5 跳过动画）"),
    ParamDef("aj_fast_refresh_wait_max", "河道自动加入参数", "速刷 A 出去判胜等待上限", "int", 1000, 100, 5000, "ms",
             desc="河道速刷模式开启时，A 出去后等待 WIN/结束信号的最大延时"),
    ParamDef("aj_lockout_transition_sec", "河道自动加入参数", "直前缓冲转场抵扣", "float", 4.5, 0.0, 15.0, "s",
             desc="离场→回河道→抢本→加载→入场动画的预估自然耗时（从本回合预估直前中扣除）"),
    ParamDef("aj_lockout_allow_sec", "河道自动加入参数", "直前缓冲允许吃直前", "float", 0.5, 0.0, 10.0, "s",
             desc="允许进下一场后最多承受的残余直前秒数（越大越早回河道抢房，越小越稳）"),

    # ---- 自动收菜（后台双标签页结算）参数 ----
    ParamDef("ac_refresh_base", "自动收菜参数", "无未领取列表刷新基准", "int", 10000, 3000, 60000, "ms",
             desc="在 #quest/assist/unclaimed 无待结算副本时的基础刷新间隔"),
    ParamDef("ac_refresh_range_min", "自动收菜参数", "刷新随机偏移下限", "int", -2345, -10000, 0, "ms"),
    ParamDef("ac_refresh_range_max", "自动收菜参数", "刷新随机偏移上限", "int", 2678, 0, 15000, "ms"),
    ParamDef("ac_action_delay_min", "自动收菜参数", "进入/返回动作延迟下限", "int", 600, 100, 5000, "ms",
             desc="发现待结算副本进入或结算后返回列表前的最小随机缓冲"),
    ParamDef("ac_action_delay_max", "自动收菜参数", "进入/返回动作延迟上限", "int", 1400, 100, 8000, "ms"),

    # ---- 自动自发参数（全部真接线至 AutoHostModule & AutoJoinModule） ----
    ParamDef("ah_jam_window_min", "自动自发参数", "河道堵车统计时间窗", "int", 10, 1, 120, "分",
             desc="河道加入在该时间窗内累计达到堵车次数阈值时，自动插播 1 场自发"),
    ParamDef("ah_jam_threshold", "自动自发参数", "河道堵车触发次数", "int", 3, 1, 20, "次",
             desc="时间窗内累计出现多少次同时参战上限（堵车）弹窗后触发自动自发"),
    ParamDef("ah_supporter_timeout_s", "自动自发参数", "自发选召页进本超时", "int", 35, 10, 180, "s",
             desc="跳转到自发选召页后超过此秒数仍未进本则重试或暂停告警"),
    ParamDef("ah_battle_stale_timeout_s", "自动自发参数", "自发战斗兜底超时", "int", 900, 60, 7200, "s",
             desc="自发进入战斗后超过此秒数仍无结束信号则判定异常结束并继续下一场"),
    ParamDef("ah_between_delay_min", "自动自发参数", "连发场间缓冲下限", "int", 800, 100, 10000, "ms",
             desc="上一场自发结算完成后跳转下一场自发前的最小随机停顿"),
    ParamDef("ah_between_delay_max", "自动自发参数", "连发场间缓冲上限", "int", 1600, 100, 15000, "ms",
             desc="上一场自发结算完成后跳转下一场自发前的最大随机停顿"),

    # ---- 圣遗物强化参数 ----
    ParamDef("artifact_target_skill", "圣遗物强化参数", "目标词条序号", "int", 4, 1, 4, "",
             desc="要冲级的圣遗物词条编号（1~4，默认第 4 词条）"),
    ParamDef("artifact_target_level", "圣遗物强化参数", "目标词条等级", "int", 5, 2, 5, "Lv",
             desc="目标词条达到此等级后自动停机报喜（默认 Lv 5）"),
    ParamDef("artifact_strategy", "圣遗物强化参数", "强化分段策略", "choice", "two_stage",
             desc="控制每次强化跨越的等级阶梯（默认两段式 1→3→5 兼顾杯子与重置石）",
             choices=tuple(ARTIFACT_STRATEGIES)),
    ParamDef("artifact_min_cups", "圣遗物强化参数", "武器杯保留下限", "int", 50, 0, 999999, "个",
             desc="强化后武器强化杯余额低于此值时自动停止"),
    ParamDef("artifact_min_reset_treasure", "圣遗物强化参数", "重置素材保留下限", "int", 50, 0, 999999, "个",
             desc="重置后所需素材余额低于此值时自动取消并停止"),
    ParamDef("artifact_action_delay_min", "圣遗物强化参数", "操作步进延迟下限", "int", 350, 150, 3000, "ms",
             desc="每次强化/点击/重置步骤之间的最小随机缓冲"),
    ParamDef("artifact_action_delay_max", "圣遗物强化参数", "操作步进延迟上限", "int", 650, 200, 5000, "ms",
             desc="每次强化/点击/重置步骤之间的最大随机缓冲"),

    # ---- 高难战斗全量录制参数 ----
    ParamDef("br_reload_delay_min", "高难战斗录制", "拿完数据后 F5 延迟下限", "int", 80, 0, 2000, "ms",
             desc="收到 normal_attack_result 等完整回包并写盘后，自动触发 F5 刷新的最小随机延迟"),
    ParamDef("br_reload_delay_max", "高难战斗录制", "拿完数据后 F5 延迟上限", "int", 180, 0, 3000, "ms",
             desc="收到 normal_attack_result 等完整回包并写盘后，自动触发 F5 刷新的最大随机延迟"),

    # ---- 手机 SkyLeap 公网/局域网 HTTPS 录像同步 ----
    ParamDef("mobile_sync_enabled", "手机 SkyLeap 同步", "启用手机录像接收服务", "bool", True,
             desc="自动在后台监听 HTTPS 端口，接收手机端 SkyLeap 上传的高难录像并生成战报与回测"),
    ParamDef("mobile_sync_bind", "手机 SkyLeap 同步", "监听地址", "str", "0.0.0.0",
             desc="0.0.0.0 允许局域网与路由器公网转发访问；仅本机调试可填 127.0.0.1"),
    ParamDef("mobile_sync_port", "手机 SkyLeap 同步", "监听端口", "int", 8098, 1024, 65535, "",
             desc="默认 8098（避开 VideoDL 的 8099）；路由器做公网端口转发（如 44498->8098）即可外网直传"),
    ParamDef("mobile_sync_token", "手机 SkyLeap 同步", "独立鉴权 Token", "str", "",
             desc="留空则自动复用工作区 config.toml 中与 VideoDL 一致的账号密码（支持 Token 或 账号:密码）"),
    ParamDef("mobile_sync_tls_cert", "手机 SkyLeap 同步", "TLS 证书路径", "str", "",
             desc="留空自动使用工作区 certs/fullchain.pem（cezearu.top）"),
    ParamDef("mobile_sync_tls_key", "手机 SkyLeap 同步", "TLS 私钥路径", "str", "",
             desc="留空自动使用工作区 certs/privkey.pem"),
]

PARAM_MAP: dict[str, ParamDef] = {p.key: p for p in PARAM_DEFS}

EXTRA_DEFAULTS: dict[str, Any] = {
    "floating_visible": True,
    "floating_x": 30,
    "floating_y": 150,
    "hub_geometry": "820x600",
    "hub_compact_mode": False,
    "hub_normal_width": 880,
    "raid_catalog_multi_open": True,
    # 周回助手
    "loop_enabled": False,
    "loop_target_url": "",
    "loop_target_meta": {},
    "loop_cycle_enabled": True,
    "loop_cycle_raid_timeout": 180,
    "loop_cycle_result_timeout": 60,
    "loop_cycle_supporter_timeout": 60,
    # 全局进场 Boss 刷新
    "boss_refresh_enabled": False,
    "boss_refresh_list": list(DEFAULT_BOSS_LIST),
    # 特定技能刷新（周回助手默认生效，可开关同步用于河道；含固定长动画快捷开关）
    "skill_refresh_enabled": False,
    "skill_refresh_in_autojoin": False,
    "skill_refresh_fc_enabled": False,
    "skill_refresh_zosimos_enabled": False,
    "skill_refresh_chatra_s1_enabled": True,
    "skill_refresh_list": [],
    # 河道加入（Phase 3）
    "autojoin_enabled": False,
    "autojoin_visible": True,
    "autojoin_auto_return": True,
    "autojoin_fast_refresh": False,
    "autojoin_repair_mode": False,
    "aj_lockout_buffer_enabled": True,
    "autojoin_raid_configs": [dict(x) for x in DEFAULT_AJ_RAIDS],
    "autojoin_slot_refresh": {"slot1": False, "slot2": False, "slot3": False, "slot4": False},
    # SuperKey 定时停止 & 自动胜利信（独立开关，无需按 F8/F9/F10 启动 SuperKey）
    "sk_timer_enabled": False,
    "sk_timer_minutes": 10,
    "sk_auto_cheer": False,
    # 自动收菜（后台双标签页结算）
    "autocollect_enabled": False,
    # 自动自发（每日自发清单 + 河道堵车联动 + 自动放野）
    "autohost_items": [],
    "autohost_skill_refresh_enabled": False,
    "autohost_inherit_sk_timer": False,
    "autohost_jam_trigger_enabled": False,
    # 肝度统计 & 出货通知（双标签页汇总，Windows 通知 + PushDeer + Telegram）
    "drop_notify_win_enabled": True,
    "drop_notify_pushdeer_enabled": False,
    "drop_notify_tg_enabled": True,
    "drop_watch_items": [],
    "drop_pinned_items": [],
    # 圣遗物强化通知开关与按 ID 绑定的累计消耗缓存
    "artifact_notify_win": True,
    "artifact_notify_pushdeer": False,
    "artifact_stats_cache": {},
    # 高难战斗全量录制（默认仅针对天元 / 极法）
    "br_enabled": False,
    "br_target_tengen": True,
    "br_target_faa0": True,
    "br_record_all_raids": False,
    "br_auto_reload_after_attack": True,
    "br_auto_reload_after_skill": False,
    "br_capture_ws": True,
    # 天元 Phase 3 全自动执行器
    "tengen_anchor_deck_id": "",
    "tengen_anchor_deck_name": "",
    "tengen_anchor_signature": {},
    "tengen_auto_backup_40": False,
    "tengen_auto_fast_queue": True,
    "tengen_auto_notify_pause": True,
    "tengen_practice_loop": False,
}


class ConfigStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._data: dict[str, Any] = {}
        self._listeners: list[Callable[[str, Any], None]] = []
        self.last_load_warning: str = ""
        self._load_defaults()
        self.load()

    def _load_defaults(self) -> None:
        self._data = {p.key: p.default for p in PARAM_DEFS}
        for k, v in EXTRA_DEFAULTS.items():
            if isinstance(v, list):
                self._data[k] = [dict(x) if isinstance(x, dict) else x for x in v]
            elif isinstance(v, dict):
                self._data[k] = dict(v)
            else:
                self._data[k] = v

    def load(self) -> None:
        with self._lock:
            self.last_load_warning = ""
            if not self.path.exists():
                self.save()
                return
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    raise ValueError(f"配置文件顶层应为 JSON 对象，实际为 {type(raw).__name__}")
                for k, v in raw.items():
                    self._data[k] = self._coerce(k, v)
                if self._data.get("autojoin_repair_mode") and self._data.get("autohost_jam_trigger_enabled"):
                    self._data["autojoin_repair_mode"] = False
            except Exception as exc:  # noqa: BLE001
                bak = backup_corrupt_file(self.path)
                bak_note = f"，原文件已备份至 {bak.name}" if bak is not None else ""
                self.last_load_warning = f"配置文件 {self.path.name} 解析失败，已回退默认配置{bak_note}: {exc}"
                self._load_defaults()

    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps(self._data, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(tmp, self.path)

    def _coerce(self, key: str, value: Any) -> Any:
        p = PARAM_MAP.get(key)
        if p is None:
            if key == "boss_refresh_list":
                if isinstance(value, list):
                    return [str(x).strip() for x in value if str(x).strip()]
                return list(DEFAULT_BOSS_LIST)
            if key == "skill_refresh_list":
                if isinstance(value, list):
                    out = []
                    seen: set[tuple[str, str]] = set()
                    mc_slot_ids = {"8000", "8001", "8002"}
                    for item in value:
                        if not isinstance(item, dict):
                            continue
                        aid = str(item.get("ability_id") or "").strip()
                        if not aid:
                            continue
                        icon_id = str(item.get("icon_id") or "").strip()
                        name = str(item.get("name") or "").strip()
                        dedup_key = (aid, icon_id or name) if aid in mc_slot_ids else (aid, "")
                        if dedup_key in seen:
                            continue
                        seen.add(dedup_key)
                        note = str(item.get("note") or "").strip() or name or aid
                        out.append({
                            "ability_id": aid,
                            "icon_id": icon_id,
                            "name": name,
                            "note": note,
                            "enabled": bool(item.get("enabled", True)),
                        })
                    return out
                return []
            if key == "autojoin_raid_configs":
                if isinstance(value, list):
                    out = []
                    for item in value:
                        if not isinstance(item, dict):
                            continue
                        nm = str(item.get("name", "")).strip()
                        if not nm:
                            continue
                        hp_min = max(0, min(100, int(item.get("hpMin", 0) or 0)))
                        raw_max = int(item.get("hpMax", 100) or 100)
                        # 自动兼容旧版严格不等式留下的 101 上限
                        hp_max = 100 if raw_max >= 100 else max(0, raw_max)
                        max_p = max(1, min(30, int(item.get("maxPlayers", 30) or 30)))
                        try:
                            sk_cnt = max(0, min(50, int(float(item.get("skillRefreshCount", 0) or 0))))
                        except (TypeError, ValueError):
                            sk_cnt = 0
                        try:
                            ret_turns = max(0, min(99, int(float(item.get("retreatTurns", 0) or 0))))
                        except (TypeError, ValueError):
                            ret_turns = 0
                        try:
                            min_honor = max(0, min(999_999_999, int(round(float(item.get("minHonor", 0) or 0)))))
                        except (TypeError, ValueError):
                            min_honor = 0
                        out.append({
                            "name": nm,
                            "hpMin": hp_min,
                            "hpMax": hp_max,
                            "maxPlayers": max_p,
                            "enabled": bool(item.get("enabled", True)),
                            "questId": str(item.get("questId") or "").strip(),
                            "summonRefresh": bool(item.get("summonRefresh", False)),
                            "skillRefreshCount": sk_cnt,
                            "retreatTurns": ret_turns,
                            "minHonor": min_honor,
                        })
                    return out
                return [dict(x) for x in DEFAULT_AJ_RAIDS]
            if key == "autohost_items":
                if isinstance(value, list):
                    out = []
                    seen_qids: set[str] = set()
                    for item in value:
                        if not isinstance(item, dict):
                            continue
                        qid = str(item.get("questId") or item.get("quest_id") or "").strip()
                        if not qid or qid in seen_qids:
                            continue
                        seen_qids.add(qid)
                        try:
                            target_cnt = max(1, int(float(item.get("targetCount", 1) or 1)))
                        except (TypeError, ValueError):
                            target_cnt = 1
                        unlimited = bool(item.get("unlimited", False))
                        sk_mode = str(item.get("skMode") or "full").strip().lower()
                        if sk_mode not in ("full", "attack"):
                            sk_mode = "full"
                        try:
                            b_turn = max(0, min(99, int(float(item.get("backupTurn", 0) or 0))))
                        except (TypeError, ValueError):
                            b_turn = 0
                        try:
                            b_honor = max(0, min(999_999_999, int(round(float(item.get("backupHonor", 0) or 0)))))
                        except (TypeError, ValueError):
                            b_honor = 0
                        out.append({
                            "questId": qid,
                            "name": str(item.get("name") or "").strip(),
                            "enabled": bool(item.get("enabled", True)),
                            "targetCount": target_cnt,
                            "unlimited": unlimited,
                            "skMode": sk_mode,
                            "autoBackup": bool(item.get("autoBackup", False)),
                            "backupTurn": b_turn,
                            "backupHonor": b_honor,
                            "hostUrl": str(item.get("hostUrl") or "").strip(),
                        })
                    return out
                return []
            if key == "autojoin_slot_refresh":
                base = {"slot1": False, "slot2": False, "slot3": False, "slot4": False}
                if isinstance(value, dict):
                    for sk in base:
                        base[sk] = bool(value.get(sk, False))
                return base
            if key in ("loop_cycle_raid_timeout", "loop_cycle_result_timeout", "loop_cycle_supporter_timeout"):
                try:
                    return max(10, min(1800, int(float(value))))
                except (TypeError, ValueError):
                    return EXTRA_DEFAULTS[key]
            if key == "sk_timer_minutes":
                try:
                    return max(1, min(360, int(float(value))))
                except (TypeError, ValueError):
                    return EXTRA_DEFAULTS[key]
            return value
        try:
            if p.kind == "bool":
                if isinstance(value, str):
                    return value.lower() in ("1", "true", "yes", "on")
                return bool(value)
            if p.kind == "int":
                v = int(float(value))
                if p.min_val is not None:
                    v = max(int(p.min_val), v)
                if p.max_val is not None:
                    v = min(int(p.max_val), v)
                return v
            if p.kind == "float":
                v = float(value)
                if p.min_val is not None:
                    v = max(float(p.min_val), v)
                if p.max_val is not None:
                    v = min(float(p.max_val), v)
                return v
            if p.kind == "choice":
                s = str(value or "")
                valid = {k for k, _ in p.choices}
                return s if s in valid else p.default
            if p.kind == "str":
                return "" if value is None else str(value)
        except (TypeError, ValueError):
            return p.default
        return value

    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            val = self._data.get(key, default)
            if isinstance(val, list):
                return [dict(x) if isinstance(x, dict) else x for x in val]
            if isinstance(val, dict):
                return dict(val)
            return val

    def set(self, key: str, value: Any, *, persist: bool = True) -> Any:
        extra_notifies: list[tuple[str, Any]] = []
        with self._lock:
            val = self._coerce(key, value)
            old = self._data.get(key)
            if isinstance(val, list):
                self._data[key] = [dict(x) if isinstance(x, dict) else x for x in val]
            elif isinstance(val, dict):
                self._data[key] = dict(val)
            else:
                self._data[key] = val
            # 严格互斥：河道修车模式 <-> 堵车自动自发插播
            if key == "autojoin_repair_mode" and bool(val) and bool(self._data.get("autohost_jam_trigger_enabled", False)):
                self._data["autohost_jam_trigger_enabled"] = False
                extra_notifies.append(("autohost_jam_trigger_enabled", False))
            elif key == "autohost_jam_trigger_enabled" and bool(val) and bool(self._data.get("autojoin_repair_mode", False)):
                self._data["autojoin_repair_mode"] = False
                extra_notifies.append(("autojoin_repair_mode", False))
            if persist:
                self.save()
            listeners = list(self._listeners)
        if val != old:
            for fn in listeners:
                try:
                    fn(key, val)
                except Exception:  # noqa: BLE001
                    pass
        for ek, ev in extra_notifies:
            for fn in listeners:
                try:
                    fn(ek, ev)
                except Exception:  # noqa: BLE001
                    pass
        return val

    def subscribe(self, fn: Callable[[str, Any], None]) -> None:
        with self._lock:
            if fn not in self._listeners:
                self._listeners.append(fn)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._data)
