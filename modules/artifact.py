"""圣遗物自动强化模块（ArtifactEnhanceModule）— 独立标签页纯 CDP 自动冲词条（零 DOM 注入）。

设计特性：
  1. 独立 CDP 会话（GbfSession role="artifact"），与主战会话及自动收菜会话严格隔离，互不抢页；
  2. 支持自定义目标词条（1~4，默认第 4 词条）、目标等级（默认 Lv 5）与分段策略（默认 1→3→5 两段式）；
  3. 数学提前剪枝：只要 目标词条当前Lv + 剩余可强化次数 < 目标Lv，立即判定无望并触发重置，绝不浪费武器杯；
  4. 自动处理全流程细节：
     - 视口自适应：目标按钮在视口外或被底部快捷栏遮挡时，自动发 CDP mouseWheel 滚入安全区；
     - 下拉框主动切档：通过纯 CDP 焦点 + ArrowUp/ArrowDown + Tab 精准选档，并校验预览面板与目标档位一致；
     - 动画/弹窗收口：自动点击跳过 .prt-cjs-container.show 强化动画，等待 Lvリセット完了 按钮无遮挡后点击关闭；
     - 双重安全线：锁定初始圣遗物 ID（切页即停）、武器杯/重置素材保留下限、验证码最高优先级停机；
  5. 达标或素材不足时发送 Windows 系统通知（可选叠加 PushDeer 推送）。
"""

from __future__ import annotations

import http.client
import json
import random
import re
import threading
import time
from typing import Any, Callable

from core.captcha import CaptchaGuard
from core.cdp import CdpError, list_targets
from core.config import ConfigStore
from core.logger import LogBus
from core.session import GbfSession

__all__ = [
    "ArtifactEnhanceModule",
    "DETECT_ARTIFACT_JS",
    "decide_artifact_action",
    "find_option_index_for_target_lv",
    "next_checkpoint_lv",
    "parse_artifact_id",
    "parse_int_from_text",
    "parse_preview_cup_remaining",
    "parse_reset_treasure_counts",
    "select_artifact_target",
]

_ARTIFACT_DETAIL_HASH = "#artifact/detail/"
_ARTIFACT_ID_RE = re.compile(r"#artifact/detail/(\d+)")
_INT_RE = re.compile(r"(\d+)")
_OPT_TARGET_LV_RE = re.compile(r"(?:→|->)\s*(\d+)\s*$")
_ARROW_PAIR_RE = re.compile(r"(\d+)\s*(?:→|->)\s*(\d+)")

# 圣遗物强化页只读 DOM 探测（零注入、零状态修改）
DETECT_ARTIFACT_JS = r"""
(() => {
  const hash = location.hash || '';
  const href = location.href || '';
  const vis = el => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    return r.width > 2 && r.height > 2
      && cs.display !== 'none'
      && cs.visibility !== 'hidden'
      && parseFloat(cs.opacity || '1') > 0.05;
  };

  const footer = document.querySelector('.prt-treasure-footer, .cnt-global-footer');
  const footerTop = footer && vis(footer) ? footer.getBoundingClientRect().top : innerHeight;
  const safeTop = 44;
  const safeBottom = Math.max(safeTop + 60, Math.min(innerHeight - 10, footerTop - 6));

  const boxOf = el => {
    if (!el || !vis(el)) return null;
    const r = el.getBoundingClientRect();
    const cx = r.left + r.width / 2;
    const cy = r.top + r.height / 2;
    const inView = cx >= 0 && cx <= innerWidth && cy >= 0 && cy <= innerHeight;
    const topEl = inView ? document.elementFromPoint(cx, cy) : null;
    const unobstructed = !!(topEl && (topEl === el || el.contains(topEl) || topEl.contains(el)));
    return {
      x: Math.round(r.left),
      y: Math.round(r.top),
      w: Math.round(r.width),
      h: Math.round(r.height),
      inSafeView: r.top >= safeTop && r.bottom <= safeBottom,
      unobstructed,
    };
  };

  const nameEl = document.querySelector('.prt-artifact-status-name');
  const lvEl = document.querySelector('.prt-artifact-status-level');
  const lvText = lvEl ? (lvEl.textContent || '').trim() : '';
  const lvMatch = lvText.match(/\d+/);
  const level = lvMatch ? parseInt(lvMatch[0], 10) : 0;

  const skills = Array.from(document.querySelectorAll('ul.artifact-skill-list .prt-artifact-skill-item')).map((el, i) => {
    const sLvTxt = (el.querySelector('.artifact-skill-level')?.textContent || '').trim();
    const m = sLvTxt.match(/\d+/);
    const eff = (el.querySelector('.artifact-skill-effect')?.textContent || '').replace(/\s+/g, ' ').trim();
    return {
      idx: i + 1,
      lv: m ? parseInt(m[0], 10) : 0,
      text: eff,
    };
  });

  const cjsEl = document.querySelector('.prt-cjs-container.show');
  let cjs = null;
  if (cjsEl && vis(cjsEl)) {
    const r = cjsEl.getBoundingClientRect();
    const top = Math.max(safeTop + 30, Math.round(r.top) + 30);
    const bot = Math.min(safeBottom - 30, Math.round(r.bottom) - 30);
    if (bot > top + 20) {
      cjs = {
        x: Math.max(10, Math.round(r.left) + 20),
        y: top,
        w: Math.max(40, Math.round(r.width) - 40),
        h: bot - top,
      };
    } else {
      cjs = { x: Math.round(innerWidth * 0.25), y: Math.round(innerHeight * 0.3), w: Math.round(innerWidth * 0.5), h: Math.round(innerHeight * 0.3) };
    }
  }

  const tabEnhEl = document.querySelector('li.btn-tabs.tab-enhance');
  const tabItemEl = document.querySelector('li.btn-tab-item.prt-tabs.item');
  const cupEl = document.querySelector('li.btn-frame-list-item[data-kind="75"][data-id="1"]');
  const selEl = document.querySelector('select.prt-set-num.level-select');
  const useMatEl = document.querySelector('.btn-use-material');
  const selMatEl = document.querySelector('.btn-select-material');
  const contEl = document.querySelector('.btn-continue-enhance');
  const resetEl = document.querySelector('.btn-reset-button');

  let selectInfo = null;
  if (selEl && vis(selEl)) {
    const container = selEl.parentElement && selEl.parentElement.parentElement && selEl.parentElement.parentElement.parentElement
      ? selEl.parentElement.parentElement.parentElement
      : selEl.parentElement;
    selectInfo = {
      val: selEl.value,
      idx: selEl.selectedIndex,
      options: Array.from(selEl.options).map(o => ({ v: o.value, t: (o.textContent || '').trim() })),
      previewText: container ? (container.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 220) : '',
      box: boxOf(selEl),
    };
  }

  let captcha = false;
  const popups = [];
  for (const root of document.querySelectorAll('.pop-usual.pop-show, .popup-view-root .pop-show')) {
    if (!vis(root)) continue;
    const header = (root.querySelector('.prt-popup-header')?.textContent || '').trim();
    const body = (root.querySelector('.prt-popup-body')?.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 280);
    if (header.indexOf('画像認証') !== -1 || body.indexOf('画像認証') !== -1) {
      captcha = true;
    }
    const chkEl = root.querySelector('.btn-confirm-check');
    const okEl = root.querySelector('.btn-usual-ok');
    const cancelEl = root.querySelector('.btn-usual-cancel');
    const closeEl = root.querySelector('.btn-usual-close');
    popups.push({
      header,
      body,
      check: chkEl && vis(chkEl) ? { selected: chkEl.classList.contains('selected'), box: boxOf(chkEl) } : null,
      ok: okEl && vis(okEl) ? { disabled: okEl.classList.contains('disable') || okEl.classList.contains('btn-disable'), box: boxOf(okEl) } : null,
      cancel: cancelEl && vis(cancelEl) ? { box: boxOf(cancelEl) } : null,
      close: closeEl && vis(closeEl) ? { box: boxOf(closeEl) } : null,
    });
  }

  return JSON.stringify({
    hash,
    href,
    vw: innerWidth,
    vh: innerHeight,
    safeTop,
    safeBottom: Math.round(safeBottom),
    name: nameEl ? (nameEl.textContent || '').trim() : '',
    level,
    skills,
    cjs,
    captcha,
    tabEnhance: tabEnhEl && vis(tabEnhEl) ? { active: tabEnhEl.classList.contains('active'), box: boxOf(tabEnhEl) } : null,
    tabItem: tabItemEl && vis(tabItemEl) ? { active: tabItemEl.classList.contains('active'), box: boxOf(tabItemEl) } : null,
    cup: cupEl && vis(cupEl) ? { text: (cupEl.textContent || '').trim(), box: boxOf(cupEl) } : null,
    select: selectInfo,
    useMat: useMatEl && vis(useMatEl) ? { disabled: useMatEl.classList.contains('disable') || useMatEl.classList.contains('btn-disable'), box: boxOf(useMatEl) } : null,
    selMat: selMatEl && vis(selMatEl) ? { box: boxOf(selMatEl) } : null,
    continueBtn: contEl && vis(contEl) ? { box: boxOf(contEl) } : null,
    resetBtn: resetEl && vis(resetEl) ? { disabled: resetEl.classList.contains('disable') || resetEl.classList.contains('btn-disable'), box: boxOf(resetEl) } : null,
    popups,
  });
})()
"""


# ==============================================================================
# 纯函数决策与解析（便于完整单元测试）
# ==============================================================================


def parse_artifact_id(hash_or_url: str) -> str:
    m = _ARTIFACT_ID_RE.search(str(hash_or_url or ""))
    return m.group(1) if m else ""


def parse_int_from_text(text: str) -> int:
    m = _INT_RE.search(str(text or "").replace(",", ""))
    return int(m.group(1)) if m else 0


def parse_reset_treasure_counts(popup_body: str) -> tuple[int, int] | None:
    """从图5弹窗正文解析重置素材变动，例如 'トレジャーの所持数 9950 →9945' -> (9950, 9945)。"""
    cleaned = str(popup_body or "").replace(",", "")
    m = _ARROW_PAIR_RE.search(cleaned)
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


def parse_preview_cup_remaining(preview_text: str) -> tuple[int, int] | None:
    """从强化预览区解析 '所持数 121148 → 121139' -> (121148, 121139)。"""
    cleaned = str(preview_text or "").replace(",", "")
    m = re.search(r"所持数\s*(\d+)\s*(?:→|->)\s*(\d+)", cleaned)
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


def next_checkpoint_lv(cur_lv: int, strategy: str) -> int:
    """根据当前等级与分段策略，返回本轮应强化到的目标等级。"""
    lv = max(1, min(5, int(cur_lv)))
    if lv >= 5:
        return 5
    if strategy == "step_by_step":
        return min(5, lv + 1)
    if strategy == "one_shot":
        return 5
    # 默认 two_stage: 1 -> 3 -> 5
    return 3 if lv < 3 else 5


def decide_artifact_action(
    cur_lv: int,
    target_skill_lv: int,
    target_lv: int = 5,
    strategy: str = "two_stage",
) -> tuple[str, int]:
    """核心决策函数：返回 (action, next_lv)。

    action ∈ {"done", "reset", "enhance"}：
      - "done"    : 目标词条已达到 target_lv，立即停止报喜
      - "reset"   : 剩余可强化次数已不可能让目标词条达到 target_lv（或已满 Lv5 未达标），需要重置
      - "enhance" : 仍有希望，继续强化到 next_lv
    """
    t_lv = max(2, min(5, int(target_lv)))
    c_lv = max(1, min(5, int(cur_lv)))
    s_lv = max(1, min(5, int(target_skill_lv)))

    if s_lv >= t_lv:
        return "done", c_lv

    remaining_ups = max(0, 5 - c_lv)
    if s_lv + remaining_ups < t_lv or c_lv >= 5:
        return "reset", 1

    max_needed_lv = min(5, c_lv + (t_lv - s_lv))
    return "enhance", min(next_checkpoint_lv(c_lv, strategy), max_needed_lv)


def find_option_index_for_target_lv(
    options: list[dict[str, Any]],
    next_lv: int,
) -> tuple[int, int] | None:
    """在 select.options 中查找目标等级对应的 (index, cups_needed)。"""
    for idx, opt in enumerate(options or []):
        t = str(opt.get("t", "") or "")
        m = _OPT_TARGET_LV_RE.search(t)
        if m and int(m.group(1)) == int(next_lv):
            cups = parse_int_from_text(str(opt.get("v", "") or ""))
            return idx, cups
    return None


def select_artifact_target(
    targets: list[dict],
    *,
    excluded_ids: set[str] | None = None,
) -> dict | None:
    """从 Chrome 打开的 GBF 页面中匹配 #artifact/detail/ 标签页。"""
    excluded = excluded_ids or set()
    for t in targets:
        tid = str(t.get("id", ""))
        if tid in excluded:
            continue
        if _ARTIFACT_DETAIL_HASH in str(t.get("url", "")):
            return t
    return None


# ==============================================================================
# 主模块：ArtifactEnhanceModule
# ==============================================================================


class ArtifactEnhanceModule:
    def __init__(
        self,
        main_session: GbfSession,
        config: ConfigStore,
        logger: LogBus,
        captcha: CaptchaGuard,
        *,
        get_excluded_target_ids: Callable[[], set[str]] | None = None,
    ) -> None:
        self.main_session = main_session
        self.config = config
        self.log = logger
        self.captcha = captcha
        self._get_excluded_ids = get_excluded_target_ids
        self._win_notifier: Callable[[str, str], None] | None = None

        self.session = GbfSession(
            config,
            logger,
            role="artifact",
            log_module="Artifact",
            target_selector=self._select_target,
        )

        self._lock = threading.Lock()
        self._thread_running = False
        self._thread: threading.Thread | None = None

        # 运行态与实时预览快照（供 GUI 渲染）
        self._enhancing = False
        self._locked_artifact_id: str = ""
        self._bound = False
        self.status_text: str = "未绑定圣遗物标签页"
        self.artifact_id: str = ""
        self.artifact_name: str = ""
        self.artifact_level: int = 0
        self.cup_count: int = -1
        self.reset_treasure_count: int = -1
        self.skills: list[dict[str, Any]] = []
        self.last_hash: str = ""
        cached_stats = self.config.get("artifact_stats_cache", {}) or {}
        if isinstance(cached_stats, dict) and str(cached_stats.get("artifact_id") or "").strip():
            self._stats_artifact_id: str = str(cached_stats.get("artifact_id") or "").strip()
            self._stats_completed: bool = bool(cached_stats.get("completed", False))
            self.stats: dict[str, int] = {
                "enhances": int(cached_stats.get("enhances", 0) or 0),
                "resets": int(cached_stats.get("resets", 0) or 0),
                "cups_used": int(cached_stats.get("cups_used", 0) or 0),
                "treasure_used": int(cached_stats.get("treasure_used", 0) or 0),
            }
        else:
            self._stats_artifact_id = ""
            self._stats_completed = False
            self.stats = {
                "enhances": 0,
                "resets": 0,
                "cups_used": 0,
                "treasure_used": 0,
            }

        self._eval_fails = 0
        self._last_err_log = 0.0
        self._last_preview_at = 0.0
        self._stalled_ticks = 0
        self._pending_enhance: dict[str, Any] | None = None

        self.config.subscribe(self._on_config_changed)

    # ---------------- properties ----------------

    @property
    def enhancing(self) -> bool:
        return self._enhancing

    @property
    def connected(self) -> bool:
        return self.session.connected

    @property
    def target_id(self) -> str:
        return self.session.target_id or self.session.pinned_target_id

    @property
    def bound(self) -> bool:
        return self._bound

    def set_win_notifier(self, fn: Callable[[str, str], None] | None) -> None:
        self._win_notifier = fn

    def _select_target(self, targets: list[dict]) -> dict | None:
        if not self._bound:
            return None
        excluded = self._get_excluded_ids() if self._get_excluded_ids else set()
        return select_artifact_target(targets, excluded_ids=excluded)

    def _on_config_changed(self, key: str, value: Any) -> None:
        if key in ("cdp_endpoint", "url_match"):
            self.stop_enhance("CDP 配置变更")
            self.session.close()

    # ---------------- lifecycle ----------------

    def start(self) -> None:
        if self._thread_running:
            return
        self._thread_running = True
        self._thread = threading.Thread(target=self._loop, name="artifact-loop", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._enhancing = False
        self._thread_running = False
        self.session.close()

    # ---------------- bind / unbind / start / stop ----------------

    def bind_artifact_tab(self) -> tuple[bool, str]:
        """扫描 Chrome 标签页并绑定至当前打开的 #artifact/detail/ 页面。"""
        endpoint = str(self.config.get("cdp_endpoint", "http://127.0.0.1:9222"))
        url_match = str(self.config.get("url_match", "granbluefantasy"))
        try:
            targets = list_targets(endpoint, url_match, timeout=3.0)
        except (CdpError, OSError) as exc:
            msg = f"无法连接 Chrome ({endpoint}): {exc}"
            self.status_text = "连接 Chrome 失败"
            return False, msg

        excluded = self._get_excluded_ids() if self._get_excluded_ids else set()
        # 仅排除自动收菜页；若主会话恰好停在圣遗物页则礼貌让出
        t = select_artifact_target(targets, excluded_ids=excluded)
        if not t:
            msg = "未找到打开的圣遗物强化页（#artifact/detail/…），请先在独立标签页中点进目标圣遗物"
            self.status_text = "未找到圣遗物标签页"
            return False, msg

        tid = str(t.get("id", ""))
        self.stop_enhance("重新绑定标签页")

        # 若主会话恰好绑在这个 tab 上，断开主会话让其去连其它战斗页
        if self.main_session.target_id == tid:
            self.main_session.close()

        self.session.close()
        self._bound = True
        self.session.pin_target(tid)
        try:
            self.session.ensure_connected()
            state = self._probe()
            if state:
                self._update_preview(state)
            self.status_text = f"已绑定：{self.artifact_name or '圣遗物'} Lv {self.artifact_level}"
            self.log.info(
                "Artifact",
                f"已绑定圣遗物标签页 ({tid[:10]}…)：{self.artifact_name} #{self.artifact_id} Lv {self.artifact_level}",
            )
            return True, f"已绑定：{self.artifact_name} (#{self.artifact_id})"
        except Exception as exc:  # noqa: BLE001
            self.status_text = f"绑定失败：{exc}"
            return False, f"绑定失败：{exc}"

    def unbind_tab(self) -> None:
        self.stop_enhance("解除绑定")
        self._bound = False
        self.session.pin_target("")
        self.session.close()
        self.artifact_id = ""
        self.artifact_name = ""
        self.artifact_level = 0
        self.cup_count = -1
        self.skills = []
        self.last_hash = ""
        self.status_text = "未绑定圣遗物标签页"
        self.log.info("Artifact", "已解除圣遗物标签页绑定")

    def refresh_preview(self) -> tuple[bool, str]:
        """手动立即刷新一次当前绑定圣遗物的词条与杯子余量。"""
        if not self._bound:
            return self.bind_artifact_tab()
        try:
            self.session.ensure_connected()
            state = self._probe()
            if state:
                self._update_preview(state)
                return True, f"已刷新：{self.artifact_name} Lv {self.artifact_level}"
            return False, "读取页面状态失败"
        except Exception as exc:  # noqa: BLE001
            return False, f"刷新失败：{exc}"

    def start_enhance(self) -> tuple[bool, str]:
        """启动自动强化循环。"""
        if self._enhancing:
            return True, "圣遗物强化已在运行中"

        if self.captcha.is_active:
            return False, "当前处于验证码冻结状态，请先完成画像認証"

        if not self._bound or not self.session.connected:
            ok, msg = self.bind_artifact_tab()
            if not ok:
                return False, msg

        try:
            state = self._probe()
        except Exception as exc:  # noqa: BLE001
            return False, f"无法读取圣遗物页：{exc}"

        if not state:
            return False, "圣遗物页面状态为空"

        self._update_preview(state)
        aid = parse_artifact_id(state.get("hash", ""))
        if not aid:
            return False, "绑定标签页当前不在 #artifact/detail/ 页面"

        t_skill = int(self.config.get("artifact_target_skill", 4))
        t_lv = int(self.config.get("artifact_target_level", 5))
        strategy = str(self.config.get("artifact_strategy", "two_stage"))

        skills = state.get("skills") or []
        if len(skills) < t_skill:
            return False, f"当前页面仅识别到 {len(skills)} 条词条，无法锁定第 {t_skill} 词条"

        cur_sk_lv = int(skills[t_skill - 1].get("lv", 1))
        if cur_sk_lv >= t_lv:
            msg = f"第 {t_skill} 词条当前已是 Lv {cur_sk_lv}（已达目标 Lv {t_lv}），无需强化"
            self.status_text = msg
            return False, msg

        with self._lock:
            self._locked_artifact_id = aid
            if aid != self._stats_artifact_id or self._stats_completed:
                self._stats_artifact_id = aid
                self._stats_completed = False
                self.stats = {"enhances": 0, "resets": 0, "cups_used": 0, "treasure_used": 0}
                self._persist_stats()
            self._stalled_ticks = 0
            self._pending_enhance = None
            self._enhancing = True
            self.status_text = f"运行中：冲刺词条 {t_skill} → Lv {t_lv}"

        self.log.info(
            "Artifact",
            f"开始自动强化：{self.artifact_name} (#{aid}) | 目标=词条{t_skill} Lv{t_lv} | 策略={strategy} | 累计={self.stats}",
        )
        return True, self.status_text

    def _persist_stats(self) -> None:
        if not self._stats_artifact_id:
            return
        self.config.set(
            "artifact_stats_cache",
            {
                "artifact_id": self._stats_artifact_id,
                "completed": self._stats_completed,
                "enhances": int(self.stats.get("enhances", 0)),
                "resets": int(self.stats.get("resets", 0)),
                "cups_used": int(self.stats.get("cups_used", 0)),
                "treasure_used": int(self.stats.get("treasure_used", 0)),
            },
        )

    def stop_enhance(self, reason: str = "手动停止") -> None:
        was = self._enhancing
        self._enhancing = False
        self._locked_artifact_id = ""
        self._pending_enhance = None
        if was:
            self.status_text = f"已停止：{reason}"
            self.log.info("Artifact", f"圣遗物强化已停止（{reason}）| 统计={self.stats}")

    # ---------------- internal helpers ----------------

    def _notify(self, title: str, message: str) -> None:
        if bool(self.config.get("artifact_notify_win", True)) and self._win_notifier is not None:
            try:
                self._win_notifier(title, message)
            except Exception as exc:  # noqa: BLE001
                self.log.debug("Artifact", f"Windows 通知发送异常: {exc}")
        if bool(self.config.get("artifact_notify_pushdeer", False)):
            ts = time.strftime("%H:%M:%S")
            channels: list[str] = []
            if str(self.config.get("pushdeer_key", "") or "").strip():
                channels.append("pushdeer")
            if bool(self.config.get("tg_enabled", False)) and self.captcha.notifier.telegram_status_summary()[0]:
                channels.append("telegram")
            if channels:
                self.captcha.push_async(
                    f"[Hitosi-圣遗物] {title}：{message} ({ts})",
                    force=True,
                    channels=tuple(channels),
                )

    def _rand_delay_s(self) -> float:
        lo = max(150, int(self.config.get("artifact_action_delay_min", 350)))
        hi = max(lo, int(self.config.get("artifact_action_delay_max", 650)))
        return random.randint(lo, hi) / 1000.0

    def _sleep_interruptible(self, seconds: float) -> None:
        end = time.monotonic() + max(0.05, seconds)
        while self._thread_running and self._enhancing and time.monotonic() < end:
            time.sleep(min(0.08, max(0.01, end - time.monotonic())))

    def _probe(self) -> dict[str, Any] | None:
        return self.session.eval_json(DETECT_ARTIFACT_JS, timeout=4.0)

    def _update_preview(self, state: dict[str, Any]) -> None:
        self.last_hash = str(state.get("hash", "") or "")
        aid = parse_artifact_id(self.last_hash)
        if not aid:
            self.artifact_id = ""
            self.artifact_name = ""
            self.artifact_level = 0
            self.skills = []
            if not self._enhancing and self._bound:
                self.status_text = "绑定页未停留在圣遗物强化页（#artifact/detail/…）"
            return
        self.artifact_id = aid
        # 切换到另一个圣遗物时自动重置累计消耗；同一圣遗物刷新/重载则保持累计记录
        if not self._enhancing and self._stats_artifact_id and aid != self._stats_artifact_id:
            with self._lock:
                self._stats_artifact_id = aid
                self._stats_completed = False
                self.stats = {"enhances": 0, "resets": 0, "cups_used": 0, "treasure_used": 0}
                self._persist_stats()
        if state.get("name"):
            self.artifact_name = str(state["name"])
        if state.get("level"):
            self.artifact_level = int(state["level"])
        if state.get("skills"):
            self.skills = list(state["skills"])
        cup = state.get("cup")
        if isinstance(cup, dict) and cup.get("text"):
            self.cup_count = parse_int_from_text(cup["text"])
        sel = state.get("select")
        if isinstance(sel, dict) and sel.get("previewText"):
            pair = parse_preview_cup_remaining(sel["previewText"])
            if pair is not None:
                self.cup_count = pair[0]
        if not self._enhancing and self._bound and self.status_text.startswith("绑定页未停留"):
            self.status_text = f"已绑定：{self.artifact_name or '圣遗物'} Lv {self.artifact_level}"

    def _click_box(self, box: dict[str, Any], label: str) -> None:
        client = self.session.ensure_connected()
        x = float(box["x"]) + float(box["w"]) * random.uniform(0.32, 0.68)
        y = float(box["y"]) + float(box["h"]) * random.uniform(0.32, 0.68)
        hold_ms = random.uniform(28.0, 52.0)
        client.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
        time.sleep(random.uniform(0.03, 0.06))
        client.send(
            "Input.dispatchMouseEvent",
            {"type": "mousePressed", "x": x, "y": y, "button": "left", "buttons": 1, "clickCount": 1},
        )
        time.sleep(hold_ms / 1000.0)
        client.send(
            "Input.dispatchMouseEvent",
            {"type": "mouseReleased", "x": x, "y": y, "button": "left", "buttons": 0, "clickCount": 1},
        )
        self.log.debug("Artifact", f"点击 {label} @ ({x:.1f}, {y:.1f})")

    def _wheel_scroll(self, vw: int, vh: int, delta_y: int) -> None:
        client = self.session.ensure_connected()
        cx = max(100.0, vw * 0.48)
        cy = max(120.0, vh * 0.45)
        client.send(
            "Input.dispatchMouseEvent",
            {"type": "mouseWheel", "x": cx, "y": cy, "deltaX": 0, "deltaY": int(delta_y)},
        )
        time.sleep(0.22)

    def _send_key(self, key: str, vk: int) -> None:
        client = self.session.ensure_connected()
        client.send(
            "Input.dispatchKeyEvent",
            {
                "type": "rawKeyDown",
                "key": key,
                "code": key,
                "windowsVirtualKeyCode": vk,
                "nativeVirtualKeyCode": vk,
            },
        )
        time.sleep(0.03)
        client.send(
            "Input.dispatchKeyEvent",
            {
                "type": "keyUp",
                "key": key,
                "code": key,
                "windowsVirtualKeyCode": vk,
                "nativeVirtualKeyCode": vk,
            },
        )

    def _scroll_and_click(
        self,
        state: dict[str, Any],
        box: dict[str, Any],
        label: str,
    ) -> bool:
        """若目标按钮不在安全视口或被底栏遮挡，先用 CDP 滚轮滚入再点击；返回是否已执行点击。"""
        if box.get("inSafeView") and box.get("unobstructed"):
            self._click_box(box, label)
            return True

        vw = int(state.get("vw", 600) or 600)
        vh = int(state.get("vh", 900) or 900)
        safe_top = int(state.get("safeTop", 44) or 44)
        safe_bottom = int(state.get("safeBottom", vh - 60) or (vh - 60))
        y = int(box.get("y", 0))
        h = int(box.get("h", 0))

        if y + h > safe_bottom:
            self._wheel_scroll(vw, vh, 320)
            return False
        if y < safe_top:
            self._wheel_scroll(vw, vh, -320)
            return False

        # 在安全视口内但暂时被动画/透明层挡住，等待下一拍
        self.log.debug("Artifact", f"{label} 暂被遮挡，等待遮罩消散…")
        return False

    def _select_dropdown_option(self, cur_idx: int, target_idx: int) -> None:
        """纯 CDP 操作 <select class='prt-set-num level-select'>（无原生弹出菜单，直接 Tab 提交）。"""
        delta = target_idx - cur_idx
        if delta == 0:
            return
        client = self.session.ensure_connected()
        client.evaluate("document.querySelector('select.prt-set-num.level-select')?.focus()", timeout=3.0)
        time.sleep(0.06)
        key, vk = ("ArrowDown", 40) if delta > 0 else ("ArrowUp", 38)
        for _ in range(abs(delta)):
            self._send_key(key, vk)
            time.sleep(0.06)
        # Tab 失焦触发 Chromium 原生 change 事件，让 GBF 立即同步经验值与所持数预览
        self._send_key("Tab", 9)
        self.log.debug("Artifact", f"下拉框选档 idx {cur_idx} -> {target_idx}")

    # ---------------- main worker loop ----------------

    def _loop(self) -> None:
        while self._thread_running:
            if not self._bound:
                time.sleep(0.4)
                continue

            try:
                self.session.ensure_connected()
                state = self._probe()
                if not state:
                    time.sleep(0.35)
                    continue
                self._eval_fails = 0
                self._update_preview(state)

                if self._enhancing:
                    self._step_enhance(state)
                else:
                    # 绑定空闲态每 1.2s 轻刷新一次预览，实时同步词条等级和杯子数
                    self._last_preview_at = time.monotonic()
                    time.sleep(1.2)
            except (CdpError, OSError, http.client.HTTPException, TimeoutError) as exc:
                self._eval_fails += 1
                now = time.monotonic()
                if now - self._last_err_log >= 5.0:
                    self._last_err_log = now
                    self.log.warn("Artifact", f"圣遗物会话异常: {exc}")
                if self._eval_fails >= 4:
                    self.session.close()
                    if self._enhancing:
                        self.stop_enhance("CDP 连接断开")
                time.sleep(0.8)
            except Exception as exc:  # noqa: BLE001
                now = time.monotonic()
                if now - self._last_err_log >= 5.0:
                    self._last_err_log = now
                    self.log.error("Artifact", f"圣遗物循环未捕获异常: {exc}")
                if self._enhancing:
                    self.stop_enhance(f"内部异常: {exc}")
                time.sleep(1.0)

    def _step_enhance(self, state: dict[str, Any]) -> None:
        # 1. 最高优先级：验证码冻结
        if self.captcha.is_active or state.get("captcha"):
            self.stop_enhance("检测到验证码，安全停止")
            self._notify("圣遗物强化已暂停", "检测到画像認証弹窗，已自动停止。")
            return

        # 2. 安全防误操作：确认仍在锁定的圣遗物 ID 页面
        cur_id = parse_artifact_id(state.get("hash", ""))
        if not cur_id or cur_id != self._locked_artifact_id:
            self.stop_enhance(f"页面已离开绑定圣遗物 #{self._locked_artifact_id}")
            return

        # 3. 强化成功全屏动画层 (.prt-cjs-container.show) -> 点击跳过
        cjs = state.get("cjs")
        if cjs:
            self._pending_enhance = None
            self._stalled_ticks = 0
            self._click_box(cjs, "跳过强化动画")
            self._sleep_interruptible(self._rand_delay_s())
            return

        t_skill = int(self.config.get("artifact_target_skill", 4))
        t_lv = int(self.config.get("artifact_target_level", 5))
        strategy = str(self.config.get("artifact_strategy", "two_stage"))
        min_cups = int(self.config.get("artifact_min_cups", 50))
        min_treasure = int(self.config.get("artifact_min_reset_treasure", 50))

        cur_lv = int(state.get("level", 0) or 0)
        skills = state.get("skills") or []
        if len(skills) < t_skill or cur_lv < 1:
            time.sleep(0.35)
            return

        sk_lv = int(skills[t_skill - 1].get("lv", 1))
        action, next_lv = decide_artifact_action(cur_lv, sk_lv, t_lv, strategy)

        # 4. 弹窗处理（Lvリセット完了 / Lvリセット確認 / 処理待機中 / 未知弹窗）
        popups = state.get("popups") or []
        if popups:
            self._handle_popup(state, popups[0], action, min_treasure)
            return

        # 5. 确保停留在顶部「強化」分页
        tab_enh = state.get("tabEnhance")
        if tab_enh and not tab_enh.get("active") and tab_enh.get("box"):
            self._scroll_and_click(state, tab_enh["box"], "強化分页")
            self._sleep_interruptible(self._rand_delay_s())
            return

        # 6. 达标停机报喜！
        if action == "done":
            sk_desc = str(skills[t_skill - 1].get("text", "") or "")
            summary = f"{self.artifact_name} 词条{t_skill} 已升至 Lv {sk_lv}（{sk_desc[:28]}）"
            self._stats_completed = True
            self._persist_stats()
            self.stop_enhance(f"目标达成！词条{t_skill} Lv {sk_lv}")
            self.status_text = f"★ 目标达成！词条{t_skill} Lv {sk_lv}"
            self.log.info("Artifact", f"★ {summary} | 共强化 {self.stats['enhances']} 次、重置 {self.stats['resets']} 次")
            self._notify("圣遗物强化达标！", summary)
            return

        # 7. 需要重置（目标词条已不可能达标）
        if action == "reset":
            self.status_text = f"词条{t_skill}=Lv{sk_lv}（总Lv{cur_lv}），准备重置…"
            rst = state.get("resetBtn")
            if rst and not rst.get("disabled") and rst.get("box"):
                self._stalled_ticks = 0
                clicked = self._scroll_and_click(state, rst["box"], "Lvをリセットする")
                self._sleep_interruptible(self._rand_delay_s() if clicked else 0.25)
                return
            self._sleep_interruptible(0.3)
            return

        # 8. 继续强化至 next_lv
        self.status_text = f"强化中：Lv {cur_lv} → {next_lv}（词条{t_skill} 当前 Lv{sk_lv}）"

        # 8a. 若停留在图4强化结果页（含「続けて強化する」按钮），先点继续强化回到素材页
        cont = state.get("continueBtn")
        if cont and cont.get("box"):
            self._pending_enhance = None
            self._stalled_ticks = 0
            clicked = self._scroll_and_click(state, cont["box"], "続けて強化する")
            self._sleep_interruptible(self._rand_delay_s() if clicked else 0.25)
            return

        # 8b. 若已选中杯子进入数量选择页（图2/图3：存在下拉框与「強化する」）
        sel = state.get("select")
        use_mat = state.get("useMat")
        if sel and use_mat and use_mat.get("box"):
            # 防重放确认：上次点击「強化する」后若页面尚未推进，短暂等待而不重复点击，超时停机保护
            pend = self._pending_enhance
            if pend is not None:
                if cur_lv != pend["from_lv"] or cur_id != pend["artifact_id"]:
                    self._pending_enhance = None
                else:
                    waited = time.monotonic() - float(pend["clicked_at"])
                    if waited < 5.0:
                        self._sleep_interruptible(0.25)
                        return
                    msg = f"点击強化する(Lv{cur_lv}→{pend['to_lv']})超 5s 页面未响应，已停止防止重复扣杯"
                    self.stop_enhance(msg)
                    self._notify("圣遗物强化已停止", msg)
                    return

            opt = find_option_index_for_target_lv(sel.get("options") or [], next_lv)
            if opt is None:
                self.stop_enhance(f"下拉框无 Lv {cur_lv}→{next_lv} 选项（武器杯不足）")
                self._notify("圣遗物强化已停止", f"武器强化杯不足，无法升至 Lv {next_lv}。")
                return
            target_opt_idx, cups_needed = opt

            # 校验强化后的杯子保留下限（解析失败 fail-closed，绝不放行扣光库存）
            pair = parse_preview_cup_remaining(sel.get("previewText", ""))
            if pair is not None:
                rem_after = pair[1]
            elif self.cup_count >= 0:
                rem_after = self.cup_count - cups_needed
            else:
                preview_raw = str(sel.get("previewText", "") or "")[:100]
                msg = f"无法解析武器强化杯余量，为保护下限已停止（preview={preview_raw!r}）"
                self.stop_enhance(msg)
                self._notify("圣遗物强化已停止", msg)
                return

            if rem_after < min_cups:
                msg = f"武器强化杯预计剩余 {rem_after} < 保留下限 {min_cups}，已自动停止"
                self.stop_enhance(msg)
                self._notify("圣遗物强化已停止", msg)
                return

            # 确认下拉框已选到目标档位且预览面板已同步刷新
            cur_idx = int(sel.get("idx", -1))
            preview_txt = str(sel.get("previewText", ""))
            preview_ok = bool(re.search(rf"(?:→|->)\s*{next_lv}\b", preview_txt))
            if cur_idx != target_opt_idx:
                self._select_dropdown_option(cur_idx, target_opt_idx)
                self._sleep_interruptible(0.32)
                return
            if not preview_ok:
                # 兜底再发一次 Tab 促使 GBF 刷新预览
                self._send_key("Tab", 9)
                self._sleep_interruptible(0.32)
                return

            if use_mat.get("disabled"):
                self.stop_enhance("強化する 按钮不可用（武器杯不足）")
                self._notify("圣遗物强化已停止", "強化する 按钮不可用，请检查武器强化杯余量。")
                return

            self._stalled_ticks = 0
            clicked = self._scroll_and_click(state, use_mat["box"], f"強化する (Lv{cur_lv}→{next_lv})")
            if clicked:
                self._pending_enhance = {
                    "artifact_id": cur_id,
                    "from_lv": cur_lv,
                    "to_lv": next_lv,
                    "clicked_at": time.monotonic(),
                }
                self.stats["enhances"] += 1
                self.stats["cups_used"] += cups_needed
                if self._locked_artifact_id:
                    self._stats_artifact_id = self._locked_artifact_id
                self._persist_stats()
                self._sleep_interruptible(max(0.5, self._rand_delay_s()))
            else:
                self._sleep_interruptible(0.25)
            return
        self._pending_enhance = None

        # 8c. 初始素材页（图1）：确保在「アイテム」分页并点击武器强化杯
        tab_item = state.get("tabItem")
        if tab_item and not tab_item.get("active") and tab_item.get("box"):
            self._scroll_and_click(state, tab_item["box"], "アイテム分页")
            self._sleep_interruptible(self._rand_delay_s())
            return

        cup = state.get("cup")
        if cup and cup.get("box"):
            cnt = parse_int_from_text(cup.get("text", ""))
            self.cup_count = cnt
            if cnt <= min_cups or cnt < 3:
                msg = f"武器强化杯余额 {cnt} 已触及下限（{min_cups}），已自动停止"
                self.stop_enhance(msg)
                self._notify("圣遗物强化已停止", msg)
                return
            self._stalled_ticks = 0
            clicked = self._scroll_and_click(state, cup["box"], "武器强化杯子")
            self._sleep_interruptible(self._rand_delay_s() if clicked else 0.25)
            return

        # 若画面中既无杯子也无下拉框，可能窗口较矮、杯子在下方尚未渲染进视口，轻向下滚一次
        self._stalled_ticks += 1
        if self._stalled_ticks <= 3:
            self._wheel_scroll(int(state.get("vw", 600) or 600), int(state.get("vh", 900) or 900), 300)
            self._sleep_interruptible(0.3)
        elif self._stalled_ticks >= 15:
            self.stop_enhance("长时间未检测到武器强化杯子或强化按钮，请检查页面状态")

    def _handle_popup(
        self,
        state: dict[str, Any],
        pop: dict[str, Any],
        action: str,
        min_treasure: int,
    ) -> None:
        header = str(pop.get("header", "") or "")
        body = str(pop.get("body", "") or "")

        # 重置完成提示弹窗 -> 等待无遮挡后点关闭
        if "リセット完了" in header or "リセットしました" in body:
            close_btn = pop.get("close") or pop.get("ok")
            if close_btn and close_btn.get("box"):
                box = close_btn["box"]
                if box.get("inSafeView") and box.get("unobstructed"):
                    self._click_box(box, "关闭 Lvリセット完了")
                    self._sleep_interruptible(self._rand_delay_s())
                    return
                # 入场动画遮罩尚未散去，短等再试
                self._sleep_interruptible(0.25)
                return
            self._sleep_interruptible(0.3)
            return

        # 图5：Lvリセット確認
        if "リセット確認" in header or "リセットします" in body:
            # 二次保护：若此时并非 reset 决策（比如词条已达标），坚决取消！
            if action != "reset":
                cancel = pop.get("cancel")
                if cancel and cancel.get("box"):
                    self._click_box(cancel["box"], "保护性取消重置")
                self.stop_enhance("检测到非预期重置弹窗，已自动取消保护圣遗物")
                return

            counts = parse_reset_treasure_counts(body)
            cost = 0
            if counts is None:
                if min_treasure > 0:
                    cancel = pop.get("cancel")
                    if cancel and cancel.get("box"):
                        self._click_box(cancel["box"], "余量解析失败取消重置")
                    msg = f"无法解析重置素材余量，为保护下限({min_treasure})已取消并停止（body={body[:80]!r}）"
                    self.stop_enhance(msg)
                    self._notify("圣遗物强化已停止", msg)
                    return
            else:
                before, after = counts
                cost = max(0, before - after)
                self.reset_treasure_count = before
                if after < min_treasure:
                    cancel = pop.get("cancel")
                    if cancel and cancel.get("box"):
                        self._click_box(cancel["box"], "素材不足取消重置")
                    msg = f"重置素材预计剩余 {after} < 保留下限 {min_treasure}，已取消并停止"
                    self.stop_enhance(msg)
                    self._notify("圣遗物强化已停止", msg)
                    return

            chk = pop.get("check")
            if chk and not chk.get("selected") and chk.get("box"):
                if chk["box"].get("inSafeView") and chk["box"].get("unobstructed"):
                    self._click_box(chk["box"], "勾选 リセットする")
                    self._sleep_interruptible(0.3)
                    return
                self._sleep_interruptible(0.25)
                return

            ok_btn = pop.get("ok")
            if not ok_btn or not ok_btn.get("box"):
                self._sleep_interruptible(0.25)
                return

            if ok_btn.get("disabled"):
                cancel = pop.get("cancel")
                if cancel and cancel.get("box"):
                    self._click_box(cancel["box"], "重置素材不足取消")
                msg = "重置确认 OK 仍不可用（可能重置素材不足），已取消并停止"
                self.stop_enhance(msg)
                self._notify("圣遗物强化已停止", msg)
                return

            if ok_btn["box"].get("inSafeView") and ok_btn["box"].get("unobstructed"):
                self._click_box(ok_btn["box"], "确认重置 OK")
                self.stats["resets"] += 1
                self.stats["treasure_used"] += cost
                if self._locked_artifact_id:
                    self._stats_artifact_id = self._locked_artifact_id
                self._persist_stats()
                if counts is not None:
                    self.reset_treasure_count = counts[1]
                self._sleep_interruptible(max(0.5, self._rand_delay_s()))
            else:
                self._sleep_interruptible(0.25)
            return

        # 処理待機中 -> 礼貌等待
        if "処理待機中" in header or "処理待機中" in body:
            self.log.warn("Artifact", "遇到「処理待機中」弹窗，等待 1.2s 后继续…")
            self._sleep_interruptible(1.2)
            return

        # 其余未知弹窗 -> 绝不盲点，安全停机
        self.log.warn("Artifact", f"遇到未知弹窗：[{header}] {body[:120]}")
        self.stop_enhance(f"遇到未知弹窗：{header or '请人工确认'}")
        self._notify("圣遗物强化已暂停", f"遇到未知弹窗：{header or body[:40]}")
