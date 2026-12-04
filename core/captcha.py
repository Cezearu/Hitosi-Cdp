"""画像認証（验证码）全局最高优先级守护 + PushDeer 通知。

核心规则（已按 REQUIREMENTS.md 定稿）：
  1. 选人页（hash 含 supporter）出现可见弹窗 header 含「画像認証」时，active=True，
     最高优先级打断一切自动化动作（含 SuperKey 全部点击、Navigator 跳转/刷新、Loop/AutoJoin）；
  2. 仅当当前处于自动化流程中（owner 非空：Loop / Autojoin / SuperKey）才触发 PushDeer 推送；
     手动游玩时用户自己能看到，不推送；
  3. 首次命中立即推送，弹窗未消失且 URL 未变时按配置间隔（默认 30min）重复推送；
     弹窗消失或页面 URL 变化时立刻复位并解除打断。
"""

from __future__ import annotations

import json
import threading
import time
import urllib.parse
import urllib.request
from typing import Callable

from .config import ConfigStore
from .logger import LogBus

__all__ = ["CaptchaGuard"]


class CaptchaGuard:
    def __init__(
        self,
        config: ConfigStore,
        logger: LogBus,
        on_trigger: Callable[[str], None] | None = None,
    ) -> None:
        self.config = config
        self.log = logger
        self._on_trigger = on_trigger

        self._lock = threading.Lock()
        self._active = False
        self._snapshot_url = ""
        self._last_push_ts = 0.0
        self._owner = ""

    @property
    def is_active(self) -> bool:
        with self._lock:
            return self._active

    @property
    def owner(self) -> str:
        with self._lock:
            return self._owner

    def update(
        self,
        *,
        url: str,
        hash_str: str,
        captcha_visible: bool,
        owner: str | None,
    ) -> bool:
        """更新验证码可见状态，返回 True 表示当前应打断一切自动化动作。"""
        if "supporter" not in (hash_str or ""):
            self._reset_if_needed()
            return False

        if not captcha_visible:
            self._reset_if_needed()
            return False

        now = time.time()
        repush_sec = max(60, int(self.config.get("captcha_repush_min", 30)) * 60)

        should_push = False
        just_activated = False
        effective_owner = owner or ""

        with self._lock:
            # URL 变了说明不是同一个弹窗现场，先重置推送计时
            if self._snapshot_url and url and url != self._snapshot_url:
                self._last_push_ts = 0.0
                self._snapshot_url = ""

            if not self._active:
                self._active = True
                just_activated = True
                self._owner = effective_owner

            if effective_owner:
                self._owner = effective_owner
                if self._last_push_ts == 0.0:
                    self._last_push_ts = now
                    self._snapshot_url = url
                    should_push = True
                elif (now - self._last_push_ts) >= repush_sec:
                    self._last_push_ts = now
                    should_push = True

        if just_activated:
            self.log.warn(
                "Captcha",
                f"检测到「画像認証」弹窗（归属={effective_owner or '手动'}），已最高优先级冻结所有自动操作！",
            )
            if self._on_trigger is not None:
                try:
                    self._on_trigger(effective_owner)
                except Exception:  # noqa: BLE001
                    pass

        if should_push and effective_owner:
            ts = time.strftime("%H:%M:%S")
            text = f"[Hitosi-{effective_owner}]弹验证码啦！时间：{ts}"
            self.push_async(text)

        return True

    def _reset_if_needed(self) -> None:
        was_active = False
        with self._lock:
            if self._active or self._last_push_ts > 0:
                was_active = self._active
                self._active = False
                self._last_push_ts = 0.0
                self._snapshot_url = ""
                self._owner = ""
        if was_active:
            self.log.info("Captcha", "画像認証弹窗已消失/离开选人页，解除冻结")

    def push_async(self, text: str, *, force: bool = False) -> None:
        threading.Thread(
            target=self._push_sync,
            args=(text, force),
            name="pushdeer-send",
            daemon=True,
        ).start()

    def _push_sync(self, text: str, force: bool = False) -> tuple[bool, str]:
        key = str(self.config.get("pushdeer_key", "") or "").strip()
        enabled = bool(self.config.get("pushdeer_enabled", False))
        if not key:
            msg = "PushDeer Key 为空，跳过推送"
            self.log.warn("Captcha", msg)
            return False, msg
        if not force and not enabled:
            self.log.debug("Captcha", "PushDeer 开关未开启，跳过推送")
            return False, "开关未开启"

        url = (
            "https://api2.pushdeer.com/message/push?"
            f"pushkey={urllib.parse.quote(key)}&text={urllib.parse.quote(text)}"
        )
        try:
            with urllib.request.urlopen(url, timeout=8) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
            if isinstance(data, dict) and data.get("code") == 0:
                self.log.info("Captcha", f"PushDeer 推送成功: {text}")
                return True, "推送成功"
            msg = f"PushDeer 返回异常: {raw[:160]}"
            self.log.warn("Captcha", msg)
            return False, msg
        except Exception as exc:  # noqa: BLE001
            msg = f"PushDeer 推送失败: {exc}"
            self.log.error("Captcha", msg)
            return False, msg

    def test_push(self, callback: Callable[[bool, str], None] | None = None) -> None:
        def worker() -> None:
            ts = time.strftime("%H:%M:%S")
            ok, msg = self._push_sync(f"[Hitosi-CDP]测试通知成功！时间：{ts}", force=True)
            if callback is not None:
                callback(ok, msg)

        threading.Thread(target=worker, name="pushdeer-test", daemon=True).start()
