# 天元全自动执行器（Phase 3）DOM 选择器与流程规格（SSOT）

> 数据来源：2026-12-31 两轮实机被动录制 `data/tengen_dom_trace.jsonl`（共斗练习房 + 40 前全程 + 正式自发实战 `47693366297`）+ 用户逐项确认口径。  
> 用途：直接作为 Phase 3 纯 CDP 拟人键鼠执行器与练习房/正式自发进本状态机的开发单一事实源。

---

## 1. 运行模式与入口边界（已拍板）

| 场景 | 入口路径 | 循环/收尾策略 | 40% 放野 |
|---|---|---|---|
| **日常正式实战** | 直接走自发选召入口 `#quest/supporter/305491/...`（复用 `AutoHost` 入口，**不建共斗房**） | 单次自发或按日常队列结算 | **默认不放野**（仅手动勾选开关时才在 40% 复用 `superkey.py` `.btn-assist` 逻辑） |
| **练习房压测/调优** | 共斗建练习房 `#coopraid` → `#lobby/room/entry` → `#lobby/room/<id>` → `#quest/supporter_lobby/305491/...` | **通关后**可在同练习房继续循环下一把；**撤退后房间即不存在**，若撤退必须重新建房 | 练习房不放野 |

### 1.1 编成与友召硬门控（已拍板）
- **编成锚定校验**：执行器锚定一套目标编成配置（目标 `deck_id` + 暗书起源法师角色/召唤指纹）。
  - 选召页校验当前选中滑块 `div.lis-deck.flex-active-slide[data-deck-id]` 是否与锚定配置一致；不一致则**暂停提醒**，不自动改武器/召唤装备。
  - 进战后由 `start.json` 二次硬校验 `is_dark_zosimos == True` 与关键编成指纹，不符立即停机报警。
- **250 哈迪斯友召硬门控**：
  - 选召页强制切到「フレンド・他」+ 闇 Tab `div.icon-supporter-type-6.btn-type[data-type="6"]`。
  - 匹配首个 `div.btn-supporter.lis-supporter[data-attribute="6"][data-supporter-evolution="6"]` 且文本包含 `Lv 250` 与 `ハデス`。
  - **若列表无 Lv250 哈迪斯，直接暂停报警**（严禁降级选 Lv200 哈迪斯或巴哈/方阵）。

---

## 2. 练习房创建 → 选天元 → 开战 DOM 映射（已实锤）

### 2.1 进入共斗建房页
1. 路由 `#coopraid`：
   - 若出现历史房间解散提示弹窗 `div.pop-usual.pop-notice.pop-show`（`オーナーにより解散が実行された…`），先点 `div.btn-usual-ok`。
   - 切至「マルチバトル」Tab：`div.btn-tabs.btn-lobby`（已激活时带 `.active`）。
   - 点建房按钮：`div.btn-create-room[data-href="lobby/room/entry"]`。

### 2.2 房间设置页 `#lobby/room/entry`
目标表单状态（对照 `POST /lobby/room_entry` 实包）：

| 表单项 | DOM 选择器 | 目标状态 / 值 | 重要性 |
|---|---|---|---|
| 难度 | `div.btn-room-level.high` | 必选（带 `.active`，`room_type=1`）；严禁停在 `calamitous` | **必选** |
| 募集 Rank | `div.prt-select-limit select` | 保持默认（无所谓） | 可忽略 |
| 募集对象 | `div.prt-select-member select` | 保持默认（无所谓） | 可忽略 |
| 连续回数 | `select.frm-list-select-continue` | `"0"`（`設定なし`，`continuequest_count="0"`） | **必选（不可连车）** |
| 参与人数 | `select.frm-list-select-number` | `"2"`（`6人までのマルチバトル`，`member_type=2`） | **必选（6 人本）** |
| 属性重复 | `select.frm-list-select-specified-attribute` | `"0"`（`属性重複あり`，`is_specified_attribute=0`） | **必选** |
| 练习目的 | `label.btn-check[for="chk-practice"]` | 无所谓（保持默认即可） | 可忽略 |
| 战斗开始承认 | `div.prt-select-approval select` | 无所谓（单人开房无区别） | 可忽略 |
| 公开到募集列表 | `div.btn-post-wanted` | **务必保持未勾选**（`invite_on=false`，不公开防路人误入） | **必选（防路人）** |
| 投稿到骑空团 | `div.btn-post-guild` | **务必保持未勾选**（`guild_on=false`） | **必选** |
| Trial Mode | `div.btn-checkbox-trial-mode` | **必勾**（带 `.checked` 类，`is_trial=1`） | **必选** |
| 创建按钮 | `div.btn-entry-room` | 校验不带 `.disabled` 后点击 | 必点 |
| Trial 确认弹窗 | `div.pop-usual.pop-trial-mode-confirm.pop-show` | 点 `div.btn-usual-ok` | 必点 |

### 2.3 房内选天元 → 选召 → 开战
1. `#lobby/room/<room_id>` 选关：
   - 点难度 9 入口：`div.btn-stage-detail[data-stage-difficulty="9"][data-stage-id="22091"]`。
   - 弹窗 `div.pop-usual.pop-stage-detail.pop-show` 中点天元：`div.btn-trial-multi-battle[data-quest-id="305491"]`（`data-index="0"`；`305581` 为极法）。
2. 点准备进选召页：
   - `div.btn-make-ready-large.not-ready[data-quest-id="305491"]`。
3. `#quest/supporter_lobby/305491/...` 选召与编成确认：
   - 切「フレンド・他」Tab（`div.prt-lobby-supporter-tab .btn-tabs` 文本含 `フレンド`）→ 闇 Tab `div.icon-supporter-type-6.btn-type[data-type="6"]`。
   - 选首个 `div.btn-supporter.lis-supporter[data-attribute="6"][data-supporter-evolution="6"]` 且文本含 `Lv 250` + `ハデス`（缺失即暂停报警）。
   - 校验当前激活编成 `div.lis-deck.flex-active-slide[data-deck-id]` 匹配锚定 `deck_id` → 点 `div.btn-usual-ok.se-quest-start[data-quest-id="305491"]`。
4. 回到 `#lobby/room/<room_id>` 后等待 `div.btn-start-approve` 可点击 → 点击触发 `POST /quest/create_quest` 进入 `#raid_multi/<raid_id>`。

### 2.4 正式日常自发天元入口（已实锤，无需建房）
1. 路由 `#quest/multi/0`（或直跳已含素材 ID 的 `#quest/supporter/305491/1/0/549`）：
   - 从列表进：点难度 9 入口 `div.btn-stage-detail[data-stage-difficulty="9"][data-stage-id="12091"]`（注意自发页 `stage-id="12091"`，共斗房内为 `22091`）。
   - 弹窗 `pop-stage-detail` 点天元：`div.btn-set-quest.multi.use-treasure[data-quest-id="305491"]`（自带 `data-limited_count` 余次与 `data-ap="100"`）。
   - 献祭素材弹窗 `div.pop-usual.pop-treasure-raid.pop-show`（`Lv325 天元たる六色の理への挑戦`）点 `div.btn-offer[data-quest-id="305491"][data-treasure-id="549"]`（`捧げる`）。
2. 选召确认页 `#quest/supporter/305491/1/0/549`：
   - **实锤细节**：正式自发若游戏开启了自动选召，进入页面后会直接展开 `pop-deck.supporter` 并显示 `div.btn-usual-ok.se-quest-start`；执行器需先校验已选友召含 `Lv 250` + `ハデス` 且当前激活编成 `div.lis-deck.flex-active-slide[data-deck-id]` 匹配锚定配置，再点击 `se-quest-start`（若自动选中的非 250 哈迪斯，先点 `btn-usual-cancel` 回友召列表重选；若列表无 250 哈迪斯则报停）。

---

## 3. 战内原子动作（`BotAction`）DOM 映射（已实锤）

| `BotAction.kind` | 核心选择器与状态判断 | 关键避坑规则 |
|---|---|---|
| `cast_ability`（常规） | 1. 开角色面板：`div.lis-character{char_slot}.btn-command-character[pos="{char_slot}"]`<br>2. 点技能：`div.ability-character-num-{char_slot+1}-{skill_slot}[ability-id="{skill_id}"][ability-recast="0"]`（父级需带 `.btn-ability-available`）<br>3. 返回：`div.btn-command-back.display-on` | 优先按 `ability-id` + `ability-character-num="{char_pos}"` 精确定位；主角 1 变身前/后共用 `ability-id="204202"`，以 `ability-name` 区分 `アセンダンス・ブルー` / `エーテルブラスト` / `ザ・ファイナル` |
| `cast_ability`（选队友） | 点技能后弹出 `div.pop-usual.pop-select-member`，点击 `div.lis-character{target_pos}.btn-command-character[pos="{target_pos}"]` | **必须用编成原位 `target_pos`（`0..5`）而非前排视觉位 `target_slot`（`0..3`）**；阵亡后补位导致视觉位与编成位不同（如 0 妈视觉位 `3` 但弹窗内 `pos="5"`） |
| `cast_ability`（时龙 3 分支） | 1. 点 `ability-id="240711"`（`ヴィンケレ・カルクルス`）<br>2. 弹 `div.pop-usual.pop-ability-hiddenweapon.select-ability`，点 `div.btn-box.enabled[data-pos="{sub_choice}"]`（`1`=刷技、`2`=3动、`3`=硬禁给主角）<br>3. 自动弹 `pop-select-member`，点目标 `pos="{target_pos}"`（主角 `pos="0"`） | 两段弹窗，全程 `barrier=True` |
| `cast_ability`（0 妈 1 解绑） | 再次点击 0 妈 1 技能（`ability-id="220311"`, `ability-character-num="5"`） | **用户确认：直接生效，无二次确认弹窗** |
| `summon`（Q 召） | `div#js-btn-quick-summon.btn-quick-summon.qs-ready` | 冷却为 `.qs-recast`，本回合已召为 `.qs-used`；找不到则自动回退召唤抽屉 |
| `summon`（普召/友召） | 1. 开抽屉：`div.btn-command-summon.summon-on`<br>2. 点召唤：`div.lis-summon.btn-summon-available[summon-id="{1..5\|supporter}"]`<br>3. 确认：`div.pop-summon-detail` 内 `div.btn-usual-ok.btn-summon-use` | 同回合限 1 次，`barrier=True` |
| `cast_fc` | 1. 点 `div#prt-cb-gauge.btn-cb-gauge.max`<br>2. `div.pop-confirm-fatal-chain.pop-show` 内点 `div.btn-usual-ok` | 仅在 `fc_gauge >= 100` 且 `.max` 存在时执行 |
| `use_potion`（绿药） | 1. 点 `div.btn-temporary`<br>2. `pop-raid-item` 点 `div.lis-item.item-small.btn-temporary-small`<br>3. 点主战条 `div.lis-character{target_slot}.btn-command-character[pos="{target_slot}"]` | 主战条点视觉位 `target_slot`（`0..3`） |
| `use_potion`（蓝药） | 1. 点 `div.btn-temporary`<br>2. `pop-raid-item` 点 `div.lis-item.item-large.btn-temporary-large`（且文本含 `オールポーション`）<br>3. 弹窗切为确认页（含 `div.prt-item-large`，或正文明确为 `オールポーションを使用します` 且不含 `エリクシール`），点 **`div.btn-usual-use`**（触发 `POST /rest/multiraid/temporary_item_result.json`，无 `character_num`） | **两大高危实锤**：① 无论是练习房（`Tエリクシール`）还是**正式实战（`エリクシール`）**，大红和蓝药都共用 `.btn-temporary-large`，必须强绑定 `.item-large.btn-temporary-large` 且排除 `.item-potion` / `エリクシール`；② 二次确认按钮是 **`div.btn-usual-use`** 而非 `btn-usual-ok`；即使缺少 `.prt-item-large`，正文明确含 `オールポーション` 且不含 `エリクシール` 仍安全放行 |
| `send_stamp` | 1. 点 `div.btn-chat.display-on:not(.comment)`（触发 `GET /rest/multiraid/stamp_list`）<br>2. 弹 `div.pop-usual.pop-ready-stamp.pop-show`（`スタンプ`）<br>3. 点当前页首个非空表情 `.lis-stamp-slider.flex-active-slide .lis-stamp:not(.empty)`（触发 `POST /rest/multiraid/chat_result.json`） | **已实锤**：练习房同样可领免费蓝药；发送后弹窗**自动关闭**，无需再点关闭按钮；必须排除 `.lis-stamp.empty` 和 `.btn-chat.comment` |
| `set_guard`（全员） | 长按（1000~1300ms）`div.btn-guard.pos0[data-pos="0"]` | **重要实锤机制**：长按任意 Guard 按钮会将全员置为**该按钮当前状态的反面**（长按未亮按钮 → 全员开启；长按已带 `.display-on` 按钮 → **全员取消**）。因此开启全员 Guard 必须长按**未带 `.disabled` 且未带 `.display-on`** 的按钮（优先 `pos0`）；若 `pos0` 已亮而其余未亮，应改用短按逐个补齐或选另一未亮按钮长按。0 妈 1 绑定期间 `pos3` 带 `.disabled` 严禁作为锚点 |
| `set_guard`（单人） | 短按（80~150ms）`div.btn-guard.pos{slot}[data-pos="{slot}"]` | **已实锤**：单点触发 `guard_setting.json (is_all=false)` 且只切换该槽位 `.display-on`、无弹窗；API 会自动将视觉槽位映射到编成 `target_num`（如视觉 `pos3` 妮娅映射 `target_num=4`）；点击前先校验不带 `.disabled` 且 `.display-on` 与目标相反 |
| `set_ougi` | 按钮 `div.btn-lock`：`.lock0` = 当前**开奥义**（点后切关 `value=1`），`.lock1` = 当前**关奥义**（点后切开 `value=0`） | 点击前以 DOM 实时 `.lock0`/`.lock1` 类二次防呆防抖 |
| `attack` | `div.btn-attack-start.display-on`（避免误点 `.btn-attack-cancel`） | 点击后按 `br_auto_reload_after_attack` / 协议回包推进下回合 |
| `backup_request` | 复用 `superkey.py` `.btn-assist` + 救援弹窗 | **默认关闭**，仅正式自发且显式开启 40% 放野开关时执行 |
| `retire`（主动撤退） | 1. 点 `div.btn-raid-menu.menu` 开 `pop-raid-menu`（`バトルメニュー`）<br>2. 点 `div.btn-withdrow.btn-red-m.breakaway`（注意 Cygames 原生拼写为 `withdrow`）<br>3. 弹 `div.pop-usual.pop-result-withdraw.pop-show`（`離脱確認`），点 **`div.btn-withdraw`**（`離脱する`，此处拼写为 `withdraw`，非 `btn-usual-ok`），触发 `POST /rest/multiraid/retire.json`<br>4. 点击画面或等待跳至 `#result_multi/empty/<raid_id>`，点 `a.btn-control.location-href`（`ルームへ`，跳转 `#quest/index`） | **已实锤**：练习房撤退后原房即解散（回到 `#coopraid` 会弹 `pop-notice` 提示解散，点 `btn-usual-ok` 后重新建房） |
| 意外错误弹窗兜底 | `div.pop-usual.common-pop-error.pop-show`（如 `召喚`: `約束の羽が足りないため召喚できません`） | 按钮为 `div.btn-usual-ok`；触发说明状态与客户端预期失步，应记录告警并 F5 同步重算或暂停 |
| 队列重置弹窗 (`rail_reset`) | `アビリティ使用` 弹窗正文含 `アビリティレールをリセットしました`（如 `0妈1` 选队友瞬间触发） | `classify_battle_popup` 归类为 `rail_reset`，自动点 `div.btn-usual-ok` 返回 `False` 重算重试，绝不误触发 `TARGET_MEMBER_TIMEOUT` 暂停 |

### 3.1 2027-01-01 实机容错与连打闭环增量（已实锤）
- **回包屏障精准对齐**：`_wait_advice_advance` 严格匹配真实 `pkt_kind`（`ability` / `special_skill_setting` / `temporary` / `event_temporary` / `recovery` / `start`）与 `last_pkt_ability_id`，防止在途旧技能回包（如 `245921` 猛夢丑）错位唤醒正在等后续技能（如 `220311` 阿頼耶識＋）的屏障。
- **主角 1 (`204202`) 变身 DOM 等待**：刚变身时 DOM 若短暂残留旧形态名（`エーテルブラストIV＋`），先轮询等待 DOM 变为目标形态名（如 `ザ・ファイナル・アブスティエンス`）再点击，不盲目 F5。
- **练习房连打未结算自动收菜闭环**：房内选关若弹「`自分が発見したマルチバトルが進行中のため、クエストを設定できません`」→ 点 OK 并跳转 `#quest/assist/unclaimed` → 点击未结算条目进 `#result_multi/<raid_id>` 等 `result.ready` 结算完成 → 自动导航回原房 `#lobby/room/<active_room_id>` 继续连打。
- **正式自发上限优雅停机**：检测到 `multiTengenLimitedCount == "0"` / disabled 或报错弹窗「`本日の挑戦回数上限に達しています`」时直接 `pause(DAILY_LIMIT_REACHED)`。
- **编成锚定平滑迁移与告警上下文**：战内 `_verify_battle_anchor` 自动迁移旧版 `sub_aura` 指纹并尊重人工恢复后的续跑放行；所有异常告警均附带 `battle_id` 与「是否已满 5 分钟可解散 / 差 X 分 Y 秒」上下文。

---

## 4. 完备度验收状态

- **Phase 3 全自动执行器全链路已 100% 实机闭环验收**：涵盖共斗练习房建房/连打/未结算自动收菜回房、正式日常自发献祭素材与次数上限停机、250 哈迪斯与编成锚定硬门控、全套战内原子动作、回包屏障/变身等待/`rail_reset` 容错与撤退收尾，配套全量 56 场历史录像硬不变量回归测试与 `test_tengen_auto` 均已覆盖。
