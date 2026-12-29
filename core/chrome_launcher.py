"""Chrome CDP 调试实例自动探测与拉起辅助模块（零第三方依赖，仅标准库）。"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse

__all__ = [
    "DEFAULT_CHROME_START_URL",
    "DEFAULT_CHROME_DISK_CACHE_SIZE",
    "default_chrome_user_data_dir",
    "extract_cdp_port",
    "is_local_cdp_endpoint",
    "resolve_chrome_executable",
    "build_chrome_launch_command",
    "launch_chrome_process",
]

DEFAULT_CHROME_START_URL = "https://game.granbluefantasy.jp/"
DEFAULT_CHROME_DISK_CACHE_SIZE = 1024 * 1024 * 1024  # 1 GB 专属 HTTP 磁盘缓存上限


def default_chrome_user_data_dir() -> str:
    """默认独立 Chrome 用户数据目录（例如 C:\\Users\\<user>\\GBFAgent）。"""
    return str(Path.home() / "GBFAgent")


def extract_cdp_port(endpoint: str, default: int = 9222) -> int:
    """从 CDP 端点 URL 解析调试端口号，解析失败时回退默认值。"""
    raw = str(endpoint or "").strip()
    if not raw:
        return default
    if "://" not in raw:
        raw = "http://" + raw
    try:
        parsed = urlparse(raw)
        port = parsed.port
        if port is not None and 1 <= int(port) <= 65535:
            return int(port)
    except ValueError:
        pass
    return default


def is_local_cdp_endpoint(endpoint: str) -> bool:
    """仅当 CDP 端点指向本机回环地址时才允许自动拉起本地 Chrome。"""
    raw = str(endpoint or "").strip()
    if not raw:
        return True
    if "://" not in raw:
        raw = "http://" + raw
    try:
        host = (urlparse(raw).hostname or "").strip().lower()
    except ValueError:
        return False
    return host in ("", "127.0.0.1", "localhost", "::1")


def _clean_path_str(raw: str) -> str:
    s = str(raw or "").strip()
    if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] == "'" and s[-1] == "'")):
        s = s[1:-1].strip()
    if not s:
        return ""
    return os.path.expandvars(os.path.expanduser(s))


def resolve_chrome_executable(configured_path: str = "", *, platform: str | None = None) -> str | None:
    """定位可用的 Chrome 可执行文件路径；配置项非空时严格优先校验配置路径。"""
    plat = platform or sys.platform
    cleaned = _clean_path_str(configured_path)
    if cleaned:
        p = Path(cleaned)
        if p.is_file():
            return str(p)
        found = shutil.which(cleaned)
        if found:
            return found
        return None

    candidates: list[str] = []
    if plat == "win32":
        candidates.extend([
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        ])
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app:
            candidates.append(str(Path(local_app) / "Google" / "Chrome" / "Application" / "chrome.exe"))
        for cand in candidates:
            if Path(cand).is_file():
                return cand
        for cmd_name in ("chrome.exe", "chrome"):
            found = shutil.which(cmd_name)
            if found:
                return found
        return None

    if plat == "darwin":
        candidates.extend([
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            str(Path.home() / "Applications" / "Google Chrome.app" / "Contents" / "MacOS" / "Google Chrome"),
        ])
        for cand in candidates:
            if Path(cand).is_file():
                return cand
        return None

    for cmd_name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
        found = shutil.which(cmd_name)
        if found:
            return found
    return None


def build_chrome_launch_command(
    chrome_exe: str,
    *,
    port: int = 9222,
    user_data_dir: str = "",
    profile_dir: str = "Default",
    start_url: str = DEFAULT_CHROME_START_URL,
    disk_cache_size: int = DEFAULT_CHROME_DISK_CACHE_SIZE,
) -> list[str]:
    """构造与用户快捷方式一致的 Chrome 调试启动命令行。"""
    exe = _clean_path_str(chrome_exe)
    data_dir = _clean_path_str(user_data_dir) or default_chrome_user_data_dir()
    prof = str(profile_dir or "").strip() or "Default"
    url = str(start_url or "").strip() or DEFAULT_CHROME_START_URL

    cmd = [
        exe,
        f"--remote-debugging-port={int(port)}",
        f"--user-data-dir={data_dir}",
        f"--profile-directory={prof}",
    ]
    if int(disk_cache_size) > 0:
        cmd.append(f"--disk-cache-size={int(disk_cache_size)}")
    cmd.extend([
        "--no-first-run",
        "--no-default-browser-check",
        "--new-window",
        url,
    ])
    return cmd


def launch_chrome_process(cmd: list[str]) -> subprocess.Popen:
    """以脱离父进程的方式启动 Chrome，确保关闭 Hitosi CDP 不会连带关闭浏览器。"""
    popen_kw: dict[str, object] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if sys.platform == "win32":
        flags = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0)
        )
        if flags:
            popen_kw["creationflags"] = flags
    else:
        popen_kw["start_new_session"] = True
    return subprocess.Popen(cmd, **popen_kw)  # type: ignore[arg-type]
