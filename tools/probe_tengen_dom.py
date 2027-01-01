"""天元全自动 Phase 2：全程被动点击 + DOM + 接口只读录制工具。

核心特性：
  - 使用 CDP Page.createIsolatedWorld 创建独立隔离上下文，绝不修改页面 window/原型/DOM；
  - 捕获每次点击（pointerdown 瞬间抓目标 + 6 层祖先链，防止弹窗关闭后丢元素；pointerup 记按住时长，
    自动区分单点 Guard 与 1~2s 长按全员 Guard）、表单变更（<select> 全部选项与 radio/checkbox）、
    每次路由/弹窗/抽屉切换时的完整同屏可见控件（未点到的按钮与选项也一并落盘）；
  - F5 刷新或整页跳转后自动重挂隔离上下文，全程不断录；
  - 同步抓包 GBF 业务 API 路径与脱敏 POST 负载（跳过静态资源与 special_token）；
  - 结束录制自动生成紧凑可读的 tengen_dom_digest.md 供逐项提问与注释确认。

推荐用法（全程录制，一条命令跑完开房 + 选召 + 战内操作 + 撤退，结束后按 Ctrl+C）：
  python app/hitosi_cdp/tools/probe_tengen_dom.py --record --reset

兼容旧单次/交互采点：
  python app/hitosi_cdp/tools/probe_tengen_dom.py --label battle_main
  python app/hitosi_cdp/tools/probe_tengen_dom.py --interactive
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlparse

APP_ROOT = Path(__file__).resolve().parent.parent
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from core.cdp import CdpClient, CdpError, discover_target

DEFAULT_OUT = APP_ROOT / "data" / "tengen_dom_probe.json"
DEFAULT_TRACE = APP_ROOT / "data" / "tengen_dom_trace.jsonl"
DEFAULT_DIGEST = APP_ROOT / "data" / "tengen_dom_digest.md"

_GBF_HOSTS = ("granbluefantasy.jp", "mbga.jp")
_STATIC_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".js", ".css", ".mp3", ".ogg", ".woff", ".woff2", ".ico")
_INTERESTING_API_PARTS = (
    "/rest/",
    "/lobby/",
    "/coopraid/",
    "/quest/",
    "/chat/",
    "/party/",
    "/result",
    "/supporter",
)
_SECRET_KEYS = frozenset({"special_token", "token", "auth", "cookie", "session", "uid", "user_id"})

# ---------------- 隔离上下文全程被动录制器（零页面全局污染、零 DOM 写入） ----------------
INSTALL_RECORDER_JS = r"""
(() => {
  if (globalThis.__hitosiDomRec && globalThis.__hitosiDomRec.installed) {
    return 'already';
  }

  const vis = (el, allowZeroOpacity = false) => {
    if (!el || el.nodeType !== 1) return false;
    const cs = getComputedStyle(el);
    if (cs.display === 'none' || cs.visibility === 'hidden') return false;
    if (!allowZeroOpacity && parseFloat(cs.opacity || '1') <= 0.01) return false;
    const r = el.getBoundingClientRect();
    return r.width >= 4 && r.height >= 4;
  };

  const getAttrs = el => {
    const attrs = {};
    if (!el || !el.attributes) return attrs;
    for (const a of el.attributes) {
      const k = a.name;
      if (/^(data-|ability-|pos|slot|index|character|summon|stamp|type|name|value|role|aria-|href|action|for|disabled|checked|selected)/.test(k)) {
        const v = String(a.value || '');
        if (v.length > 0) attrs[k] = v.slice(0, 120);
      }
    }
    return attrs;
  };

  const snapEl = (el, withHit = false) => {
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    const vw = innerWidth, vh = innerHeight;
    let hitSelf = undefined;
    if (withHit) {
      const cx = r.left + r.width / 2;
      const cy = r.top + r.height / 2;
      hitSelf = false;
      if (cx > 0 && cy > 0 && cx < vw && cy < vh) {
        const hit = document.elementFromPoint(cx, cy);
        hitSelf = !!(hit && (hit === el || el.contains(hit) || hit.contains(el)));
      }
    }
    const obj = {
      tag: el.tagName.toLowerCase(),
      id: el.id || '',
      cls: String(el.className || '').replace(/\s+/g, ' ').trim().slice(0, 160),
      text: (el.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 90),
      attrs: getAttrs(el),
      rect: {
        x: Math.round(r.left * 10) / 10,
        y: Math.round(r.top * 10) / 10,
        w: Math.round(r.width * 10) / 10,
        h: Math.round(r.height * 10) / 10,
      },
    };
    if (withHit) obj.hitSelf = hitSelf;
    if (cs.pointerEvents === 'none') obj.pe = 'none';
    if (el.tagName === 'SELECT') {
      obj.value = el.value;
      obj.selectedText = (el.options && el.selectedIndex >= 0 && el.options[el.selectedIndex])
        ? String(el.options[el.selectedIndex].text || '').trim().slice(0, 60)
        : '';
      obj.options = Array.from(el.options || []).slice(0, 40).map(o => ({
        v: String(o.value || ''),
        t: String(o.text || '').trim().slice(0, 60),
        sel: !!o.selected,
      }));
    } else if (el.tagName === 'INPUT') {
      obj.inputType = el.type || '';
      if (el.type === 'checkbox' || el.type === 'radio') obj.checked = !!el.checked;
      if (el.type !== 'password') obj.value = String(el.value || '').slice(0, 60);
    }
    return obj;
  };

  const ancestorChain = el => {
    const out = [];
    let cur = el;
    for (let i = 0; i < 6 && cur && cur.nodeType === 1; i++) {
      if (cur === document.body || cur === document.documentElement) break;
      out.push(snapEl(cur, false));
      cur = cur.parentElement;
    }
    return out;
  };

  const collect = (selector, limit = 80, withHit = false, allowZeroOpacity = false) => {
    const out = [];
    const seen = new Set();
    for (const el of document.querySelectorAll(selector)) {
      if (seen.has(el) || !vis(el, allowZeroOpacity)) continue;
      seen.add(el);
      out.push(snapEl(el, withHit));
      if (out.length >= limit) break;
    }
    return out;
  };

  const captureScreen = () => {
    const hash = location.hash || '';
    const href = location.href || '';
    const vw = innerWidth, vh = innerHeight;

    const popups = [];
    const seenPop = new Set();
    for (const node of document.querySelectorAll('.pop-usual.pop-show, .popup-view-root .pop-show, .pop-show, .prt-popup-header, .pop-chat, .pop-raid-chat, .prt-chat-area, .prt-stamp-list')) {
      const root = node.closest('.pop-usual, .popup-view-root, .pop-show, .pop-chat, .pop-raid-chat') || node.parentElement || node;
      if (!root || seenPop.has(root) || !vis(root)) continue;
      seenPop.add(root);
      const hdr = root.querySelector('.prt-popup-header');
      const body = root.querySelector('.prt-popup-body, .txt-popup-body');
      const controls = [];
      const seenB = new Set();
      for (const b of root.querySelectorAll(
        'button, a, select, input, label, [class*="btn-"], [class*="lis-"], [class*="ico-"], [class*="item-"], [class*="tab-"], [class*="stamp"], [data-index], [ability-id], [data-attribute], [data-quest-id], [data-stamp-id]'
      )) {
        if (seenB.has(b) || !vis(b)) continue;
        seenB.add(b);
        controls.push(snapEl(b, true));
        if (controls.length >= 80) break;
      }
      popups.push({
        rootCls: String(root.className || '').replace(/\s+/g, ' ').trim().slice(0, 140),
        header: hdr ? (hdr.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 90) : '',
        body: body ? (body.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 160) : '',
        controls,
      });
      if (popups.length >= 6) break;
    }

    const isRaid = /(^#|\/)raid/i.test(hash);
    const groups = {};
    if (isRaid) {
      groups.attackBtns = collect('.btn-attack-start, .btn-attack-cancel, .btn-auto', 10, true);
      groups.ougiBtns = collect('.btn-lock, [class*="btn-lock"], [class*="special-skill"]', 10, true);
      groups.fcBtns = collect('#prt-cb-gauge, [class*="cb-gauge"], [class*="fatal-chain"], [class*="fatal_chain"], .prt-fatal-chain, .btn-fatal-chain', 10, true);
      groups.guardBtns = collect('[class*="guard"], .btn-guard, .prt-guard', 20, true);
      groups.characters = collect('.btn-command-character, [class*="lis-character"]', 12, true);
      groups.abilities = collect('.lis-ability, [ability-id], [class*="ability-character-num"], .prt-ability-list [class*="btn-"], .btn-command-back', 40, true);
      groups.summons = collect('.btn-command-summon, .lis-summon, [class*="quick-summon"], .prt-quick-summon, .prt-summon-list [class*="btn-"], .prt-summon-list [class*="lis-"]', 30, true);
      groups.potions = collect('[class*="temporary"], [class*="potion"], .btn-temporary, .prt-temporary', 20, true);
      groups.chatStamps = collect('[class*="chat"], [class*="stamp"], [data-stamp-id], .btn-chat, .prt-chat, .lis-stamp, .btn-stamp', 50, true);
      groups.battleMenu = collect('.btn-raid-menu, [class*="retire"], [class*="withdrow"], .btn-assist, .btn-sub-menu', 15, true);
    } else {
      // 共斗开房、房间设置、副本标签、天元选择、准备、选召页、结算页通用采集（表单允许透明覆盖原生 select/input）
      groups.forms = collect('select, input, textarea', 40, false, true);
      groups.tabs = collect('[class*="tab"], [data-attribute], [class*="icon-supporter-type"], [class*="btn-filter"], [class*="btn-category"]', 40, true);
      groups.buttons = collect('button, [class*="btn-"], [class*="lis-"], [data-quest-id], [data-supporter-user-id]', 90, true);
    }

    // 生成去重签名（保留完整类名至 80 字符与表单值，防止 Guard display-on 或 checkbox 变更被吞掉）
    const sigParts = [hash, String(popups.length)];
    for (const p of popups) sigParts.push('P:' + p.header + ':' + p.rootCls.slice(0, 50) + ':' + p.controls.length);
    for (const [k, arr] of Object.entries(groups)) {
      sigParts.push(
        k + ':' + arr.length + ':' + arr.slice(0, 12).map(
          x => (x.cls || '').slice(0, 80) + '|' + (x.text || '').slice(0, 16) + '|' + String(x.value ?? x.checked ?? '')
        ).join(',')
      );
    }
    const sig = sigParts.join('||');
    return {
      hash,
      href,
      vw,
      vh,
      scrollX: Math.round(window.scrollX || 0),
      scrollY: Math.round(window.scrollY || 0),
      popups,
      groups,
      sig,
    };
  };

  const state = {
    installed: true,
    seq: 0,
    lastSig: '',
    lastScreenId: 0,
    pendingDown: null,
    queue: [],
  };

  const pushEvent = ev => {
    state.seq += 1;
    ev.localSeq = state.seq;
    ev.tMs = Math.round(performance.now());
    state.queue.push(ev);
    if (state.queue.length > 500) state.queue.shift();
  };

  const maybeEmitScreen = (trigger) => {
    const scr = captureScreen();
    if (scr.sig !== state.lastSig) {
      state.lastSig = scr.sig;
      state.lastScreenId += 1;
      pushEvent({
        type: 'screen',
        trigger,
        screenId: state.lastScreenId,
        screen: scr,
      });
    }
    return state.lastScreenId;
  };

  document.addEventListener('pointerdown', e => {
    if (e.pointerType === 'mouse' && e.button !== 0) return;
    const x = Math.round(e.clientX * 10) / 10;
    const y = Math.round(e.clientY * 10) / 10;
    const hit = document.elementFromPoint(e.clientX, e.clientY) || e.target;
    const screenId = maybeEmitScreen('before_click');
    const cid = state.seq + 1;
    state.pendingDown = {
      clickId: cid,
      downAt: performance.now(),
      x,
      y,
      hash: location.hash || '',
    };
    pushEvent({
      type: 'click_down',
      clickId: cid,
      screenId,
      hash: location.hash || '',
      href: location.href || '',
      x,
      y,
      pointerType: e.pointerType || 'mouse',
      chain: ancestorChain(hit),
    });
  }, { capture: true, passive: true });

  document.addEventListener('pointerup', e => {
    if (!state.pendingDown) return;
    const pd = state.pendingDown;
    state.pendingDown = null;
    const holdMs = Math.max(0, Math.round(performance.now() - pd.downAt));
    pushEvent({
      type: 'click_up',
      clickId: pd.clickId,
      holdMs,
      x: Math.round(e.clientX * 10) / 10,
      y: Math.round(e.clientY * 10) / 10,
      hash: location.hash || '',
    });
  }, { capture: true, passive: true });

  document.addEventListener('change', e => {
    const t = e.target;
    if (!t || t.nodeType !== 1) return;
    const screenId = maybeEmitScreen('form_change');
    pushEvent({
      type: 'form_change',
      screenId,
      hash: location.hash || '',
      target: snapEl(t, false),
    });
  }, { capture: true, passive: true });

  // 立即抓一帧当前屏幕
  maybeEmitScreen('init');

  globalThis.__hitosiDomRec = {
    installed: true,
    drain: () => {
      maybeEmitScreen('poll');
      const items = state.queue.splice(0, state.queue.length);
      return JSON.stringify(items);
    },
  };
  return 'installed';
})()
"""

DRAIN_RECORDER_JS = r"""
(() => {
  if (!globalThis.__hitosiDomRec || !globalThis.__hitosiDomRec.drain) return null;
  return globalThis.__hitosiDomRec.drain();
})()
"""

# ---------------- 单次快照 JS（保留兼容 --label / --interactive） ----------------
PROBE_DOM_JS = r"""
(() => {
  const hash = location.hash || '';
  const vw = innerWidth;
  const vh = innerHeight;

  const vis = el => {
    if (!el) return false;
    const cs = getComputedStyle(el);
    if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity || '1') <= 0.01) return false;
    const r = el.getBoundingClientRect();
    return r.width >= 6 && r.height >= 6;
  };

  const snapEl = el => {
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    const cx = r.left + r.width / 2;
    const cy = r.top + r.height / 2;
    let hitSelf = false;
    if (cx > 0 && cy > 0 && cx < vw && cy < vh) {
      const hit = document.elementFromPoint(cx, cy);
      hitSelf = !!(hit && (hit === el || el.contains(hit) || hit.contains(el)));
    }
    const attrs = {};
    for (const a of el.attributes || []) {
      const k = a.name;
      if (/^(data-|ability-|pos|slot|index|character|summon|stamp|type|name|aria-)/.test(k)) {
        attrs[k] = String(a.value || '').slice(0, 120);
      }
    }
    const txt = (el.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 80);
    return {
      tag: el.tagName.toLowerCase(),
      id: el.id || '',
      cls: String(el.className || '').replace(/\s+/g, ' ').trim().slice(0, 160),
      text: txt,
      attrs,
      rect: {
        x: Math.round(r.left * 10) / 10,
        y: Math.round(r.top * 10) / 10,
        w: Math.round(r.width * 10) / 10,
        h: Math.round(r.height * 10) / 10,
      },
      pe: cs.pointerEvents || '',
      hitSelf,
    };
  };

  const collect = (selector, limit = 60) => {
    const out = [];
    const seen = new Set();
    for (const el of document.querySelectorAll(selector)) {
      if (seen.has(el) || !vis(el)) continue;
      seen.add(el);
      out.push(snapEl(el));
      if (out.length >= limit) break;
    }
    return out;
  };

  const popups = [];
  for (const pop of document.querySelectorAll('.pop-usual.pop-show, .popup-view-root .pop-show, .pop-show, .prt-popup-header')) {
    const root = pop.closest('.pop-usual, .popup-view-root, .pop-show') || pop;
    if (!vis(root)) continue;
    const hdr = root.querySelector('.prt-popup-header');
    const body = root.querySelector('.prt-popup-body, .txt-popup-body');
    const btns = [];
    for (const b of root.querySelectorAll('[class*="btn-"], [class*="lis-"], [class*="ico-"], [class*="item-"], [data-index], [ability-id], button')) {
      if (vis(b)) btns.push(snapEl(b));
      if (btns.length >= 40) break;
    }
    popups.push({
      rootCls: String(root.className || '').slice(0, 120),
      header: hdr ? (hdr.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 80) : '',
      body: body ? (body.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 140) : '',
      controls: btns,
    });
    if (popups.length >= 5) break;
  }

  return JSON.stringify({
    hash,
    vw,
    vh,
    scrollX: window.scrollX || 0,
    scrollY: window.scrollY || 0,
    popups,
    attackBtns: collect('.btn-attack-start, .btn-attack-cancel, .btn-auto'),
    ougiBtns: collect('.btn-lock, [class*="btn-lock"], [class*="special-skill"], [class*="ougi"]'),
    fcBtns: collect('[class*="fatal-chain"], [class*="fatal_chain"], .prt-fatal-chain, .btn-fatal-chain'),
    guardBtns: collect('[class*="guard"], .btn-guard, .prt-guard'),
    characters: collect('.btn-command-character, [class*="lis-character"], .prt-command-chara'),
    abilities: collect('.lis-ability, [ability-id], [class*="ability-character-num"], .prt-ability-list [class*="btn-"], .btn-command-back'),
    abilityRail: collect('[class*="ability-rail"], [class*="rail"], .prt-ability-queue'),
    summons: collect('.btn-command-summon, .lis-summon, [class*="summon"], [class*="quick-summon"], .prt-quick-summon'),
    potions: collect('[class*="temporary"], [class*="potion"], .btn-temporary, .prt-temporary'),
    chatStamps: collect('[class*="chat"], [class*="stamp"], .btn-chat, .prt-chat, .lis-stamp'),
    battleMenu: collect('.btn-raid-menu, [class*="menu"], [class*="retire"], .btn-assist'),
    supporterTabs: collect('.prt-tab-list [class*="btn-"], [class*="icon-supporter-type"], [data-attribute]'),
    supporterRows: collect('.btn-supporter, .lis-supporter, .prt-supporter-detail, .btn-usual-ok'),
    lobbyBtns: collect('.btn-make-ready, .btn-quest-start, .btn-start, [class*="btn-lobby"], [class*="btn-room"], [class*="btn-usual-"]'),
  });
})()
"""


def _now_ts() -> str:
    return time.strftime("%H:%M:%S")


def _sanitize_obj(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {
            str(k): _sanitize_obj(v)
            for k, v in obj.items()
            if str(k).lower() not in _SECRET_KEYS
        }
    if isinstance(obj, list):
        return [_sanitize_obj(x) for x in obj[:30]]
    if isinstance(obj, str):
        return obj[:160]
    return obj


def _sanitize_post_data(raw: str | None) -> Any:
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    if s.startswith("{") or s.startswith("["):
        try:
            return _sanitize_obj(json.loads(s))
        except ValueError:
            return s[:200]
    try:
        pairs = parse_qsl(s, keep_blank_values=True)
        if pairs:
            return {k: v[:100] for k, v in pairs if k.lower() not in _SECRET_KEYS}
    except Exception:  # noqa: BLE001
        pass
    return s[:200]


def _pick_best_click_node(chain: list[dict[str, Any]]) -> dict[str, Any]:
    """从祖先链中挑选最具语义的代表节点（优先带 btn-/lis-/ability-id/select/input/id 的节点）。"""
    if not chain:
        return {}
    for node in chain:
        cls = str(node.get("cls") or "")
        attrs = node.get("attrs") or {}
        tag = str(node.get("tag") or "")
        if (
            tag in ("button", "select", "input", "a")
            or any(k in cls for k in ("btn-", "lis-", "tab-", "ico-ability", "prt-guard", "quick-summon", "fatal-chain"))
            or any(k in attrs for k in ("ability-id", "data-quest-id", "data-attribute", "data-index", "data-supporter-user-id"))
            or bool(node.get("id"))
        ):
            return node
    return chain[0]


def _short_node_desc(node: dict[str, Any]) -> str:
    if not node:
        return "?"
    tag = node.get("tag") or ""
    nid = f"#{node['id']}" if node.get("id") else ""
    cls_tokens = [c for c in str(node.get("cls") or "").split() if c][:4]
    cls = ("." + ".".join(cls_tokens)) if cls_tokens else ""
    attrs = node.get("attrs") or {}
    attr_bits = [f"{k}={v}" for k, v in list(attrs.items())[:3]]
    attr_s = f" [{', '.join(attr_bits)}]" if attr_bits else ""
    txt = str(node.get("text") or "").strip()
    txt_s = f' "{txt[:32]}"' if txt else ""
    return f"{tag}{nid}{cls}{attr_s}{txt_s}"


class PassiveDomRecorder:
    """基于 CDP 隔离上下文的全程被动点击 + DOM + API 录制器。"""

    def __init__(self, endpoint: str, url_match: str, trace_path: Path, digest_path: Path) -> None:
        self.endpoint = endpoint
        self.url_match = url_match
        self.trace_path = trace_path
        self.digest_path = digest_path
        self._lock = threading.Lock()
        self._client: CdpClient | None = None
        self._main_frame_id: str = ""
        self._iso_ctx_id: int | None = None
        self._need_reinstall = threading.Event()
        self._seq = 0
        self._pending_clicks: dict[int, dict[str, Any]] = {}
        self._trace_fp = None

    def _write_rec(self, rec: dict[str, Any]) -> None:
        with self._lock:
            self._seq += 1
            rec["seq"] = self._seq
            rec["ts"] = _now_ts()
            if self._trace_fp is not None:
                self._trace_fp.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
                self._trace_fp.flush()

    def _on_cdp_event(self, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        params = msg.get("params") or {}
        if method == "Page.frameNavigated":
            frame = params.get("frame") or {}
            if not frame.get("parentId"):
                self._main_frame_id = str(frame.get("id") or self._main_frame_id)
                url = str(frame.get("url") or "")
                self._write_rec({"type": "navigate", "url": url})
                print(f"[{_now_ts()}] [NAV ] {url}", flush=True)
                self._need_reinstall.set()
        elif method == "Page.loadEventFired":
            self._need_reinstall.set()
        elif method == "Network.requestWillBeSent":
            req = params.get("request") or {}
            url = str(req.get("url") or "")
            if not url:
                return
            try:
                u = urlparse(url)
            except ValueError:
                return
            host = (u.hostname or "").lower()
            path = u.path or ""
            if not any(h in host for h in _GBF_HOSTS):
                return
            if path.lower().endswith(_STATIC_EXTS):
                return
            if not any(part in path for part in _INTERESTING_API_PARTS):
                return
            http_method = str(req.get("method") or "GET")
            post_clean = _sanitize_post_data(req.get("postData"))
            rec = {
                "type": "api_req",
                "method": http_method,
                "path": path,
                "post": post_clean,
            }
            self._write_rec(rec)
            post_hint = f" {json.dumps(post_clean, ensure_ascii=False)[:80]}" if post_clean else ""
            print(f"[{_now_ts()}] [API ] {http_method} {path}{post_hint}", flush=True)

    def _ensure_isolated_world(self) -> int:
        assert self._client is not None
        if not self._main_frame_id:
            ft = self._client.call("Page.getFrameTree", timeout=5.0)
            self._main_frame_id = str(((ft.get("frameTree") or {}).get("frame") or {}).get("id") or "")
        res = self._client.call(
            "Page.createIsolatedWorld",
            {
                "frameId": self._main_frame_id,
                "worldName": "hitosi_dom_probe",
                "grantUniveralAccess": False,
            },
            timeout=5.0,
        )
        ctx_id = int(res["executionContextId"])
        self._client.call(
            "Runtime.evaluate",
            {
                "expression": INSTALL_RECORDER_JS,
                "contextId": ctx_id,
                "returnByValue": True,
            },
            timeout=5.0,
        )
        self._iso_ctx_id = ctx_id
        self._need_reinstall.clear()
        return ctx_id

    def _eval_isolated(self, expr: str) -> Any:
        assert self._client is not None
        if self._iso_ctx_id is None or self._need_reinstall.is_set():
            self._ensure_isolated_world()
        try:
            res = self._client.call(
                "Runtime.evaluate",
                {
                    "expression": expr,
                    "contextId": self._iso_ctx_id,
                    "returnByValue": True,
                },
                timeout=4.0,
            )
            if "exceptionDetails" in res:
                raise CdpError(str(res["exceptionDetails"]))
            return (res.get("result") or {}).get("value")
        except CdpError:
            # 页面刷新或跳转后旧上下文失效 -> 立刻重建隔离世界
            self._iso_ctx_id = None
            self._ensure_isolated_world()
            res = self._client.call(
                "Runtime.evaluate",
                {
                    "expression": expr,
                    "contextId": self._iso_ctx_id,
                    "returnByValue": True,
                },
                timeout=4.0,
            )
            return (res.get("result") or {}).get("value")

    def run(self, *, reset: bool = False) -> None:
        target = discover_target(self.endpoint, self.url_match)
        ws_url = target.get("webSocketDebuggerUrl")
        if not ws_url:
            raise RuntimeError(f"目标标签页缺少 webSocketDebuggerUrl: {target}")

        self.trace_path.parent.mkdir(parents=True, exist_ok=True)
        mode = "w" if reset else "a"
        self._trace_fp = self.trace_path.open(mode, encoding="utf-8")

        client = CdpClient(ws_url)
        client.connect()
        self._client = client
        client.add_event_listener(self._on_cdp_event)
        client.call("Page.enable", timeout=5.0)
        client.call("Network.enable", timeout=5.0)
        self._ensure_isolated_world()

        print("=== 天元全流程被动 DOM + 点击 + 接口录制已启动（零页面污染，F5 自动重挂） ===", flush=True)
        print(f"绑定页面: {target.get('url', '')}", flush=True)
        print(f"输出轨迹: {self.trace_path}", flush=True)
        print("请直接在 Chrome 中正常操作（开房→设置→选天元→准备→选250哈迪斯→开战→战内技能/表情/召唤/Guard/药水/FC/Attack→撤退）。", flush=True)
        print("全部操作完成后按 Ctrl+C 停止并自动生成摘要清单。\n", flush=True)

        try:
            while client.alive:
                raw = self._eval_isolated(DRAIN_RECORDER_JS)
                if raw is None:
                    self._ensure_isolated_world()
                    raw = self._eval_isolated(DRAIN_RECORDER_JS)
                if isinstance(raw, str) and raw:
                    try:
                        events = json.loads(raw)
                    except ValueError:
                        events = []
                    for ev in events:
                        self._handle_dom_event(ev)
                time.sleep(0.18)
        except KeyboardInterrupt:
            print("\n收到 Ctrl+C，正在收尾并生成可读摘要…", flush=True)
        finally:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass
            if self._trace_fp is not None:
                self._trace_fp.close()
                self._trace_fp = None

        digest_md = build_digest_md(self.trace_path, self.digest_path)
        lines_cnt = len(digest_md.splitlines())
        print(f"录制完成！轨迹文件: {self.trace_path}", flush=True)
        print(f"摘要清单: {self.digest_path} ({lines_cnt} 行)", flush=True)

    def _handle_dom_event(self, ev: dict[str, Any]) -> None:
        etype = ev.get("type")
        if etype == "screen":
            scr = ev.get("screen") or {}
            sid = ev.get("screenId")
            self._write_rec(ev)
            pop_hdrs = [p.get("header") or p.get("rootCls", "")[:24] for p in (scr.get("popups") or [])]
            g_cnt = sum(len(v or []) for v in (scr.get("groups") or {}).values())
            pop_s = f" popups={pop_hdrs}" if pop_hdrs else ""
            print(
                f"[{_now_ts()}] [VIEW #{sid:02d}] {scr.get('hash', '')} ({scr.get('vw')}x{scr.get('vh')}) controls={g_cnt}{pop_s}",
                flush=True,
            )
        elif etype == "click_down":
            cid = int(ev.get("clickId") or 0)
            self._pending_clicks[cid] = ev
            self._write_rec(ev)
            best = _pick_best_click_node(ev.get("chain") or [])
            print(
                f"[{_now_ts()}] [CLICK] {ev.get('hash', '')} @({ev.get('x')},{ev.get('y')}) -> {_short_node_desc(best)}",
                flush=True,
            )
        elif etype == "click_up":
            self._write_rec(ev)
            hold_ms = int(ev.get("holdMs") or 0)
            if hold_ms >= 450:
                print(f"[{_now_ts()}] [HOLD ] click#{ev.get('clickId')} 长按 {hold_ms}ms!", flush=True)
        elif etype == "form_change":
            self._write_rec(ev)
            t = ev.get("target") or {}
            val_s = t.get("selectedText") or t.get("value") or ("checked=" + str(t.get("checked")))
            print(
                f"[{_now_ts()}] [FORM ] {ev.get('hash', '')} {_short_node_desc(t)} => {val_s}",
                flush=True,
            )


def build_digest_md(trace_path: Path, digest_path: Path) -> str:
    """将 tengen_dom_trace.jsonl 汇总为紧凑可读的 Markdown 清单（点击时间线 + 去重页面控件图谱）。"""
    records: list[dict[str, Any]] = []
    if trace_path.is_file():
        for line in trace_path.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                records.append(json.loads(s))
            except ValueError:
                continue

    # 按顺序就近配对 click_down 与 click_up（页面刷新后 clickId 会从 1 重置，不能按全局 clickId 建字典）
    hold_by_rec_idx: dict[int, int] = {}
    pending_down_idx: int | None = None
    pending_down_cid: int | None = None
    for idx, r in enumerate(records):
        rt = r.get("type")
        if rt == "navigate":
            pending_down_idx = None
            pending_down_cid = None
        elif rt == "click_down":
            pending_down_idx = idx
            pending_down_cid = int(r.get("clickId") or 0)
        elif rt == "click_up":
            cid = int(r.get("clickId") or 0)
            if pending_down_idx is not None and pending_down_cid == cid:
                hold_by_rec_idx[pending_down_idx] = int(r.get("holdMs") or 0)
                pending_down_idx = None
                pending_down_cid = None

    lines: list[str] = [
        "# 天元全流程 DOM & 点击录制摘要",
        "",
        f"- 原始轨迹：`{trace_path}`（共 {len(records)} 条事件）",
        "",
        "## 1. 操作时间线（点击 / 长按 / 表单 / 接口 / 跳转）",
        "",
        "| # | 时间 | 类型 | Hash / 路径 | 目标元素 / 内容 | 备注 |",
        "|---:|---|---|---|---|---|",
    ]

    screens: list[dict[str, Any]] = []
    step_no = 0
    for idx, r in enumerate(records):
        rt = r.get("type")
        ts = r.get("ts") or ""
        if rt == "screen":
            screens.append(r)
        elif rt == "navigate":
            step_no += 1
            url = str(r.get("url") or "").replace("|", "/")
            lines.append(f"| {step_no} | {ts} | NAV | `{url}` | 页面跳转/刷新 | - |")
        elif rt == "click_down":
            step_no += 1
            hold = hold_by_rec_idx.get(idx, 0)
            tag_type = f"HOLD({hold}ms)" if hold >= 450 else f"CLICK({hold}ms)"
            best = _pick_best_click_node(r.get("chain") or [])
            desc = _short_node_desc(best).replace("|", "/")
            h = str(r.get("hash") or "").replace("|", "/")
            lines.append(f"| {step_no} | {ts} | {tag_type} | `{h}` | `{desc}` | @({r.get('x')},{r.get('y')}) view#{r.get('screenId')} |")
        elif rt == "form_change":
            step_no += 1
            t = r.get("target") or {}
            desc = _short_node_desc(t).replace("|", "/")
            val = str(t.get("selectedText") or t.get("value") or t.get("checked")).replace("|", "/")
            h = str(r.get("hash") or "").replace("|", "/")
            lines.append(f"| {step_no} | {ts} | FORM | `{h}` | `{desc}` | 值=`{val}` |")
        elif rt == "api_req":
            step_no += 1
            path = str(r.get("path") or "").replace("|", "/")
            post = r.get("post")
            post_s = json.dumps(post, ensure_ascii=False)[:100].replace("|", "/") if post else "-"
            lines.append(f"| {step_no} | {ts} | API | `{r.get('method')} {path}` | `{post_s}` | - |")

    lines.extend(["", "## 2. 捕获的独立界面与未点击同屏控件清单", ""])
    for sc in screens:
        sid = sc.get("screenId")
        scr = sc.get("screen") or {}
        lines.append(f"### View #{sid} — `{scr.get('hash', '')}` ({scr.get('vw')}x{scr.get('vh')}) [{sc.get('trigger')}]")
        if scr.get("href"):
            lines.append(f"- URL: `{scr.get('href')}`")
        for pop in scr.get("popups") or []:
            lines.append(f"- **Popup** `{pop.get('rootCls', '')}` | header=`{pop.get('header', '')}` | body=`{pop.get('body', '')}`")
            for c in (pop.get("controls") or [])[:20]:
                lines.append(f"  - `{_short_node_desc(c)}` rect={c.get('rect')}")
        for grp_name, items in (scr.get("groups") or {}).items():
            if not items:
                continue
            lines.append(f"- **{grp_name}** ({len(items)})")
            for c in items[:25]:
                extra = ""
                if c.get("options"):
                    opts = ", ".join(f"{o['v']}:{o['t']}" + ("*" if o.get("sel") else "") for o in c["options"][:12])
                    extra = f" options=[{opts}]"
                lines.append(f"  - `{_short_node_desc(c)}` rect={c.get('rect')}{extra}")
        lines.append("")

    md = "\n".join(lines) + "\n"
    digest_path.parent.mkdir(parents=True, exist_ok=True)
    digest_path.write_text(md, encoding="utf-8")
    return md


# ---------------- 兼容旧单次/交互快照模式 ----------------

def capture_once(endpoint: str, url_match: str, label: str) -> dict[str, Any]:
    target = discover_target(endpoint, url_match)
    ws_url = target.get("webSocketDebuggerUrl")
    if not ws_url:
        raise RuntimeError(f"目标标签页缺少 webSocketDebuggerUrl: {target}")
    client = CdpClient(ws_url)
    client.connect()
    try:
        raw = client.evaluate(PROBE_DOM_JS, timeout=6.0)
    finally:
        client.close()
    parsed = json.loads(raw) if isinstance(raw, str) else {}
    return {
        "label": label,
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "target_url": target.get("url", ""),
        "data": parsed,
    }


def _load_store(out_path: Path) -> dict[str, Any]:
    if out_path.is_file():
        try:
            obj = json.loads(out_path.read_text(encoding="utf-8"))
            if isinstance(obj, dict) and isinstance(obj.get("captures"), list):
                return obj
        except (OSError, ValueError):
            pass
    return {"version": 1, "captures": []}


def _save_store(out_path: Path, store: dict[str, Any]) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(store, ensure_ascii=False, indent=2), encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description="天元全自动只读 DOM + 点击 + 接口测绘工具")
    ap.add_argument("--endpoint", default="http://127.0.0.1:9222", help="Chrome CDP 调试端点")
    ap.add_argument("--url-match", default="granbluefantasy", help="GBF 主战页 URL 匹配串")
    ap.add_argument("--record", action="store_true", help="全程被动录制点击、长按、弹窗、表单、同屏控件与 API（推荐）")
    ap.add_argument("--trace-out", default=str(DEFAULT_TRACE), help="全程录制轨迹 JSONL 输出路径")
    ap.add_argument("--digest-out", default=str(DEFAULT_DIGEST), help="全程录制可读摘要 Markdown 输出路径")
    ap.add_argument("--label", default="", help="单次采集场景标签")
    ap.add_argument("--interactive", action="store_true", help="交互式逐画面采集")
    ap.add_argument("--out", default=str(DEFAULT_OUT), help="单次采集输出 JSON 路径")
    ap.add_argument("--reset", action="store_true", help="清空旧记录重新开始")
    args = ap.parse_args()

    if args.record:
        rec = PassiveDomRecorder(
            args.endpoint,
            args.url_match,
            Path(args.trace_out),
            Path(args.digest_out),
        )
        rec.run(reset=args.reset)
        return 0

    out_path = Path(args.out)
    store = {"version": 1, "captures": []} if args.reset else _load_store(out_path)
    if args.interactive:
        print("=== 单点交互采集模式（输入标签按回车，q 退出） ===")
        idx = 1
        while True:
            try:
                raw_in = input(f"场景标签 [默认 scene_{idx} | q 退出]: ").strip()
            except (EOFError, KeyboardInterrupt):
                break
            if raw_in.lower() in ("q", "quit", "exit"):
                break
            lbl = raw_in or f"scene_{idx}"
            snap = capture_once(args.endpoint, args.url_match, lbl)
            store["captures"].append(snap)
            _save_store(out_path, store)
            print(f"  [OK] {lbl} hash={(snap.get('data') or {}).get('hash', '')}")
            idx += 1
        return 0

    lbl = args.label or "snapshot"
    snap = capture_once(args.endpoint, args.url_match, lbl)
    store["captures"].append(snap)
    _save_store(out_path, store)
    print(f"[OK] {lbl} -> {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
