"""画像認証（验证码）全局最高优先级守护 + 远程通知（PushDeer / Telegram）。

核心规则（已按 REQUIREMENTS.md 定稿）：
  1. 选人页（hash 含 supporter）出现可见弹窗 header 含「画像認証」时，active=True，
     最高优先级打断一切自动化动作（含 SuperKey 全部点击、Navigator 跳转/刷新、Loop/AutoJoin）；
  2. 仅当当前处于自动化流程中（owner 非空：Loop / Autojoin / SuperKey）才触发远程推送；
     手动游玩时用户自己能看到，不推送；
  3. 首次命中立即推送，弹窗未消失且 URL 未变时按配置间隔（默认 30min）重复推送；
     弹窗消失或页面 URL 变化时立刻复位并解除打断；
  4. 启用 Telegram 且开启截图开关时，仅截取当前页面画面随告警发送，便于人工查看现场后手动处理。
"""

from __future__ import annotations

import threading
import time
from typing import Callable, Iterable

from .config import ConfigStore
from .logger import LogBus
from .notifier import RemoteNotifier

__all__ = ["CaptchaGuard"]

ScreenshotResult = tuple[bytes, str, str] | bytes | None


class CaptchaGuard:
    def __init__(
        self,
        config: ConfigStore,
        logger: LogBus,
        on_trigger: Callable[[str], None] | None = None,
        screenshot_fn: Callable[[], ScreenshotResult] | None = None,
    ) -> None:
        self.config = config
        self.log = logger
        self._on_trigger = on_trigger
        self._screenshot_fn = screenshot_fn
        self.notifier = RemoteNotifier(config, logger)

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
            if (
                self._screenshot_fn is not None
                and bool(self.config.get("tg_enabled", False))
                and bool(self.config.get("tg_captcha_screenshot", True))
            ):
                self._push_with_screenshot_async(text)
            else:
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

    def _capture_screenshot_safe(self) -> tuple[bytes | None, str, str]:
        if self._screenshot_fn is None:
            return None, "captcha.jpg", "image/jpeg"
        try:
            shot = self._screenshot_fn()
            if isinstance(shot, tuple) and len(shot) == 3 and shot[0]:
                return bytes(shot[0]), str(shot[1] or "captcha.jpg"), str(shot[2] or "image/jpeg")
            if isinstance(shot, (bytes, bytearray)) and shot:
                return bytes(shot), "captcha.jpg", "image/jpeg"
        except Exception as exc:  # noqa: BLE001
            self.log.warn("Captcha", f"验证码截屏失败，将降级为纯文本推送: {exc}")
        return None, "captcha.jpg", "image/jpeg"

    def _push_with_screenshot_async(self, text: str) -> None:
        def worker() -> None:
            photo, filename, mime = self._capture_screenshot_safe()
            self._push_sync(
                text,
                force=False,
                photo=photo,
                photo_filename=filename,
                photo_mime=mime,
            )

        threading.Thread(target=worker, name="captcha-notify-send", daemon=True).start()

    def push_async(
        self,
        text: str,
        *,
        force: bool = False,
        channels: Iterable[str] | None = None,
        photo: bytes | None = None,
        photo_filename: str = "captcha.jpg",
        photo_mime: str = "image/jpeg",
    ) -> None:
        threading.Thread(
            target=self._push_sync,
            args=(text, force),
            kwargs={
                "channels": tuple(channels) if channels is not None else None,
                "photo": photo,
                "photo_filename": photo_filename,
                "photo_mime": photo_mime,
            },
            name="remote-notify-send",
            daemon=True,
        ).start()

    def _push_sync(
        self,
        text: str,
        force: bool = False,
        *,
        channels: Iterable[str] | None = None,
        photo: bytes | None = None,
        photo_filename: str = "captcha.jpg",
        photo_mime: str = "image/jpeg",
    ) -> tuple[bool, str]:
        return self.notifier.send_sync(
            text,
            force=force,
            channels=channels,
            photo=photo,
            photo_filename=photo_filename,
            photo_mime=photo_mime,
        )

    def test_push(self, callback: Callable[[bool, str], None] | None = None) -> None:
        """测试 PushDeer 通道连通性。"""
        def worker() -> None:
            ts = time.strftime("%H:%M:%S")
            ok, msg = self.notifier.send_pushdeer_sync(f"[Hitosi-CDP]测试通知成功！时间：{ts}", force=True)
            if callback is not None:
                callback(ok, msg)

        threading.Thread(target=worker, name="pushdeer-test", daemon=True).start()

    def test_telegram(
        self,
        callback: Callable[[bool, str], None] | None = None,
        *,
        with_screenshot: bool = False,
    ) -> None:
        """测试 Telegram 通道连通性（可选附带当前页面截屏以验证 sendPhoto 链路）。"""
        def worker() -> None:
            ts = time.strftime("%H:%M:%S")
            photo: bytes | None = None
            filename = "captcha.jpg"
            mime = "image/jpeg"
            if with_screenshot and self._screenshot_fn is not None:
                photo, filename, mime = self._capture_screenshot_safe()
            suffix = "（含当前页面截图）" if photo else ""
            ok, msg = self.notifier.send_telegram_sync(
                f"[Hitosi-CDP] Telegram 测试通知成功{suffix}！时间：{ts}",
                force=True,
                photo=photo,
                photo_filename=filename,
                photo_mime=mime,
            )
            if callback is not None:
                callback(ok, msg)

        threading.Thread(target=worker, name="telegram-test", daemon=True).start()
