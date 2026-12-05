"""统一日志总线 — 支持 Debug 开关、模块前缀、环形缓冲与 GUI 实时推送。"""

from __future__ import annotations

import collections
import os
import queue
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from core.version import APP_NAME, APP_SUBTITLE, __version__

__all__ = ["LogEntry", "LogBus"]


@dataclass(frozen=True)
class LogEntry:
    ts: str
    level: str   # INFO | WARN | ERROR | DEBUG
    module: str  # Core | SuperKey | Network | Nav | Captcha | Loop | AutoJoin | Farm
    message: str

    def format(self) -> str:
        if self.level == "INFO":
            return f"[{self.ts}][{self.module}] {self.message}"
        return f"[{self.ts}][{self.level}][{self.module}] {self.message}"


class LogBus:
    MAX_FILE_BYTES = 5 * 1024 * 1024  # 5 MB 单文件上限，超出自动轮转 .1

    def __init__(
        self,
        max_entries: int = 1500,
        console: bool = False,
        log_file: str | Path | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._entries: collections.deque[LogEntry] = collections.deque(maxlen=max_entries)
        self._subscribers: list[queue.Queue[LogEntry]] = []
        self._debug_enabled = False
        self._console = console
        self.log_file: Path | None = Path(log_file) if log_file else None
        if self.log_file is not None:
            try:
                self.log_file.parent.mkdir(parents=True, exist_ok=True)
                self._append_file_line(
                    f"========== {APP_NAME} ({APP_SUBTITLE}) v{__version__} 启动 {time.strftime('%Y-%m-%d %H:%M:%S')} =========="
                )
            except OSError:
                self.log_file = None

    def _append_file_line(self, line: str) -> None:
        if self.log_file is None:
            return
        try:
            if self.log_file.exists() and self.log_file.stat().st_size >= self.MAX_FILE_BYTES:
                backup = self.log_file.with_suffix(self.log_file.suffix + ".1")
                try:
                    os.replace(self.log_file, backup)
                except OSError:
                    pass
            with self.log_file.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass

    @property
    def debug_enabled(self) -> bool:
        return self._debug_enabled

    @debug_enabled.setter
    def debug_enabled(self, value: bool) -> None:
        self._debug_enabled = bool(value)

    def subscribe(self) -> queue.Queue[LogEntry]:
        q: queue.Queue[LogEntry] = queue.Queue()
        with self._lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue[LogEntry]) -> None:
        with self._lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    def snapshot(self) -> list[LogEntry]:
        with self._lock:
            return list(self._entries)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def emit(self, module: str, message: str, level: str = "INFO") -> None:
        level = level.upper()
        if level == "DEBUG" and not self._debug_enabled:
            return
        now_t = time.time()
        ts = time.strftime("%H:%M:%S", time.localtime(now_t)) + f".{int(now_t * 1000) % 1000:03d}"
        entry = LogEntry(ts=ts, level=level, module=module, message=message)
        with self._lock:
            self._entries.append(entry)
            subs = list(self._subscribers)
            if self.log_file is not None:
                self._append_file_line(entry.format())
        for q in subs:
            try:
                q.put_nowait(entry)
            except queue.Full:
                pass
        if self._console:
            try:
                print(entry.format(), flush=True)
            except Exception:  # noqa: BLE001
                pass

    def info(self, module: str, message: str) -> None:
        self.emit(module, message, "INFO")

    def warn(self, module: str, message: str) -> None:
        self.emit(module, message, "WARN")

    def error(self, module: str, message: str) -> None:
        self.emit(module, message, "ERROR")

    def debug(self, module: str, message: str) -> None:
        self.emit(module, message, "DEBUG")
