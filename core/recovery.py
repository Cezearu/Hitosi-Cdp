"""CDP 页面崩溃、浏览器错页与 GBF 版本更新弹窗自愈公共判定与退避控制器。"""

from __future__ import annotations

import threading
import time
from typing import Any

__all__ = [
    "is_browser_error_url",
    "is_recoverable_pinned_url",
    "is_crash_cdp_error",
    "classify_gbf_popup",
    "ReloadBackoff",
]

_BROWSER_ERROR_PREFIXES = (
    "chrome-error://",
    "chrome://crash",
    "edge://error",
    "data:text/html,chromewebdata",
)

_CRASH_ERROR_TOKENS = (
    "target crashed",
    "renderer crashed",
    "timeout waiting for runtime.evaluate",
    "timeout waiting for runtime.enable",
    "inspected target navigated or closed",
    "cannot find context with specified id",
    "execution context was destroyed",
    "session closed",
    "target closed",
)

_VERSION_UPDATE_PHRASES = (
    "アップデート",
    "バージョンアップ",
    "最新バージョン",
    "新しいバージョン",
    "バージョンが更新",
    "バージョンが異な",
    "ゲームの更新",
    "データの更新",
    "データ更新",
    "更新が行われました",
    "更新があります",
    "最新の状態に更新",
)

_VERSION_UPDATE_EN_PHRASES = (
    "game update",
    "version update",
    "new version",
    "has been updated",
    "update available",
    "please reload",
)

_RELOAD_CONTEXT_TOKENS = (
    "更新",
    "バージョン",
    "データ",
    "ページ",
    "最新",
    "トップ",
    "top",
)


def is_browser_error_url(url: str) -> bool:
    """判断 URL 是否为 Chrome 断网/崩溃/内部错误页。"""
    u = str(url or "").strip().lower()
    if not u:
        return False
    return any(u.startswith(prefix) for prefix in _BROWSER_ERROR_PREFIXES)


def is_recoverable_pinned_url(url: str) -> bool:
    """判断已钉住标签页的当前 URL 是否属于应保活等待恢复的瞬态/异常态。"""
    u = str(url or "").strip()
    if not u or u == "about:blank":
        return True
    return is_browser_error_url(u)


def is_crash_cdp_error(exc_or_msg: Any) -> bool:
    """判断 CDP 异常文案是否指向渲染进程崩溃或卡死无响应。"""
    text = str(exc_or_msg or "").strip().lower()
    if not text:
        return False
    return any(tok in text for tok in _CRASH_ERROR_TOKENS)


def classify_gbf_popup(header: str, body: str) -> str:
    """对 GBF 可见弹窗进行安全分类。

    返回值：
      - "captcha"        : 画像認証（最高优先级冻结，绝不刷新/点击）
      - "maintenance"    : 游戏维护提示（绝不高频刷新）
      - "version_update" : 游戏/客户端版本更新提示（应强制刷新 ignoreCache=True）
      - "conflict"       : 処理待機中 / ターン処理待機
      - "network_error"  : 通信エラー / エラーコード（供后台收菜页退避恢复）
      - ""               : 普通业务弹窗
    """
    hdr = str(header or "").strip()
    bd = str(body or "").strip()
    if not hdr and not bd:
        return ""
    combined = f"{hdr}\n{bd}"
    low = combined.lower()

    if "画像認証" in combined:
        return "captcha"

    if "メンテナンス" in combined or "maintenance" in low:
        return "maintenance"

    if any(p in combined for p in _VERSION_UPDATE_PHRASES) or any(p in low for p in _VERSION_UPDATE_EN_PHRASES):
        return "version_update"

    if "バージョン" in combined and any(t in combined or t in low for t in ("更新", "再読", "リロード", "確認", "top", "トップ")):
        return "version_update"

    if ("再読み込み" in combined or "リロード" in combined) and any(t in combined or t in low for t in _RELOAD_CONTEXT_TOKENS):
        return "version_update"

    if "処理待機中" in combined or "ターン処理待機" in combined:
        return "conflict"

    if "通信エラー" in combined or "エラーコード" in combined or "network error" in low or "error code" in low:
        return "network_error"

    return ""


class ReloadBackoff:
    """线程安全的指数退避刷新控制器，防止断网或持续异常时疯狂 F5。"""

    def __init__(
        self,
        delays: tuple[float, ...] = (4.0, 10.0, 20.0, 40.0, 60.0),
        healthy_reset_s: float = 20.0,
    ) -> None:
        self._delays = tuple(max(0.5, float(d)) for d in delays) or (5.0,)
        self._healthy_reset_s = max(1.0, float(healthy_reset_s))
        self._lock = threading.Lock()
        self._attempts = 0
        self._next_allowed_at = 0.0
        self._healthy_since = 0.0

    @property
    def attempts(self) -> int:
        with self._lock:
            return self._attempts

    def can_attempt(self, now: float | None = None) -> bool:
        t = time.monotonic() if now is None else float(now)
        with self._lock:
            return t >= self._next_allowed_at

    def seconds_until_next(self, now: float | None = None) -> float:
        t = time.monotonic() if now is None else float(now)
        with self._lock:
            return max(0.0, self._next_allowed_at - t)

    def record_attempt(self, now: float | None = None) -> int:
        t = time.monotonic() if now is None else float(now)
        with self._lock:
            idx = min(self._attempts, len(self._delays) - 1)
            delay = self._delays[idx]
            self._attempts += 1
            self._next_allowed_at = t + delay
            self._healthy_since = 0.0
            return self._attempts

    def note_healthy(self, now: float | None = None) -> None:
        t = time.monotonic() if now is None else float(now)
        with self._lock:
            if self._attempts == 0:
                return
            if self._healthy_since <= 0.0:
                self._healthy_since = t
            elif (t - self._healthy_since) >= self._healthy_reset_s:
                self._attempts = 0
                self._next_allowed_at = 0.0
                self._healthy_since = 0.0

    def reset(self) -> None:
        with self._lock:
            self._attempts = 0
            self._next_allowed_at = 0.0
            self._healthy_since = 0.0
