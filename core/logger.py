"""统一日志总线 — 支持 Debug 开关、模块前缀、环形缓冲与 GUI 实时推送。"""

from __future__ import annotations

import collections
import datetime
import os
import queue
import re
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from core.version import APP_NAME, APP_SUBTITLE, __version__

__all__ = ["LogEntry", "LogBus"]

_DAILY_LOG_RE = re.compile(r"^(?P<prefix>.+_)(?P<date>\d{8})(?P<ext>\.log)$")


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
    DEFAULT_RETENTION_DAYS = 7        # 自动保留最近 7 天日志（0 表示不自动清理）

    def __init__(
        self,
        max_entries: int = 1500,
        console: bool = False,
        log_file: str | Path | None = None,
        retention_days: int = DEFAULT_RETENTION_DAYS,
    ) -> None:
        self._lock = threading.Lock()
        self._entries: collections.deque[LogEntry] = collections.deque(maxlen=max_entries)
        self._subscribers: list[queue.Queue[LogEntry]] = []
        self._debug_enabled = False
        self._console = console
        self.retention_days = max(0, int(retention_days))
        self.log_file: Path | None = Path(log_file) if log_file else None
        self._daily_prefix: str | None = None
        self._daily_ext: str = ".log"
        self._current_date: str | None = None
        if self.log_file is not None:
            m = _DAILY_LOG_RE.match(self.log_file.name)
            if m:
                self._daily_prefix = m.group("prefix")
                self._current_date = m.group("date")
                self._daily_ext = m.group("ext")
            try:
                self.log_file.parent.mkdir(parents=True, exist_ok=True)
                self.cleanup_old_logs()
                self._append_file_line(
                    f"========== {APP_NAME} ({APP_SUBTITLE}) v{__version__} 启动 {time.strftime('%Y-%m-%d %H:%M:%S')} =========="
                )
            except OSError:
                self.log_file = None

    def cleanup_old_logs(self, *, today: datetime.date | None = None) -> int:
        """按文件名日期清理超过 retention_days 的历史日志（含 .1 轮转文件）。"""
        if self.log_file is None or self._daily_prefix is None or self.retention_days <= 0:
            return 0
        ref_day = today or datetime.date.today()
        cutoff = ref_day - datetime.timedelta(days=self.retention_days)
        removed = 0
        try:
            log_dir = self.log_file.parent
            if not log_dir.exists():
                return 0
            pat = re.compile(
                rf"^{re.escape(self._daily_prefix)}(\d{{8}}){re.escape(self._daily_ext)}(?:\.1)?$"
            )
            for item in log_dir.iterdir():
                if not item.is_file():
                    continue
                m = pat.match(item.name)
                if not m:
                    continue
                try:
                    file_day = datetime.datetime.strptime(m.group(1), "%Y%m%d").date()
                except ValueError:
                    continue
                if file_day < cutoff:
                    try:
                        item.unlink()
                        removed += 1
                    except OSError:
                        pass
        except OSError:
            pass
        return removed

    def _maybe_rollover_date(self) -> None:
        """跨午夜运行自动切换到新日期的日志文件，并顺手清理过期旧日志。"""
        if self.log_file is None or self._daily_prefix is None:
            return
        today_str = time.strftime("%Y%m%d")
        if today_str != self._current_date:
            self._current_date = today_str
            self.log_file = self.log_file.parent / f"{self._daily_prefix}{today_str}{self._daily_ext}"
            self.cleanup_old_logs()

    def _append_file_line(self, line: str) -> None:
        if self.log_file is None:
            return
        try:
            self._maybe_rollover_date()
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
