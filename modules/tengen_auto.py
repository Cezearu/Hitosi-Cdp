"""天元（暗书起源法师 Solo）Phase 3 纯 CDP 拟人键鼠全自动执行器。

设计基线（严格遵循 高难相关工程/TENGEN_AUTO_DOM_SPEC.md）：
  - 决策与执行完全解耦：由 BattleRecorderModule 实时喂包给 TengenLiveAdvisor，
    再由 build_tengen_turn_plan 生成确定性 TurnPlan，经 validate_turn_plan 校验零违规后执行；
  - 纯 CDP 拟人键鼠：所有游戏按钮均通过平滑鼠移（mouseMoved 贝塞尔弧线）+ 盒内抖动 +
    真实按压时长（Input.dispatchMouseEvent）驱动，绝不注入页面全局或调用合成 .click()；
  - 闭环屏障重算：选队友 / 时龙3分支 / 主角1变身 / 暗书第3技 / 0妈1解绑 / 召唤 / FC /
    喝药 / Guard / 奥义开关 / 表情 / Attack 均为同步屏障，等待真实回包后重算最新 TurnPlan；
    常规安全无目标技能在开启混合快队列时允许小节奏连点；
  - 不可逾越的安全红线：
      1. CaptchaGuard（画像認証）P0 冻结；
      2. コンティニュー（大红复活弹窗）严禁点击、立刻报停；
      3. 选召页必须校验 Lv250 ハデス（evolution=6），无则直接报停、绝不降级；
      4. 锚定编成（deck_id + 关键角色/召唤指纹）与 start.json is_dark_zosimos 双校验，不符报停；
      5. 蓝药强绑定 .item-large.btn-temporary-large 且排除 .item-potion/エリクシール，二次确认用 .btn-usual-use；
      6. 选队友弹窗固定用编成原位 target_pos（0..5），主战条用视觉槽位 target_slot（0..3）；
      7. 长按全员 Guard 严格防反向关闭（仅长按未带 .disabled 且未带 .display-on 的锚点，优先 pos0）。
"""

from __future__ import annotations

import json
import math
import random
import re
import threading
import time
from typing import TYPE_CHECKING, Any

from core.cdp import CdpError
from core.tengen_actions import (
    ACTION_ATTACK,
    ACTION_BACKUP_REQUEST,
    ACTION_CAST_ABILITY,
    ACTION_CAST_FC,
    ACTION_PAUSE_ALERT,
    ACTION_SEND_STAMP,
    ACTION_SET_GUARD,
    ACTION_SET_OUGI,
    ACTION_SUMMON,
    ACTION_USE_POTION,
    ACTION_WAIT_ENTRY,
    ACTION_WAIT_PEARLS,
    validate_turn_plan,
)

if TYPE_CHECKING:
    from core.captcha import CaptchaGuard
    from core.config import ConfigStore
    from core.logger import LogBus
    from core.navigator import Navigator
    from core.network_bus import BattleActionEvent, NetworkBus
    from core.session import GbfSession
    from modules.battle_recorder import BattleRecorderModule
    from modules.superkey import SuperKeyModule

__all__ = [
    "TENGEN_QUEST_ID",
    "TENGEN_TREASURE_ID",
    "TengenAutoModule",
    "build_deck_fingerprint",
    "compare_deck_anchor",
    "pick_250_hades_supporter",
    "choose_guard_clicks",
    "classify_battle_popup",
    "decide_practice_room_step",
    "decide_daily_host_step",
]

TENGEN_QUEST_ID = "305491"
TENGEN_TREASURE_ID = "549"
TENGEN_LOBBY_STAGE_ID = "22091"
TENGEN_MULTI_STAGE_ID = "12091"
_RAID_ID_RE = re.compile(r"#raid_multi/(\d+)")
_LOBBY_ROOM_RE = re.compile(r"#lobby/room/(\d+)")

# ==============================================================================
# 只读 DOM 探测 JS（严格只读，除原生 <select> 赋值辅助外零 DOM 改写）
# ==============================================================================

INSPECT_PREBATTLE_JS = r"""
(() => {
  const hash = location.hash || '';
  const href = location.href || '';
  const vw = innerWidth, vh = innerHeight;

  const vis = (el, allowZeroOpacity = false) => {
    if (!el || el.nodeType !== 1) return false;
    const cs = getComputedStyle(el);
    if (cs.display === 'none' || cs.visibility === 'hidden') return false;
    if (!allowZeroOpacity && parseFloat(cs.opacity || '1') <= 0.01) return false;
    const r = el.getBoundingClientRect();
    return r.width >= 4 && r.height >= 4;
  };

  const boxOf = (el, allowZeroOpacity = false) => {
    if (!vis(el, allowZeroOpacity)) return null;
    const r = el.getBoundingClientRect();
    const cx = r.left + r.width / 2;
    const cy = r.top + r.height / 2;
    const inView = cx > 0 && cy > 0 && cx < vw && cy < vh;
    let hitSelf = false;
    if (inView) {
      const hit = document.elementFromPoint(cx, cy);
      hitSelf = !!(hit && (hit === el || el.contains(hit) || hit.contains(el)));
    }
    return {
      x: Math.round(r.left * 10) / 10,
      y: Math.round(r.top * 10) / 10,
      w: Math.round(r.width * 10) / 10,
      h: Math.round(r.height * 10) / 10,
      inView,
      hitSelf,
      cls: String(el.className || '').replace(/\s+/g, ' ').trim(),
      text: (el.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 140),
    };
  };

  const pickOne = (sel, allowZeroOpacity = false) => {
    for (const el of document.querySelectorAll(sel)) {
      const b = boxOf(el, allowZeroOpacity);
      if (b) return b;
    }
    return null;
  };

  const popups = [];
  const seenPop = new Set();
  for (const node of document.querySelectorAll('.pop-usual.pop-show, .popup-view-root .pop-show, .pop-show, .prt-popup-header')) {
    const root = node.closest('.pop-usual, .popup-view-root, .pop-show') || node.parentElement || node;
    if (!root || seenPop.has(root) || !vis(root)) continue;
    seenPop.add(root);
    const hdr = root.querySelector('.prt-popup-header');
    const body = root.querySelector('.prt-popup-body, .txt-popup-body');
    const okBtn = boxOf(root.querySelector('.btn-usual-ok'));
    const cancelBtn = boxOf(root.querySelector('.btn-usual-cancel'));
    const closeBtn = boxOf(root.querySelector('.btn-usual-close'));
    const offerBtn = boxOf(root.querySelector('.btn-offer[data-quest-id="305491"], .btn-offer'));
    const trialTengenBtn = boxOf(root.querySelector('.btn-trial-multi-battle[data-quest-id="305491"]'));
    const multiTengenEl = root.querySelector('.btn-set-quest[data-quest-id="305491"]');
    const multiTengenBtn = boxOf(multiTengenEl);
    const multiTengenLimitedCount = multiTengenEl ? String(multiTengenEl.getAttribute('data-limited_count') ?? '') : '';
    const multiTengenDisabled = !!(multiTengenEl && (multiTengenEl.classList.contains('disable') || multiTengenEl.classList.contains('disabled')));
    popups.push({
      rootCls: String(root.className || '').replace(/\s+/g, ' ').trim(),
      header: hdr ? (hdr.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 90) : '',
      body: body ? (body.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 220) : '',
      okBtn,
      cancelBtn,
      closeBtn,
      offerBtn,
      trialTengenBtn,
      multiTengenBtn,
      multiTengenLimitedCount,
      multiTengenDisabled,
    });
  }

  const readSelect = sel => {
    const el = document.querySelector(sel);
    if (!el) return null;
    const b = boxOf(el, true);
    return {
      exists: true,
      value: String(el.value ?? ''),
      selectedText: (el.options && el.selectedIndex >= 0 && el.options[el.selectedIndex])
        ? String(el.options[el.selectedIndex].text || '').trim()
        : '',
      box: b,
    };
  };

  // 共斗大厅 & 建房
  const coop = {
    lobbyTab: pickOne('.btn-tabs.btn-lobby'),
    createRoomBtn: pickOne('.btn-create-room[data-href="lobby/room/entry"], .btn-create-room'),
  };

  // 练习房创建表单
  const roomEntry = {
    levelHigh: pickOne('.btn-room-level.high'),
    levelCalamitous: pickOne('.btn-room-level.calamitous'),
    selContinue: readSelect('select.frm-list-select-continue'),
    selNumber: readSelect('select.frm-list-select-number'),
    selAttr: readSelect('select.frm-list-select-specified-attribute'),
    postWanted: pickOne('.btn-post-wanted'),
    postGuild: pickOne('.btn-post-guild'),
    trialCheckbox: pickOne('.btn-checkbox-trial-mode'),
    entryBtn: pickOne('.btn-entry-room'),
  };

  // 练习房内 / 正式自发列表
  const room = {
    stage9Lobby: pickOne('.btn-stage-detail[data-stage-difficulty="9"][data-stage-id="22091"]'),
    stage9Multi: pickOne('.btn-stage-detail[data-stage-difficulty="9"][data-stage-id="12091"]'),
    makeReadyBtn: pickOne('.btn-make-ready-large.not-ready[data-quest-id="305491"], .btn-make-ready-large.not-ready'),
    makeReadyAny: pickOne('.btn-make-ready-large[data-quest-id="305491"], .btn-make-ready-large'),
    startApproveBtn: pickOne('.btn-start-approve'),
    questStartDisabled: !!pickOne('.btn-quest-start.disable'),
    questImageTengen: !!document.querySelector('.prt-quest-image[data-quest-id="305491"]'),
  };

  // 选召与编成确认页
  const friendTab = (() => {
    for (const el of document.querySelectorAll('.prt-lobby-supporter-tab .btn-tabs')) {
      const b = boxOf(el);
      if (b && b.text.indexOf('フレンド') !== -1) return b;
    }
    return null;
  })();
  const darkTab = pickOne('.icon-supporter-type-6.btn-type[data-type="6"], .icon-supporter-type-6');
  const supporters = [];
  for (const el of document.querySelectorAll('.btn-supporter.lis-supporter')) {
    const b = boxOf(el);
    if (!b) continue;
    supporters.push({
      userId: String(el.getAttribute('data-supporter-user-id') || ''),
      attribute: String(el.getAttribute('data-attribute') || ''),
      evolution: String(el.getAttribute('data-supporter-evolution') || ''),
      supMax: String(el.getAttribute('data-supporter-max') || ''),
      text: b.text,
      box: b,
    });
    if (supporters.length >= 120) break;
  }
  let activeDeck = null;
  const activeDeckEl = document.querySelector('.lis-deck.flex-active-slide');
  if (activeDeckEl) {
    activeDeck = {
      deckId: String(activeDeckEl.getAttribute('data-deck-id') || ''),
      deckName: String(activeDeckEl.getAttribute('data-deck-name') || ''),
      text: (activeDeckEl.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 140),
    };
  }
  const selectedSupText = (() => {
    const deckPop = document.querySelector('.pop-deck');
    if (!deckPop || !vis(deckPop)) return '';
    for (const sel of [
      '.prt-supporter-info',
      '.prt-supporter-detail',
      '.prt-supporter-confirm',
      '.prt-supporter-summon',
      '.prt-supporter-area',
      '.txt-supporter-name',
      '[class*="supporter-info"]',
      '[class*="supporter-detail"]',
      '[class*="supporter-summon"]',
    ]) {
      for (const el of deckPop.querySelectorAll(sel)) {
        if (el.closest('.lis-deck, .prt-deck-slider, .prt-btn-deck')) continue;
        if (!vis(el)) continue;
        const t = (el.textContent || '').replace(/\s+/g, ' ').trim();
        if (t) return t.slice(0, 140);
      }
    }
    return '';
  })();
  const supporter = {
    friendTab,
    darkTab,
    supporters,
    activeDeck,
    selectedSupText,
    okStartBtn: pickOne('.btn-usual-ok.se-quest-start'),
    cancelDeckBtn: pickOne('.prt-btn-deck .btn-usual-cancel, .pop-deck .btn-usual-cancel'),
  };

  // 结算 / 空结果页
  const resultEmptyLink = pickOne('a.btn-control.location-href');
  const resultOkBtn = pickOne('.btn-control, .btn-result-ok');
  const result = {
    emptyRoomLink: resultEmptyLink,
    isEmpty: hash.indexOf('/empty') !== -1,
    ready: hash.indexOf('#result_multi/') !== -1
      && document.readyState === 'complete'
      && (hash.indexOf('/empty') !== -1 || !!resultEmptyLink || !!resultOkBtn || popups.length > 0),
  };

  // 未结算列表 #quest/assist/unclaimed
  const unclaimedItems = [];
  if (hash.indexOf('#quest/assist/unclaimed') !== -1) {
    for (const el of document.querySelectorAll('.btn-multi-raid.lis-raid[data-href^="result_multi/"]')) {
      const b = boxOf(el);
      if (!b) continue;
      const dh = String(el.getAttribute('data-href') || '');
      const parts = dh.split('/');
      unclaimedItems.push({ raidId: parts[1] || '', href: dh, box: b });
    }
  }
  const unclaimedLoading = document.querySelector('#loading, .prt-loading');
  const unclaimedReady = hash.indexOf('#quest/assist/unclaimed') !== -1
    && document.readyState === 'complete'
    && !(unclaimedLoading && vis(unclaimedLoading))
    && (unclaimedItems.length > 0 || !!document.querySelector('.prt-list-top, .cnt-assist, .txt-empty, .prt-empty, .txt-lead, .prt-assist-list, .lis-empty'));
  const unclaimed = {
    ready: unclaimedReady,
    items: unclaimedItems,
  };

  return JSON.stringify({ hash, href, vw, vh, popups, coop, roomEntry, room, supporter, result, unclaimed });
})()
"""

INSPECT_BATTLE_DOM_JS = r"""
(() => {
  const hash = location.hash || '';
  const href = location.href || '';
  const vw = innerWidth, vh = innerHeight;

  const vis = el => {
    if (!el || el.nodeType !== 1) return false;
    const cs = getComputedStyle(el);
    if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity || '1') <= 0.01) return false;
    const r = el.getBoundingClientRect();
    return r.width >= 4 && r.height >= 4;
  };

  const boxOf = el => {
    if (!vis(el)) return null;
    const r = el.getBoundingClientRect();
    const cx = r.left + r.width / 2;
    const cy = r.top + r.height / 2;
    const inView = cx > 0 && cy > 0 && cx < vw && cy < vh;
    let hitSelf = false;
    if (inView) {
      const hit = document.elementFromPoint(cx, cy);
      hitSelf = !!(hit && (hit === el || el.contains(hit) || hit.contains(el)));
    }
    return {
      x: Math.round(r.left * 10) / 10,
      y: Math.round(r.top * 10) / 10,
      w: Math.round(r.width * 10) / 10,
      h: Math.round(r.height * 10) / 10,
      inView,
      hitSelf,
      cls: String(el.className || '').replace(/\s+/g, ' ').trim(),
      text: (el.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 140),
    };
  };

  const pickOne = sel => {
    for (const el of document.querySelectorAll(sel)) {
      const b = boxOf(el);
      if (b) return b;
    }
    return null;
  };

  const cmdMask = document.querySelector('#command-mask');
  const commandMasked = !!(cmdMask && cmdMask.classList.contains('active-mask') && vis(cmdMask));

  // 全部可见弹窗
  const popups = [];
  const seenPop = new Set();
  for (const node of document.querySelectorAll('.pop-usual.pop-show, .popup-view-root .pop-show, .pop-show, .prt-popup-header')) {
    const root = node.closest('.pop-usual, .popup-view-root, .pop-show') || node.parentElement || node;
    if (!root || seenPop.has(root) || !vis(root)) continue;
    if (root.classList.contains('pop-hide')) continue;
    seenPop.add(root);
    const hdr = root.querySelector('.prt-popup-header');
    const body = root.querySelector('.prt-popup-body, .txt-popup-body');
    const suEl = root.querySelector('.btn-usual-ok.btn-summon-use');
    const hdrText = hdr ? (hdr.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 90) : '';
    const item = {
      rootCls: String(root.className || '').replace(/\s+/g, ' ').trim(),
      header: hdrText,
      body: body ? (body.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 220) : '',
      okBtn: boxOf(root.querySelector('.btn-usual-ok')),
      useBtn: boxOf(root.querySelector('.btn-usual-use')),
      cancelBtn: boxOf(root.querySelector('.btn-usual-cancel')),
      closeBtn: boxOf(root.querySelector('.btn-usual-close')),
      summonUseBtn: boxOf(suEl),
      summonUseId: suEl ? String(suEl.getAttribute('summon-id') || '') : '',
      isSummonDetail: root.classList.contains('pop-summon-detail') || hdrText.includes('召喚石情報'),
      withdrawMenuBtn: boxOf(root.querySelector('.btn-withdrow')),
      withdrawConfirmBtn: boxOf(root.querySelector('.btn-withdraw')),
      smallPotBtn: boxOf(root.querySelector('.lis-item.item-small.btn-temporary-small')),
      largePotBtn: boxOf(root.querySelector('.lis-item.item-large.btn-temporary-large:not(.item-potion)')),
      hasSmallPrompt: !!root.querySelector('.prt-item-small'),
      hasLargePrompt: !!root.querySelector('.prt-item-large'),
    };
    if (root.classList.contains('pop-select-member')) {
      const members = [];
      for (const m of root.querySelectorAll('.btn-command-character[pos]')) {
        const mb = boxOf(m);
        if (!mb) continue;
        members.push({
          pos: parseInt(m.getAttribute('pos') || '-1', 10),
          masked: m.classList.contains('mask-black'),
          box: mb,
        });
      }
      item.members = members;
    }
    if (root.classList.contains('pop-ability-hiddenweapon') || root.classList.contains('select-ability')) {
      const choices = [];
      for (const ch of root.querySelectorAll('.btn-box[data-pos]')) {
        const cb = boxOf(ch);
        if (!cb) continue;
        choices.push({
          dataPos: parseInt(ch.getAttribute('data-pos') || '0', 10),
          enabled: ch.classList.contains('enabled'),
          box: cb,
        });
      }
      item.subChoices = choices;
    }
    if (root.classList.contains('pop-ready-stamp')) {
      const stamps = [];
      for (const st of root.querySelectorAll('.lis-stamp-slider.flex-active-slide .lis-stamp:not(.empty), .lis-stamp:not(.empty)')) {
        const sb = boxOf(st);
        if (!sb) continue;
        stamps.push(sb);
        if (stamps.length >= 6) break;
      }
      item.stamps = stamps;
    }
    popups.push(item);
  }

  // 主战条角色（视觉槽位 0..3）
  const mainChars = [];
  for (const el of document.querySelectorAll('.prt-member .btn-command-character[pos]')) {
    const b = boxOf(el);
    if (!b) continue;
    mainChars.push({
      slot: parseInt(el.getAttribute('pos') || '-1', 10),
      box: b,
    });
  }

  // 当前展开的角色面板与技能列表
  let openCharSlot = null;
  const openAbilities = [];
  for (let s = 0; s < 4; s++) {
    const pane = document.querySelector(`.prt-command-chara.chara${s + 1}`);
    if (!pane || !vis(pane)) continue;
    const pr = pane.getBoundingClientRect();
    // 面板展开时位于主舞台区域（x 在视口内，而非滚出左侧/右侧）
    if (pr.left > -20 && pr.left < vw - 20) {
      openCharSlot = s;
      for (const li of pane.querySelectorAll('.lis-ability')) {
        const ico = li.querySelector('[ability-id]') || li;
        const b = boxOf(ico) || boxOf(li);
        if (!b) continue;
        openAbilities.push({
          slot: parseInt(li.getAttribute('data-ability-index') || '0', 10),
          abilityId: String(ico.getAttribute('ability-id') || ''),
          charPos: parseInt(ico.getAttribute('ability-character-num') || '-1', 10),
          recast: String(ico.getAttribute('ability-recast') || ''),
          name: String(ico.getAttribute('ability-name') || ''),
          available: li.classList.contains('btn-ability-available'),
          box: b,
        });
      }
      break;
    }
  }

  // 召唤抽屉与 Q 召（严格检查 .prt-summon-list.opened / .summon-show，避免关闭态误判已展开）
  const summonToggleBtn = pickOne('.btn-command-summon');
  const quickSummonEl = document.querySelector('#js-btn-quick-summon');
  const quickSummon = quickSummonEl ? {
    box: boxOf(quickSummonEl),
    ready: quickSummonEl.classList.contains('qs-ready'),
    recast: quickSummonEl.classList.contains('qs-recast'),
    used: quickSummonEl.classList.contains('qs-used'),
  } : null;
  const summonListEl = document.querySelector('.prt-summon-list');
  const summonCmdEl = summonListEl ? summonListEl.closest('.prt-command-summon') : document.querySelector('.prt-command-summon');
  const summonDrawerOpen = !!(
    summonListEl
    && (summonListEl.classList.contains('opened') || (summonCmdEl && summonCmdEl.classList.contains('summon-show')))
    && vis(summonListEl)
  );
  const summons = [];
  if (summonDrawerOpen) {
    for (const el of summonListEl.querySelectorAll('.lis-summon')) {
      const b = boxOf(el);
      if (!b || !b.inView) continue;
      summons.push({
        pos: parseInt(el.getAttribute('pos') || '0', 10),
        summonIdAttr: String(el.getAttribute('summon-id') || ''),
        summonCode: String(el.getAttribute('summon-code') || ''),
        recast: String(el.getAttribute('summon-recast') || ''),
        available: el.classList.contains('btn-summon-available'),
        isQuick: el.classList.contains('is-quick'),
        box: b,
      });
    }
  }

  // Guard 按钮（视觉槽位 0..3）
  const guards = [];
  for (let s = 0; s < 4; s++) {
    const el = document.querySelector(`#prt-guard-buttons .btn-guard.pos${s}, .btn-guard[data-pos="${s}"]`);
    if (!el) continue;
    const parent = el.closest('.prt-guard');
    const b = boxOf(el);
    guards.push({
      slot: s,
      disabled: el.classList.contains('disabled'),
      displayOn: el.classList.contains('display-on'),
      masked: !!(parent && parent.classList.contains('mask-black')),
      box: b,
    });
  }

  // 奥义开关
  const lockEl = document.querySelector('.btn-lock');
  const ougiLock = lockEl ? {
    box: boxOf(lockEl),
    ougiOn: lockEl.classList.contains('lock0'),
    ougiOff: lockEl.classList.contains('lock1'),
  } : null;

  // FC
  const fcEl = document.querySelector('#prt-cb-gauge');
  const fcGauge = fcEl ? {
    box: boxOf(fcEl),
    isMax: fcEl.classList.contains('max'),
  } : null;

  return JSON.stringify({
    hash,
    href,
    vw,
    vh,
    commandMasked,
    popups,
    mainChars,
    openCharSlot,
    openAbilities,
    backBtn: pickOne('.btn-command-back.display-on'),
    attackBtn: pickOne('.btn-attack-start.display-on'),
    attackCancelBtn: pickOne('.btn-attack-cancel.display-on'),
    summonToggleBtn,
    summonDrawerOpen,
    quickSummon,
    summons,
    guards,
    ougiLock,
    fcGauge,
    potionBtn: pickOne('.btn-temporary'),
    chatStampBtn: pickOne('.btn-chat.display-on:not(.comment)'),
    menuBtn: pickOne('.btn-raid-menu.menu'),
    nextResultBtn: pickOne('.btn-result, .btn-usual-next, .prt-result-btn .btn-usual-ok'),
    canvasTapArea: pickOne('.prt-canvas-mask.main-tap-area'),
  });
})()
"""


def _build_set_select_js(selector: str, target_value: str) -> str:
    sel_j = json.dumps(selector)
    val_j = json.dumps(str(target_value))
    return f"""
(() => {{
  const el = document.querySelector({sel_j});
  if (!el) return JSON.stringify({{ ok: false, reason: 'missing' }});
  const before = String(el.value ?? '');
  const hasOpt = Array.from(el.options || []).some(o => String(o.value) === {val_j});
  if (!hasOpt) return JSON.stringify({{ ok: false, reason: 'option_not_found', before }});
  el.value = {val_j};
  el.dispatchEvent(new Event('input', {{ bubbles: true }}));
  el.dispatchEvent(new Event('change', {{ bubbles: true }}));
  const selText = (el.options && el.selectedIndex >= 0 && el.options[el.selectedIndex])
    ? String(el.options[el.selectedIndex].text || '').trim()
    : '';
  return JSON.stringify({{ ok: String(el.value) === {val_j}, before, after: String(el.value), selectedText: selText }});
}})()
"""


_FOCUS_SCROLLER_JS = r"""
(() => {
  const ae = document.activeElement;
  if (ae && /^(SELECT|INPUT|TEXTAREA)$/i.test(ae.tagName || '')) {
    try { ae.blur(); } catch (_) {}
  }
  const anchors = [
    document.querySelector('#wrapper'),
    document.querySelector('#mobage-game-container'),
    document.body,
  ];
  for (const start of anchors) {
    let el = start;
    while (el && el !== document.documentElement) {
      const cs = getComputedStyle(el);
      const oy = cs.overflowY || '';
      if ((oy === 'auto' || oy === 'scroll' || oy === 'overlay') && el.scrollHeight > el.clientHeight + 8) {
        if (!el.hasAttribute('tabindex')) el.setAttribute('tabindex', '-1');
        try { el.focus({ preventScroll: true }); } catch (_) {}
        return JSON.stringify({ focused: true, container: String(el.className || el.id || el.tagName) });
      }
      el = el.parentElement;
    }
  }
  return JSON.stringify({ focused: false, container: 'window' });
})()
"""


def _build_scroll_to_y_js(y_px: float) -> str:
    return f"""
(() => {{
  const dy = Math.round({float(y_px):.1f} - innerHeight * 0.45);
  const findScroller = () => {{
    const anchors = [
      document.querySelector('#wrapper'),
      document.querySelector('#mobage-game-container'),
      document.body,
    ];
    for (const start of anchors) {{
      let el = start;
      while (el && el !== document.documentElement) {{
        const cs = getComputedStyle(el);
        const oy = cs.overflowY || '';
        if ((oy === 'auto' || oy === 'scroll' || oy === 'overlay') && el.scrollHeight > el.clientHeight + 8) {{
          return el;
        }}
        el = el.parentElement;
      }}
    }}
    return document.scrollingElement || document.documentElement;
  }};
  const sc = findScroller();
  if (sc && sc !== document.documentElement && sc !== document.body) {{
    sc.scrollTop += dy;
    return JSON.stringify({{ scrollY: Math.round(sc.scrollTop || 0), container: String(sc.className || sc.id || sc.tagName) }});
  }}
  window.scrollBy({{ top: dy, behavior: 'instant' }});
  return JSON.stringify({{ scrollY: Math.round(window.scrollY || 0), container: 'window' }});
}})()
"""


# ==============================================================================
# 纯逻辑辅助函数（零外部依赖，供单测直接覆盖所有关键不变量）
# ==============================================================================


def build_deck_fingerprint(
    deck_dict: dict[str, Any] | None = None,
    *,
    live_party: list[dict[str, Any]] | None = None,
    live_summons: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """生成用于编成锚定校验的紧凑指纹（核心角色名 + 战内可发动召唤石 ID/名 + 主手武器）。

    注意：GBF 编成的 2 个纯加护副召唤槽（sub_aura1 / sub_aura2）不会出现在战斗 start.json 的
    summon 列表中，因此与主召/常规副召（main / sub1~sub4）分开存放，避免进战误报缺召。
    """
    chars: list[str] = []
    summons: list[str] = []
    sub_aura_summons: list[str] = []
    main_weapon = ""

    if isinstance(deck_dict, dict):
        for n in deck_dict.get("npcs") or []:
            nm = str((n or {}).get("name") or "").strip()
            if nm:
                chars.append(nm)
        for s in deck_dict.get("summons") or []:
            if not isinstance(s, dict):
                continue
            slot = str(s.get("slot") or "").strip().lower()
            sid = str(s.get("master_id") or s.get("summon_id") or s.get("id") or "").strip()
            sname = str(s.get("name") or "").strip()
            tag = sid or sname
            if not tag:
                continue
            if slot.startswith("sub_aura"):
                sub_aura_summons.append(tag)
            else:
                summons.append(tag)
        weapons = deck_dict.get("weapons") or []
        if weapons and isinstance(weapons[0], dict):
            main_weapon = str(weapons[0].get("name") or weapons[0].get("master_id") or "").strip()

    if not chars and live_party:
        for p in live_party:
            nm = str((p or {}).get("name") or "").strip()
            if nm and int((p or {}).get("pos") or 0) > 0:
                chars.append(nm)
    if not summons and live_summons:
        for s in live_summons:
            slot = str((s or {}).get("slot") or "").strip().lower()
            if slot == "supporter":
                continue
            sid = str((s or {}).get("id") or "").strip()
            sname = str((s or {}).get("name") or "").strip()
            tag = sid or sname
            if tag:
                summons.append(tag)

    return {
        "chars": sorted(set(chars)),
        "summons": sorted(set(summons)),
        "sub_aura_summons": sorted(set(sub_aura_summons)),
        "main_weapon": main_weapon,
    }


def compare_deck_anchor(
    anchor_deck_id: str,
    anchor_sig: dict[str, Any] | None,
    *,
    actual_deck_id: str = "",
    actual_deck_name: str = "",
    live_summon_ids: list[str] | None = None,
    is_dark_zosimos: bool | None = None,
) -> tuple[bool, str]:
    """校验当前编成是否与用户锚定配置一致，不一致返回 (False, 明确差异提示)。"""
    anc_id = str(anchor_deck_id or "").strip()
    act_id = str(actual_deck_id or "").strip()
    if anc_id and act_id and anc_id != act_id:
        nm_hint = f"「{actual_deck_name}」" if actual_deck_name else ""
        return False, f"编成编号不符：当前 #{act_id}{nm_hint} ≠ 锚定 #{anc_id}"

    if is_dark_zosimos is False:
        return False, "进战校验失败：当前编成非暗书起源法师天元 Solo 队伍"

    if isinstance(anchor_sig, dict) and live_summon_ids is not None:
        anc_sums = {str(x) for x in (anchor_sig.get("summons") or []) if str(x).isdigit()}
        act_sums = {str(x) for x in live_summon_ids if str(x).isdigit()}
        if anc_sums and act_sums:
            # 只要锚定的核心召唤石（10位 master_id）中任意一块缺失即报警（例如忘带 000 或路西法）
            missing = sorted(anc_sums - act_sums)
            if missing:
                return False, f"召唤石与锚定编成不一致：缺少召唤 ID {missing}"

    return True, ""


def pick_250_hades_supporter(supporters: list[dict[str, Any]]) -> dict[str, Any] | None:
    """严格筛选首个 Lv 250 ハデス（evolution='6' 且 supMax='1'/文本含 Lv 250）；绝不降级选 200/220/230。

    优先选择当前视口内可直接点击（inView 且 hitSelf）的条目；若均在视口外（如位于列表下方），
    则返回首个匹配项，由执行器自动按 PageDown 翻页滚入并确认可点击后再触发点击。
    """
    first_match: dict[str, Any] | None = None
    for item in supporters or []:
        if not isinstance(item, dict):
            continue
        attr = str(item.get("attribute") or "")
        evo = str(item.get("evolution") or "")
        sup_max = str(item.get("supMax") or "")
        txt = str(item.get("text") or "")
        if attr in ("6", "16", "26", "") and evo == "6" and "ハデス" in txt and "Lv 250" in txt:
            if sup_max and sup_max != "1":
                continue
            box = item.get("box") if isinstance(item.get("box"), dict) else {}
            if box.get("inView", False) and box.get("hitSelf", False):
                return item
            if first_match is None:
                first_match = item
    return first_match


def choose_guard_clicks(
    guard_mode: str,
    target_slots: list[int],
    dom_guards: list[dict[str, Any]],
) -> list[tuple[str, int]]:
    """根据当前 DOM 中各槽位 Guard 状态（disabled / displayOn），生成防反向误关的安全点击指令。

    返回列表元素为 (click_kind, visual_slot)，其中 click_kind in ('long', 'short')：
      - 实锤机制：长按某槽位会将全员切为「该槽位当前状态的反面」。
        因此全员开 Guard 时，只能长按「未 disabled 且未 displayOn」的槽位（优先 pos0）；
        若所有存活槽位均已 displayOn，返回空列表（幂等跳过）。
      - 单人开 Guard 时，仅对目标槽位中「未 disabled 且未 displayOn」的槽位发短按。
    """
    by_slot = {int(g.get("slot", -1)): g for g in (dom_guards or []) if isinstance(g, dict)}
    if guard_mode == "all":
        usable = [
            s for s in (0, 1, 2, 3)
            if s in by_slot and not by_slot[s].get("disabled") and by_slot[s].get("box")
        ]
        if not usable:
            return []
        not_on = [s for s in usable if not by_slot[s].get("displayOn")]
        if not not_on:
            return []  # 全部可防御槽位已处于 Guard 态
        # 优先长按 pos0（前提是 pos0 未亮且未 disabled），否则长按首个未亮且未 disabled 的槽位
        anchor = 0 if 0 in not_on else not_on[0]
        return [("long", anchor)]

    # single mode
    clicks: list[tuple[str, int]] = []
    for raw_s in target_slots or []:
        s = int(raw_s)
        g = by_slot.get(s)
        if not g or g.get("disabled") or g.get("displayOn") or not g.get("box"):
            continue
        clicks.append(("short", s))
    return clicks


def classify_battle_popup(popups: list[dict[str, Any]]) -> tuple[str, dict[str, Any] | None]:
    """按安全优先级分类战内可见弹窗（画像認証 P0 > コンティニュー红线 > 胜利/等待/错误）。"""
    for pop in popups or []:
        hdr = str(pop.get("header") or "")
        body = str(pop.get("body") or "")
        if "画像認証" in hdr or "認証文字" in body:
            return "captcha", pop
    for pop in popups or []:
        hdr = str(pop.get("header") or "")
        body = str(pop.get("body") or "")
        if "コンティニュー" in hdr or "エリクシールを使用して再戦" in body:
            return "continue_redline", pop
    for pop in popups or []:
        hdr = str(pop.get("header") or "")
        body = str(pop.get("body") or "")
        rcls = str(pop.get("rootCls") or "")
        if "バトルに勝利" in hdr or "このバトルは終了しました" in body:
            return "win", pop
        if "ターン処理待機" in hdr or "処理待機中" in hdr or "直前のターンを処理中" in body:
            return "wait_reload", pop
        if "アビリティレールをリセット" in body:
            return "rail_reset", pop
        if "common-pop-error" in rcls:
            return "error", pop
    return "none", None


def _find_unsettled_block_popup(popups: list[dict[str, Any]]) -> dict[str, Any] | None:
    """识别「上一把未结算/进行中导致无法开新本」的拦截弹窗。"""
    for pop in popups or []:
        hdr = str(pop.get("header") or "")
        body = str(pop.get("body") or "")
        if (
            "クエストを開始できません" in hdr
            or "マルチバトルが進行中" in body
            or "未確認のバトル" in body
            or "確認していないバトル" in body
            or "未確認バトル" in body
        ):
            return pop
    return None


def decide_practice_room_step(
    state: dict[str, Any],
    *,
    anchor_deck_id: str = "",
    picked_verified_hades: bool = False,
    cancel_count: int = 0,
    active_room_id: str = "",
) -> dict[str, Any]:
    """纯函数：根据当前非战斗页 DOM 快照，推导共斗练习房创建到进本的下一步操作。"""
    h = str(state.get("hash") or "")
    popups = state.get("popups") or []

    # 最高优先级：验证码拦截
    for pop in popups:
        if "画像認証" in str(pop.get("header") or "") or "認証文字" in str(pop.get("body") or ""):
            return {"op": "pause", "code": "CAPTCHA", "reason": "检测到画像認証弹窗"}

    # 0. 已进入战斗页
    m_raid = _RAID_ID_RE.search(h)
    if m_raid:
        return {"op": "entered_raid", "raid_id": m_raid.group(1)}

    # 0b. 未确认战斗列表页 #quest/assist/unclaimed：逐个进入结算后再返回练习房/共斗建房
    if h.startswith("#quest/assist/unclaimed"):
        unc = state.get("unclaimed") or {}
        items = unc.get("items") or []
        if items:
            first = items[0]
            rid = str(first.get("raidId") or "")
            if rid:
                return {"op": "navigate", "hash": f"#result_multi/{rid}", "reason": f"进入未结算副本 #{rid} 完成收菜"}
            if first.get("box"):
                return {"op": "click", "box": first["box"], "reason": "点击进入未结算副本完成收菜"}
        if unc.get("ready"):
            if active_room_id:
                return {"op": "navigate", "hash": f"#lobby/room/{active_room_id}", "reason": "未确认列表已清空，返回练习房继续自发"}
            return {"op": "navigate", "hash": "#coopraid", "reason": "未确认列表已清空，前往共斗建房"}
        return {"op": "wait", "reason": "等待未确认列表加载完成"}

    # 1. 结算 / 空结算页：等待结算就绪后优先回到原练习房继续连打，无房间则跳 #coopraid 建新房
    if "#result_multi" in h:
        res_info = state.get("result") if isinstance(state.get("result"), dict) else {}
        if "ready" in res_info and not res_info.get("ready") and "/empty" not in h:
            return {"op": "wait", "reason": "等待结算页完成收菜"}
        if active_room_id:
            return {"op": "navigate", "hash": f"#lobby/room/{active_room_id}", "reason": f"结算完成，返回练习房 #{active_room_id} 继续下一把"}
        return {"op": "navigate", "hash": "#coopraid", "reason": "离开结算页前往共斗建房"}

    # 2. 共斗入口页 #coopraid
    if h == "#coopraid" or h.startswith("#coopraid/"):
        unsettled = _find_unsettled_block_popup(popups)
        if unsettled:
            if unsettled.get("okBtn"):
                return {"op": "click", "box": unsettled["okBtn"], "reason": "关闭未结算拦截提示，前往收菜页结算", "goto_unclaimed_after": True}
            return {"op": "navigate", "hash": "#quest/assist/unclaimed", "reason": "检测到未结算战斗拦截，前往未确认列表收菜"}
        for pop in popups:
            if "pop-notice" in str(pop.get("rootCls") or "") and pop.get("okBtn"):
                return {"op": "click", "box": pop["okBtn"], "reason": "关闭历史房间解散提示"}
        coop = state.get("coop") or {}
        ltab = coop.get("lobbyTab")
        if ltab and "active" not in str(ltab.get("cls") or ""):
            return {"op": "click", "box": ltab, "reason": "切换共斗「マルチバトル」Tab"}
        cbtn = coop.get("createRoomBtn")
        if cbtn:
            return {"op": "click", "box": cbtn, "reason": "点击创建共斗房间"}
        return {"op": "wait", "reason": "等待共斗页按钮加载"}

    # 3. 练习房设置页 #lobby/room/entry
    if h.startswith("#lobby/room/entry"):
        for pop in popups:
            rcls = str(pop.get("rootCls") or "")
            if ("pop-trial-mode-confirm" in rcls or "トライアルモード" in str(pop.get("header") or "")) and pop.get("okBtn"):
                return {"op": "click", "box": pop["okBtn"], "reason": "确认以 Trial Mode 创建练习房"}
        re_dom = state.get("roomEntry") or {}
        lv_high = re_dom.get("levelHigh")
        if lv_high and "active" not in str(lv_high.get("cls") or ""):
            return {"op": "click", "box": lv_high, "reason": "选择 HL 难度 (high)"}
        sel_cont = re_dom.get("selContinue") or {}
        if sel_cont.get("exists") and sel_cont.get("value") != "0":
            return {"op": "set_select", "selector": "select.frm-list-select-continue", "value": "0", "reason": "连续回数设为「設定なし」"}
        sel_num = re_dom.get("selNumber") or {}
        if sel_num.get("exists") and sel_num.get("value") != "2":
            return {"op": "set_select", "selector": "select.frm-list-select-number", "value": "2", "reason": "人数上限设为「6人までのマルチバトル」"}
        sel_attr = re_dom.get("selAttr") or {}
        if sel_attr.get("exists") and sel_attr.get("value") != "0":
            return {"op": "set_select", "selector": "select.frm-list-select-specified-attribute", "value": "0", "reason": "属性限制设为「属性重複あり」"}
        pw = re_dom.get("postWanted")
        if pw and ("checked" in str(pw.get("cls") or "") or " on" in f" {pw.get('cls') or ''} "):
            return {"op": "click", "box": pw, "reason": "取消勾选「募集リストに掲載する」防路人进入"}
        pg = re_dom.get("postGuild")
        if pg and ("checked" in str(pg.get("cls") or "") or " on" in f" {pg.get('cls') or ''} "):
            return {"op": "click", "box": pg, "reason": "取消勾选投稿至骑空团"}
        tc = re_dom.get("trialCheckbox")
        if tc and "checked" not in str(tc.get("cls") or ""):
            return {"op": "click", "box": tc, "reason": "勾选 Trial Mode（练习模式）"}
        ebtn = re_dom.get("entryBtn")
        if ebtn:
            if "disabled" in str(ebtn.get("cls") or ""):
                return {"op": "pause", "code": "ROOM_ENTRY_DISABLED", "reason": "建房按钮「募集する」处于禁用态，请检查房间设置"}
            return {"op": "click", "box": ebtn, "reason": "点击「募集する」创建练习房"}
        return {"op": "wait", "reason": "等待建房表单加载"}

    # 4. 练习房内 #lobby/room/<room_id>
    m_room = _LOBBY_ROOM_RE.match(h)
    if m_room:
        room_id = m_room.group(1)
        unsettled = _find_unsettled_block_popup(popups)
        if unsettled:
            if unsettled.get("okBtn"):
                return {
                    "op": "click",
                    "box": unsettled["okBtn"],
                    "reason": "关闭未结算拦截提示，前往收菜页结算",
                    "room_id": room_id,
                    "goto_unclaimed_after": True,
                }
            return {
                "op": "navigate",
                "hash": "#quest/assist/unclaimed",
                "reason": "检测到未结算战斗拦截，前往未确认列表收菜",
                "room_id": room_id,
            }
        for pop in popups:
            if pop.get("trialTengenBtn"):
                return {"op": "click", "box": pop["trialTengenBtn"], "reason": "选择练习本「天元たる六色の理」(305491)", "room_id": room_id}
        rm = state.get("room") or {}
        if rm.get("startApproveBtn"):
            return {"op": "click", "box": rm["startApproveBtn"], "reason": "点击「クエスト開始」进入天元战斗", "room_id": room_id}
        if rm.get("makeReadyBtn"):
            return {"op": "click", "box": rm["makeReadyBtn"], "reason": "点击「準備OK」前往选召页", "room_id": room_id}
        if rm.get("stage9Lobby"):
            return {"op": "click", "box": rm["stage9Lobby"], "reason": "打开难度 ★9 副本列表 (22091)", "room_id": room_id}
        return {"op": "wait", "reason": f"等待练习房 #{room_id} 控件就绪", "room_id": room_id}

    # 5. 选召与编成确认页 #quest/supporter_lobby/305491/...
    if h.startswith("#quest/supporter_lobby/"):
        if TENGEN_QUEST_ID not in h:
            return {"op": "pause", "code": "WRONG_QUEST_SUPPORTER", "reason": f"选召页并非天元({TENGEN_QUEST_ID}): {h}"}
        return _decide_supporter_step(
            state,
            anchor_deck_id=anchor_deck_id,
            picked_verified_hades=picked_verified_hades,
            cancel_count=cancel_count,
        )

    # 6. 其他页面（如 #mypage / #quest/index）：直跳共斗入口
    return {"op": "navigate", "hash": "#coopraid", "reason": "前往共斗大厅创建练习房"}


def decide_daily_host_step(
    state: dict[str, Any],
    *,
    anchor_deck_id: str = "",
    picked_verified_hades: bool = False,
    cancel_count: int = 0,
) -> dict[str, Any]:
    """纯函数：根据当前非战斗页 DOM 快照，推导正式日常自发天元进本的下一步操作。"""
    h = str(state.get("hash") or "")
    popups = state.get("popups") or []

    for pop in popups:
        if "画像認証" in str(pop.get("header") or "") or "認証文字" in str(pop.get("body") or ""):
            return {"op": "pause", "code": "CAPTCHA", "reason": "检测到画像認証弹窗"}
        pop_txt = f"{pop.get('header') or ''} {pop.get('body') or ''}"
        if any(kw in pop_txt for kw in ("回数上限", "挑戦回数", "自発回数", "制限回数", "挑戦できる回数", "上限に達して")):
            return {"op": "pause", "code": "DAILY_LIMIT_REACHED", "reason": "今日天元自发次数已用完"}

    m_raid = _RAID_ID_RE.search(h)
    if m_raid:
        return {"op": "entered_raid", "raid_id": m_raid.group(1)}

    if h.startswith("#quest/assist/unclaimed"):
        unc = state.get("unclaimed") or {}
        items = unc.get("items") or []
        if items:
            first = items[0]
            rid = str(first.get("raidId") or "")
            if rid:
                return {"op": "navigate", "hash": f"#result_multi/{rid}", "reason": f"进入未结算副本 #{rid} 完成收菜"}
            if first.get("box"):
                return {"op": "click", "box": first["box"], "reason": "点击进入未结算副本完成收菜"}
        if unc.get("ready"):
            return {"op": "navigate", "hash": "#quest/multi/0", "reason": "未确认列表已清空，返回多人自发列表"}
        return {"op": "wait", "reason": "等待未确认列表加载完成"}

    if "#result_multi" in h:
        res_info = state.get("result") if isinstance(state.get("result"), dict) else {}
        if "ready" in res_info and not res_info.get("ready") and "/empty" not in h:
            return {"op": "wait", "reason": "等待结算页完成收菜"}
        return {"op": "navigate", "hash": "#quest/multi/0", "reason": "结算完成，返回多人自发列表"}

    if h.startswith("#quest/supporter/"):
        if TENGEN_QUEST_ID not in h:
            return {"op": "pause", "code": "WRONG_QUEST_SUPPORTER", "reason": f"自发选召页并非天元({TENGEN_QUEST_ID}): {h}"}
        return _decide_supporter_step(
            state,
            anchor_deck_id=anchor_deck_id,
            picked_verified_hades=picked_verified_hades,
            cancel_count=cancel_count,
        )

    if h.startswith("#quest/multi"):
        unsettled = _find_unsettled_block_popup(popups)
        if unsettled:
            if unsettled.get("okBtn"):
                return {"op": "click", "box": unsettled["okBtn"], "reason": "关闭未结算拦截提示，前往收菜页结算", "goto_unclaimed_after": True}
            return {"op": "navigate", "hash": "#quest/assist/unclaimed", "reason": "检测到未结算战斗拦截，前往未确认列表收菜"}
        for pop in popups:
            if pop.get("offerBtn"):
                return {"op": "click", "box": pop["offerBtn"], "reason": "献祭自发素材（捧げる）"}
            if pop.get("multiTengenBtn"):
                lim_raw = str(pop.get("multiTengenLimitedCount") or "").strip()
                if lim_raw == "0" or bool(pop.get("multiTengenDisabled")):
                    return {"op": "pause", "code": "DAILY_LIMIT_REACHED", "reason": "今日天元自发次数已用完（剩余 0 次）"}
                return {"op": "click", "box": pop["multiTengenBtn"], "reason": "选择自发「天元たる六色の理」(305491)"}
        rm = state.get("room") or {}
        if rm.get("stage9Multi"):
            return {"op": "click", "box": rm["stage9Multi"], "reason": "打开多人自发难度 ★9 (12091)"}
        return {"op": "wait", "reason": "等待多人自发列表加载"}

    return {"op": "navigate", "hash": "#quest/multi/0", "reason": "前往多人自发列表开启天元"}


def _decide_supporter_step(
    state: dict[str, Any],
    *,
    anchor_deck_id: str = "",
    picked_verified_hades: bool = False,
    cancel_count: int = 0,
) -> dict[str, Any]:
    sup = state.get("supporter") or {}
    ok_btn = sup.get("okStartBtn")
    if ok_btn:
        # 已在编成确认弹层：校验友召是否为 Lv250 ハデス + 编成是否匹配锚定 deck_id
        sel_txt = str(sup.get("selectedSupText") or "")
        sup_mismatch = bool(sel_txt) and ("ハデス" not in sel_txt or "250" not in sel_txt)
        # 若本页刚刚由执行器亲自点击过已校验的 Lv250 ハデス，且弹层文本未与ハデス冲突（仅缺 Lv250 字样），则放行
        if sup_mismatch and picked_verified_hades and "ハデス" in sel_txt:
            sup_mismatch = False
        if sup_mismatch:
            # 防死循环熔断：连续退回重选 >=2 次仍不匹配则直接暂停报人工核对
            if cancel_count >= 2:
                return {
                    "op": "pause",
                    "code": "NO_250_HADES",
                    "reason": f"多次重选后确认弹层友召仍非 Lv250 ハデス（{sel_txt[:60]}），已防死循环暂停",
                }
            # 若自动选召选了非 250 哈迪斯，先取消回到友召列表手动筛选
            cbtn = sup.get("cancelDeckBtn")
            if cbtn:
                return {
                    "op": "click",
                    "box": cbtn,
                    "is_supporter_cancel": True,
                    "reason": f"已选友召非 Lv250 ハデス（{sel_txt[:40]}），退回列表重选",
                }
            return {"op": "pause", "code": "NO_250_HADES", "reason": f"已选友召非 Lv250 ハデス：{sel_txt[:60]}"}

        ad = sup.get("activeDeck") or {}
        act_id = str(ad.get("deckId") or "")
        act_name = str(ad.get("deckName") or "")
        ok_deck, err_msg = compare_deck_anchor(
            anchor_deck_id,
            None,
            actual_deck_id=act_id,
            actual_deck_name=act_name,
        )
        if not ok_deck:
            return {"op": "pause", "code": "ANCHOR_DECK_MISMATCH", "reason": err_msg}
        return {"op": "click", "box": ok_btn, "reason": f"确认编成 #{act_id or '?'} ({act_name or '当前'}) 并准备/出击"}

    # 尚在友召列表页
    ftab = sup.get("friendTab")
    if ftab and "active" not in str(ftab.get("cls") or ""):
        return {"op": "click", "box": ftab, "reason": "切换「フレンド・他」友召 Tab"}

    dtab = sup.get("darkTab")
    if dtab and "selected" not in str(dtab.get("cls") or ""):
        return {"op": "click", "box": dtab, "reason": "切换闇属性友召 Tab"}

    supporters = sup.get("supporters") or []
    if not supporters:
        return {"op": "wait", "reason": "等待友召列表渲染"}

    picked = pick_250_hades_supporter(supporters)
    if picked is None:
        return {
            "op": "pause",
            "code": "NO_250_HADES",
            "reason": f"当前闇友召列表({len(supporters)}个)未找到 Lv 250 ハデス，已按安全策略报停",
        }
    return {
        "op": "click",
        "box": picked["box"],
        "picked_hades_uid": str(picked.get("userId") or ""),
        "reason": f"选择友召 Lv250 ハデス (uid={picked.get('userId', '')})",
    }


# ==============================================================================
# Phase 3 主执行器模块
# ==============================================================================


class TengenAutoModule:
    """天元 Phase 3 全自动执行器（支持单回合步进、战内接管、练习房自动建房压测、正式自发）。"""

    def __init__(
        self,
        session: GbfSession,
        network: NetworkBus,
        navigator: Navigator,
        battle_recorder: BattleRecorderModule,
        config: ConfigStore,
        logger: LogBus,
        captcha: CaptchaGuard,
        superkey: SuperKeyModule,
    ) -> None:
        self.session = session
        self.network = network
        self.navigator = navigator
        self.recorder = battle_recorder
        self.config = config
        self.log = logger
        self.captcha = captcha
        self.superkey = superkey

        self._lock = threading.RLock()
        self._run_gen: int = 0
        self._mode: str = "idle"          # idle | battle_step | battle_auto | practice_once | practice_loop | daily_host
        self._phase: str = "idle"         # idle | prebattle | battle | wait_pearls | paused | retreating
        self._status_text: str = "待机"
        self._last_action_text: str = ""
        self._pause_code: str = ""
        self._pause_reason: str = ""
        self._active_raid_id: str = ""
        self._active_room_id: str = ""
        self._runs_completed: int = 0
        self._wait_pearls_until: float = 0.0
        self._state_version: int = 0

        self._stop_ev = threading.Event()
        self._resume_ev = threading.Event()
        self._worker: threading.Thread | None = None

        # 回包同步屏障
        self._advice_ev = threading.Event()
        self._advice_seq: int = 0
        self._last_pkt_kind: str = ""
        self._last_pkt_raid_id: str = ""
        self._last_pkt_ability_id: str = ""
        self._last_pkt_summon_id: str = ""
        self._last_pkt_has_steal_attack: bool = False
        self._last_attack_had_ougi: bool = False
        self._guard_noop_streak: int = 0
        self._last_rei_unbind_ts: float = 0.0
        self._autocollect_wake_hook: Any = None
        self._last_advice: dict[str, Any] | None = None
        self._battle_end_flag: str = ""   # "" | "win" | "lose" | "retreat"

        # 拟人光标位置与滚动/选召防呆状态
        self._cursor: tuple[float, float] | None = None
        self._last_scroll_y: float | None = None
        self._last_scroll_at: float = 0.0
        self._scroll_stall_count: int = 0
        self._picked_hades_hash: str = ""
        self._picked_hades_at: float = 0.0
        self._supporter_cancel_hash: str = ""
        self._supporter_cancel_count: int = 0
        self._anchor_override_raid_id: str = ""
        self._t1_wait_reloads: int = 0
        self._error_popup_hits: dict[int, int] = {}
        self._pearls_notified_raid_id: str = ""

        self.recorder.subscribe_advice_updated(self._on_advice_updated)
        self.network.subscribe_battle_action(self._on_battle_action)

    # ---------------- properties & live status ----------------

    @property
    def is_active(self) -> bool:
        with self._lock:
            return self._mode != "idle"

    @property
    def is_paused(self) -> bool:
        with self._lock:
            return self._phase == "paused"

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            rem_wait = max(0, int(round(self._wait_pearls_until - time.monotonic()))) if self._phase == "wait_pearls" else 0
            return {
                "active": self._mode != "idle",
                "mode": self._mode,
                "phase": self._phase,
                "paused": self._phase == "paused",
                "status_text": self._status_text,
                "last_action": self._last_action_text,
                "pause_code": self._pause_code,
                "pause_reason": self._pause_reason,
                "raid_id": self._active_raid_id,
                "room_id": self._active_room_id,
                "runs_completed": self._runs_completed,
                "wait_pearls_rem_s": rem_wait,
                "anchor_deck_id": str(self.config.get("tengen_anchor_deck_id", "") or ""),
                "anchor_deck_name": str(self.config.get("tengen_anchor_deck_name", "") or ""),
                "state_version": self._state_version,
            }

    def _set_status(
        self,
        text: str,
        *,
        phase: str | None = None,
        last_action: str | None = None,
    ) -> None:
        with self._lock:
            self._status_text = text
            if phase is not None:
                self._phase = phase
            if last_action is not None:
                self._last_action_text = last_action
            self._state_version += 1

    def set_autocollect_wake_hook(self, fn: Any) -> None:
        self._autocollect_wake_hook = fn

    def _wake_autocollect(self, reason: str) -> None:
        fn = self._autocollect_wake_hook
        if callable(fn):
            try:
                fn(reason)
            except Exception:  # noqa: BLE001
                pass

    # ---------------- event subscribers ----------------

    def _on_advice_updated(self, raid_id: str, pkt_kind: str, advice: dict[str, Any]) -> None:
        hg = advice.get("hidden_gauges") if isinstance(advice, dict) else None
        hg = hg if isinstance(hg, dict) else {}
        with self._lock:
            self._advice_seq += 1
            self._last_pkt_kind = pkt_kind
            self._last_pkt_raid_id = raid_id
            self._last_pkt_ability_id = str(hg.get("last_pkt_ability_id") or "")
            self._last_pkt_summon_id = str(hg.get("last_pkt_summon_id") or "")
            self._last_pkt_has_steal_attack = bool(hg.get("last_pkt_has_steal_attack", False))
            if "last_attack_had_ougi" in hg:
                self._last_attack_had_ougi = bool(hg.get("last_attack_had_ougi", False))
            self._last_advice = advice
            if pkt_kind == "retire" and (not self._active_raid_id or raid_id == self._active_raid_id):
                self._battle_end_flag = "retreat"
        self._advice_ev.set()

    def _on_battle_action(self, ev: BattleActionEvent) -> None:
        if ev.has_win or ev.has_lose:
            with self._lock:
                if not self._active_raid_id or not ev.raid_id or ev.raid_id == self._active_raid_id:
                    self._battle_end_flag = "win" if ev.has_win else "lose"
            self._advice_ev.set()

    # ---------------- anchor deck helpers ----------------

    def anchor_current_deck(self) -> tuple[bool, str]:
        """将当前最近缓存或实战中的编成锚定为天元执行器目标配置。"""
        dc = self.recorder.deck_cache
        summary = dc.summary_counts()
        prio = str(summary.get("last_priority") or "").strip()
        deck_obj: dict[str, Any] | None = None
        if prio:
            with dc._lock:
                raw = dc._decks.get(prio)
                if isinstance(raw, dict):
                    deck_obj = json.loads(json.dumps(raw))

        live_party: list[dict[str, Any]] | None = None
        live_summons: list[dict[str, Any]] | None = None
        with self.recorder._lock:
            sess = self.recorder._sessions.get(self.recorder._current_raid_id) if self.recorder._current_raid_id else None
            if sess and sess.advisor and sess.advisor.initialized:
                live_party = list(sess.advisor.party or [])
                live_summons = list(sess.advisor.summons or [])

        if not prio and not live_summons:
            return False, "尚无编成缓存或实战数据：请先打开一次编成页/选召页或进入天元后再点锚定"

        deck_name = str((deck_obj or {}).get("name") or "").strip()
        sig = build_deck_fingerprint(deck_obj, live_party=live_party, live_summons=live_summons)
        self.config.set("tengen_anchor_deck_id", prio)
        self.config.set("tengen_anchor_deck_name", deck_name)
        self.config.set("tengen_anchor_signature", sig)
        with self._lock:
            self._state_version += 1
        label = f"#{prio}" + (f" ({deck_name})" if deck_name else "") if prio else "当前战内指纹"
        sum_cnt = len(sig.get("summons") or [])
        self.log.info("TengenAuto", f"已锚定天元编成：{label}（校验召唤 {sum_cnt} 块）")
        return True, f"已锚定 {label}"

    def clear_anchor_deck(self) -> None:
        self.config.set("tengen_anchor_deck_id", "")
        self.config.set("tengen_anchor_deck_name", "")
        self.config.set("tengen_anchor_signature", {})
        with self._lock:
            self._state_version += 1
        self.log.info("TengenAuto", "已清除编成锚定")

    # ---------------- public lifecycle commands ----------------

    def _ensure_recorder_ready(self) -> None:
        if not bool(self.config.get("br_enabled", False)):
            self.config.set("br_enabled", True)
        if not bool(self.config.get("br_target_tengen", True)):
            self.config.set("br_target_tengen", True)

    def _launch_mode(self, mode: str, initial_phase: str, banner: str) -> tuple[bool, str]:
        if self.captcha.is_active:
            return False, "当前处于画像認証冻结状态，禁止启动自动化"
        if not self.session.connected:
            try:
                self.session.ensure_connected()
            except Exception as exc:  # noqa: BLE001
                return False, f"尚未连接 Chrome GBF 标签页：{exc}"

        self._ensure_recorder_ready()
        with self._lock:
            if self._mode != "idle":
                return False, f"执行器正在运行中（{self._mode}），请先停止"
            self._run_gen += 1
            gen = self._run_gen
            self._mode = mode
            self._phase = initial_phase
            self._status_text = banner
            self._pause_code = ""
            self._pause_reason = ""
            self._battle_end_flag = ""
            self._last_scroll_y = None
            self._last_scroll_at = 0.0
            self._scroll_stall_count = 0
            self._picked_hades_hash = ""
            self._picked_hades_at = 0.0
            self._supporter_cancel_hash = ""
            self._supporter_cancel_count = 0
            self._anchor_override_raid_id = ""
            self._t1_wait_reloads = 0
            self._guard_noop_streak = 0
            self._last_attack_had_ougi = False
            self._error_popup_hits.clear()
            self._pearls_notified_raid_id = ""
            self._stop_ev.clear()
            self._resume_ev.clear()
            self._state_version += 1

        self.log.info("TengenAuto", f"启动模式 [{mode}]：{banner}")
        t = threading.Thread(
            target=self._run_loop,
            args=(gen, mode),
            name=f"tengen-auto-{mode}",
            daemon=True,
        )
        self._worker = t
        t.start()
        return True, banner

    def start_practice(self, *, loop: bool = False) -> tuple[bool, str]:
        mode = "practice_loop" if loop else "practice_once"
        banner = "练习房建房进本 · 通关连打" if loop else "练习房建房进本 · 单局全自动"
        return self._launch_mode(mode, "prebattle", banner)

    def start_daily_host(self) -> tuple[bool, str]:
        return self._launch_mode("daily_host", "prebattle", "正式自发天元 · 自动进本与战斗")

    def start_battle_auto(self) -> tuple[bool, str]:
        return self._launch_mode("battle_auto", "battle", "战内全自动接管中")

    def step_one_turn(self) -> tuple[bool, str]:
        return self._launch_mode("battle_step", "battle", "单回合步进执行中")

    def resume(self) -> tuple[bool, str]:
        with self._lock:
            if self._mode == "idle":
                return False, "当前未运行"
            if self._phase != "paused":
                return False, "当前未处于暂停态"
            prev_code = self._pause_code
            if prev_code == "ANCHOR_BATTLE_MISMATCH" and self._active_raid_id:
                self._anchor_override_raid_id = self._active_raid_id
            self._pause_code = ""
            self._pause_reason = ""
            self._phase = "battle" if _RAID_ID_RE.search(self.session.current_hash or "") else "prebattle"
            self._status_text = "已人工恢复继续执行"
            self._state_version += 1
        self._resume_ev.set()
        if prev_code == "ANCHOR_BATTLE_MISMATCH" and self._active_raid_id:
            self.log.info("TengenAuto", f"人工点击继续，已确认放行本场 #{self._active_raid_id} 编成锚定校验")
        else:
            self.log.info("TengenAuto", "人工点击继续，恢复执行")
        return True, "已恢复执行"

    def pause_for_captcha(self) -> None:
        if not self.is_active:
            return
        self._enter_pause("CAPTCHA", "检测到画像認証弹窗，已强制暂停", send_notify=False)

    def stop(self, reason: str = "手动停止") -> None:
        with self._lock:
            was_active = self._mode != "idle"
            self._run_gen += 1
            self._mode = "idle"
            self._phase = "idle"
            self._pause_code = ""
            self._pause_reason = ""
            self._wait_pearls_until = 0.0
            self._last_scroll_y = None
            self._scroll_stall_count = 0
            self._picked_hades_hash = ""
            self._supporter_cancel_hash = ""
            self._supporter_cancel_count = 0
            self._anchor_override_raid_id = ""
            self._status_text = f"已停止（{reason}）"
            self._state_version += 1
        self._stop_ev.set()
        self._resume_ev.set()
        self._advice_ev.set()
        if was_active:
            self.log.info("TengenAuto", f"停止执行器：{reason}")

    def retreat_current_raid(self) -> tuple[bool, str]:
        """主动执行验证过的战内撤退流（菜单 -> btn-withdrow -> btn-withdraw）。"""
        if self.captcha.is_active:
            return False, "验证码冻结中，禁止撤退点击"
        h = self.session.current_hash or ""
        if not _RAID_ID_RE.search(h):
            return False, "当前不在天元战斗页"
        self.stop("主动撤退")

        def _worker() -> None:
            try:
                self._do_retreat_sequence()
            except Exception as exc:  # noqa: BLE001
                self.log.warn("TengenAuto", f"主动撤退异常：{exc}")

        threading.Thread(target=_worker, name="tengen-retreat", daemon=True).start()
        return True, "正在执行安全撤退…"

    # ---------------- pause & alert ----------------

    def _format_battle_ctx(self, advice: dict[str, Any] | None = None) -> str:
        adv = advice if isinstance(advice, dict) else self.recorder.get_live_advice()
        if not isinstance(adv, dict) or not adv.get("initialized"):
            return ""
        parts: list[str] = []
        hp_pct = adv.get("boss_hp_pct")
        phase_lbl = str(adv.get("phase_label") or "")
        turn = adv.get("turn")
        if hp_pct is not None:
            parts.append(f"T{turn or '?'} {phase_lbl} HP {float(hp_pct):.1f}%".strip())
        bid = str(adv.get("battle_id") or "").strip()
        if bid:
            parts.append(f"救援码 {bid}")
        elapsed = adv.get("elapsed_sec")
        if isinstance(elapsed, (int, float)) and elapsed >= 0:
            em, es = divmod(int(elapsed), 60)
            if elapsed >= 300:
                parts.append(f"已开战 {em}分{es:02d}秒(已满5分可解散)")
            else:
                rem = 300 - int(elapsed)
                rm, rs = divmod(rem, 60)
                parts.append(f"已开战 {em}分{es:02d}秒(差{rm}分{rs:02d}秒满5分)")
        return " | ".join(parts)

    def _enter_pause(self, code: str, reason: str, *, send_notify: bool = True) -> None:
        with self._lock:
            self._phase = "paused"
            self._pause_code = code
            self._pause_reason = reason
            self._status_text = f"⚠ 暂停[{code}]：{reason}"
            self._resume_ev.clear()
            self._state_version += 1
        self.log.warn("TengenAuto", f"触发暂停红线 [{code}]：{reason}")
        if send_notify and bool(self.config.get("tengen_auto_notify_pause", True)):
            ctx = self._format_battle_ctx()
            suffix = f"\n{ctx}" if ctx else ""
            self._send_alert_async(f"[天元全自动暂停] {code}：{reason}{suffix}")

    def _send_alert_async(self, text: str) -> None:
        notifier = getattr(self.captcha, "notifier", None)
        if notifier is None:
            return

        def _worker() -> None:
            try:
                notifier.send_sync(
                    text,
                    title="Hitosi-CDP 天元自动提醒",
                    use_pushdeer=bool(self.config.get("drop_notify_pushdeer_enabled", False)),
                    use_telegram=bool(self.config.get("drop_notify_tg_enabled", True)),
                )
            except Exception:  # noqa: BLE001
                pass

        threading.Thread(target=_worker, name="tengen-alert", daemon=True).start()

    # ---------------- low-level human-like CDP input ----------------

    def _is_aborted(self, gen: int) -> bool:
        if self._stop_ev.is_set() or self.captcha.is_active:
            return True
        with self._lock:
            return self._run_gen != gen or self._mode == "idle"

    def _sleep_check(self, sec: float, gen: int) -> bool:
        """可中断休眠；若中途停止或触发验证码返回 False。"""
        end = time.monotonic() + max(0.0, sec)
        while time.monotonic() < end:
            if self._is_aborted(gen):
                return False
            time.sleep(min(0.05, max(0.005, end - time.monotonic())))
        return not self._is_aborted(gen)

    def _eval_json_safe(self, js: str, *, timeout: float = 4.0) -> dict[str, Any] | None:
        try:
            return self.session.eval_json(js, timeout=timeout)
        except (CdpError, OSError):
            return None

    def _move_to(self, x: float, y: float) -> None:
        client = self.session.ensure_connected()
        client.send(
            "Input.dispatchMouseEvent",
            {"type": "mouseMoved", "x": x, "y": y, "button": "none", "buttons": 0},
        )
        self._cursor = (x, y)

    def _move_smooth(self, tx: float, ty: float, duration_ms: float, gen: int) -> bool:
        if self._cursor is None:
            if not self._sleep_check(duration_ms / 1000.0, gen):
                return False
            self._move_to(tx, ty)
            return True
        sx, sy = self._cursor
        dx, dy = tx - sx, ty - sy
        dist = math.hypot(dx, dy)
        steps = random.randint(4, 7)
        arc = random.uniform(-1.0, 1.0) * min(10.0, max(1.5, dist * 0.10))
        nx, ny = (-dy / dist, dx / dist) if dist > 1e-6 else (0.0, 0.0)
        step_s = (duration_ms / 1000.0) / steps
        for k in range(1, steps + 1):
            if not self._sleep_check(step_s, gen):
                return False
            t = k / steps
            if k == steps:
                cx, cy = tx, ty
            else:
                ease = t * t * (3.0 - 2.0 * t)
                bend = math.sin(math.pi * t) * arc
                cx = sx + dx * ease + nx * bend
                cy = sy + dy * ease + ny * bend
            self._move_to(cx, cy)
        return True

    def _send_key_press(self, key: str, code: str, vk: int, gen: int) -> bool:
        """发送真实 CDP 键盘按下+抬起（如 PageDown / PageUp）。"""
        if self._is_aborted(gen):
            return False
        client = self.session.ensure_connected()
        client.send(
            "Input.dispatchKeyEvent",
            {
                "type": "rawKeyDown",
                "key": key,
                "code": code,
                "windowsVirtualKeyCode": vk,
                "nativeVirtualKeyCode": vk,
            },
        )
        hold_ok = self._sleep_check(random.uniform(0.03, 0.055), gen)
        try:
            client.send(
                "Input.dispatchKeyEvent",
                {
                    "type": "keyUp",
                    "key": key,
                    "code": code,
                    "windowsVirtualKeyCode": vk,
                    "nativeVirtualKeyCode": vk,
                },
            )
        except Exception:  # noqa: BLE001
            pass
        return hold_ok

    def _scroll_box_into_view(
        self,
        box: dict[str, Any],
        gen: int,
        *,
        vw: float = 0.0,
        vh: float = 0.0,
    ) -> None:
        """将视口外或贴边被遮挡的目标元素翻页滚入可点击视口。

        三段式自适应策略（兼容 GBF PC Chrome 外层 Mobage 滚动壳）：
          1. 离屏目标优先聚焦真实滚动容器后发送 CDP PageDown / PageUp 整页翻动（先失焦 select 防误改选项）；
             若仅贴边轻微遮挡则用小步 CDP mouseWheel 微调避免来回过冲；
          2. 若按键未产生位移（stall=1），自动切换在游戏列内发送 CDP mouseWheel；
          3. 若仍未位移（stall>=2），兜底定位真实可滚动祖先容器调整 scrollTop。
        """
        x = float(box.get("x") or 0.0)
        y = float(box.get("y") or 0.0)
        w = max(4.0, float(box.get("w") or 0.0))
        h = max(4.0, float(box.get("h") or 0.0))
        cy = y + h / 2.0
        eff_vw = float(vw) if vw > 0 else 900.0
        eff_vh = float(vh) if vh > 0 else 900.0
        now = time.monotonic()

        if (
            self._last_scroll_y is not None
            and abs(y - self._last_scroll_y) < 8.0
            and (now - self._last_scroll_at) < 3.0
        ):
            self._scroll_stall_count += 1
        else:
            self._scroll_stall_count = 0
        self._last_scroll_y = y
        self._last_scroll_at = now

        if self._scroll_stall_count >= 2:
            self._eval_json_safe(_build_scroll_to_y_js(cy), timeout=3.0)
            self._sleep_check(0.20, gen)
            return

        raw_dy = cy - eff_vh * 0.45
        sign = 1 if raw_dy >= 0 else -1
        far_offscreen = (not box.get("inView", True)) or y < 0 or (y + h) > eff_vh or abs(raw_dy) >= eff_vh * 0.45

        if self._scroll_stall_count == 0 and far_offscreen:
            self._eval_json_safe(_FOCUS_SCROLLER_JS, timeout=2.0)
            key, vk = ("PageDown", 34) if sign > 0 else ("PageUp", 33)
            try:
                self._send_key_press(key, key, vk, gen)
            except Exception:  # noqa: BLE001
                self._eval_json_safe(_build_scroll_to_y_js(cy), timeout=3.0)
            self._sleep_check(0.24, gen)
            return

        step_mag = max(180.0, min(420.0, abs(raw_dy))) if self._scroll_stall_count == 0 else max(240.0, min(680.0, abs(raw_dy)))
        step_dy = int(step_mag) * sign
        wheel_x = round(max(80.0, min(eff_vw - 40.0, x + w / 2.0)), 1)
        wheel_y = round(max(120.0, min(eff_vh - 120.0, eff_vh * 0.5)), 1)
        try:
            client = self.session.ensure_connected()
            self._move_to(wheel_x, wheel_y)
            client.send(
                "Input.dispatchMouseEvent",
                {
                    "type": "mouseWheel",
                    "x": wheel_x,
                    "y": wheel_y,
                    "deltaX": 0,
                    "deltaY": step_dy,
                },
            )
        except Exception:  # noqa: BLE001
            self._eval_json_safe(_build_scroll_to_y_js(cy), timeout=3.0)
        self._sleep_check(0.22, gen)

    def _click_box(
        self,
        box: dict[str, Any],
        gen: int,
        *,
        hold_ms_range: tuple[int, int] = (62, 118),
        move_ms_range: tuple[int, int] = (55, 130),
        reason: str = "",
        vw: float = 0.0,
        vh: float = 0.0,
    ) -> bool:
        """在元素可见矩形内 60% 安全区域内做拟人移动 + 点击/长按。"""
        if not isinstance(box, dict) or self._is_aborted(gen):
            return False
        x = float(box.get("x") or 0.0)
        y = float(box.get("y") or 0.0)
        w = max(4.0, float(box.get("w") or 0.0))
        h = max(4.0, float(box.get("h") or 0.0))

        # 若目标在视口外、贴边被裁切、或在顶/底固定栏下被遮挡（hitSelf=False），先翻页滚入再重采样坐标
        need_scroll = (
            (not box.get("inView", True))
            or (vh > 0 and (y < 0 or y + h > vh))
            or (vh > 0 and not box.get("hitSelf", True) and (y < 72 or y + h > vh - 72))
        )
        if need_scroll:
            self._scroll_box_into_view(box, gen, vw=vw, vh=vh)
            return False

        self._last_scroll_y = None
        self._scroll_stall_count = 0

        # 内缩 20% 边缘做轻微随机抖动，避免像素级死点
        jx = x + w * random.uniform(0.25, 0.75)
        jy = y + h * random.uniform(0.25, 0.75)
        jx = round(jx, 1)
        jy = round(jy, 1)

        if not self._move_smooth(jx, jy, random.uniform(*move_ms_range), gen):
            return False
        if self._is_aborted(gen):
            return False

        hold_ms = random.randint(hold_ms_range[0], hold_ms_range[1])
        client = self.session.ensure_connected()
        client.send(
            "Input.dispatchMouseEvent",
            {"type": "mousePressed", "x": jx, "y": jy, "button": "left", "buttons": 1, "clickCount": 1},
        )
        if not self._sleep_check(hold_ms / 1000.0, gen):
            # 中断时仍必须释放左键防止页面卡住按压状态
            try:
                client.send(
                    "Input.dispatchMouseEvent",
                    {"type": "mouseReleased", "x": jx, "y": jy, "button": "left", "buttons": 0, "clickCount": 1},
                )
            except Exception:  # noqa: BLE001
                pass
            return False
        client.send(
            "Input.dispatchMouseEvent",
            {"type": "mouseReleased", "x": jx, "y": jy, "button": "left", "buttons": 0, "clickCount": 1},
        )
        self._cursor = (jx, jy)
        if reason:
            self._set_status(reason, last_action=reason)
        return True

    def _wait_advice_advance(
        self,
        prev_seq: int,
        gen: int,
        *,
        timeout_s: float = 8.0,
        want_kinds: tuple[str, ...] | None = None,
        want_ability_id: str = "",
        want_summon_id: str = "",
    ) -> bool:
        """同步屏障：等待 BattleRecorderModule 收到目标回包并更新 TengenLiveAdvisor。

        除 pkt_kind 外，可选核对 ability_id / summon_id，杜绝前一在途动作的延迟回包
        错位提前唤醒当前动作（特别是 0CD 开关技 阿頼耶識＋ 反复绑/解绑振荡）。
        """
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self._is_aborted(gen):
                return False
            with self._lock:
                if self._battle_end_flag:
                    return True
                if self._advice_seq > prev_seq:
                    k = self._last_pkt_kind
                    if k == "start" and (not want_kinds or "start" in want_kinds):
                        return True
                    kind_ok = (not want_kinds) or (k in want_kinds)
                    id_ok = True
                    if kind_ok and want_ability_id and k == "ability" and self._last_pkt_ability_id:
                        id_ok = (self._last_pkt_ability_id == want_ability_id)
                    if kind_ok and want_summon_id and k == "summon" and self._last_pkt_summon_id:
                        id_ok = (self._last_pkt_summon_id == want_summon_id)
                    if kind_ok and id_ok:
                        return True
                    # 收到非目标包（或上一个在途动作的回包）时推进 seq 继续等，避免错位早醒
                    prev_seq = self._advice_seq
            self._advice_ev.clear()
            self._advice_ev.wait(timeout=min(0.25, max(0.05, deadline - time.monotonic())))
        return False

    # ---------------- main orchestration loop ----------------

    def _run_loop(self, gen: int, mode: str) -> None:
        try:
            while not self._is_aborted(gen):
                # 暂停等待人工点击「继续」或「停止」
                if self.is_paused:
                    self._resume_ev.wait(timeout=0.3)
                    continue

                if self.navigator.is_navigating:
                    self._sleep_check(0.18, gen)
                    continue

                if mode in ("practice_once", "practice_loop", "daily_host"):
                    h = self.session.current_hash or ""
                    if not _RAID_ID_RE.search(h):
                        self._step_prebattle(gen, mode)
                        continue

                # 战内执行闭环
                done_state = self._run_battle_session(gen, mode)
                if self._is_aborted(gen):
                    break

                if done_state == "step_done":
                    self.stop("单回合步进完成")
                    break
                if done_state == "win":
                    with self._lock:
                        self._runs_completed += 1
                        settled_rid = self._active_raid_id
                    self.log.info("TengenAuto", f"天元战斗胜利！(累计通关 {self._runs_completed} 场)")
                    self._wake_autocollect("天元通关结算")
                    if mode == "practice_loop" and self._active_room_id:
                        if settled_rid:
                            self._set_status("通关！前往结算页收菜后返回练习房", phase="prebattle")
                            self.navigator.jump_now(
                                f"{self.session.origin}/#result_multi/{settled_rid}",
                                reason="练习房通关先结算再连打",
                            )
                        else:
                            self._set_status("通关！前往未确认列表收菜后返回练习房", phase="prebattle")
                            self.navigator.jump_now(
                                f"{self.session.origin}/#quest/assist/unclaimed",
                                reason="练习房通关先收菜再连打",
                            )
                        self._sleep_check(1.8, gen)
                        continue
                    self._send_alert_async(f"[天元全自动胜利] 累计通关 {self._runs_completed} 场")
                    self.stop("战斗胜利")
                    break
                if done_state in ("lose", "retreat", "left_raid"):
                    msg_map = {
                        "lose": "战斗失败（已停机，严禁自动大红）",
                        "retreat": "检测到主动撤退（原练习房已解散）",
                        "left_raid": "已离开天元战斗页",
                    }
                    if done_state == "lose" and bool(self.config.get("tengen_auto_notify_pause", True)):
                        ctx = self._format_battle_ctx()
                        suffix = f"\n{ctx}" if ctx else ""
                        self._send_alert_async(f"[天元战斗团灭] {msg_map['lose']}{suffix}")
                    self.stop(msg_map.get(done_state, done_state))
                    break
                if done_state == "paused":
                    # 停留在循环中等待人工恢复或停止
                    continue
        except Exception as exc:  # noqa: BLE001
            self.log.error("TengenAuto", f"执行器运行异常：{exc}")
            self._enter_pause("EXECUTOR_EXCEPTION", str(exc))

    # ---------------- pre-battle state machine ----------------

    def _step_prebattle(self, gen: int, mode: str) -> None:
        self._set_status(
            "正在自动建练习房/进本…" if mode.startswith("practice") else "正在正式自发天元…",
            phase="prebattle",
        )
        state = self._eval_json_safe(INSPECT_PREBATTLE_JS, timeout=4.0)
        if not state:
            self._sleep_check(0.35, gen)
            return

        cur_hash = str(state.get("hash") or "")
        vw = float(state.get("vw") or 0.0)
        vh = float(state.get("vh") or 0.0)
        if not cur_hash.startswith("#quest/supporter"):
            self._picked_hades_hash = ""
            self._supporter_cancel_hash = ""
            self._supporter_cancel_count = 0

        picked_verified_hades = bool(
            cur_hash
            and cur_hash == self._picked_hades_hash
            and (time.monotonic() - self._picked_hades_at) < 20.0
        )
        cancel_count = self._supporter_cancel_count if cur_hash == self._supporter_cancel_hash else 0

        anchor_id = str(self.config.get("tengen_anchor_deck_id", "") or "").strip()
        if mode == "daily_host":
            decision = decide_daily_host_step(
                state,
                anchor_deck_id=anchor_id,
                picked_verified_hades=picked_verified_hades,
                cancel_count=cancel_count,
            )
        else:
            decision = decide_practice_room_step(
                state,
                anchor_deck_id=anchor_id,
                picked_verified_hades=picked_verified_hades,
                cancel_count=cancel_count,
                active_room_id=self._active_room_id,
            )

        if decision.get("room_id"):
            with self._lock:
                self._active_room_id = str(decision["room_id"])

        op = str(decision.get("op") or "wait")
        reason = str(decision.get("reason") or "")

        if op == "entered_raid":
            rid = str(decision.get("raid_id") or "")
            with self._lock:
                self._active_raid_id = rid
                self._battle_end_flag = ""
            self._set_status(f"已进入天元战斗 #{rid}，等待 start.json…", phase="battle")
            self._sleep_check(0.6, gen)
            return

        if op == "pause":
            self._enter_pause(str(decision.get("code") or "PREBATTLE_PAUSE"), reason)
            return

        if op == "navigate":
            target_hash = str(decision.get("hash") or "#coopraid")
            url = f"{self.session.origin}/{target_hash}"
            self._set_status(reason, last_action=reason)
            self.navigator.jump_now(url, reason=f"TengenAuto:{reason}")
            self._sleep_check(1.0, gen)
            return

        if op == "set_select":
            sel = str(decision.get("selector") or "")
            val = str(decision.get("value") or "")
            res = self._eval_json_safe(_build_set_select_js(sel, val), timeout=3.0)
            if res and res.get("ok"):
                self.log.info("TengenAuto", f"表单设置：{reason} ({res.get('before')}→{res.get('after')})")
                self._set_status(reason, last_action=reason)
            else:
                self.log.warn("TengenAuto", f"表单设置未生效 ({sel}={val}): {res}")
            self._sleep_check(0.28, gen)
            return

        if op == "click":
            box = decision.get("box")
            if isinstance(box, dict):
                clicked = self._click_box(box, gen, reason=reason, vw=vw, vh=vh)
                if clicked:
                    if decision.get("picked_hades_uid"):
                        self._picked_hades_hash = cur_hash
                        self._picked_hades_at = time.monotonic()
                    elif decision.get("is_supporter_cancel"):
                        self._picked_hades_hash = ""
                        if self._supporter_cancel_hash != cur_hash:
                            self._supporter_cancel_hash = cur_hash
                            self._supporter_cancel_count = 1
                        else:
                            self._supporter_cancel_count += 1
                    self.log.info("TengenAuto", f"进本点击：{reason}")
                    if decision.get("goto_unclaimed_after"):
                        self._wake_autocollect("未结算拦截触发收菜")
                        self._sleep_check(0.40, gen)
                        self._set_status("上一把未结算，前往未确认列表收菜…", last_action="前往未确认列表收菜")
                        self.navigator.jump_now(
                            f"{self.session.origin}/#quest/assist/unclaimed",
                            reason="TengenAuto:未结算拦截跳收菜页",
                        )
                        self._sleep_check(1.1, gen)
                    else:
                        self._sleep_check(random.uniform(0.42, 0.72), gen)
                return

        self._set_status(reason or "等待页面响应…")
        self._sleep_check(0.40, gen)

    # ---------------- in-battle closed-loop executor ----------------

    def _run_battle_session(self, gen: int, mode: str) -> str:
        """在 #raid_multi/<raid_id> 中执行闭环：回包状态 -> TurnPlan -> 校验 -> 拟人点击 -> 屏障重算。"""
        with self._lock:
            self._battle_end_flag = ""

        # 1. 等待进入 #raid_multi 并拿到 start.json 初始化好的 advisor 快照
        wait_start_deadline = time.monotonic() + 25.0
        blank_hash_since = 0.0
        advice: dict[str, Any] | None = None
        while not self._is_aborted(gen):
            if self.is_paused:
                return "paused"
            with self._lock:
                if self._battle_end_flag:
                    return self._battle_end_flag
            if self.navigator.is_navigating:
                blank_hash_since = 0.0
                self._sleep_check(0.20, gen)
                continue
            h = self.session.current_hash or ""
            m_raid = _RAID_ID_RE.search(h)
            if not m_raid:
                if not h:
                    # F5 刷新重载期间 hash 会短暂为空，容忍 3.5s 避免进场刷新误判离战
                    if blank_hash_since <= 0.0:
                        blank_hash_since = time.monotonic()
                    if (time.monotonic() - blank_hash_since) < 3.5:
                        self._sleep_check(0.20, gen)
                        continue
                return "left_raid"
            blank_hash_since = 0.0
            rid = m_raid.group(1)
            with self._lock:
                self._active_raid_id = rid
            advice = self.recorder.get_live_advice()
            active_rec_rid = self.recorder.get_active_raid_id()
            if advice and advice.get("initialized") and (not active_rec_rid or active_rec_rid == rid):
                break
            if time.monotonic() > wait_start_deadline:
                self._enter_pause("START_TIMEOUT", "进战超过 25s 仍未收到天元 start.json（请确认高难录制已开启）")
                return "paused"
            self._set_status(f"等待天元 #{rid} 战斗数据初始化…", phase="battle")
            self._sleep_check(0.35, gen)

        if self._is_aborted(gen) or advice is None:
            return "aborted"

        # 2. 进战硬编成校验（is_dark_zosimos + 锚定召唤石指纹）
        if not self._verify_battle_anchor(advice):
            return "paused"

        step_start_turn = int(advice.get("turn") or 1)
        last_attack_turn = -1

        # 3. 战内主闭环
        blank_hash_since = 0.0
        while not self._is_aborted(gen):
            if self.is_paused:
                return "paused"
            with self._lock:
                if self._battle_end_flag:
                    return self._battle_end_flag

            if self.navigator.is_navigating:
                blank_hash_since = 0.0
                self._sleep_check(0.20, gen)
                continue

            h = self.session.current_hash or ""
            m_raid = _RAID_ID_RE.search(h)
            if not m_raid:
                if not h:
                    if blank_hash_since <= 0.0:
                        blank_hash_since = time.monotonic()
                    if (time.monotonic() - blank_hash_since) < 3.5:
                        self._sleep_check(0.20, gen)
                        continue
                return "left_raid"
            blank_hash_since = 0.0
            if self._active_raid_id and m_raid.group(1) != self._active_raid_id:
                return "left_raid"

            dom = self._eval_json_safe(INSPECT_BATTLE_DOM_JS, timeout=4.0)
            if not dom:
                self._sleep_check(0.30, gen)
                continue

            # 3a. 优先处理战内弹窗红线
            pop_kind, pop_obj = classify_battle_popup(dom.get("popups") or [])
            if pop_kind == "captcha":
                self._enter_pause("CAPTCHA", "战内检测到画像認証弹窗", send_notify=False)
                return "paused"
            if pop_kind == "continue_redline":
                self._enter_pause("CONTINUE_POPUP_STOP", "检测到コンティニュー（大红复活弹窗），触发最高安全红线停机")
                return "paused"
            if pop_kind == "win":
                return "win"
            if pop_kind == "wait_reload":
                if pop_obj and pop_obj.get("okBtn"):
                    self._click_box(pop_obj["okBtn"], gen, reason="关闭回合处理等待弹窗")
                self._sleep_check(0.25, gen)
                self.navigator.reload(expected_hash=h, delay_ms=120, reason="TengenAuto:回合处理等待F5")
                self._sleep_check(1.2, gen)
                continue
            if pop_kind == "rail_reset":
                self.log.info("TengenAuto", "捕获技能队列重置提示（アビリティレールをリセットしました），已自动确认继续")
                if pop_obj and pop_obj.get("okBtn"):
                    self._click_box(pop_obj["okBtn"], gen, reason="确认技能队列重置提示")
                self._sleep_check(0.35, gen)
                continue
            if pop_kind == "error":
                cur_t = int((self.recorder.get_live_advice() or {}).get("turn") or 0)
                hits = self._error_popup_hits.get(cur_t, 0) + 1
                self._error_popup_hits[cur_t] = hits
                err_body = str((pop_obj or {}).get("body") or "未知错误弹窗")
                self.log.warn("TengenAuto", f"捕获战内错误弹窗({hits}次)：{err_body}")
                if pop_obj and pop_obj.get("okBtn"):
                    self._click_box(pop_obj["okBtn"], gen, reason=f"关闭错误弹窗: {err_body[:24]}")
                if hits >= 2:
                    self._enter_pause("REPEATED_ERROR_POPUP", f"同回合重复报错弹窗：{err_body}")
                    return "paused"
                self.navigator.reload(expected_hash=h, delay_ms=180, reason="TengenAuto:错误弹窗F5重同步")
                self._sleep_check(1.3, gen)
                continue

            # 3b. 拉取最新实时建议与 TurnPlan
            advice = self.recorder.get_live_advice()
            if not advice or not advice.get("initialized"):
                self._sleep_check(0.25, gen)
                continue

            # 实战进入 40% 真玉试炼（开始解龙玉）时发送一次 TG 提醒（附救援码）
            pearls_now = advice.get("pearls") or []
            if (
                pearls_now
                and not bool(advice.get("is_trial_multi", False))
                and self._active_raid_id
                and self._pearls_notified_raid_id != self._active_raid_id
            ):
                self._pearls_notified_raid_id = self._active_raid_id
                bid = str(advice.get("battle_id") or "").strip()
                cruc = int(advice.get("crucible_lv") or 0)
                hp_p = float(advice.get("boss_hp_pct") or 40.0)
                bid_part = f" | 救援码 {bid}" if bid else ""
                msg = f"[天元进40%解龙玉] T{advice.get('turn', '?')} HP {hp_p:.1f}% | 坩埚 Lv{cruc} | 真玉 {len(pearls_now)}颗{bid_part}"
                self.log.info("TengenAuto", msg)
                self._send_alert_async(msg)

            cur_turn = int(advice.get("turn") or 1)
            if mode == "battle_step" and last_attack_turn == step_start_turn and cur_turn > step_start_turn:
                return "step_done"

            plan = advice.get("action_plan")
            if not isinstance(plan, dict):
                self._sleep_check(0.25, gen)
                continue

            # 硬不变量校验：任何红线违规立刻停机，绝不硬执行
            violations = validate_turn_plan(plan, advice)
            if violations:
                self._enter_pause("PLAN_INVARIANT_VIOLATION", "; ".join(violations[:3]))
                return "paused"

            if not plan.get("eligible"):
                self._enter_pause("INELIGIBLE_PLAN", str(plan.get("blocked_reason") or "当前对局不符合暗书起源法师规则"))
                return "paused"

            actions = plan.get("actions") or []
            if not actions:
                self._sleep_check(0.30, gen)
                continue

            # 3c. 执行队列头部动作（混合快队列仅对连续非屏障常规技能生效，其余一律单步同步重算）
            act = actions[0]
            kind = str(act.get("kind") or "")
            label = str(act.get("label") or kind)
            self._set_status(f"T{cur_turn} 执行：{label}", phase="battle", last_action=f"T{cur_turn} {label}")

            if kind == ACTION_PAUSE_ALERT:
                self._enter_pause(
                    str(act.get("alert_code") or "ADVISOR_PAUSE"),
                    str(act.get("reason") or label),
                )
                return "paused"

            if kind == ACTION_WAIT_ENTRY:
                self._handle_wait_entry(gen, h)
                continue

            if kind == ACTION_WAIT_PEARLS:
                self._handle_wait_pearls(gen, h, act, advice)
                continue

            if kind == ACTION_BACKUP_REQUEST:
                self._handle_backup_request(gen)
                continue

            # 常规动作需要页面非锁定态
            if dom.get("commandMasked"):
                self._sleep_check(0.18, gen)
                continue

            prev_seq = self._advice_seq

            if kind == ACTION_SEND_STAMP:
                ok = self._exec_send_stamp(dom, gen)
                if ok:
                    self._wait_advice_advance(prev_seq, gen, timeout_s=6.0, want_kinds=("stamp",))
                continue

            if kind == ACTION_CAST_ABILITY:
                fast_q = bool(self.config.get("tengen_auto_fast_queue", True))
                # 同角色连续非屏障常规技能打包顺序连点，结束后统一等回包重算（杜绝双点竞态）
                batch: list[dict[str, Any]] = [act]
                if fast_q and not bool(act.get("barrier", True)):
                    for nxt in actions[1:]:
                        if (
                            nxt.get("kind") == ACTION_CAST_ABILITY
                            and not bool(nxt.get("barrier", True))
                            and nxt.get("char_slot") == act.get("char_slot")
                        ):
                            batch.append(nxt)
                        else:
                            break
                any_cast = False
                cur_dom = dom
                for b_idx, b_act in enumerate(batch):
                    if self._is_aborted(gen):
                        break
                    is_more = b_idx + 1 < len(batch)
                    if b_idx > 0:
                        self._set_status(
                            f"T{cur_turn} 连点：{b_act.get('label') or b_act.get('skill_name')}",
                            phase="battle",
                            last_action=f"T{cur_turn} {b_act.get('label') or b_act.get('skill_name')}",
                        )
                        cur_dom = self._eval_json_safe(INSPECT_BATTLE_DOM_JS, timeout=4.0) or cur_dom
                    ok_cast = self._exec_cast_ability(b_act, cur_dom, gen, keep_panel_open=is_more)
                    if not ok_cast:
                        break
                    any_cast = True
                    if is_more:
                        self._sleep_check(random.uniform(0.18, 0.30), gen)
                if any_cast:
                    self._guard_noop_streak = 0
                    want_ab_id = str(batch[-1].get("skill_id") or "") if len(batch) == 1 else ""
                    # 5/7 奥义后 GBF 存在 10~14s 服务器硬直，给够等待窗口避免在硬直期超时重按
                    wait_s = 18.0 if self._last_attack_had_ougi else 12.0
                    got_ab = self._wait_advice_advance(
                        prev_seq,
                        gen,
                        timeout_s=wait_s,
                        want_kinds=("ability", "start"),
                        want_ability_id=want_ab_id,
                    )
                    if not got_ab and want_ab_id == "220311":
                        # 0CD 开关技(阿頼耶識＋)超时绝不直接二连点击（会反向解绑），直接 F5 同步真实状态！
                        self.log.warn("TengenAuto", "0妈1(阿頼耶識＋)等待回包超时，F5 重同步真实绑定状态防反复开关")
                        seq_f5 = self._advice_seq
                        self.navigator.reload(expected_hash=h, delay_ms=120, reason="TengenAuto:0妈1超时重同步F5")
                        self._wait_advice_advance(seq_f5, gen, timeout_s=10.0, want_kinds=("start",))
                    elif got_ab and self._last_pkt_kind == "ability" and self._last_pkt_has_steal_attack:
                        # 暗牛 1(三思九丑＋)第 3 次起带双人偷跑（~10s 长动画）：优先等待 SkillRefresh 自动 F5，
                        # 若未接管则由执行器主动 F5 跳过动画，彻底防止后续技能/召唤卡死或超时重按！
                        self._sleep_check(0.28, gen)
                        if (
                            not self._is_aborted(gen)
                            and not self._battle_end_flag
                            and not self.navigator.is_navigating
                            and self._last_pkt_kind != "start"
                        ):
                            seq_f5 = self._advice_seq
                            self.log.info("TengenAuto", "检测到暗牛1偷跑普攻，自动 F5 跳过长动画")
                            self.navigator.reload(expected_hash=h, delay_ms=80, reason="TengenAuto:暗牛1偷跑F5")
                            self._wait_advice_advance(seq_f5, gen, timeout_s=10.0, want_kinds=("start",))
                            self._sleep_check(0.25, gen)
                        elif self.navigator.is_navigating and not self._is_aborted(gen):
                            seq_f5 = self._advice_seq
                            self._wait_advice_advance(seq_f5, gen, timeout_s=10.0, want_kinds=("start",))
                            self._sleep_check(0.25, gen)
                continue

            if kind == ACTION_SUMMON:
                ok = self._exec_summon(act, dom, gen)
                if ok:
                    self._guard_noop_streak = 0
                    want_sum_id = str(act.get("summon_slot") or "")
                    wait_s = 18.0 if self._last_attack_had_ougi else 12.0
                    self._wait_advice_advance(
                        prev_seq,
                        gen,
                        timeout_s=wait_s,
                        want_kinds=("summon", "start"),
                        want_summon_id=want_sum_id,
                    )
                continue

            if kind == ACTION_CAST_FC:
                ok = self._exec_cast_fc(dom, gen)
                if ok:
                    self._guard_noop_streak = 0
                    self._wait_advice_advance(prev_seq, gen, timeout_s=10.0, want_kinds=("fc", "start"))
                continue

            if kind == ACTION_USE_POTION:
                ok = self._exec_use_potion(act, dom, gen)
                if ok:
                    self._guard_noop_streak = 0
                    self._wait_advice_advance(
                        prev_seq,
                        gen,
                        timeout_s=8.0,
                        want_kinds=("temporary", "event_temporary", "recovery", "start"),
                    )
                continue

            if kind == ACTION_SET_GUARD:
                ok = self._exec_set_guard(act, dom, gen)
                if ok:
                    self._guard_noop_streak = 0
                    self._wait_advice_advance(prev_seq, gen, timeout_s=6.0, want_kinds=("guard_setting", "start"))
                else:
                    self._guard_noop_streak += 1
                    if self._guard_noop_streak >= 2:
                        self._guard_noop_streak = 0
                        self.log.warn("TengenAuto", f"Guard 无可点槽位({label})，F5 同步服务器 guard_status 防死锁")
                        seq_f5 = self._advice_seq
                        self.navigator.reload(expected_hash=h, delay_ms=150, reason="TengenAuto:Guard状态重同步F5")
                        self._wait_advice_advance(seq_f5, gen, timeout_s=10.0, want_kinds=("start",))
                    else:
                        self._sleep_check(0.25, gen)
                continue

            if kind == ACTION_SET_OUGI:
                ok = self._exec_set_ougi(act, dom, gen)
                if ok:
                    self._guard_noop_streak = 0
                    self._wait_advice_advance(prev_seq, gen, timeout_s=5.0, want_kinds=("special_skill_setting", "start"))
                continue

            if kind == ACTION_ATTACK:
                ok = self._exec_attack(dom, gen)
                if ok:
                    self._guard_noop_streak = 0
                    last_attack_turn = cur_turn
                    self._wait_after_attack(prev_seq, cur_turn, h, gen)
                    if mode == "battle_step":
                        return "step_done"
                continue

            self.log.warn("TengenAuto", f"未知动作类型，暂停：{kind}")
            self._enter_pause("UNKNOWN_ACTION", f"未识别的动作指令: {kind}")
            return "paused"

        return "aborted"

    # ---------------- anchor verification in battle ----------------

    def _verify_battle_anchor(self, advice: dict[str, Any]) -> bool:
        if self._active_raid_id and self._active_raid_id == self._anchor_override_raid_id:
            return True

        anchor_id = str(self.config.get("tengen_anchor_deck_id", "") or "").strip()
        anchor_sig = self.config.get("tengen_anchor_signature", {})
        if isinstance(anchor_sig, dict) and "sub_aura_summons" not in anchor_sig and anchor_id:
            # 自动迁移旧版 7 块锚定指纹：从 DeckCache 识别并剔除纯加护位（sub_aura1/2），避免必报缺召
            dc = getattr(self.recorder, "deck_cache", None)
            deck_raw: dict[str, Any] | None = None
            if dc is not None:
                with dc._lock:
                    raw = dc._decks.get(anchor_id)
                    if isinstance(raw, dict):
                        deck_raw = raw
            if deck_raw:
                active_ids: set[str] = set()
                aura_ids: set[str] = set()
                for s in deck_raw.get("summons") or []:
                    if not isinstance(s, dict):
                        continue
                    slot = str(s.get("slot") or "").strip().lower()
                    sid = str(s.get("master_id") or s.get("summon_id") or s.get("id") or "").strip()
                    if not sid:
                        continue
                    if slot.startswith("sub_aura"):
                        aura_ids.add(sid)
                    else:
                        active_ids.add(sid)
                aura_only = aura_ids - active_ids
                cur_sums = [str(x) for x in (anchor_sig.get("summons") or [])]
                if aura_only and any(x in aura_only for x in cur_sums):
                    cleaned = dict(anchor_sig)
                    cleaned["summons"] = sorted(x for x in cur_sums if x not in aura_only)
                    cleaned["sub_aura_summons"] = sorted(aura_only)
                    self.config.set("tengen_anchor_signature", cleaned)
                    anchor_sig = cleaned
                    self.log.info(
                        "TengenAuto",
                        f"已自动迁移编成 #{anchor_id} 锚定指纹：剔除纯加护召唤位 {sorted(aura_only)}（校验召唤 {len(cleaned['summons'])} 块）",
                    )

        live_sum_ids: list[str] = []
        with self.recorder._lock:
            sess = self.recorder._sessions.get(self._active_raid_id)
            if sess and sess.advisor:
                live_sum_ids = [str(s.get("id") or "") for s in (sess.advisor.summons or []) if s.get("id")]
        ok, err = compare_deck_anchor(
            anchor_id,
            anchor_sig if isinstance(anchor_sig, dict) else None,
            live_summon_ids=live_sum_ids,
            is_dark_zosimos=bool(advice.get("is_dark_zosimos", False)),
        )
        if not ok:
            self._enter_pause("ANCHOR_BATTLE_MISMATCH", err)
            return False
        return True

    # ---------------- individual action executors ----------------

    def _ensure_main_command_bar(self, dom: dict[str, Any], gen: int) -> dict[str, Any] | None:
        """若残留召唤详情弹窗、或角色技能面板/召唤抽屉处于打开态，先关闭并返回主战条。"""
        for pop in dom.get("popups") or []:
            if pop.get("isSummonDetail") or "召喚石情報" in str(pop.get("header") or ""):
                cbtn = pop.get("cancelBtn") or pop.get("closeBtn")
                if cbtn and cbtn.get("hitSelf"):
                    self._click_box(cbtn, gen, reason="关闭残留召唤详情弹窗")
                    self._sleep_check(0.22, gen)
                    dom = self._eval_json_safe(INSPECT_BATTLE_DOM_JS, timeout=4.0) or dom
                    break
        need_back = (
            dom.get("openCharSlot") is not None
            or bool(dom.get("summons"))
        )
        if not need_back:
            return dom
        back = dom.get("backBtn")
        if back and back.get("hitSelf"):
            self._click_box(back, gen, reason="返回主战条")
            self._sleep_check(random.uniform(0.22, 0.34), gen)
            return self._eval_json_safe(INSPECT_BATTLE_DOM_JS, timeout=4.0)
        return dom

    def _handle_wait_entry(self, gen: int, cur_hash: str) -> None:
        """T1 ティコ 退场换 ニーア：先短等，若尚未切入则发 F5 跳过开场动画同步 start.json。"""
        self._set_status("T1 等待缇可退场换妮娅…", phase="battle")
        self._sleep_check(1.2, gen)
        adv = self.recorder.get_live_advice() or {}
        nxt = ((adv.get("action_plan") or {}).get("next_action") or {})
        if nxt.get("kind") != ACTION_WAIT_ENTRY:
            return
        self._t1_wait_reloads += 1
        if self._t1_wait_reloads > 3:
            self._enter_pause("TICO_NOT_SWAPPED", "T1 多次刷新后 4 号位仍为 ティコ，未自动交换 ニーア")
            return
        self.log.info("TengenAuto", f"T1 仍检测到 ティコ，F5 跳过开场动画 ({self._t1_wait_reloads}/3)")
        self.navigator.reload(expected_hash=cur_hash, delay_ms=120, reason="TengenAuto:T1等待妮娅换位F5")
        self._sleep_check(1.6, gen)

    def _handle_wait_pearls(
        self,
        gen: int,
        cur_hash: str,
        act: dict[str, Any],
        advice: dict[str, Any],
    ) -> None:
        """40% 剩余 <=4TA 且外玉未消：原地等到 5 分钟后 F5 验证外玉清空。"""
        wait_min = int(act.get("wait_min_sec") or 305)
        hg = advice.get("hidden_gauges") or {}
        seen_mono = float(hg.get("pearls_seen_monotonic") or 0.0)
        now = time.monotonic()
        if seen_mono > 0.0:
            target_mono = seen_mono + wait_min
        else:
            target_mono = max(self._wait_pearls_until, now + wait_min)
        with self._lock:
            self._wait_pearls_until = target_mono
            self._phase = "wait_pearls"
            self._state_version += 1

        pearls_s = "".join(act.get("non_dark_pearls") or [])
        self.log.info("TengenAuto", f"进入 40% 原地等外玉({pearls_s})，剩余约 {max(0, int(target_mono - now))}s")
        while time.monotonic() < target_mono:
            if self._is_aborted(gen) or self.is_paused:
                return
            rem = max(0, int(round(target_mono - time.monotonic())))
            self._set_status(f"40% 等外玉({pearls_s})消失 · 剩余 {rem}s", phase="wait_pearls")
            self._sleep_check(1.0, gen)

        if self._is_aborted(gen):
            return
        self._set_status("外玉倒计时结束，F5 同步 Boss 状态…", phase="battle")
        prev_seq = self._advice_seq
        self.navigator.reload(expected_hash=cur_hash, delay_ms=150, reason="TengenAuto:40%等玉完成F5")
        self._wait_advice_advance(prev_seq, gen, timeout_s=10.0, want_kinds=("start",))

    def _handle_backup_request(self, gen: int) -> None:
        if not bool(self.config.get("tengen_auto_backup_40", False)):
            return
        ok = self.superkey.request_backup(expected_raid_id=self._active_raid_id)
        self.log.info("TengenAuto", f"40% 自动放野结果: {'成功' if ok else '未成功/已放野'}")
        self._sleep_check(0.8, gen)

    def _exec_send_stamp(self, dom: dict[str, Any], gen: int) -> bool:
        dom = self._ensure_main_command_bar(dom, gen)
        if not dom:
            return False
        btn = dom.get("chatStampBtn")
        if not btn or not btn.get("hitSelf"):
            self._sleep_check(0.25, gen)
            return False
        if not self._click_box(btn, gen, reason="打开表情面板领免费蓝药"):
            return False
        # 等待 pop-ready-stamp 出现首个非空表情
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not self._is_aborted(gen):
            self._sleep_check(0.18, gen)
            d2 = self._eval_json_safe(INSPECT_BATTLE_DOM_JS, timeout=4.0)
            if not d2:
                continue
            for pop in d2.get("popups") or []:
                stamps = pop.get("stamps") or []
                if stamps:
                    return self._click_box(stamps[0], gen, reason="发送表情领取 2 瓶蓝药")
        self.log.warn("TengenAuto", "打开表情面板超时，未找到可用表情")
        return False

    def _exec_cast_ability(
        self,
        act: dict[str, Any],
        dom: dict[str, Any],
        gen: int,
        *,
        keep_panel_open: bool = False,
    ) -> bool:
        char_slot = act.get("char_slot")
        char_pos = act.get("char_pos")
        skill_slot = act.get("skill_slot")
        skill_id = str(act.get("skill_id") or "")
        skill_name = str(act.get("skill_name") or "")
        sub_choice = act.get("sub_choice")
        target_pos = act.get("target_pos")
        target_slot = act.get("target_slot")
        label = str(act.get("label") or skill_name or "技能")

        if char_slot is None:
            return False

        # 二次硬安全护栏：绝不允许对主角施放时龙 3-3
        if sub_choice == 3 and (target_slot == 0 or target_pos == 0):
            self._enter_pause("FORBID_ORO_3_3_MC", "硬安全拦截：禁止对主角施放时龙 3-3")
            return False

        # 1. 打开目标角色面板（若已打开同一角色则直接复点，免多按一次返回）
        if dom.get("openCharSlot") != char_slot:
            dom = self._ensure_main_command_bar(dom, gen)
            if not dom:
                return False
            cbox = next((c["box"] for c in (dom.get("mainChars") or []) if c.get("slot") == char_slot), None)
            if not cbox:
                self._sleep_check(0.25, gen)
                return False
            if not self._click_box(cbox, gen, reason=f"打开位{char_slot + 1}角色面板"):
                return False
            # 等待角色技能面板滑入
            deadline = time.monotonic() + 3.5
            dom = None
            while time.monotonic() < deadline and not self._is_aborted(gen):
                self._sleep_check(0.14, gen)
                d2 = self._eval_json_safe(INSPECT_BATTLE_DOM_JS, timeout=4.0)
                if d2 and d2.get("openCharSlot") == char_slot and d2.get("openAbilities"):
                    dom = d2
                    break
            if not dom:
                return False

        # 2. 精准定位技能图标（优先 ability-id + char_pos，再退回技能槽位）
        def _pick_ability(abilities: list[dict[str, Any]]) -> dict[str, Any] | None:
            for ab in abilities:
                if skill_id and ab.get("abilityId") == skill_id:
                    if char_pos is not None and ab.get("charPos", -1) >= 0 and ab.get("charPos") != char_pos:
                        continue
                    return ab
            if skill_slot:
                for ab in abilities:
                    if ab.get("slot") == skill_slot:
                        return ab
            return None

        def _morph_name_ok(ab: dict[str, Any] | None) -> bool:
            if ab is None:
                return False
            ab_name = str(ab.get("name") or "")
            if not skill_name or not ab_name:
                return True
            if skill_id == "204202":
                return skill_name[:4] in ab_name
            if skill_id == "240711":
                return skill_name[:3] in ab_name
            return True

        chosen_ab = _pick_ability(dom.get("openAbilities") or [])
        # 若刚按完刷新 CD 技能（如主角4 エーテル・ゼノグロシア）或主角1/时龙3刚触发变身（204202/240711），
        # 前端 DOM 图标亮起与形态名称切换可能有 0.2~2.4s 动画延迟；先短轮询等待再决定是否 F5 重同步。
        if chosen_ab is None or not chosen_ab.get("available") or not _morph_name_ok(chosen_ab):
            wait_sec = 2.6 if skill_id in ("204202", "240711") else 1.2
            wait_deadline = time.monotonic() + wait_sec
            while time.monotonic() < wait_deadline and not self._is_aborted(gen):
                self._sleep_check(0.16, gen)
                d_wait = self._eval_json_safe(INSPECT_BATTLE_DOM_JS, timeout=4.0)
                if d_wait and d_wait.get("openCharSlot") == char_slot:
                    cand = _pick_ability(d_wait.get("openAbilities") or [])
                    if cand is not None and cand.get("available") and _morph_name_ok(cand):
                        dom = d_wait
                        chosen_ab = cand
                        break
                    if cand is not None:
                        chosen_ab = cand

        if chosen_ab is None or not chosen_ab.get("available"):
            self.log.warn("TengenAuto", f"技能 DOM 不可用或未就绪 ({label})，尝试 F5 重同步状态")
            self.navigator.reload(expected_hash=dom.get("hash"), delay_ms=150, reason=f"TengenAuto:技能不可用重同步:{label}")
            self._sleep_check(1.3, gen)
            return False

        # 主角 1 变身前/后均共用 ability-id=204202，校验技能名防双按错变身
        if skill_id == "204202" and skill_name and chosen_ab.get("name"):
            if skill_name[:4] not in str(chosen_ab.get("name")):
                self.log.warn(
                    "TengenAuto",
                    f"主角1形态不符（期望 {skill_name}，实际 {chosen_ab.get('name')}），F5 重同步",
                )
                self.navigator.reload(expected_hash=dom.get("hash"), delay_ms=150, reason="TengenAuto:主角1形态重同步")
                self._sleep_check(1.3, gen)
                return False

        # 时龙 3 变身前 (カーザ・トラクト) / 变身后 (ヴィンケレ・カルクルス) 共用 ability-id=240711，校验技能名防形态错位误点
        if skill_id == "240711" and skill_name and chosen_ab.get("name"):
            if skill_name[:3] not in str(chosen_ab.get("name")):
                self.log.warn(
                    "TengenAuto",
                    f"时龙3形态不符（期望 {skill_name}，实际 {chosen_ab.get('name')}），F5 重同步",
                )
                self.navigator.reload(expected_hash=dom.get("hash"), delay_ms=150, reason="TengenAuto:时龙3形态重同步")
                self._sleep_check(1.3, gen)
                return False

        # 0妈1(220311) 刚解绑后立即重新绑定队友时，若前端解绑动画仍留在行动轨（アビリティレール），
        # 过快二次点击会触发「使用アビリティの効果が変更されたため、アビリティレールをリセットしました」并吞掉选人窗；
        # 仅在此场景补足短暂动画落稳缓冲，避免反复弹队列变更提示。
        if (
            skill_id == "220311"
            and (target_pos is not None or target_slot is not None)
            and self._last_rei_unbind_ts > 0.0
        ):
            elapsed_unbind = time.monotonic() - self._last_rei_unbind_ts
            if 0.0 <= elapsed_unbind < 2.4:
                self._sleep_check(2.4 - elapsed_unbind, gen)
            self._last_rei_unbind_ts = 0.0

        if not self._click_box(chosen_ab["box"], gen, reason=f"施放 {label}"):
            return False

        # 3. 若为时龙 3 分支选择技能（两段弹窗：先 data-pos=1/2/3，再 pop-select-member）
        if sub_choice is not None:
            ok_sub = False
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not self._is_aborted(gen):
                self._sleep_check(0.16, gen)
                d2 = self._eval_json_safe(INSPECT_BATTLE_DOM_JS, timeout=4.0)
                if not d2:
                    continue
                for pop in d2.get("popups") or []:
                    for ch in pop.get("subChoices") or []:
                        if ch.get("dataPos") == sub_choice and ch.get("enabled") and (ch.get("box") or {}).get("hitSelf", True):
                            ok_sub = self._click_box(ch["box"], gen, reason=f"选择分支 data-pos={sub_choice}")
                            break
                    if ok_sub:
                        break
                if ok_sub:
                    break
            if not ok_sub:
                self._enter_pause("SUB_CHOICE_TIMEOUT", f"未找到技能分支 data-pos={sub_choice}")
                return False

        # 4. 若为选队友技能（妮娅2/3、0妈1绑定、时龙3-1/3-2）：必须用编成原位 target_pos！
        if target_pos is not None or target_slot is not None:
            aim_pos = int(target_pos if target_pos is not None else target_slot)
            ok_target = False
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not self._is_aborted(gen):
                self._sleep_check(0.16, gen)
                d2 = self._eval_json_safe(INSPECT_BATTLE_DOM_JS, timeout=4.0)
                if not d2:
                    continue
                for pop in d2.get("popups") or []:
                    if "アビリティレールをリセット" in str(pop.get("body") or ""):
                        self.log.info(
                            "TengenAuto",
                            f"选队友技能({label})触发队列变更重置提示，已自动点 OK 并重试",
                        )
                        if pop.get("okBtn"):
                            self._click_box(pop["okBtn"], gen, reason="关闭技能队列重置提示")
                        self._sleep_check(0.35, gen)
                        return False
                    for mem in pop.get("members") or []:
                        if mem.get("pos") == aim_pos and not mem.get("masked") and (mem.get("box") or {}).get("hitSelf", True):
                            ok_target = self._click_box(mem["box"], gen, reason=f"选定目标队友 pos={aim_pos}")
                            break
                    if ok_target:
                        break
                if ok_target:
                    break
            if not ok_target:
                self._enter_pause("TARGET_MEMBER_TIMEOUT", f"选队友弹窗未找到可选目标 pos={aim_pos} ({label})")
                return False

        # 4b. 若为关 0妈1 解绑（不期望弹出选队友窗），快速复查是否意外弹出了选人弹窗：
        # 弹出说明游戏内 0妈实际已处于未绑定态，立刻 F5 重同步真实状态，绝不干等 12~18s 超时！
        if bool(act.get("toggle_unbind")) and target_pos is None and target_slot is None:
            self._sleep_check(0.30, gen)
            d_chk = self._eval_json_safe(INSPECT_BATTLE_DOM_JS, timeout=4.0)
            if d_chk and any((pop.get("members") or []) for pop in (d_chk.get("popups") or [])):
                self.log.warn(
                    "TengenAuto",
                    f"关0妈1({label})意外弹出选队友窗（说明实际已解绑），立刻 F5 重同步防超时死循环",
                )
                self.navigator.reload(expected_hash=d_chk.get("hash"), delay_ms=120, reason="TengenAuto:0妈1已解绑快速重同步F5")
                self._sleep_check(1.3, gen)
                return False
            self._last_rei_unbind_ts = time.monotonic()

        # 5. 非连点场景下按需保持或稍后由下一动作统一返回
        if not keep_panel_open:
            self._sleep_check(0.12, gen)
        return True

    def _exec_summon(self, act: dict[str, Any], dom: dict[str, Any], gen: int) -> bool:
        slot = act.get("summon_slot")
        code = str(act.get("summon_id") or "")
        sname = str(act.get("summon_name") or slot)
        use_quick = bool(act.get("use_quick", False))

        dom = self._ensure_main_command_bar(dom, gen)
        if not dom:
            return False

        # 1. 优先 Q 召（如路西法）：直接信任页面 #js-btn-quick-summon 按钮的实时就绪/CD/已用状态
        qs = dom.get("quickSummon") or {}
        if use_quick and qs:
            if qs.get("ready") and qs.get("box") and qs["box"].get("hitSelf"):
                return self._click_box(qs["box"], gen, reason=f"Q召 {sname}")
            if qs.get("used"):
                self.log.warn("TengenAuto", f"Q召按钮显示本回合已召唤 ({sname})，跳过重复开抽屉")
                return False
            if qs.get("recast"):
                self.log.warn("TengenAuto", f"Q召按钮显示仍在冷却中 ({sname})，F5 重同步召唤 CD")
                self.navigator.reload(expected_hash=dom.get("hash"), delay_ms=150, reason=f"TengenAuto:Q召冷却重同步:{sname}")
                self._sleep_check(1.3, gen)
                return False

        # 2. 打开召唤抽屉（仅当召唤抽屉已真实展开且目标可命中才跳过点击开关）
        want_attr = "supporter" if str(slot) == "supporter" else str(slot)

        def _pick_target_sum(dom_obj: dict[str, Any]) -> dict[str, Any] | None:
            for s in dom_obj.get("summons") or []:
                if s.get("summonIdAttr") == want_attr:
                    return s
            if code:
                for s in dom_obj.get("summons") or []:
                    if s.get("summonCode") == code and s.get("available"):
                        return s
            return None

        target_sum = _pick_target_sum(dom)
        if target_sum is None or not (target_sum.get("box") or {}).get("hitSelf", True):
            stog = dom.get("summonToggleBtn")
            if not stog or not stog.get("hitSelf"):
                self._sleep_check(0.25, gen)
                return False
            if not self._click_box(stog, gen, reason="打开召唤石列表"):
                return False
            deadline = time.monotonic() + 3.8
            dom = None
            target_sum = None
            prev_xy: tuple[float, float] | None = None
            while time.monotonic() < deadline and not self._is_aborted(gen):
                self._sleep_check(0.16, gen)
                d2 = self._eval_json_safe(INSPECT_BATTLE_DOM_JS, timeout=4.0)
                if not d2 or not d2.get("summons"):
                    prev_xy = None
                    continue
                cand = _pick_target_sum(d2)
                cbox = (cand or {}).get("box") or {}
                if cand is not None and cbox.get("hitSelf", True):
                    cur_xy = (float(cbox.get("x") or 0.0), float(cbox.get("y") or 0.0))
                    # GBF 召唤抽屉从右向左滑入（~300ms）：必须连续两次采样坐标稳定（<=1.5px）后再点，
                    # 彻底杜绝半途中按旧坐标把主召(slot=1)点偏到相邻的 000(slot=2)！
                    if prev_xy is not None and abs(cur_xy[0] - prev_xy[0]) <= 1.5 and abs(cur_xy[1] - prev_xy[1]) <= 1.5:
                        dom = d2
                        target_sum = cand
                        break
                    prev_xy = cur_xy
                else:
                    prev_xy = None
            if not dom or target_sum is None:
                self.log.warn("TengenAuto", f"打开召唤抽屉超时，未定位到 {sname} (slot={slot})")
                return False

        # 3. 校验召唤石可用后点击召唤卡片
        if target_sum is None or not target_sum.get("available"):
            self.log.warn("TengenAuto", f"召唤石 {sname} (slot={slot}) 当前不可用，F5 重同步")
            self.navigator.reload(expected_hash=dom.get("hash"), delay_ms=150, reason=f"TengenAuto:召唤不可用重同步:{sname}")
            self._sleep_check(1.3, gen)
            return False

        if not self._click_box(target_sum["box"], gen, reason=f"选择召唤 {sname}"):
            return False

        # 4. 校验并点击召唤石详情弹窗确认按钮 .btn-usual-ok.btn-summon-use（核对 summon-id 防误召其他召唤）
        deadline = time.monotonic() + 4.5
        while time.monotonic() < deadline and not self._is_aborted(gen):
            self._sleep_check(0.15, gen)
            d2 = self._eval_json_safe(INSPECT_BATTLE_DOM_JS, timeout=4.0)
            if not d2:
                continue
            for pop in d2.get("popups") or []:
                ubtn = pop.get("summonUseBtn")
                su_id = str(pop.get("summonUseId") or "").strip()
                is_sum_pop = bool(pop.get("isSummonDetail")) or ("召喚石情報" in str(pop.get("header") or ""))
                if ubtn and ubtn.get("hitSelf"):
                    if su_id and su_id != want_attr:
                        self.log.warn(
                            "TengenAuto",
                            f"召唤确认弹窗目标不符（期望 slot={want_attr}/{sname}，实际 summon-id={su_id}），关闭重选",
                        )
                        cbtn = pop.get("cancelBtn") or pop.get("closeBtn")
                        if cbtn and cbtn.get("hitSelf"):
                            self._click_box(cbtn, gen, reason="关闭误点召唤详情弹窗")
                        return False
                    return self._click_box(ubtn, gen, reason=f"确认召唤 {sname}")
                if is_sum_pop and not ubtn:
                    cbtn = pop.get("cancelBtn") or pop.get("closeBtn")
                    if cbtn and cbtn.get("hitSelf"):
                        body_snip = str(pop.get("body") or "")[:40]
                        self.log.warn(
                            "TengenAuto",
                            f"误点到不可用召唤弹窗（期望 {sname} slot={want_attr}，实际：{body_snip}），关闭重试",
                        )
                        self._click_box(cbtn, gen, reason="关闭不可用召唤弹窗")
                        return False
        self.log.warn("TengenAuto", f"未等到召唤确认弹窗 ({sname})")
        return False

    def _exec_cast_fc(self, dom: dict[str, Any], gen: int) -> bool:
        dom = self._ensure_main_command_bar(dom, gen)
        if not dom:
            return False
        fc = dom.get("fcGauge") or {}
        if not fc.get("isMax") or not fc.get("box"):
            self.log.warn("TengenAuto", "FC 槽尚未满 100%(.max)，跳过")
            return False
        if not self._click_box(fc["box"], gen, reason="点击 Fatal Chain"):
            return False
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline and not self._is_aborted(gen):
            self._sleep_check(0.15, gen)
            d2 = self._eval_json_safe(INSPECT_BATTLE_DOM_JS, timeout=4.0)
            if not d2:
                continue
            for pop in d2.get("popups") or []:
                if "pop-confirm-fatal-chain" in str(pop.get("rootCls") or "") or "フェイタルチェイン" in str(pop.get("header") or ""):
                    if pop.get("okBtn"):
                        return self._click_box(pop["okBtn"], gen, reason="确认释放 Fatal Chain")
        return False

    def _exec_use_potion(self, act: dict[str, Any], dom: dict[str, Any], gen: int) -> bool:
        pkind = str(act.get("potion_kind") or "")
        target_slot = act.get("target_slot")
        dom = self._ensure_main_command_bar(dom, gen)
        if not dom:
            return False
        pbtn = dom.get("potionBtn")
        if not pbtn or not pbtn.get("hitSelf"):
            self._sleep_check(0.25, gen)
            return False
        if not self._click_box(pbtn, gen, reason="打开药水面板"):
            return False

        # 等待 pop-raid-item 弹窗（兼容按 header='アイテムを使用' 兜底识别）
        item_pop = None
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline and not self._is_aborted(gen):
            self._sleep_check(0.15, gen)
            d2 = self._eval_json_safe(INSPECT_BATTLE_DOM_JS, timeout=4.0)
            if not d2:
                continue
            for pop in d2.get("popups") or []:
                rcls = str(pop.get("rootCls") or "")
                hdr = str(pop.get("header") or "")
                if "pop-raid-item" in rcls or (hdr == "アイテムを使用" and (pop.get("smallPotBtn") or pop.get("largePotBtn"))):
                    item_pop = pop
                    break
            if item_pop:
                break
        if not item_pop:
            self.log.warn("TengenAuto", f"药水面板弹窗超时未出现 (kind={pkind})")
            return False

        if pkind == "green":
            sbtn = item_pop.get("smallPotBtn")
            if not sbtn or "エリクシール" in str(sbtn.get("text") or ""):
                self._enter_pause("POTION_MISSING", "药水面板未找到绿药（キュアポーション）")
                return False
            if not self._click_box(sbtn, gen, reason="选择绿药（キュアポーション）"):
                return False
            # 等待提示「回復するメンバーをタッチしてください」后点击主战条对应视觉槽位
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline and not self._is_aborted(gen):
                self._sleep_check(0.15, gen)
                d2 = self._eval_json_safe(INSPECT_BATTLE_DOM_JS, timeout=4.0)
                if not d2:
                    continue
                cbox = next((c["box"] for c in (d2.get("mainChars") or []) if c.get("slot") == target_slot), None)
                if cbox and cbox.get("hitSelf"):
                    ok = self._click_box(cbox, gen, reason=f"绿药喂给视觉槽位 {target_slot}")
                    if ok:
                        self.log.info("TengenAuto", f"已施放绿药 → 槽位{target_slot} ({act.get('target_name') or ''})")
                    return ok
            self.log.warn("TengenAuto", f"绿药目标槽位不可点击超时 (slot={target_slot})")
            return False

        if pkind == "blue":
            lbtn = item_pop.get("largePotBtn")
            ltxt = str((lbtn or {}).get("text") or "")
            if not lbtn or "オールポーション" not in ltxt or "エリクシール" in ltxt:
                self._enter_pause("POTION_MISSING", f"药水面板未命中安全蓝药按钮：{ltxt}")
                return False
            if not self._click_box(lbtn, gen, reason="选择蓝药（オールポーション）"):
                return False
            # 实锤：蓝药二次确认按钮是 .btn-usual-use（非 .btn-usual-ok），兼容 hasLargePrompt 或正文命中オールポーション
            deadline = time.monotonic() + 4.0
            last_cancel = None
            while time.monotonic() < deadline and not self._is_aborted(gen):
                self._sleep_check(0.15, gen)
                d2 = self._eval_json_safe(INSPECT_BATTLE_DOM_JS, timeout=4.0)
                if not d2:
                    continue
                for pop in d2.get("popups") or []:
                    body = str(pop.get("body") or "")
                    if pop.get("cancelBtn"):
                        last_cancel = pop["cancelBtn"]
                    if pop.get("useBtn") and (pop.get("hasLargePrompt") or "オールポーション" in body):
                        if "エリクシール" in body:
                            self._enter_pause("ELIXIR_GUARD_STOP", "药水确认窗疑似大红，立即中断！")
                            return False
                        ok = self._click_box(pop["useBtn"], gen, reason="确认喝蓝药 (.btn-usual-use)")
                        if ok:
                            self.log.info("TengenAuto", "已确认喝蓝药（オールポーション）")
                        return ok
            self.log.warn("TengenAuto", "蓝药二次确认弹窗超时，尝试取消关闭弹窗防卡死")
            if last_cancel:
                self._click_box(last_cancel, gen, reason="超时关闭药水弹窗")
            return False

        return False

    def _exec_set_guard(self, act: dict[str, Any], dom: dict[str, Any], gen: int) -> bool:
        dom = self._ensure_main_command_bar(dom, gen)
        if not dom:
            return False
        guards = dom.get("guards") or []
        if any(g.get("masked") for g in guards):
            self._sleep_check(0.20, gen)
            return False

        mode = str(act.get("guard_mode") or "single")
        slots = [int(s) for s in (act.get("guard_slots") or [])]
        clicks = choose_guard_clicks(mode, slots, guards)
        if not clicks:
            return False  # 已处于目标 Guard 态

        by_slot = {int(g["slot"]): g for g in guards if "slot" in g}
        any_clicked = False
        for ckind, slot in clicks:
            g = by_slot.get(slot)
            if not g or not g.get("box"):
                continue
            if ckind == "long":
                ok = self._click_box(
                    g["box"],
                    gen,
                    hold_ms_range=(1120, 1320),
                    reason=f"长按 pos{slot} 开启全员 Guard",
                )
            else:
                ok = self._click_box(
                    g["box"],
                    gen,
                    hold_ms_range=(68, 120),
                    reason=f"短按 pos{slot} 开启单人 Guard",
                )
            if ok:
                any_clicked = True
                if len(clicks) > 1:
                    self._sleep_check(0.28, gen)
        return any_clicked

    def _exec_set_ougi(self, act: dict[str, Any], dom: dict[str, Any], gen: int) -> bool:
        want_on = bool(act.get("ougi_on"))
        dom = self._ensure_main_command_bar(dom, gen)
        if not dom:
            return False
        ol = dom.get("ougiLock") or {}
        if not ol.get("box"):
            return False
        if bool(ol.get("ougiOn")) == want_on:
            return False  # DOM 已与目标一致，跳过冗余点击
        return self._click_box(
            ol["box"],
            gen,
            reason="切换为开奥义 (lock0)" if want_on else "切换为关奥义 (lock1)",
        )

    def _exec_attack(self, dom: dict[str, Any], gen: int) -> bool:
        dom = self._ensure_main_command_bar(dom, gen)
        if not dom:
            return False
        if dom.get("attackCancelBtn"):
            # 已按出 Attack 正在排队
            self._sleep_check(0.25, gen)
            return False
        abtn = dom.get("attackBtn")
        if not abtn or not abtn.get("hitSelf"):
            self._sleep_check(0.22, gen)
            return False
        return self._click_box(abtn, gen, reason="点击 Attack 推进回合")

    def _wait_after_attack(self, prev_seq: int, sent_turn: int, raid_hash: str, gen: int) -> None:
        """等待 normal_attack_result 落地与下一回合 start.json 同步（不与 BattleRecorder 自动 F5 冲突）。"""
        # 1. 先等 attack 回包或结束事件（最长 20s 覆盖奥义直前/长动画）
        got_atk = self._wait_advice_advance(prev_seq, gen, timeout_s=20.0, want_kinds=("attack", "start"))
        if self._is_aborted(gen):
            return
        with self._lock:
            if self._battle_end_flag:
                return

        # 2. 等待新回合 start.json（若 br_auto_reload_after_attack 开启，由 BattleRecorder 发 F5；
        #    若超过 3.5s 仍未推进回合，则由执行器兜底发一次 F5）
        adv_now = self.recorder.get_live_advice() or {}
        if int(adv_now.get("turn") or 0) > sent_turn:
            self._sleep_check(0.35, gen)
            return

        fallback_deadline = time.monotonic() + (3.8 if self.recorder.auto_reload_after_attack else 1.2)
        reloaded_fallback = False
        hard_deadline = time.monotonic() + 18.0
        while time.monotonic() < hard_deadline and not self._is_aborted(gen):
            with self._lock:
                if self._battle_end_flag:
                    return
            adv_now = self.recorder.get_live_advice() or {}
            if int(adv_now.get("turn") or 0) > sent_turn:
                self._sleep_check(0.30, gen)
                return
            if not reloaded_fallback and time.monotonic() >= fallback_deadline and got_atk:
                reloaded_fallback = True
                self.navigator.reload(expected_hash=raid_hash, delay_ms=100, reason="TengenAuto:A后兜底F5同步下回合")
            self._sleep_check(0.22, gen)

    def _do_retreat_sequence(self) -> None:
        """执行实锤撤退流：btn-raid-menu.menu -> btn-withdrow -> pop-result-withdraw -> btn-withdraw。"""
        with self._lock:
            self._run_gen += 1
            gen = self._run_gen
            self._mode = "retreating"
            self._phase = "retreating"
            self._status_text = "正在执行安全撤退…"
            self._stop_ev.clear()
            self._state_version += 1

        try:
            dom = self._eval_json_safe(INSPECT_BATTLE_DOM_JS, timeout=4.0)
            if not dom or not dom.get("menuBtn"):
                return
            self._click_box(dom["menuBtn"], gen, reason="打开战斗菜单")
            # 等待菜单弹窗出现 .btn-withdrow
            w_btn = None
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline and not self._is_aborted(gen):
                time.sleep(0.18)
                d2 = self._eval_json_safe(INSPECT_BATTLE_DOM_JS, timeout=4.0)
                if not d2:
                    continue
                for pop in d2.get("popups") or []:
                    if pop.get("withdrawMenuBtn"):
                        w_btn = pop["withdrawMenuBtn"]
                        break
                if w_btn:
                    break
            if not w_btn or self._is_aborted(gen):
                return
            self._click_box(w_btn, gen, reason="点击菜单撤退 (.btn-withdrow)")
            # 等待離脱確認弹窗出现 .btn-withdraw
            c_btn = None
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline and not self._is_aborted(gen):
                time.sleep(0.18)
                d2 = self._eval_json_safe(INSPECT_BATTLE_DOM_JS, timeout=4.0)
                if not d2:
                    continue
                for pop in d2.get("popups") or []:
                    if pop.get("withdrawConfirmBtn"):
                        c_btn = pop["withdrawConfirmBtn"]
                        break
                if c_btn:
                    break
            if c_btn and not self._is_aborted(gen):
                self._click_box(c_btn, gen, reason="确认离脱 (.btn-withdraw)")
                self.log.info("TengenAuto", "已发送撤退确认 (retire.json)")

                # 撤退后点击 Next / 画布推进结算页，避免停留在死亡战局页影响下次一键开练习房
                post_deadline = time.monotonic() + 7.5
                tapped_next = 0
                while time.monotonic() < post_deadline and not self._is_aborted(gen):
                    time.sleep(0.35)
                    d_post = self._eval_json_safe(INSPECT_BATTLE_DOM_JS, timeout=4.0)
                    if not isinstance(d_post, dict) or "hash" not in d_post:
                        break
                    ph = str(d_post.get("hash") or "")
                    if "#result_multi" in ph:
                        pre = self._eval_json_safe(INSPECT_PREBATTLE_JS, timeout=3.0)
                        link = ((pre or {}).get("result") or {}).get("emptyRoomLink")
                        if isinstance(link, dict) and link.get("hitSelf", True):
                            self._click_box(link, gen, reason="离开空结算页 (ルームへ)")
                        break
                    if not _RAID_ID_RE.search(ph):
                        break
                    nbtn = d_post.get("nextResultBtn")
                    if isinstance(nbtn, dict) and nbtn.get("hitSelf", True):
                        self._click_box(nbtn, gen, reason="撤退后点击 Next 推进结算")
                        tapped_next += 1
                        continue
                    # 实锤：retire.json 后败北画面由主画布 .prt-canvas-mask.main-tap-area 承接 Next 点击
                    ctap = d_post.get("canvasTapArea")
                    if (
                        isinstance(ctap, dict)
                        and not d_post.get("menuBtn")
                        and not d_post.get("attackBtn")
                        and tapped_next < 3
                    ):
                        # Next 按钮位于主画布偏下居中区域
                        tap_box = {
                            "x": float(ctap.get("x") or 64.0) + float(ctap.get("w") or 480.0) * 0.35,
                            "y": float(ctap.get("y") or 0.0) + float(ctap.get("h") or 490.0) * 0.72,
                            "w": max(40.0, float(ctap.get("w") or 480.0) * 0.30),
                            "h": 44.0,
                            "inView": True,
                            "hitSelf": True,
                        }
                        self._click_box(tap_box, gen, reason="撤退后点击画面 Next 进入结算")
                        tapped_next += 1
        finally:
            with self._lock:
                self._mode = "idle"
                self._phase = "idle"
                self._status_text = "已撤退"
                self._state_version += 1
