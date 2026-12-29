"""共享 GBF CDP 会话管理器 — 统一维护连接、域开启、路由快照与事件广播。

并发设计（杜绝死锁与阻塞 GUI 主线程）：
  - _connect_lock：仅串行化后台重连流程，绝不暴露给 GUI 或 cdp-reader 线程；
  - _state_lock  ：仅做微秒级内存字段读写，锁内绝不执行任何网络 IO / CDP call / 外部回调。
"""

from __future__ import annotations

import json
import threading
import time
from typing import Callable

from .cdp import CdpClient, CdpError, discover_target, list_targets
from .config import ConfigStore
from .logger import LogBus
from .recovery import is_browser_error_url, is_crash_cdp_error, is_recoverable_pinned_url

__all__ = ["GbfSession"]


class GbfSession:
    def __init__(
        self,
        config: ConfigStore,
        logger: LogBus,
        *,
        role: str = "main",
        log_module: str = "Core",
        target_selector: Callable[[list[dict]], dict | None] | None = None,
    ) -> None:
        self.config = config
        self.log = logger
        self.role = role
        self._log_module = log_module
        self._target_selector = target_selector

        self._connect_lock = threading.Lock()
        self._state_lock = threading.Lock()

        self._client: CdpClient | None = None
        self._target_id: str = ""
        self._pinned_target_id: str = ""
        self._current_url: str = ""
        self._current_hash: str = ""
        self._crashed: bool = False
        self._crashed_at: float = 0.0
        self._event_listeners: list[Callable[[dict], None]] = []
        self._hash_listeners: list[Callable[[str, str], None]] = []
        self._crash_listeners: list[Callable[[str], None]] = []

    # ---------------- lock-free / micro-lock properties ----------------

    @property
    def client(self) -> CdpClient | None:
        return self._client

    @property
    def connected(self) -> bool:
        c = self._client
        return c is not None and c.alive

    @property
    def crashed(self) -> bool:
        return self._crashed

    def mark_crashed(self, reason: str = "") -> None:
        with self._state_lock:
            was = self._crashed
            self._crashed = True
            self._crashed_at = time.monotonic()
            listeners = list(self._crash_listeners) if not was else []
        if not was and listeners:
            for fn in listeners:
                try:
                    fn(reason or "crashed")
                except Exception:  # noqa: BLE001
                    pass

    def clear_crashed(self) -> None:
        with self._state_lock:
            self._crashed = False
            self._crashed_at = 0.0

    @property
    def target_id(self) -> str:
        return self._target_id

    @property
    def pinned_target_id(self) -> str:
        return self._pinned_target_id

    def pin_target(self, target_id: str) -> None:
        with self._state_lock:
            self._pinned_target_id = str(target_id or "")

    def clear_pin(self) -> None:
        with self._state_lock:
            self._pinned_target_id = ""

    @property
    def current_url(self) -> str:
        return self._current_url

    @property
    def current_hash(self) -> str:
        return self._current_hash

    @property
    def origin(self) -> str:
        url = self._current_url
        if "://" in url:
            scheme, rest = url.split("://", 1)
            host = rest.split("/", 1)[0]
            if host:
                return f"{scheme}://{host}"
        return "https://game.granbluefantasy.jp"

    # ---------------- subscriptions ----------------

    def add_cdp_listener(self, fn: Callable[[dict], None]) -> None:
        with self._state_lock:
            if fn not in self._event_listeners:
                self._event_listeners.append(fn)

    def add_hash_listener(self, fn: Callable[[str, str], None]) -> None:
        with self._state_lock:
            if fn not in self._hash_listeners:
                self._hash_listeners.append(fn)

    def add_crash_listener(self, fn: Callable[[str], None]) -> None:
        with self._state_lock:
            if fn not in self._crash_listeners:
                self._crash_listeners.append(fn)

    # ---------------- lifecycle ----------------

    def ensure_connected(self) -> CdpClient:
        # 无锁快路径
        c = self._client
        if c is not None and c.alive:
            return c

        with self._connect_lock:
            c = self._client
            if c is not None and c.alive:
                return c
            if c is not None:
                self.close()

            endpoint = str(self.config.get("cdp_endpoint", "http://127.0.0.1:9222"))
            url_match = str(self.config.get("url_match", "granbluefantasy"))
            target = self._pick_target(endpoint, url_match)
            ws_url = target["webSocketDebuggerUrl"]

            client = CdpClient(ws_url)
            client.add_event_listener(self._on_cdp_event)
            try:
                client.connect(timeout=8.0)
                # 注意：此处完全不持有 _state_lock，cdp-reader 可自由派发事件不死锁
                # 先启 Page 与 Inspector（由 Browser 进程托管，渲染进程已崩溃时也能收到状态）
                client.call("Page.enable", timeout=5)
                try:
                    client.call("Inspector.enable", timeout=3)
                except (CdpError, OSError):
                    pass
                client.call("Runtime.enable", timeout=5)
                client.call("Network.enable", {"maxPostDataSize": 65536}, timeout=5)
            except Exception as exc:
                if is_crash_cdp_error(exc):
                    self.mark_crashed(str(exc))
                client.close()
                raise

            target_id = str(target.get("id", ""))
            init_url = str(target.get("url", ""))
            init_hash = ""
            listeners: list[Callable[[str, str], None]] = []
            with self._state_lock:
                self._client = client
                self._target_id = target_id
                self._crashed = False
                self._crashed_at = 0.0
                if init_url:
                    self._current_url = init_url
                    init_hash = ("#" + init_url.split("#", 1)[1]) if "#" in init_url else ""
                    self._current_hash = init_hash
                    if init_hash:
                        listeners = list(self._hash_listeners)

            if init_hash and listeners:
                for fn in listeners:
                    try:
                        fn("", init_hash)
                    except Exception:  # noqa: BLE001
                        pass

            self.log.info(
                self._log_module,
                f"已连接 GBF 页面 [{self.role}] {target_id[:12]}… ({url_match})",
            )
            return client

    def _pick_target(self, endpoint: str, url_match: str) -> dict:
        with self._state_lock:
            pinned = self._pinned_target_id
        if not pinned and self._target_selector is None:
            return discover_target(endpoint, url_match, timeout=3.0)
        targets = list_targets(endpoint, url_match, timeout=3.0)
        if pinned:
            for t in targets:
                if str(t.get("id", "")) == pinned:
                    return t
            # 刚通过 Target.createTarget 新建的标签页在初始跳转前 URL 可能短暂为 about:blank，
            # 此时保持绑定不清除 pin，避免与后台线程竞态解绑。
            try:
                all_targets = list_targets(endpoint, "", timeout=3.0)
            except (CdpError, OSError):
                all_targets = []
            for t in all_targets:
                if str(t.get("id", "")) == pinned:
                    t_url = str(t.get("url", "") or "").strip()
                    if is_recoverable_pinned_url(t_url):
                        return t
                    break
            # 被钉住的标签页已关闭或离开目标站点，清除钉住标记回退自动匹配
            with self._state_lock:
                if self._pinned_target_id == pinned:
                    self._pinned_target_id = ""
        if not targets:
            raise CdpError(f"没有匹配 '{url_match}' 的 Chrome 页面（端点: {endpoint}）")
        if self._target_selector is not None:
            chosen = self._target_selector(targets)
            if chosen is not None:
                return chosen
            raise CdpError(f"未找到符合 [{self.role}] 角色的 Chrome 标签页（共 {len(targets)} 个 GBF 页）")
        return targets[0]

    def recover_crashed_page(
        self,
        *,
        fallback_url: str = "",
        ignore_cache: bool = False,
        reason: str = "",
    ) -> bool:
        """通过 Browser 进程托管的 Page.reload / Page.navigate 复活崩溃或错页目标。

        在 Chrome 渲染进程崩溃（Aw, Snap!）后，Runtime.enable/evaluate 会失败，
        但直接向该 target 发送 Page.reload 可由 Browser 进程拉起新渲染进程并重载原页面。
        复活后会主动断开旧连接，确保下一拍 ensure_connected 重新完整初始化所有 CDP 域。
        """
        with self._connect_lock:
            cur_url = self._current_url
            c = self._client
            if c is not None and c.alive:
                try:
                    if fallback_url and is_browser_error_url(cur_url):
                        c.call("Page.navigate", {"url": fallback_url}, timeout=8.0)
                    else:
                        c.call("Page.reload", {"ignoreCache": bool(ignore_cache)}, timeout=8.0)
                    self.clear_crashed()
                    self.close()
                    self.log.warn(
                        self._log_module,
                        f"已通过 CDP 复活崩溃/异常页面 [{self.role}]"
                        + (f"（{reason}）" if reason else ""),
                    )
                    return True
                except (CdpError, OSError) as exc:
                    self.log.debug(self._log_module, f"在现有会话上复活页面失败，尝试直连目标重载: {exc}")
                    self.close()

            endpoint = str(self.config.get("cdp_endpoint", "http://127.0.0.1:9222"))
            url_match = str(self.config.get("url_match", "granbluefantasy"))
            try:
                target = self._pick_target(endpoint, url_match)
            except (CdpError, OSError) as exc:
                self.log.debug(self._log_module, f"复活页面未找到目标 [{self.role}]: {exc}")
                return False

            ws_url = str(target.get("webSocketDebuggerUrl") or "")
            if not ws_url:
                return False
            t_url = str(target.get("url", "") or "").strip()
            temp = CdpClient(ws_url, recv_timeout=3.0)
            try:
                temp.connect(timeout=6.0)
                try:
                    temp.call("Page.enable", timeout=3.0)
                except (CdpError, OSError):
                    pass
                if fallback_url and is_recoverable_pinned_url(t_url):
                    temp.call("Page.navigate", {"url": fallback_url}, timeout=8.0)
                else:
                    temp.call("Page.reload", {"ignoreCache": bool(ignore_cache)}, timeout=8.0)
                self.clear_crashed()
                self.log.warn(
                    self._log_module,
                    f"已直连目标复活崩溃/异常页面 [{self.role}] {str(target.get('id', ''))[:12]}…"
                    + (f"（{reason}）" if reason else ""),
                )
                return True
            except (CdpError, OSError) as exc:
                self.log.warn(self._log_module, f"复活崩溃页面失败 [{self.role}]: {exc}")
                return False
            finally:
                try:
                    temp.close()
                except Exception:  # noqa: BLE001
                    pass

    def close(self) -> None:
        with self._state_lock:
            client = self._client
            self._client = None
            self._target_id = ""
        if client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass

    # ---------------- helpers ----------------

    def update_location(self, url: str | None = None, hash_str: str | None = None) -> None:
        changed: tuple[str, str] | None = None
        with self._state_lock:
            if url:
                self._current_url = url
                new_h = ("#" + url.split("#", 1)[1]) if "#" in url else ""
                if new_h != self._current_hash:
                    old_h = self._current_hash
                    self._current_hash = new_h
                    changed = (old_h, new_h)
            elif hash_str is not None and hash_str != self._current_hash:
                old_h = self._current_hash
                self._current_hash = hash_str
                if self._current_url:
                    base = self._current_url.split("#", 1)[0]
                    self._current_url = base + hash_str
                changed = (old_h, hash_str)
            listeners = list(self._hash_listeners) if changed else []

        if changed:
            old_h, new_h = changed
            self.log.debug(self._log_module, f"hash 变更: {old_h or '(empty)'} -> {new_h or '(empty)'}")
            for fn in listeners:
                try:
                    fn(old_h, new_h)
                except Exception:  # noqa: BLE001
                    pass

    def eval_json(self, expression: str, timeout: float = 4.0) -> dict:
        client = self.ensure_connected()
        raw = client.evaluate(expression, timeout=timeout)
        if not isinstance(raw, str):
            raise CdpError("Runtime.evaluate 返回空值（页面正在跳转或刷新）")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise CdpError(f"页面探测返回非 JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise CdpError("页面探测返回格式异常")
        return data

    def fetch_hash(self, timeout: float = 3.0) -> str:
        client = self.ensure_connected()
        val = client.evaluate("location.hash || ''", timeout=timeout)
        h = str(val or "")
        self.update_location(hash_str=h)
        return h

    def fetch_url(self, timeout: float = 3.0) -> str:
        client = self.ensure_connected()
        val = client.evaluate("location.href || ''", timeout=timeout)
        u = str(val or "")
        if u:
            self.update_location(url=u)
        return u

    # ---------------- CDP event relay ----------------

    def _on_cdp_event(self, msg: dict) -> None:
        method = msg.get("method", "")
        params = msg.get("params") or {}

        if method == "Inspector.targetCrashed":
            self.log.warn(self._log_module, f"检测到页面渲染进程崩溃 (Inspector.targetCrashed) [{self.role}]")
            self.mark_crashed("Inspector.targetCrashed")
        elif method == "Page.navigatedWithinDocument":
            url = params.get("url")
            if url:
                self.update_location(url=str(url))
        elif method == "Page.frameNavigated":
            frame = params.get("frame") or {}
            if not frame.get("parentId"):
                url = frame.get("url")
                if url:
                    u_str = str(url)
                    if not is_browser_error_url(u_str):
                        self.clear_crashed()
                    self.update_location(url=u_str)

        with self._state_lock:
            listeners = list(self._event_listeners)
        for fn in listeners:
            try:
                fn(msg)
            except Exception:  # noqa: BLE001
                pass
