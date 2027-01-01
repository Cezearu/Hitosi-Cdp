"""超级按键精灵（SuperKey）集成模块。

保留原 app/superkey/superkey.py 全部经实战验证的点击与探测逻辑：
  - Supporter 页：蓝色 OK 延迟 + 1~3 随机连击 + 平滑鼠标曲线 + 超时重试
  - Raid 页：LOADING → READY_TAP（20±5ms 扩展区连点 + AUTO 生效判定）→ FIGHTING
  - 两种模式：F10（兜底点攻擊）/ F9（FULL 像素亮度双确认兜底）
  - Extra 页：从 supporter_raid 进入后自动纯键鼠吃 ソウルシード 补豆

一体化增强：
  - 共享 GbfSession（无需独立 WebSocket 连接）；
  - 全部关键参数实时读取 ConfigStore（修改即生效）；
  - Supporter 页顺带探测「画像認証」弹窗，验证码出现时最高优先级冻结全部点击；
  - Navigator 正在执行跳转/刷新期间自动避让，消除点击与跳转撞车；
  - 预留 run_bp_refill_flow() 供 Phase 3 河道自动加入直接同步串联调用。
"""

from __future__ import annotations

import base64
import collections
import math
import random
import re
import threading
import time
from typing import Callable

from core.captcha import CaptchaGuard
from core.cdp import CdpError
from core.config import ConfigStore
from core.logger import LogBus
from core.navigator import Navigator
from core.network_bus import BattleActionEvent, NetworkBus
from core.pngmini import png_rect_average_rgb
from core.session import GbfSession

__all__ = ["BattleCtx", "SuperKeyModule", "DETECT_PAGE_JS"]

# 顶层路由只读探测：按 location.hash 分流，并同步检测选人页画像認証弹窗
DETECT_PAGE_JS = r"""
(() => {
  const hash = location.hash || '';
  const href = location.href || '';
  const supRe = /supporter/i;
  const raidRe = /(^#|\/)raid/i;
  const extraRe = /^#quest\/extra(\/|$|\?)/i;

  const isBrowserError = (
    location.protocol === 'chrome-error:' ||
    href.indexOf('chrome-error://') === 0 ||
    !!document.querySelector('#main-frame-error, .neterror, #sub-frame-error') ||
    (document.readyState === 'complete' &&
      !document.querySelector('#wrapper, .contents, .cnt-global-header, #cnt-global-header') &&
      /\b(502|503|504)\b|bad gateway|service unavailable|gateway time-?out/i.test((document.body && document.body.innerText) || ''))
  );
  if (isBrowserError) {
    return JSON.stringify({
      page: 'error', hash, href, browserError: true,
      popupHeader: '', popupBody: '', popupBtns: [], captcha: false,
    });
  }

  const vis = el => {
    if (!el) return false;
    const s = getComputedStyle(el);
    return s.display !== 'none' && s.visibility !== 'hidden' && parseFloat(s.opacity || '1') > 0;
  };

  const collectBtns = root => {
    const btns = [];
    if (!root) return btns;
    const seenBtns = new Set();
    for (const b of root.querySelectorAll('.btn-usual-ok, .btn-usual-close, .btn-usual-cancel, .btn-usual-text, .btn-command-forward, .prt-popup-footer [class*="btn-"]')) {
      if (seenBtns.has(b)) continue;
      seenBtns.add(b);
      if (vis(b)) {
        const t = (b.textContent || '').replace(/\s+/g, ' ').trim();
        btns.push(t || String(b.className || '').trim().slice(0, 40));
      }
    }
    return btns;
  };

  const findVisiblePopup = () => {
    const nodes = document.querySelectorAll('.prt-popup-header');
    for (const el of nodes) {
      if (el.offsetParent !== null || el.getClientRects().length > 0) {
        if (vis(el)) {
          const root = el.closest('.popup-view-root, .pop-usual') || el.parentElement;
          const bodyEl = root ? root.querySelector('.prt-popup-body, .txt-popup-body') : null;
          return {
            header: (el.textContent || '').trim(),
            body: bodyEl ? (bodyEl.textContent || '').replace(/\s+/g, ' ').trim() : '',
            btns: collectBtns(root),
            root,
          };
        }
      }
    }
    for (const root of document.querySelectorAll('.pop-usual.pop-show, .popup-view-root .pop-show')) {
      if ((root.offsetParent !== null || root.getClientRects().length > 0) && vis(root)) {
        const bodyEl = root.querySelector('.prt-popup-body, .txt-popup-body');
        const bodyText = bodyEl ? (bodyEl.textContent || '').replace(/\s+/g, ' ').trim() : '';
        if (bodyText) {
          const hdrEl = root.querySelector('.prt-popup-header');
          return {
            header: hdrEl ? (hdrEl.textContent || '').trim() : '',
            body: bodyText,
            btns: collectBtns(root),
            root,
          };
        }
      }
    }
    return { header: '', body: '', btns: [], root: null };
  };

  if (supRe.test(hash)) {
    const pop = findVisiblePopup();
    const popupHeader = pop.header;
    const popupBody = pop.body;
    const captcha = popupHeader.indexOf('画像認証') !== -1;
    const bpAfterEl = document.querySelector('.txt-stamina-after');
    const bpAfterRaw = bpAfterEl ? parseInt(bpAfterEl.textContent, 10) : NaN;
    const staminaAfter = isNaN(bpAfterRaw) ? null : bpAfterRaw;
    let ok = null;
    if (!captcha) {
      for (const el of document.querySelectorAll('.btn-usual-ok.se-quest-start, .prt-btn-deck .btn-usual-ok')) {
        const r = el.getBoundingClientRect();
        if (r.width < 10 || r.height < 10) continue;
        const cs = getComputedStyle(el);
        if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity || '1') === 0) continue;
        if (cs.pointerEvents === 'none') continue;
        if (el.classList.contains('disable') || el.classList.contains('btn-disable')) continue;
        if (el.getAttribute('aria-disabled') === 'true') continue;
        const cx = r.left + r.width / 2, cy = r.top + r.height / 2;
        if (cx <= 0 || cy <= 0 || cx >= innerWidth || cy >= innerHeight) continue;
        const hit = document.elementFromPoint(cx, cy);
        if (!hit || !(hit === el || el.contains(hit) || hit.contains(el))) continue;
        ok = { x: r.left, y: r.top, w: r.width, h: r.height, cls: String(el.className) };
        break;
      }
    }
    return JSON.stringify({
      page: 'supporter', hash, href,
      popupHeader, popupBody, popupBtns: pop.btns, captcha, staminaAfter, ok,
      vw: innerWidth, vh: innerHeight,
    });
  }

  if (extraRe.test(hash)) {
    const bpValEl = document.querySelector('.prt-user-bp-value');
    const bpRaw = bpValEl ? bpValEl.getAttribute('data-current-bp') : null;
    const bp = (bpRaw !== null && /^\d+$/.test(bpRaw)) ? parseInt(bpRaw, 10) : null;
    const bpBtn = document.querySelector('.prt-user-bp');
    const br = bpBtn ? bpBtn.getBoundingClientRect() : null;
    const bpBox = (br && br.width > 10 && br.height > 10 && vis(bpBtn))
      ? { x: br.left, y: br.top, w: br.width, h: br.height }
      : null;
    const pop = findVisiblePopup();
    return JSON.stringify({
      page: 'extra', hash, href, bp, bpBox,
      popupHeader: pop.header, popupBody: pop.body, popupBtns: pop.btns,
      vw: innerWidth, vh: innerHeight,
    });
  }

  if (!raidRe.test(hash)) {
    const pop = findVisiblePopup();
    const isTrialLobby = /^#lobby\/room\/\d+/.test(hash) &&
      !!(document.body && (document.body.innerText || '').indexOf('トライアルモード') !== -1);
    return JSON.stringify({
      page: 'other', hash, href,
      popupHeader: pop.header, popupBody: pop.body, popupBtns: pop.btns,
      isTrialLobby,
    });
  }

  // ---- RAID 页面 ----
  const pop = findVisiblePopup();
  const popupHeader = pop.header;
  const popupBody = pop.body;
  const popupBtns = pop.btns;
  const rd = document.querySelector('.prt-ready');
  const rr = rd ? rd.getBoundingClientRect() : null;
  const ready = !!rr && rr.width > 0 && rr.height > 0 && vis(rd);

  const ta = document.querySelector('.main-tap-area');
  const tr = ta ? ta.getBoundingClientRect() : null;
  const tap = tr && tr.width > 10 && tr.height > 10
    ? { x: tr.left, y: tr.top, w: tr.width, h: tr.height, cls: String(ta.className) }
    : null;

  let auto = false;
  const scope = document.querySelector('.prt-auto-setting');
  if (scope && vis(scope)) {
    const btn = scope.querySelector('.btn-ready-auto');
    if (btn && vis(btn)) {
      const br = btn.getBoundingClientRect();
      if (br.width > 0 && br.height > 0) auto = true;
    }
    if (!auto && /(^|\s)(on|active)(\s|$)/.test(String(scope.className))) auto = true;
    if (!auto) {
      const pool = [scope].concat(Array.from(scope.querySelectorAll('*')));
      for (const el of pool) {
        const t = (el.textContent || '').replace(/\s+/g, ' ').trim();
        if (t && t.length <= 24 && /^AUTO/.test(t) && vis(el)) { auto = true; break; }
      }
    }
  }

  // 贯彻 GBF 回合制底层语义：攻击与取消同时 display-off = 我方回合已 A 出去
  const atkEl = document.querySelector('.btn-attack-start');
  const cancelEl = document.querySelector('.btn-attack-cancel');
  const attackDispatched = !!(
    atkEl && cancelEl &&
    atkEl.classList.contains('display-off') &&
    cancelEl.classList.contains('display-off')
  );

  let attack = null;
  for (const el of document.querySelectorAll('.btn-attack-start')) {
    const r = el.getBoundingClientRect();
    if (r.width < 40 || r.height < 20) continue;
    const cs = getComputedStyle(el);
    if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity || '1') === 0) continue;
    if (cs.pointerEvents === 'none') continue;
    if (el.classList.contains('display-off') || el.classList.contains('btn-disable')) continue;
    const cx = r.left + r.width / 2, cy = r.top + r.height / 2;
    if (cx <= 0 || cy <= 0 || cx >= innerWidth || cy >= innerHeight) continue;
    const hit = document.elementFromPoint(cx, cy);
    if (!hit || !(hit === el || el.contains(hit) || hit.contains(el))) continue;
    attack = { x: r.left, y: r.top, w: r.width, h: r.height, cls: String(el.className) };
    break;
  }

  let full = null;
  const fa = document.querySelector('.btn-auto');
  if (fa) {
    const fr = fa.getBoundingClientRect();
    const fcs = getComputedStyle(fa);
    if (fr.width > 20 && fr.height > 10 && vis(fa) && parseFloat(fcs.opacity || '1') >= 0.9 && fcs.pointerEvents !== 'none') {
      full = {
        x: fr.left,
        y: fr.top,
        w: fr.width,
        h: fr.height,
        sx: window.scrollX || 0,
        sy: window.scrollY || 0,
        cls: String(fa.className),
      };
    }
  }

  // 多 Wave 单人本判定
  let wave = { isWave: false, current: 0, max: 0 };
  const humanEl = document.getElementById('prt-total-human');
  if (humanEl && humanEl.style.display === 'none') {
    let curW = 1, maxW = 1;
    const wp = document.getElementById('prt-wave-num');
    const ic = wp ? wp.querySelector('.txt-info-num') : null;
    if (ic) {
      const divs = ic.querySelectorAll('div[class^="num-info"]');
      if (divs.length >= 2) {
        const m0 = divs[0].className.match(/num-info-?(\d+)/);
        const m1 = divs[1].className.match(/num-info-?(\d+)/);
        curW = m0 ? (parseInt(m0[1], 10) || 1) : 1;
        maxW = m1 ? (parseInt(m1[1], 10) || 1) : 1;
      }
    }
    wave = { isWave: true, current: curW, max: maxW };
  }

  // 1号位角色 HP（团灭检测）+ 真实战斗状态指纹（可靠心跳，不受倒计时时钟干扰）
  const char0El = document.querySelector('.btn-command-character.lis-character0 .txt-hp-value');
  const char0Raw = char0El ? parseInt(char0El.textContent, 10) : NaN;
  const char0Hp = isNaN(char0Raw) ? null : char0Raw;

  const bossHpEl = document.querySelector('.txt-gauge-value, .prt-gauge-hp-inner');
  const bossHpSig = bossHpEl
    ? ((bossHpEl.textContent || '').trim() || (bossHpEl.style && bossHpEl.style.width) || '')
    : '';
  const turnEl = document.querySelector('.prt-turn-info .prt-number');
  const turnSig = turnEl ? Array.from(turnEl.querySelectorAll('div')).map(d => d.className).join(',') : '';

  // 团灭应援弹窗（header 含 参戦メンバーの応援）：定位非取消/非关闭的应援确认按钮
  let cheerBtn = null;
  if (popupHeader.indexOf('参戦メンバーの応援') !== -1 && pop.root) {
    const cands = [];
    const seenC = new Set();
    for (const sel of ['[class*="btn-cheer"]', '.btn-usual-cheer', '.btn-usual-ok', '.prt-popup-footer [class*="btn-"]', '[class*="btn-"]', 'button', 'a']) {
      for (const b of pop.root.querySelectorAll(sel)) {
        if (seenC.has(b)) continue;
        const cls = String(b.className || '');
        if ((sel === 'button' || sel === 'a') && (b.textContent || '').indexOf('応援') === -1) continue;
        seenC.add(b);
        cands.push(b);
      }
    }
    for (const b of cands) {
      const cls = String(b.className || '');
      if (/(cancel|close|disable)/i.test(cls)) continue;
      if (!vis(b)) continue;
      const cs = getComputedStyle(b);
      if (cs.pointerEvents === 'none') continue;
      const r = b.getBoundingClientRect();
      if (r.width < 40 || r.height < 20) continue;
      const cx = r.left + r.width / 2, cy = r.top + r.height / 2;
      if (cx <= 0 || cy <= 0 || cx >= innerWidth || cy >= innerHeight) continue;
      const hit = document.elementFromPoint(cx, cy);
      if (!hit || !(hit === b || b.contains(hit) || hit.contains(b))) continue;
      cheerBtn = { x: r.left, y: r.top, w: r.width, h: r.height, cls: cls.trim().slice(0, 60) };
      break;
    }
  }

  return JSON.stringify({
    page: 'raid', hash, href,
    popupHeader, popupBody, popupBtns, cheerBtn, ready, tap, auto,
    attack, full, attackDispatched, wave,
    char0Hp, bossHpSig, turnSig,
    vw: innerWidth, vh: innerHeight,
  });
})()
"""

# READY_TAP 专用超轻探测：降低连点期评估开销
DETECT_READY_JS = r"""
(() => {
  const hash = location.hash || '';
  const vis = el => {
    if (!el) return false;
    const s = getComputedStyle(el);
    return s.display !== 'none' && s.visibility !== 'hidden' && parseFloat(s.opacity || '1') > 0;
  };
  const rd = document.querySelector('.prt-ready');
  const rr = rd ? rd.getBoundingClientRect() : null;
  const ready = !!rr && rr.width > 0 && rr.height > 0 && vis(rd);

  const ta = document.querySelector('.main-tap-area');
  const tr = ta ? ta.getBoundingClientRect() : null;
  const tap = tr && tr.width > 10 && tr.height > 10
    ? { x: tr.left, y: tr.top, w: tr.width, h: tr.height }
    : null;

  let auto = false;
  const scope = document.querySelector('.prt-auto-setting');
  if (scope && vis(scope)) {
    const btn = scope.querySelector('.btn-ready-auto');
    if (btn && vis(btn)) {
      const br = btn.getBoundingClientRect();
      if (br.width > 0 && br.height > 0) auto = true;
    }
    if (!auto && /(^|\s)(on|active)(\s|$)/.test(String(scope.className))) auto = true;
    if (!auto) {
      const pool = [scope].concat(Array.from(scope.querySelectorAll('*')));
      for (const el of pool) {
        const t = (el.textContent || '').replace(/\s+/g, ' ').trim();
        if (t && t.length <= 24 && /^AUTO/.test(t) && vis(el)) { auto = true; break; }
      }
    }
  }
  let captcha = false;
  for (const el of document.querySelectorAll('.prt-popup-header')) {
    const r = el.getBoundingClientRect();
    if (r.width > 10 && r.height > 10 && vis(el)) {
      if ((el.textContent || '').indexOf('画像認証') !== -1) {
        captcha = true;
        break;
      }
    }
  }
  return JSON.stringify({ hash, href: location.href || '', ready, tap, auto, captcha, vw: innerWidth, vh: innerHeight });
})()
"""

# BP 回復弹窗只读探测
DETECT_BP_MODAL_JS = r"""
(() => {
  const vis = el => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    return r.width > 5 && r.height > 5 && cs.display !== 'none' && cs.visibility !== 'hidden';
  };
  const pop = document.querySelector('.pop-recover-stamina.pop-show');
  let seed = null;
  if (pop && vis(pop)) {
    const cards = Array.from(pop.querySelectorAll('.prt-item-disp'));
    const card = cards.find(el => {
      const nm = el.querySelector('.txt-item-name');
      return nm && nm.textContent.trim() === 'ソウルシード';
    });
    if (card) {
      const sel = card.querySelector('select.use-item-num');
      const btn = card.querySelector('.btn-use-item');
      const sr = sel ? sel.getBoundingClientRect() : null;
      const br = btn ? btn.getBoundingClientRect() : null;
      seed = {
        hasSelect: !!sel && vis(sel),
        curVal: sel ? sel.value : null,
        maxVal: (sel && sel.options.length) ? sel.options[sel.options.length - 1].value : null,
        selBox: (sr && sr.width > 5) ? { x: sr.left, y: sr.top, w: sr.width, h: sr.height } : null,
        btnBox: (br && br.width > 5) ? { x: br.left, y: br.top, w: br.width, h: br.height } : null,
        afterPoint: ((card.querySelector('.txt-after-point') || {}).textContent || '').trim(),
        afterNum: ((card.querySelector('.txt-after-num') || {}).textContent || '').trim(),
      };
    }
  }
  const donePop = document.querySelector('.pop-complete-recover-stamina.pop-show');
  let done = null;
  if (donePop && vis(donePop)) {
    const okBtn = donePop.querySelector('.btn-usual-ok, .btn-usual-close');
    const or = okBtn ? okBtn.getBoundingClientRect() : null;
    done = {
      text: (donePop.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 140),
      okBox: (or && or.width > 5 && vis(okBtn)) ? { x: or.left, y: or.top, w: or.width, h: or.height } : null,
    };
  }
  return JSON.stringify({ popOpen: !!pop && vis(pop), seed, done, vw: innerWidth, vh: innerHeight });
})()
"""

# 通用顶部状态栏 BP 只读探测（同时兼容 #quest/assist、#quest/extra 等所有任务页）
DETECT_BP_HEADER_JS = r"""
(() => {
  const hash = location.hash || '';
  const vis = el => {
    if (!el) return false;
    const s = getComputedStyle(el);
    return s.display !== 'none' && s.visibility !== 'hidden' && parseFloat(s.opacity || '1') > 0;
  };
  const bpValEl = document.querySelector('.prt-user-bp-value');
  let bp = null;
  if (bpValEl) {
    const bpRaw = bpValEl.getAttribute('data-current-bp');
    if (bpRaw !== null && /^\d+$/.test(bpRaw)) {
      bp = parseInt(bpRaw, 10);
    } else {
      const m = (bpValEl.textContent || '').match(/\d+/);
      if (m) bp = parseInt(m[0], 10);
    }
  }
  const bpBtn = document.querySelector('.prt-user-bp');
  const br = bpBtn ? bpBtn.getBoundingClientRect() : null;
  const bpBox = (br && br.width > 10 && br.height > 10 && vis(bpBtn))
    ? { x: br.left, y: br.top, w: br.width, h: br.height }
    : null;
  return JSON.stringify({ hash, bp, bpBox, vw: innerWidth, vh: innerHeight });
})()
"""

# 仅在弹窗内按钮超出当前视口时平滑滚入视野
SCROLL_SEED_BTN_JS = r"""
(() => {
  const pop = document.querySelector('.pop-recover-stamina.pop-show');
  if (!pop) return false;
  const cards = Array.from(pop.querySelectorAll('.prt-item-disp'));
  const card = cards.find(el => {
    const nm = el.querySelector('.txt-item-name');
    return nm && nm.textContent.trim() === 'ソウルシード';
  });
  const btn = card ? card.querySelector('.btn-use-item') : null;
  if (!btn) return false;
  btn.scrollIntoView({ block: 'center', inline: 'nearest' });
  return true;
})()
"""

# 战斗页「救援依頼（放野）」入口按钮与弹窗确认按钮只读探测（并记录弹窗按钮清单便于实机校验）
DETECT_BACKUP_JS = r"""
(() => {
  const hash = location.hash || '';
  const vis = el => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    return r.width > 8 && r.height > 8
      && cs.display !== 'none' && cs.visibility !== 'hidden'
      && parseFloat(cs.opacity || '1') > 0 && cs.pointerEvents !== 'none';
  };
  const toBox = el => {
    if (!vis(el)) return null;
    const r = el.getBoundingClientRect();
    return { x: r.left, y: r.top, w: r.width, h: r.height, cls: String(el.className || '').trim().slice(0, 60) };
  };

  let entryBtn = null;
  for (const sel of ['.btn-assist', '[class*="btn-assist"]']) {
    for (const el of document.querySelectorAll(sel)) {
      const cls = String(el.className || '');
      if (/(disable|off)/i.test(cls)) continue;
      const box = toBox(el);
      if (box) { entryBtn = box; break; }
    }
    if (entryBtn) break;
  }

  let continuePopup = false;
  let cheerDismissBtn = null;
  let popup = null;
  for (const hdr of document.querySelectorAll('.prt-popup-header')) {
    if (!vis(hdr)) continue;
    const htxt = (hdr.textContent || '').replace(/\s+/g, ' ').trim();
    if (htxt.indexOf('コンティニュー') !== -1) {
      continuePopup = true;
      continue;
    }
    const root = hdr.closest('.popup-view-root, .pop-usual, .pop-raid-assist') || hdr.parentElement;
    const bodyEl = root ? root.querySelector('.prt-popup-body') : null;
    const btxt = bodyEl ? (bodyEl.textContent || '').replace(/\s+/g, ' ').trim() : '';
    if (htxt.indexOf('参戦メンバーの応援') !== -1 && root && !cheerDismissBtn) {
      const cancelEl = root.querySelector('.btn-usual-cancel, .btn-usual-close');
      const cbox = toBox(cancelEl);
      if (cbox) cheerDismissBtn = cbox;
      continue;
    }
    if (htxt.indexOf('応援') !== -1 && btxt.indexOf('応援しました') !== -1 && root && !cheerDismissBtn) {
      const okEl = root.querySelector('.btn-usual-ok, .btn-usual-close, .btn-usual-cancel');
      const obox = toBox(okEl);
      if (obox) cheerDismissBtn = obox;
      continue;
    }
    if (htxt.indexOf('救援') === -1) continue;
    const btns = [];
    let confirmBtn = null;
    let closeBtn = null;
    const isDone = (
      btxt.indexOf('送りました') !== -1
      || btxt.indexOf('送信しました') !== -1
      || btxt.indexOf('依頼しました') !== -1
      || btxt.indexOf('出しました') !== -1
    );
    const unavailable = !isDone && (
      btxt.indexOf('できません') !== -1
      || btxt.indexOf('送れません') !== -1
      || btxt.indexOf('依頼できません') !== -1
      || /あと\s*\d+\s*分/.test(btxt)
    );
    if (root) {
      const seen = new Set();
      for (const b of root.querySelectorAll('.btn-usual-text, .btn-usual-ok, .btn-usual-close, .btn-usual-cancel, [class*="btn-"]')) {
        if (seen.has(b) || !vis(b)) continue;
        seen.add(b);
        const cls = String(b.className || '').trim();
        const txt = (b.textContent || '').replace(/\s+/g, ' ').trim();
        const box = toBox(b);
        if (!box) continue;
        btns.push({ cls: cls.slice(0, 50), text: txt.slice(0, 30) });
        if (/(close|cancel)/i.test(cls)) {
          if (!closeBtn) closeBtn = box;
          continue;
        }
        if (/(disable)/i.test(cls)) continue;
        if (!unavailable && (txt.indexOf('救援依頼') !== -1 || txt.indexOf('依頼') !== -1 || /btn-usual-text|btn-usual-ok/i.test(cls))) {
          if (!confirmBtn) confirmBtn = box;
        }
      }
    }
    popup = { header: htxt, body: btxt.slice(0, 140), isDone, unavailable, confirmBtn, closeBtn, btns: btns.slice(0, 8) };
    break;
  }

  return JSON.stringify({ hash, entryBtn, popup, continuePopup, cheerDismissBtn, vw: innerWidth, vh: innerHeight });
})()
"""

# 放野弹窗按钮超出视口时平滑滚入视野中心
SCROLL_BACKUP_BTN_JS = r"""
(() => {
  for (const hdr of document.querySelectorAll('.prt-popup-header')) {
    const cs = getComputedStyle(hdr);
    if (cs.display === 'none' || cs.visibility === 'hidden') continue;
    if ((hdr.textContent || '').indexOf('救援') === -1) continue;
    const root = hdr.closest('.popup-view-root, .pop-usual, .pop-raid-assist') || hdr.parentElement;
    if (!root) continue;
    const target = root.querySelector('.btn-usual-text, .btn-usual-ok');
    if (target) {
      target.scrollIntoView({ block: 'center', inline: 'nearest' });
      return true;
    }
  }
  const entry = document.querySelector('.btn-assist');
  if (entry) {
    entry.scrollIntoView({ block: 'center', inline: 'nearest' });
    return true;
  }
  return false;
})()
"""

_SUPPORTER_RAID_RE = re.compile(r"supporter_raid", re.I)
_MULTI_RAID_ID_RE = re.compile(r"#raid_multi/(\d+)")
_ANY_RAID_ID_RE = re.compile(r"#raid(?:_multi)?/([\w-]+)", re.I)
_RAID_HASH_RE = re.compile(r"(^#|/)raid", re.I)


class BattleCtx:
    """单场战斗（按 raid_hash 唯一标识）的状态上下文。"""

    LOADING = "loading"
    READY_TAP = "ready_tap"
    FIGHTING = "fighting"

    def __init__(self, raid_hash: str) -> None:
        self.raid_hash = raid_hash
        self.state = self.LOADING
        self.entered_at = time.monotonic()
        self.tap_started_at: float | None = None
        self.tap_count = 0
        self.acted = False
        self.ready_was_off = False
        self.counted = False
        self.waiting_since: float | None = None
        self.full_vis_since: float | None = None
        self.last_attack_at = 0.0
        self.last_full_at = 0.0
        self.last_cheer_at = 0.0
        self.full_probe_at = 0.0
        self.full_off_streak = 0
        self.full_state = ""
        self.loading_slow_logged = False


class SuperKeyModule:
    MAX_CACHED_BATTLES = 10

    def __init__(
        self,
        session: GbfSession,
        config: ConfigStore,
        logger: LogBus,
        navigator: Navigator,
        captcha: CaptchaGuard,
        network: NetworkBus | None = None,
        is_autohost_active: Callable[[], bool] | None = None,
    ) -> None:
        self.session = session
        self.config = config
        self.log = logger
        self.navigator = navigator
        self.captcha = captcha
        self.network = network
        self._is_autohost_active = is_autohost_active or (lambda: False)

        self.enabled = False
        self.mode = "attack"  # "attack" | "full"
        self.auto_bp = True
        self.dry_run = False
        # 由 AutoJoin 主动串联补豆 / AutoHost 放野点击时置 True，避免常规点击撞车
        self.external_bp_flow_active = False
        self.external_backup_flow_active = False
        self._bp_override_enabled = False

        # 定时结束倒计时状态（支持自动自发插播期间冻结暂停与回归后继续倒计时）
        self._timer_lock = threading.Lock()
        self._timer_deadline: float | None = None
        self._timer_paused_remaining_s: float | None = None
        self.last_started_at: float | None = None
        self.last_stopped_at: float | None = None
        self.last_stop_reason: str = ""
        self.last_mode: str = "attack"

        # 自动胜利信独立状态（不依赖 SuperKey 启动 / 不依赖河道加入总开关，按 raid_id 防重复）
        self._cheer_lock = threading.Lock()
        self._cheered_raid_ids: collections.OrderedDict[str, float] = collections.OrderedDict()
        self._cheer_reloaded_ids: collections.OrderedDict[str, float] = collections.OrderedDict()
        self._cheer_returning_id = ""
        self._last_cheer_click_at = 0.0

        # 页面与场次状态
        self._last_page = ""
        self._last_raid_hash = ""
        self._supporter_ok_clicked = False
        self._last_ok_at = 0.0
        self._bp_armed = False
        self._extra_wait_since: float | None = None
        self.battles: dict[str, BattleCtx] = {}
        self.active_battle: BattleCtx | None = None

        self._cursor: tuple[float, float] | None = None
        self._stop_flag = False
        self._repair_fallback_attack = False

        # 定时结束「本场收尾兜底」状态：倒计时归零若仍在副本中（含 READY 界面），继续完成当前战斗后再彻底停止
        self._drain_lock = threading.Lock()
        self._drain_pending = False
        self._drain_reason = ""
        self._drain_raid_id = ""
        self._drain_raid_hash = ""
        self._drain_started_at = 0.0
        self._drain_awaiting_raid_until = 0.0
        self._last_wave_info: dict[str, Any] = {"isWave": False, "current": 0, "max": 0}

        self.stats = {
            "cycles": 0,
            "phase1": 0,
            "phase2": 0,
            "attacks": 0,
            "fulls": 0,
            "cheers": 0,
            "bp_refills": 0,
            "errors": 0,
        }
        self.session.add_hash_listener(self._on_hash_changed)
        if self.network is not None:
            self.network.subscribe_battle_action(self._on_battle_action)

    def set_autohost_active_checker(self, fn: Callable[[], bool]) -> None:
        self._is_autohost_active = fn

    # ---------------- 定时倒计时（支持自动自发插播冻结与恢复） ----------------

    def set_timer(self, minutes: float) -> None:
        secs = max(1.0, float(minutes) * 60.0)
        with self._timer_lock:
            self._timer_deadline = time.monotonic() + secs
            self._timer_paused_remaining_s = None

    def set_timer_respecting_pause(self, minutes: float) -> float:
        """设定定时倒计时；若当前正因自发插播而冻结，则同步更新冻结剩余时长。"""
        secs = max(60.0, float(minutes) * 60.0)
        with self._timer_lock:
            if self._timer_paused_remaining_s is not None:
                self._timer_paused_remaining_s = secs
                self._timer_deadline = None
            else:
                self._timer_deadline = time.monotonic() + secs
                self._timer_paused_remaining_s = None
        return secs

    def adjust_timer(self, delta_minutes: float) -> float:
        """在当前剩余定时上增减分钟数（最小保底 1 分钟，不意外瞬间归零）。"""
        delta_s = float(delta_minutes) * 60.0
        now = time.monotonic()
        with self._timer_lock:
            if self._timer_paused_remaining_s is not None:
                new_rem = max(60.0, self._timer_paused_remaining_s + delta_s)
                self._timer_paused_remaining_s = new_rem
                return new_rem
            if self._timer_deadline is not None:
                cur_rem = max(0.0, self._timer_deadline - now)
                new_rem = max(60.0, cur_rem + delta_s)
                self._timer_deadline = now + new_rem
                return new_rem
            new_rem = max(60.0, delta_s)
            self._timer_deadline = now + new_rem
            return new_rem

    def clear_timer(self) -> None:
        with self._timer_lock:
            self._timer_deadline = None
            self._timer_paused_remaining_s = None

    def pause_timer(self, reason: str = "") -> float | None:
        with self._timer_lock:
            if self._timer_paused_remaining_s is not None:
                return self._timer_paused_remaining_s
            if self._timer_deadline is None:
                return None
            rem = max(0.0, self._timer_deadline - time.monotonic())
            self._timer_paused_remaining_s = rem
            self._timer_deadline = None
        if reason:
            self.log.info("SuperKey", f"定时倒计时已暂停（剩余 {int(rem // 60):02d}:{int(rem % 60):02d}，原因：{reason}）")
        return rem

    def resume_timer(self, reason: str = "") -> float | None:
        with self._timer_lock:
            rem = self._timer_paused_remaining_s
            if rem is None:
                return None
            self._timer_deadline = time.monotonic() + max(0.0, rem)
            self._timer_paused_remaining_s = None
        if reason:
            self.log.info("SuperKey", f"定时倒计时已恢复（剩余 {int(rem // 60):02d}:{int(rem % 60):02d}，原因：{reason}）")
        return rem

    def timer_remaining_s(self) -> tuple[float | None, bool]:
        """返回 (剩余秒数或None, 是否处于暂停冻结状态)。"""
        with self._timer_lock:
            if self._timer_paused_remaining_s is not None:
                return self._timer_paused_remaining_s, True
            if self._timer_deadline is not None:
                return self._timer_deadline - time.monotonic(), False
            return None, False

    # ---------------- 自动胜利信（独立下属功能） ----------------

    @property
    def auto_cheer_enabled(self) -> bool:
        return bool(self.config.get("sk_auto_cheer", False))

    @staticmethod
    def _extract_multi_raid_id(hash_str: str) -> str:
        m = _MULTI_RAID_ID_RE.search(hash_str or "")
        return m.group(1) if m else ""

    @staticmethod
    def _extract_any_raid_id(hash_str: str) -> str:
        m = _ANY_RAID_ID_RE.search(hash_str or "")
        return m.group(1) if m else ""

    @staticmethod
    def _is_raid_hash(hash_str: str) -> bool:
        h = hash_str or ""
        return bool(h and "#result" not in h and _RAID_HASH_RE.search(h))

    @property
    def is_draining(self) -> bool:
        return bool(self.enabled and self._drain_pending)

    def _clear_drain_state(self) -> None:
        with self._drain_lock:
            self._drain_pending = False
            self._drain_reason = ""
            self._drain_raid_id = ""
            self._drain_raid_hash = ""
            self._drain_started_at = 0.0
            self._drain_awaiting_raid_until = 0.0

    def _finish_drain_stop(self, detail: str) -> None:
        with self._drain_lock:
            if not self._drain_pending:
                return
            reason = self._drain_reason or "定时到"
        self.stop(f"{reason}·{detail}")

    def _check_drain_hash_change(self, new_hash: str) -> bool:
        """检查收尾期间页面路由变化：若已离开当前战斗或切换至其他副本则立即彻底停止。"""
        if not self.enabled or not self._drain_pending:
            return False
        now = time.monotonic()
        with self._drain_lock:
            awaiting = self._drain_awaiting_raid_until
            target_rid = self._drain_raid_id
        if awaiting > 0:
            if self._is_raid_hash(new_hash):
                rid = self._extract_any_raid_id(new_hash)
                with self._drain_lock:
                    self._drain_raid_hash = new_hash
                    self._drain_raid_id = rid
                    self._drain_awaiting_raid_until = 0.0
                self.log.info("SuperKey", f"定时收尾：已进入刚发起的副本 ({new_hash})，待本场结束后自动停止")
                return False
            if now >= awaiting:
                self._finish_drain_stop("未进入副本")
                return True
            return False

        if not self._is_raid_hash(new_hash):
            self._finish_drain_stop("本场战斗已结束")
            return True
        new_rid = self._extract_any_raid_id(new_hash)
        if target_rid and new_rid and new_rid != target_rid:
            self._finish_drain_stop("已离开原副本")
            return True
        return False

    def _on_hash_changed(self, _old_hash: str, new_hash: str) -> None:
        if self.enabled and self._drain_pending:
            self._check_drain_hash_change(new_hash)

    def on_external_raid_finished(self, raid_id: str) -> None:
        """接收后台自动收菜等外部结算通知：若正是正在收尾的副本，立刻结束 SuperKey。"""
        rid = str(raid_id or "").strip()
        if not rid or not self.enabled or not self._drain_pending:
            return
        with self._drain_lock:
            target_rid = self._drain_raid_id
        if target_rid and rid == target_rid:
            self._finish_drain_stop("本场战斗已结算")

    def request_graceful_stop(self, reason: str = "定时到") -> bool:
        """定时结束兜底入口：若当前处于副本中（含 READY 界面或刚点完 OK 正在进本），
        保持运行直至本场战斗彻底结束后再停止；否则立即停止。

        返回 True 表示已立即停止，False 表示进入收尾等待状态。
        """
        if not self.enabled:
            self._clear_drain_state()
            return True

        now = time.monotonic()
        cur_hash = self.session.current_hash or self._last_raid_hash or ""
        in_raid = self._is_raid_hash(cur_hash) and (self._last_page in ("", "raid"))
        just_clicked_ok = (
            not in_raid
            and self._last_page == "supporter"
            and self._supporter_ok_clicked
            and (now - self._last_ok_at) < 4.0
        )

        if not in_raid and not just_clicked_ok:
            self.stop(reason)
            return True

        with self._drain_lock:
            if self._drain_pending:
                return False
            self._drain_pending = True
            self._drain_reason = reason
            self._drain_started_at = now
            if in_raid:
                self._drain_raid_hash = cur_hash
                self._drain_raid_id = self._extract_any_raid_id(cur_hash)
                self._drain_awaiting_raid_until = 0.0
            else:
                self._drain_raid_hash = ""
                self._drain_raid_id = ""
                self._drain_awaiting_raid_until = now + 5.0

        if in_raid:
            self.log.info(
                "SuperKey",
                f"{reason}，检测到当前副本尚未结束 ({cur_hash})，保持运行直至本场战斗结束后自动停止",
            )
        else:
            self.log.info(
                "SuperKey",
                f"{reason}，刚点击选人页 OK，等待进入并完成本场战斗后自动停止",
            )
        return False

    def _is_raid_cheered(self, raid_id: str) -> bool:
        if not raid_id:
            return False
        with self._cheer_lock:
            return raid_id in self._cheered_raid_ids

    def _mark_raid_cheered(self, raid_id: str) -> None:
        if not raid_id:
            return
        with self._cheer_lock:
            self._cheered_raid_ids[raid_id] = time.monotonic()
            self._cheered_raid_ids.move_to_end(raid_id)
            while len(self._cheered_raid_ids) > 200:
                self._cheered_raid_ids.popitem(last=False)

    def _on_battle_action(self, ev: BattleActionEvent) -> None:
        """监听战斗动作回包：1) 自动胜利信团灭 F5；2) 定时收尾期间检测终局 WIN / 团灭 / 结算跳转即彻底停止。"""
        # 1. 自动胜利信（独立于 SuperKey 开关状态；自动自发运行期间让位防干扰）
        if (
            ev.has_lose
            and not ev.has_win
            and self.auto_cheer_enabled
            and not self.captcha.is_active
            and not self._is_autohost_active()
        ):
            cur_hash = self.session.current_hash or ""
            if "#raid_multi/" in cur_hash and "#result" not in cur_hash:
                raid_id = str(ev.raid_id or self._extract_multi_raid_id(cur_hash) or "").strip()
                if raid_id and not self._is_raid_cheered(raid_id):
                    now = time.monotonic()
                    should_reload = False
                    with self._cheer_lock:
                        prev_reload = self._cheer_reloaded_ids.get(raid_id)
                        if prev_reload is None or (now - prev_reload) >= 3.0:
                            self._cheer_reloaded_ids[raid_id] = now
                            self._cheer_reloaded_ids.move_to_end(raid_id)
                            while len(self._cheer_reloaded_ids) > 100:
                                self._cheer_reloaded_ids.popitem(last=False)
                            should_reload = True
                    if should_reload:
                        ev.claimed = True
                        delay_ms = random.randint(350, 650)
                        self.log.info(
                            "SuperKey",
                            f"自动胜利信：检测到团灭信号 (lose/{ev.kind}, raid={raid_id}) → {delay_ms}ms 后 F5 弹出应援窗",
                        )
                        self.navigator.reload(
                            expected_hash=cur_hash,
                            delay_ms=delay_ms,
                            reason="SuperKey:自动胜利信团灭刷新",
                        )

        # 2. 定时结束收尾兜底：确认当前战斗结束即停止 SuperKey
        if self.enabled and self._drain_pending:
            with self._drain_lock:
                awaiting = self._drain_awaiting_raid_until
                target_rid = self._drain_raid_id
            if awaiting == 0.0:
                same_raid = (not target_rid) or (not ev.raid_id) or (str(ev.raid_id) == target_rid)
                if same_raid:
                    if ev.has_win:
                        is_mid_wave = bool(self._last_wave_info.get("isWave")) and not ev.is_last_raid
                        if not is_mid_wave:
                            self._finish_drain_stop("本场战斗已胜利结束")
                            return
                    elif ev.has_lose:
                        self._finish_drain_stop("本场战斗已结束（团灭）")
                        return
                    elif isinstance(ev.raw, dict) and "#result" in str(ev.raw.get("redirect") or ""):
                        self._finish_drain_stop("本场战斗已结束（结算跳转）")
                        return

    def _schedule_cheer_return(self, raid_id: str) -> None:
        with self._cheer_lock:
            if raid_id and self._cheer_returning_id == raid_id:
                return
            self._cheer_returning_id = raid_id or "__active__"

        assist_url = f"{self.session.origin}/#quest/assist"
        d_min = int(self.config.get("aj_win_return_delay_min", 350))
        d_max = max(d_min, int(self.config.get("aj_win_return_delay_max", 750)))
        delay_ms = random.randint(max(0, d_min), max(0, d_max))
        self.log.info("SuperKey", f"自动胜利信：确认已完成应援 (raid={raid_id}) → {delay_ms}ms 后跳回河道")

        if delay_ms <= 0:
            try:
                self.navigator.jump_now(assist_url, reason="SuperKey:自动胜利信回河道")
            finally:
                with self._cheer_lock:
                    if self._cheer_returning_id == (raid_id or "__active__"):
                        self._cheer_returning_id = ""
            return

        def worker() -> None:
            try:
                time.sleep(delay_ms / 1000.0)
                if self.captcha.is_active:
                    return
                now_h = self.session.current_hash or ""
                if "#quest/assist" in now_h:
                    return
                self.navigator.jump_now(assist_url, reason="SuperKey:自动胜利信回河道")
            finally:
                with self._cheer_lock:
                    if self._cheer_returning_id == (raid_id or "__active__"):
                        self._cheer_returning_id = ""

        threading.Thread(target=worker, name="sk-cheer-return", daemon=True).start()

    def _handle_auto_cheer(self, info: dict) -> bool:
        """独立处理河道多人本的自动胜利信（无需启动 SuperKey，不受 F8/F9/F10 影响）。

        返回 True 表示当前帧已由安全护栏/自动胜利信接管，主流程不应继续执行常规攻击/FULL 点击。
        """
        if info.get("page") != "raid":
            return False
        popup_hdr = str(info.get("popupHeader", "") or "")
        # 大红续关弹窗最高安全保护：无论开关如何，严禁任何点击，绝不误吃エリクシール
        if "コンティニュー" in popup_hdr:
            return True

        if not self.auto_cheer_enabled or self.captcha.is_active or self.navigator.is_navigating or self._is_autohost_active():
            return False

        raid_id = self._extract_multi_raid_id(str(info.get("hash") or ""))
        if not raid_id:
            return False

        popup_body = str(info.get("popupBody", "") or "")
        already_cheered = self._is_raid_cheered(raid_id)

        # 1. 应援弹窗（参戦メンバーの応援）：未发过胜利信则自动点击应援按钮（2s 冷却防连点）
        if "参戦メンバーの応援" in popup_hdr:
            if already_cheered:
                return True
            cheer_btn = info.get("cheerBtn")
            if cheer_btn and not info.get("ready"):
                now_m = time.monotonic()
                if (now_m - self._last_cheer_click_at) >= 2.0:
                    px, py = self.pick_point(cheer_btn, inset=0.18, vw=info.get("vw"), vh=info.get("vh"))
                    self._last_cheer_click_at = now_m
                    self.stats["cheers"] = self.stats.get("cheers", 0) + 1
                    self.log.info(
                        "SuperKey",
                        f"自动胜利信：检测到「参戦メンバーの応援」(raid={raid_id}) → 自动点击应援 ({cheer_btn.get('cls', '')}) @ ({px:.0f},{py:.0f})",
                    )
                    if not self.dry_run:
                        self.click(px, py, hold_ms=35.0)
            return True

        # 2. 应援完成确认弹窗（応援 / 応援しました）：登记 raid_id 防重复并跳回河道
        if "応援" in popup_hdr and "応援しました" in popup_body:
            if not already_cheered:
                self._mark_raid_cheered(raid_id)
                self._schedule_cheer_return(raid_id)
            return True

        return False

    # ---------------- lifecycle ----------------

    def start(self, mode: str = "attack") -> None:
        self._clear_drain_state()
        self.mode = "full" if mode == "full" else "attack"
        self.last_mode = self.mode
        self.last_started_at = time.time()
        self._stop_flag = False
        self.enabled = True
        self.log.info("SuperKey", f"启动监控（兜底：{'FULL' if self.mode == 'full' else '攻擊'}）")

    def set_mode(self, mode: str) -> None:
        """在不重置定时/收尾状态的前提下切换兜底模式（供修车/自发平滑切换）。"""
        target = "full" if mode == "full" else "attack"
        if self.mode != target:
            self.mode = target
            self.log.info("SuperKey", f"切换兜底模式 → {'FULL' if target == 'full' else '攻擊'}")

    def set_repair_fallback(self, active: bool) -> None:
        """开启/关闭修车无 FA 按钮自动回落点攻擊策略。"""
        self._repair_fallback_attack = bool(active)

    def stop(self, reason: str = "") -> None:
        self._clear_drain_state()
        was = self.enabled
        self.enabled = False
        self._stop_flag = True
        self._repair_fallback_attack = False
        self._bp_stop_requested = True
        ctx = self.active_battle
        if ctx is not None and ctx.state == BattleCtx.READY_TAP:
            ctx.state = BattleCtx.FIGHTING if ctx.acted else BattleCtx.LOADING
            ctx.tap_started_at = None
        if was:
            self.last_stopped_at = time.time()
            self.last_stop_reason = reason or "手动停止"
            self.last_mode = self.mode
        if was and reason:
            self.log.info("SuperKey", f"已停止（{reason}）")

    def reset_cursor(self) -> None:
        self._cursor = None

    def is_interrupted(self) -> bool:
        """统一打断判定：未启用 / 手动停止 / 验证码最高优先级冻结 / 正在导航。"""
        if self.captcha.is_active:
            return True
        if self.navigator.is_navigating:
            return True
        if self.external_backup_flow_active:
            return False
        if self._bp_override_enabled:
            return bool(getattr(self, "_bp_stop_requested", False))
        if not self.enabled or self._stop_flag:
            return True
        return False

    # ---------------- low-level CDP input ----------------

    def _client(self):
        return self.session.ensure_connected()

    def move_to(self, x: float, y: float) -> None:
        self._client().send(
            "Input.dispatchMouseEvent",
            {"type": "mouseMoved", "x": x, "y": y, "button": "none", "buttons": 0},
        )
        self._cursor = (x, y)

    def move_smooth(self, tx: float, ty: float, duration_ms: float) -> None:
        if self._cursor is None:
            self.sleep_interruptible(duration_ms)
            if not self.is_interrupted():
                self.move_to(tx, ty)
            return
        sx, sy = self._cursor
        dx, dy = tx - sx, ty - sy
        dist = math.hypot(dx, dy)
        steps = random.randint(4, 8)
        arc = random.uniform(-1.0, 1.0) * min(12.0, max(2.0, dist * 0.12))
        nx, ny = (-dy / dist, dx / dist) if dist > 1e-6 else (0.0, 0.0)

        step_ms = duration_ms / steps
        start = time.perf_counter()
        for k in range(1, steps + 1):
            if self.is_interrupted():
                return
            target_t = start + (step_ms * k) / 1000.0
            remain = target_t - time.perf_counter()
            if remain > 0:
                self.sleep_interruptible(remain * 1000.0)
                if self.is_interrupted():
                    return
            t = k / steps
            if k == steps:
                cx, cy = tx, ty
            else:
                ease = t * t * (3.0 - 2.0 * t)
                bend = math.sin(math.pi * t) * arc
                cx = sx + dx * ease + nx * bend
                cy = sy + dy * ease + ny * bend
            self.move_to(cx, cy)

    def sleep_interruptible(self, duration_ms: float) -> None:
        end = time.perf_counter() + max(0.0, duration_ms) / 1000.0
        while True:
            if self.is_interrupted():
                return
            remain = end - time.perf_counter()
            if remain <= 0:
                return
            time.sleep(min(remain, 0.015))

    def click(self, x: float, y: float, *, hold_ms: float = 0.0) -> None:
        client = self._client()
        if self._cursor != (x, y):
            self.move_to(x, y)
        client.send(
            "Input.dispatchMouseEvent",
            {"type": "mousePressed", "x": x, "y": y, "button": "left", "buttons": 1, "clickCount": 1},
        )
        if hold_ms > 0:
            time.sleep(hold_ms / 1000.0)
        client.send(
            "Input.dispatchMouseEvent",
            {"type": "mouseReleased", "x": x, "y": y, "button": "left", "buttons": 0, "clickCount": 1},
        )
        self._cursor = (x, y)

    def press_key(self, key: str, code: str, vk: int) -> None:
        client = self._client()
        client.call(
            "Input.dispatchKeyEvent",
            {
                "type": "rawKeyDown",
                "key": key,
                "code": code,
                "windowsVirtualKeyCode": vk,
                "nativeVirtualKeyCode": vk,
            },
            timeout=5,
        )
        client.call(
            "Input.dispatchKeyEvent",
            {
                "type": "keyUp",
                "key": key,
                "code": code,
                "windowsVirtualKeyCode": vk,
                "nativeVirtualKeyCode": vk,
            },
            timeout=5,
        )

    def sleep_jitter(self, base_ms: int, jitter_ms: int) -> None:
        delay = max(1.0, base_ms + random.uniform(-jitter_ms, jitter_ms))
        end = time.perf_counter() + delay / 1000.0
        while True:
            if self.is_interrupted():
                return
            remain = end - time.perf_counter()
            if remain <= 0:
                return
            if remain > 0.0015:
                time.sleep(min(remain - 0.001, 0.015))

    def pick_point(
        self,
        box: dict,
        inset: float = 0.03,
        *,
        scale_x: float = 1.0,
        scale_y: float = 1.0,
        vw: float | None = None,
        vh: float | None = None,
    ) -> tuple[float, float]:
        x, y, w, h = box["x"], box["y"], box["w"], box["h"]
        if scale_x != 1.0 or scale_y != 1.0:
            cx, cy = x + w / 2.0, y + h / 2.0
            x0, x1 = cx - w * scale_x / 2.0, cx + w * scale_x / 2.0
            y0, y1 = cy - h * scale_y / 2.0, cy + h * scale_y / 2.0
        else:
            ix, iy = w * inset, h * inset
            x0, x1 = x + ix, x + w - ix
            y0, y1 = y + iy, y + h - iy

        if vw and vw > 4:
            x0 = max(2.0, min(vw - 2.0, x0))
            x1 = max(2.0, min(vw - 2.0, x1))
        else:
            x0, x1 = max(0.0, x0), max(0.0, x1)
        if vh and vh > 4:
            y0 = max(2.0, min(vh - 2.0, y0))
            y1 = max(2.0, min(vh - 2.0, y1))
        else:
            y0, y1 = max(0.0, y0), max(0.0, y1)

        if x1 < x0:
            x0 = x1 = (x0 + x1) / 2.0
        if y1 < y0:
            y0 = y1 = (y0 + y1) / 2.0
        return (random.uniform(x0, x1), random.uniform(y0, y1))

    # ---------------- FULL 像素亮度判定 ----------------

    def full_button_score(self, box: dict, viewport_w: float | None = None) -> tuple[tuple[int, int, int], int]:
        """截整屏（不带 clip，避免 Chrome 改写视口导致画面闪 1~2 帧及 CSS zoom 坐标偏移），
        按实际截图宽度与视口宽度比例换算按钮内部 70%×55% 区域，早停解码并计算平均 RGB 与亮度。"""
        raw = self._client().call(
            "Page.captureScreenshot",
            {"format": "png"},
            timeout=8,
        )
        png_bytes = base64.b64decode(raw["data"])
        if png_bytes[:8] != b"\x89PNG\r\n\x1a\n" or len(png_bytes) < 24:
            raise ValueError("invalid png header")

        img_w = int.from_bytes(png_bytes[16:20], "big")
        img_h = int.from_bytes(png_bytes[20:24], "big")
        if img_w <= 0 or img_h <= 0:
            return (0, 0, 0), 0

        vw = float(viewport_w) if viewport_w and float(viewport_w) > 0 else float(img_w)
        scale = img_w / vw
        x0, y0, bw, bh = float(box["x"]), float(box["y"]), float(box["w"]), float(box["h"])
        raw_left = int(x0 * scale + bw * scale * 0.15)
        raw_right = int((x0 + bw) * scale - bw * scale * 0.15)
        raw_top = int(y0 * scale + bh * scale * 0.25)
        raw_bottom = int((y0 + bh) * scale - bh * scale * 0.20)
        if raw_right <= raw_left:
            raw_right = raw_left + 1
        if raw_bottom <= raw_top:
            raw_bottom = raw_top + 1

        left = max(0, min(img_w, raw_left))
        right = max(0, min(img_w, raw_right))
        top = max(0, min(img_h, raw_top))
        bottom = max(0, min(img_h, raw_bottom))
        if left >= right or top >= bottom:
            return (0, 0, 0), 0

        return png_rect_average_rgb(png_bytes, left, top, right, bottom)

    # ---------------- 阶段动作 ----------------

    def _phase1(self, ok: dict, vw: float | None = None, vh: float | None = None) -> None:
        p1_min = int(self.config.get("sk_phase1_min", 1))
        p1_max = max(p1_min, int(self.config.get("sk_phase1_max", 3)))
        p1_interval = int(self.config.get("sk_phase1_interval", 200))
        p1_jitter = int(self.config.get("sk_phase1_jitter", 25))
        delay_min = int(self.config.get("sk_ok_delay_min", 100))
        delay_max = max(delay_min, int(self.config.get("sk_ok_delay_max", 200)))

        n = random.randint(p1_min, p1_max)
        points = [self.pick_point(ok, inset=0.03, vw=vw, vh=vh) for _ in range(n)]
        pre_ms = random.uniform(delay_min, delay_max)
        self.log.debug("SuperKey", f"OK 延迟 {pre_ms:.0f}ms 后随机 {n} 击")
        if pre_ms > 0:
            self.sleep_interruptible(pre_ms)
            if self.is_interrupted():
                return
        done = 0
        for i, (px, py) in enumerate(points):
            if self.is_interrupted():
                break
            if i == 0:
                self.move_to(px, py)
            if not self.dry_run:
                self.click(px, py)
            done += 1
            if i < n - 1:
                delay = max(1.0, p1_interval + random.uniform(-p1_jitter, p1_jitter))
                nx, ny = points[i + 1]
                self.move_smooth(nx, ny, delay)
        self.stats["phase1"] += done
        self._supporter_ok_clicked = True
        self._last_ok_at = time.monotonic()
        self.log.info("SuperKey", f"选召页 OK 点击完成（{done} 击）")

    def _phase2(self, ctx: BattleCtx, tap: dict, vw: float | None = None, vh: float | None = None) -> None:
        if self.is_interrupted():
            return
        px, py = self.pick_point(tap, inset=0.0, scale_x=0.72, scale_y=0.75, vw=vw, vh=vh)
        if not self.dry_run:
            self.click(px, py)
        ctx.acted = True
        ctx.tap_count += 1
        self.stats["phase2"] += 1
        if ctx.tap_count == 1:
            self.log.debug("SuperKey", f"READY 连点启动 @ ({px:.0f},{py:.0f})")
        self.sleep_jitter(
            int(self.config.get("sk_phase2_interval", 20)),
            int(self.config.get("sk_phase2_jitter", 5)),
        )

    # ---------------- 战斗上下文 ----------------

    def _get_battle(self, raid_hash: str) -> BattleCtx:
        ctx = self.battles.get(raid_hash)
        if ctx is None:
            ctx = BattleCtx(raid_hash)
            self.battles[raid_hash] = ctx
            while len(self.battles) > self.MAX_CACHED_BATTLES:
                oldest = next(iter(self.battles))
                if oldest == raid_hash:
                    break
                del self.battles[oldest]
            self.log.debug("SuperKey", f"进入新战斗: {raid_hash}")
        elif raid_hash != self._last_raid_hash:
            ctx.waiting_since = None
            ctx.full_vis_since = None
            ctx.full_off_streak = 0
            ctx.full_state = ""
            ctx.ready_was_off = True
            self.log.debug("SuperKey", f"回到已有战斗: {raid_hash} (状态={ctx.state})")
        self._last_raid_hash = raid_hash
        self.active_battle = ctx
        return ctx

    def _enter_fighting(self, ctx: BattleCtx, reason: str) -> None:
        ctx.state = BattleCtx.FIGHTING
        ctx.tap_started_at = None
        if not ctx.counted:
            ctx.counted = True
            self.stats["cycles"] += 1
            self.log.info("SuperKey", f"进战就绪：{reason}（累计 {self.stats['cycles']} 场）")
        else:
            self.log.debug("SuperKey", f"转入战斗监控：{reason}")

    # ---------------- 自动补豆（可由 Extra 自动触发，也可由 Phase 3 AutoJoin 主动调用） ----------------

    def _bp_pause(self, target_xy: tuple[float, float] | None = None) -> None:
        base = int(self.config.get("sk_bp_interval", 700))
        jitter = int(self.config.get("sk_bp_jitter", 555))
        delay = max(50.0, base + random.uniform(-jitter, jitter))
        if target_xy is None or self._cursor is None:
            self.sleep_interruptible(delay)
            if target_xy is not None and not self.is_interrupted():
                self.move_to(target_xy[0], target_xy[1])
            return
        move_ms = min(delay * random.uniform(0.30, 0.55), random.uniform(140.0, 320.0))
        wait_ms = max(0.0, delay - move_ms)
        if wait_ms > 0:
            self.sleep_interruptible(wait_ms)
        if not self.is_interrupted():
            self.move_smooth(target_xy[0], target_xy[1], move_ms)

    def _wait_bp_modal(self, predicate: Callable[[dict], bool], timeout_s: float = 6.0) -> dict | None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self.is_interrupted():
                return None
            data = self.session.eval_json(DETECT_BP_MODAL_JS, timeout=4.0)
            if predicate(data):
                return data
            self.sleep_interruptible(120.0)
        return None

    def refill_bp(
        self,
        cur_bp: int,
        bp_box: dict,
        *,
        vw: float | None = None,
        vh: float | None = None,
        start_delay_s: float = 1.0,
        allow_when_disabled: bool = False,
        expected_hash_prefix: str = "#quest/extra",
    ) -> bool:
        """在 #quest/assist 或 #quest/extra 页面执行纯 CDP 键鼠吃 ソウルシード 补满 BP，返回是否确认完成。"""
        prev_override = self._bp_override_enabled
        if allow_when_disabled:
            self._bp_stop_requested = False
            self._bp_override_enabled = True
        try:
            return self._refill_bp_inner(
                cur_bp,
                bp_box,
                vw=vw,
                vh=vh,
                start_delay_s=start_delay_s,
                expected_hash_prefix=expected_hash_prefix,
            )
        finally:
            self._bp_override_enabled = prev_override

    def _refill_bp_inner(
        self,
        cur_bp: int,
        bp_box: dict,
        *,
        vw: float | None = None,
        vh: float | None = None,
        start_delay_s: float = 1.0,
        expected_hash_prefix: str = "#quest/extra",
    ) -> bool:
        bp_target = int(self.config.get("sk_bp_target", 99))
        self.log.info("SuperKey", f"自动补豆启动（{expected_hash_prefix}）：当前 BP={cur_bp} < {bp_target}")
        if self.dry_run:
            return True

        if start_delay_s > 0:
            self.sleep_interruptible(start_delay_s * 1000.0)
            if self.is_interrupted():
                return False
            fresh = self.session.eval_json(DETECT_BP_HEADER_JS, timeout=4.0)
            fresh_hash = str(fresh.get("hash") or "")
            if expected_hash_prefix and not fresh_hash.startswith(expected_hash_prefix):
                self.log.debug("SuperKey", f"自动补豆取消：等待期间已离开 {expected_hash_prefix}（当前 {fresh_hash}）")
                return False
            fresh_bp = fresh.get("bp")
            if fresh_bp is not None and fresh_bp >= bp_target:
                self.log.info("SuperKey", f"延迟后 BP={fresh_bp} 已满，无需补豆")
                return True
            if fresh.get("bpBox"):
                bp_box = fresh["bpBox"]
                vw, vh = fresh.get("vw"), fresh.get("vh")

        # 1. 点击顶部 BP 图标打开回復弹窗
        bp_pt = self.pick_point(bp_box, inset=0.12, vw=vw, vh=vh)
        self._bp_pause(bp_pt)
        if self.is_interrupted():
            return False
        self.click(bp_pt[0], bp_pt[1], hold_ms=30.0)
        self.log.debug("SuperKey", f"补豆①：点击 BP 图标 @ ({bp_pt[0]:.0f},{bp_pt[1]:.0f})")

        modal = self._wait_bp_modal(
            lambda d: bool(d.get("popOpen") and d.get("seed") and d["seed"].get("hasSelect") and d["seed"].get("selBox")),
            timeout_s=6.0,
        )
        if not modal or self.is_interrupted():
            self.log.warn("SuperKey", "自动补豆中止：未等到 BP 回復弹窗（可能无可用豆子）")
            return False

        seed = modal["seed"]
        m_vw, m_vh = modal.get("vw"), modal.get("vh")

        # 2. 选择最大数量
        if seed.get("curVal") != seed.get("maxVal"):
            sel_pt = self.pick_point(seed["selBox"], inset=0.15, vw=m_vw, vh=m_vh)
            self._bp_pause(sel_pt)
            if self.is_interrupted():
                return False
            self.click(sel_pt[0], sel_pt[1], hold_ms=30.0)

            self._bp_pause()
            if self.is_interrupted():
                return False
            self.press_key("End", "End", 35)

            self._bp_pause()
            if self.is_interrupted():
                return False
            self.press_key("Enter", "Enter", 13)

            self._bp_pause()
            if self.is_interrupted():
                return False
            check = self.session.eval_json(DETECT_BP_MODAL_JS, timeout=4.0)
            seed = check.get("seed") or {}
            m_vw, m_vh = check.get("vw"), check.get("vh")
            if not seed.get("maxVal") or seed.get("curVal") != seed.get("maxVal"):
                self.log.warn("SuperKey", f"自动补豆中止：下拉框未切到最大值 ({seed.get('curVal')}/{seed.get('maxVal')})")
                return False
            self.log.debug("SuperKey", f"补豆③：已选最大个数 {seed['curVal']}（预计 BP → {seed.get('afterPoint')}）")

        # 3. 点击 使用する（若被 select 失焦吞点击导致未弹完成窗，自动重读坐标补点一次）
        done_data = None
        for attempt in range(1, 3):
            btn_box = seed.get("btnBox")
            if not btn_box:
                self.log.warn("SuperKey", "自动补豆中止：未找到 使用する 按钮")
                return False

            # 确保按钮在可见视口内，防止坐标越界点空
            if m_vh and (btn_box["y"] < 8 or btn_box["y"] + btn_box["h"] > m_vh - 8):
                try:
                    self._client().evaluate(SCROLL_SEED_BTN_JS, timeout=3.0)
                    time.sleep(0.18)
                    refreshed = self.session.eval_json(DETECT_BP_MODAL_JS, timeout=4.0)
                    if refreshed.get("seed") and refreshed["seed"].get("btnBox"):
                        seed = refreshed["seed"]
                        btn_box = seed["btnBox"]
                        m_vw, m_vh = refreshed.get("vw"), refreshed.get("vh")
                except (CdpError, OSError):
                    pass

            use_pt = self.pick_point(btn_box, inset=0.18, vw=m_vw, vh=m_vh)
            self._bp_pause(use_pt)
            if self.is_interrupted():
                return False
            time.sleep(0.20)
            self.click(use_pt[0], use_pt[1], hold_ms=40.0 if attempt == 1 else 50.0)
            self.log.info("SuperKey", f"补豆：已点击 使用する（第 {attempt} 次 @ {use_pt[0]:.0f},{use_pt[1]:.0f}）")

            # 等待完成弹窗（首次最多 2.8s，若仍停留在选择窗则立即重读坐标重试一次）
            wait_s = 2.8 if attempt == 1 else 5.0
            done_data = self._wait_bp_modal(lambda d: bool(d.get("done")), timeout_s=wait_s)
            if done_data or self.is_interrupted():
                break

            # 检查弹窗是否还开着
            try:
                latest = self.session.eval_json(DETECT_BP_MODAL_JS, timeout=4.0)
            except (CdpError, OSError):
                latest = {}
            if latest.get("done"):
                done_data = latest
                break
            if latest.get("popOpen") and latest.get("seed") and attempt == 1:
                self.log.warn("SuperKey", "补豆：首次点击 使用する 未触发完成弹窗，重读坐标重试一次")
                seed = latest["seed"]
                m_vw, m_vh = latest.get("vw"), latest.get("vh")
                continue
            break

        if self.is_interrupted():
            return False
        if not done_data or not done_data.get("done"):
            self.log.warn("SuperKey", "自动补豆未确认完成：未出现完成弹窗")
            return False

        self.stats["bp_refills"] += 1
        done = done_data["done"]
        self.log.info("SuperKey", f"自动补豆完成：{done.get('text', '')}")
        if done.get("okBox"):
            ok_pt = self.pick_point(done["okBox"], inset=0.15, vw=done_data.get("vw"), vh=done_data.get("vh"))
            self._bp_pause(ok_pt)
            if not self.is_interrupted():
                self.click(ok_pt[0], ok_pt[1], hold_ms=30.0)
                time.sleep(0.25)
        return True

    # ---------------- 自动放野（纯 CDP 键鼠两步点击 + 弹窗 DOM 日志探测） ----------------

    def request_backup(self, *, expected_raid_id: str = "", dismiss_cheer_popup: bool = False) -> bool:
        """在多人战斗页执行纯键鼠两步放野（点击救援依頼入口 → 点击弹窗确认），并记录 DOM 按钮线索。"""
        if self.captcha.is_active or self.navigator.is_navigating:
            return False
        if self.dry_run:
            return True

        self.external_backup_flow_active = True
        try:
            data = self.session.eval_json(DETECT_BACKUP_JS, timeout=4.0)
            cur_hash = str(data.get("hash") or "")
            if expected_raid_id and expected_raid_id not in cur_hash:
                return False
            if data.get("continuePopup"):
                self.log.info("SuperKey", "自动放野跳过：当前存在大红续关弹窗（严禁碰弹窗）")
                return False

            popup = data.get("popup")
            vw, vh = data.get("vw"), data.get("vh")

            # 团灭回访补援时，若「参戦メンバーの応援」/「応援」弹窗遮挡救援按钮，先点取消/关闭露出 .btn-assist（绝不碰コンティニュー）
            if dismiss_cheer_popup and not popup and data.get("cheerDismissBtn"):
                cbox = data["cheerDismissBtn"]
                dx, dy = self.pick_point(cbox, inset=0.18, vw=vw, vh=vh)
                self.move_smooth(dx, dy, random.uniform(100.0, 180.0))
                if self.captcha.is_active or self.navigator.is_navigating:
                    return False
                self.click(dx, dy, hold_ms=30.0)
                self.log.info("SuperKey", f"自动放野前置：已关闭应援遮挡弹窗 ({cbox.get('cls', '')}) @ ({dx:.0f},{dy:.0f})")
                time.sleep(0.35)
                data = self.session.eval_json(DETECT_BACKUP_JS, timeout=4.0)
                cur_hash = str(data.get("hash") or "")
                if expected_raid_id and expected_raid_id not in cur_hash:
                    return False
                if data.get("continuePopup"):
                    self.log.info("SuperKey", "自动放野跳过：关闭应援弹窗后出现大红续关弹窗（严禁碰弹窗）")
                    return False
                popup = data.get("popup")
                vw, vh = data.get("vw"), data.get("vh")

            # 第一步：若救援弹窗尚未打开，点击 .btn-assist 打开弹窗（支持应援弹窗迟到时自动关窗重试 1 次）
            cheer_retried = False
            while not popup:
                entry_btn = data.get("entryBtn")
                if not entry_btn:
                    self.log.warn("SuperKey", "自动放野跳过：当前战斗页未找到可见的救援依頼按钮 (.btn-assist)")
                    return False
                if vh and (entry_btn["y"] < 8 or entry_btn["y"] + entry_btn["h"] > vh - 8):
                    try:
                        self._client().evaluate(SCROLL_BACKUP_BTN_JS, timeout=3.0)
                        time.sleep(0.20)
                        data = self.session.eval_json(DETECT_BACKUP_JS, timeout=4.0)
                        entry_btn = data.get("entryBtn") or entry_btn
                        vw, vh = data.get("vw"), data.get("vh")
                    except (CdpError, OSError):
                        pass
                px, py = self.pick_point(entry_btn, inset=0.15, vw=vw, vh=vh)
                self.move_smooth(px, py, random.uniform(120.0, 220.0))
                if self.captcha.is_active or self.navigator.is_navigating:
                    return False
                self.click(px, py, hold_ms=35.0)
                self.log.info("SuperKey", f"自动放野①：已点击救援入口 ({entry_btn.get('cls', '')}) @ ({px:.0f},{py:.0f})")

                late_cheer_box = None
                deadline = time.monotonic() + 4.0
                while time.monotonic() < deadline:
                    if self.captcha.is_active or self.navigator.is_navigating:
                        return False
                    time.sleep(0.18)
                    data = self.session.eval_json(DETECT_BACKUP_JS, timeout=4.0)
                    if data.get("continuePopup"):
                        self.log.info("SuperKey", "自动放野中止：等待期间出现大红续关弹窗（严禁碰弹窗）")
                        return False
                    popup = data.get("popup")
                    vw, vh = data.get("vw"), data.get("vh")
                    if popup:
                        break
                    if dismiss_cheer_popup and not cheer_retried and data.get("cheerDismissBtn"):
                        late_cheer_box = data["cheerDismissBtn"]
                        break

                if popup:
                    break
                if late_cheer_box is not None and not cheer_retried:
                    cheer_retried = True
                    dx, dy = self.pick_point(late_cheer_box, inset=0.18, vw=vw, vh=vh)
                    self.move_smooth(dx, dy, random.uniform(100.0, 180.0))
                    if self.captcha.is_active or self.navigator.is_navigating:
                        return False
                    self.click(dx, dy, hold_ms=30.0)
                    self.log.info("SuperKey", f"自动放野重试：关闭迟到的应援弹窗 ({late_cheer_box.get('cls', '')}) @ ({dx:.0f},{dy:.0f})")
                    time.sleep(0.35)
                    data = self.session.eval_json(DETECT_BACKUP_JS, timeout=4.0)
                    cur_hash = str(data.get("hash") or "")
                    if expected_raid_id and expected_raid_id not in cur_hash:
                        return False
                    if data.get("continuePopup"):
                        return False
                    popup = data.get("popup")
                    vw, vh = data.get("vw"), data.get("vh")
                    continue
                break

            if not popup:
                self.log.warn("SuperKey", "自动放野未确认：点击救援按钮后 4s 内未出现救援弹窗")
                return False

            self.log.info(
                "BackupProbe",
                f"放野弹窗探测 header={popup.get('header', '')!r} vh={vh} confirm={popup.get('confirmBtn')} btns={popup.get('btns', [])}",
            )

            if popup.get("unavailable"):
                self.log.info("SuperKey", f"自动放野跳过：当前救援冷却中或不可发送（{popup.get('body', '')[:60]}）")
                return False

            # 第二步：点击弹窗内救援依頼确认按钮（等弹窗展开动画稳定后重读坐标，超出视口则先滚入视野，最多 2 次尝试）
            confirmed = False
            if not popup.get("isDone"):
                time.sleep(0.38)
                try:
                    settled = self.session.eval_json(DETECT_BACKUP_JS, timeout=4.0)
                    if settled.get("popup"):
                        popup = settled["popup"]
                        vw, vh = settled.get("vw"), settled.get("vh")
                except (CdpError, OSError):
                    pass
                for attempt in range(1, 3):
                    confirm_btn = popup.get("confirmBtn")
                    if not confirm_btn:
                        self.log.warn("SuperKey", "自动放野中止：救援弹窗内未识别到确认按钮（请查看 BackupProbe 日志）")
                        return False
                    if vh and (confirm_btn["y"] < 8 or confirm_btn["y"] + confirm_btn["h"] > vh - 8):
                        try:
                            self._client().evaluate(SCROLL_BACKUP_BTN_JS, timeout=3.0)
                            time.sleep(0.24)
                            refreshed = self.session.eval_json(DETECT_BACKUP_JS, timeout=4.0)
                            if refreshed.get("popup"):
                                popup = refreshed["popup"]
                                confirm_btn = popup.get("confirmBtn") or confirm_btn
                                vw, vh = refreshed.get("vw"), refreshed.get("vh")
                        except (CdpError, OSError):
                            pass

                    time.sleep(random.uniform(0.22, 0.40))
                    cx, cy = self.pick_point(confirm_btn, inset=0.18, vw=vw, vh=vh)
                    self.move_smooth(cx, cy, random.uniform(120.0, 220.0))
                    if self.captcha.is_active or self.navigator.is_navigating:
                        return False
                    self.click(cx, cy, hold_ms=40.0 if attempt == 1 else 50.0)
                    self.log.info(
                        "SuperKey",
                        f"自动放野②：已点击确认按钮第 {attempt} 次 ({confirm_btn.get('cls', '')}) @ ({cx:.0f},{cy:.0f}) [vh={vh}]",
                    )

                    # 等待完成提示窗（救援依頼を送りました！）或弹窗关闭
                    deadline2 = time.monotonic() + (2.5 if attempt == 1 else 3.5)
                    while time.monotonic() < deadline2:
                        if self.captcha.is_active or self.navigator.is_navigating:
                            return False
                        time.sleep(0.22)
                        d2 = self.session.eval_json(DETECT_BACKUP_JS, timeout=4.0)
                        p2 = d2.get("popup")
                        vw, vh = d2.get("vw"), d2.get("vh")
                        if not p2:
                            confirmed = True
                            break
                        if p2.get("isDone"):
                            confirmed = True
                            ok_b = p2.get("confirmBtn") or p2.get("closeBtn")
                            if ok_b:
                                if vh and (ok_b["y"] < 8 or ok_b["y"] + ok_b["h"] > vh - 8):
                                    try:
                                        self._client().evaluate(SCROLL_BACKUP_BTN_JS, timeout=3.0)
                                        time.sleep(0.20)
                                        d3 = self.session.eval_json(DETECT_BACKUP_JS, timeout=4.0)
                                        p3 = d3.get("popup") or {}
                                        ok_b = p3.get("confirmBtn") or p3.get("closeBtn") or ok_b
                                        vw, vh = d3.get("vw"), d3.get("vh")
                                    except (CdpError, OSError):
                                        pass
                                ox, oy = self.pick_point(ok_b, inset=0.18, vw=vw, vh=vh)
                                self.click(ox, oy, hold_ms=30.0)
                            break
                        popup = p2
                    if confirmed:
                        break
                if not confirmed:
                    self.log.warn("SuperKey", f"自动放野未确认成功：确认按钮点击后弹窗仍未关闭/未出现完成提示 (vh={vh})")
                    return False
                return True
            else:
                ok_b = popup.get("confirmBtn") or popup.get("closeBtn")
                if ok_b:
                    ox, oy = self.pick_point(ok_b, inset=0.18, vw=vw, vh=vh)
                    self.click(ox, oy, hold_ms=30.0)
                return True
        except (CdpError, OSError, ValueError, TypeError) as exc:
            self.log.warn("SuperKey", f"自动放野 CDP 交互异常: {exc}")
            return False
        finally:
            self.external_backup_flow_active = False

    # ---------------- 主步进（由 UnifiedEngine 驱动） ----------------

    def is_in_ready_tap(self) -> bool:
        return bool(self.enabled and self.active_battle is not None and self.active_battle.state == BattleCtx.READY_TAP)

    def step_ready_tap(self) -> None:
        ctx = self.active_battle
        if ctx is None or self.is_interrupted():
            return
        info = self.session.eval_json(DETECT_READY_JS, timeout=4.0)
        cur_hash = info.get("hash") or ""
        if info.get("captcha"):
            self.captcha.update(
                url=str(info.get("href") or self.session.current_url),
                hash_str=cur_hash,
                captcha_visible=True,
                owner="SuperKey",
            )
            return
        if cur_hash != ctx.raid_hash:
            ctx.state = BattleCtx.FIGHTING if ctx.acted else BattleCtx.LOADING
            ctx.tap_started_at = None
            self.active_battle = None
            self._last_raid_hash = ""
            if self._drain_pending:
                self._check_drain_hash_change(cur_hash)
            return
        if not info.get("ready"):
            self._enter_fighting(ctx, f"READY 已消失（本场 {ctx.tap_count} 击）")
            return
        if info.get("auto"):
            ctx.acted = True
            self._enter_fighting(ctx, f"AUTO 已生效（本场 {ctx.tap_count} 击）")
            return
        tap_timeout = float(self.config.get("sk_ready_tap_timeout", 120.0))
        if ctx.tap_started_at is not None and (time.monotonic() - ctx.tap_started_at) >= tap_timeout:
            self._enter_fighting(ctx, f"READY 连点超时（{tap_timeout:.0f}s，回落常规监控）")
            return
        if info.get("tap"):
            self._phase2(ctx, info["tap"], vw=info.get("vw"), vh=info.get("vh"))

    def on_page_info(self, info: dict) -> None:
        """接收 UnifiedEngine 的页面探测结果；自动胜利信独立运行，常规点击仅在 SuperKey 启用时执行。"""
        page = info.get("page", "other")
        h = str(info.get("hash") or "")
        if page == "raid" and isinstance(info.get("wave"), dict):
            self._last_wave_info = dict(info["wave"])

        if self._handle_auto_cheer(info):
            if self.enabled and self._drain_pending:
                popup_hdr = str(info.get("popupHeader", "") or "")
                popup_body = str(info.get("popupBody", "") or "")
                if "コンティニュー" in popup_hdr or ("応援" in popup_hdr and "応援しました" in popup_body):
                    self._finish_drain_stop("本场战斗已结束（弹窗）")
            return

        # 定时收尾兜底裁决：先于一切新进本动作检查，确保离开战斗即立刻彻底停止且绝不补点选人页 OK
        if self.enabled and self._drain_pending:
            with self._drain_lock:
                awaiting = self._drain_awaiting_raid_until
            if awaiting > 0:
                if page == "raid" and self._is_raid_hash(h):
                    self._check_drain_hash_change(h)
                elif time.monotonic() >= awaiting:
                    self._finish_drain_stop("未进入副本")
                    return
                else:
                    return
            else:
                if page != "raid" or self._check_drain_hash_change(h):
                    if self._drain_pending:
                        self._finish_drain_stop("本场战斗已结束")
                    return
                popup_hdr = str(info.get("popupHeader", "") or "")
                popup_body = str(info.get("popupBody", "") or "")
                combined = f"{popup_hdr} {popup_body}"
                if (
                    "終了しました" in combined
                    or "討伐" in popup_hdr
                    or "撤退" in popup_hdr
                    or "コンティニュー" in popup_hdr
                ):
                    self._finish_drain_stop("本场战斗已结束（弹窗）")
                    return

        if self.is_interrupted():
            return

        if page == "supporter":
            self._handle_supporter(info)
        elif page == "extra":
            self._handle_extra(info)
        elif page == "raid":
            self._handle_raid(info)
        else:
            self._last_page = "other"
            self._bp_armed = False
            self._extra_wait_since = None
            self.active_battle = None
            self._last_raid_hash = ""

    def _handle_supporter(self, info: dict) -> None:
        if self._last_page != "supporter":
            self._supporter_ok_clicked = False
        self._last_page = "supporter"
        self.active_battle = None
        self._last_raid_hash = ""
        self._extra_wait_since = None

        h = info.get("hash") or ""
        self._bp_armed = bool(self.auto_bp and _SUPPORTER_RAID_RE.search(h))

        # 验证码出现时已在 DETECT_PAGE_JS 与 CaptchaGuard 层面双重冻结
        if info.get("captcha"):
            return

        ok = info.get("ok")
        if ok:
            now_m = time.monotonic()
            ok_retry_s = float(self.config.get("sk_ok_retry_s", 3.0))
            should_click = False
            if not self._supporter_ok_clicked and (now_m - self._last_ok_at) >= 1.5:
                should_click = True
            elif self._supporter_ok_clicked and ok_retry_s > 0 and (now_m - self._last_ok_at) >= ok_retry_s:
                self.log.debug("SuperKey", f"OK 点击 {ok_retry_s:.1f}s 后仍未跳转，自动重试")
                should_click = True
            if should_click:
                self._phase1(ok, vw=info.get("vw"), vh=info.get("vh"))
        else:
            self._supporter_ok_clicked = False

    def _handle_extra(self, info: dict) -> None:
        self._last_page = "extra"
        self.active_battle = None
        self._last_raid_hash = ""
        if self.external_bp_flow_active:
            self._bp_armed = False
            self._extra_wait_since = None
            return
        if not self.auto_bp or not self._bp_armed:
            return
        bp = info.get("bp")
        bp_box = info.get("bpBox")
        if bp is None or bp_box is None:
            if self._extra_wait_since is None:
                self._extra_wait_since = time.monotonic()
            elif time.monotonic() - self._extra_wait_since > 15.0:
                self.log.warn("SuperKey", "extra 页等待 BP 元素超时（15s），取消补豆")
                self._bp_armed = False
                self._extra_wait_since = None
            return
        self._bp_armed = False
        self._extra_wait_since = None
        bp_target = int(self.config.get("sk_bp_target", 99))
        if bp >= bp_target:
            self.log.debug("SuperKey", f"extra 页 BP={bp} >= {bp_target}，无需补豆")
            return
        self.refill_bp(bp, bp_box, vw=info.get("vw"), vh=info.get("vh"), start_delay_s=2.0)

    def _handle_raid(self, info: dict) -> None:
        self._last_page = "raid"
        self._bp_armed = False
        self._extra_wait_since = None
        raid_hash = info.get("hash") or ""
        ctx = self._get_battle(raid_hash)
        now_m = time.monotonic()

        popup_hdr = str(info.get("popupHeader", "") or "")
        # 大红续关弹窗最高安全保护：严禁任何点击，绝不误吃エリクシール
        if "コンティニュー" in popup_hdr:
            return
        # 外部正在执行自动放野点击流程时避让
        if self.external_backup_flow_active:
            return
        # 应援相关弹窗期间静默避让，不触发攻击/FULL 兜底
        if "参戦メンバーの応援" in popup_hdr or (
            "応援" in popup_hdr and "応援しました" in str(info.get("popupBody", "") or "")
        ):
            return

        attack_vis = bool(info.get("attack"))
        ctx.waiting_since = (ctx.waiting_since or now_m) if attack_vis else None

        full_ready = bool(info.get("full")) and not info.get("ready")
        ctx.full_vis_since = (ctx.full_vis_since or now_m) if full_ready else None

        tap_timeout = float(self.config.get("sk_ready_tap_timeout", 120.0))

        if ctx.state == BattleCtx.LOADING:
            if info.get("ready"):
                if info.get("auto"):
                    ctx.acted = True
                    ctx.ready_was_off = False
                    self._enter_fighting(ctx, "READY 已有 AUTO 标记")
                elif info.get("tap"):
                    ctx.state = BattleCtx.READY_TAP
                    ctx.tap_started_at = now_m
                    ctx.tap_count = 0
                    ctx.ready_was_off = False
                    self._phase2(ctx, info["tap"], vw=info.get("vw"), vh=info.get("vh"))
            elif attack_vis or info.get("full"):
                ctx.ready_was_off = True
                self._enter_fighting(ctx, "直接进入战斗界面")
            elif not ctx.loading_slow_logged and (now_m - ctx.entered_at) >= tap_timeout:
                ctx.loading_slow_logged = True
                self.log.debug("SuperKey", "战斗页加载等待较久，降频继续轮询")
            return

        if info.get("ready"):
            if ctx.ready_was_off:
                ctx.ready_was_off = False
                ctx.full_state = ""
                if info.get("auto"):
                    self.log.debug("SuperKey", "刷新/回页检测到 READY（AUTO 已开启），跳过点击")
                elif info.get("tap"):
                    self.log.debug("SuperKey", "刷新/回页检测到 READY（AUTO 未开启），点一下开启")
                    ctx.state = BattleCtx.READY_TAP
                    ctx.tap_started_at = now_m
                    ctx.tap_count = 0
                    self._phase2(ctx, info["tap"], vw=info.get("vw"), vh=info.get("vh"))
            return
        ctx.ready_was_off = True

        atk_cd = int(self.config.get("sk_attack_cooldown_ms", 1200)) / 1000.0
        if self.mode == "attack" and attack_vis and (now_m - ctx.last_attack_at) >= atk_cd:
            atk = info["attack"]
            px, py = self.pick_point(atk, inset=0.03, vw=info.get("vw"), vh=info.get("vh"))
            ctx.last_attack_at = now_m
            self.stats["attacks"] += 1
            self.log.debug("SuperKey", f"兜底：点击攻擊 @ ({px:.0f},{py:.0f})")
            if not self.dry_run:
                self.click(px, py)
            return

        # 修车模式兜底：优先维持 FULL，但若进战后未检测到 .btn-auto（未开启 FA 的副本），等待短暂稳定后直接点攻擊
        if (
            self.mode == "full"
            and self._repair_fallback_attack
            and not info.get("full")
            and not info.get("attackDispatched")
            and attack_vis
            and ctx.waiting_since is not None
            and (now_m - ctx.waiting_since) >= 0.8
            and (now_m - ctx.last_attack_at) >= atk_cd
        ):
            atk = info["attack"]
            px, py = self.pick_point(atk, inset=0.03, vw=info.get("vw"), vh=info.get("vh"))
            ctx.last_attack_at = now_m
            self.stats["attacks"] += 1
            self.log.info("SuperKey", f"修车兜底：未检测到 FA 按钮，直接点击攻擊 @ ({px:.0f},{py:.0f})")
            if not self.dry_run:
                self.click(px, py)
            return

        full_cd = int(self.config.get("sk_full_cooldown_ms", 2000)) / 1000.0
        full_bright_th = int(self.config.get("sk_full_bright", 100))
        probe_interval = 2.0 if ctx.full_state == "on" else 0.45
        if (
            self.mode == "full"
            and full_ready
            and not info.get("attackDispatched")
            and ctx.full_vis_since is not None
            and (now_m - ctx.full_vis_since) >= 0.3
            and (now_m - ctx.full_probe_at) >= probe_interval
        ):
            ctx.full_probe_at = now_m
            if full_bright_th <= 0:
                return
            try:
                rgb, bright = self.full_button_score(info["full"], info.get("vw"))
            except (CdpError, OSError, ValueError) as exc:
                self.log.debug("SuperKey", f"FULL 像素检测失败：{exc}")
                return
            if bright < 30:
                return
            if bright >= full_bright_th:
                ctx.acted = True
                ctx.full_off_streak = 0
                if ctx.full_state != "on":
                    ctx.full_state = "on"
                    self.log.debug("SuperKey", f"FULL 已生效（RGB={rgb} 亮度={bright}）")
            else:
                ctx.full_off_streak += 1
                if ctx.full_off_streak >= 2 and (now_m - ctx.last_full_at) >= full_cd:
                    fl = info["full"]
                    px, py = self.pick_point(fl, inset=0.10, vw=info.get("vw"), vh=info.get("vh"))
                    ctx.last_full_at = now_m
                    ctx.full_off_streak = 0
                    ctx.acted = True
                    ctx.full_state = "off"
                    self.stats["fulls"] += 1
                    self.log.info("SuperKey", f"兜底：FULL 未亮（RGB={rgb} 亮度={bright}），补点 FULL")
                    if not self.dry_run:
                        self.click(px, py)
