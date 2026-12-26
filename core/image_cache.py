"""本地物品 & Boss 图片异步缓存引擎（纯 Python 标准库 + Win32 GDI+，零第三方依赖）。

核心能力：
  - 将 GBF 的物品图（.jpg，如 sp/assets/item/evolution/m/20004.jpg）和 Boss 头像（.png，如 sp/assets/enemy/s/101001.png）
    异步拉取并落盘到 data/img_cache/；
  - 在 Windows 上通过系统自带 gdiplus.dll 自动将 .jpg / .png 等比缩放转码为统一尺寸 .png，
    使 Tkinter 原生 tk.PhotoImage 可直接秒加载、零拉伸、无 Pillow 依赖；
  - 缓存永久复用（命中磁盘直接返回，不重复走网络）；失败项短时退避不卡死队列。
"""

from __future__ import annotations

import ctypes
import hashlib
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable

if sys.platform == "win32":
    from ctypes import wintypes
else:
    wintypes = None  # type: ignore[assignment]

from core.logger import LogBus

__all__ = [
    "ImageCache",
    "IMG_BASE",
    "item_img_url",
    "boss_img_url",
    "ability_img_url",
    "group_thumb_url",
    "quest_thumb_url",
    "convert_to_png_gdiplus",
]

IMG_BASE = "https://prd-game-a-granbluefantasy.akamaized.net/assets/img"


def ability_img_url(icon_id: str) -> str:
    clean = str(icon_id or "").strip()
    if not clean:
        return ""
    if clean.startswith("http://") or clean.startswith("https://"):
        return clean
    if clean.startswith("/sp/"):
        return f"{IMG_BASE}{clean}"
    if clean.startswith("sp/"):
        return f"{IMG_BASE}/{clean}"
    if not re.search(r"\.(?:png|jpg|jpeg|gif)$", clean, re.I):
        clean += ".png"
    return f"{IMG_BASE}/sp/ui/icon/ability/m/{clean}"


def item_img_url(img_id: str) -> str:
    clean = str(img_id or "").strip().lstrip("/")
    if not clean:
        return ""
    if clean.startswith("http://") or clean.startswith("https://"):
        return clean
    if clean.startswith("sp/assets/"):
        clean = clean[len("sp/assets/"):]
    if not re.search(r"\.(?:jpg|jpeg|png|gif)$", clean, re.I):
        clean += ".jpg"
    return f"{IMG_BASE}/sp/assets/{clean}"


def boss_img_url(boss_img_id: str) -> str:
    clean = str(boss_img_id or "").strip()
    if not clean:
        return ""
    if clean.startswith("http://") or clean.startswith("https://"):
        return clean
    if not re.search(r"\.(?:png|jpg|jpeg)$", clean, re.I):
        clean += ".png"
    return f"{IMG_BASE}/sp/assets/enemy/s/{clean}"


def group_thumb_url(thumb_id: str) -> str:
    clean = str(thumb_id or "").strip().lstrip("/")
    if not clean:
        return ""
    if clean.startswith("http://") or clean.startswith("https://"):
        return clean
    if clean.startswith("sp/"):
        return f"{IMG_BASE}/{clean}"
    if not re.search(r"\.(?:png|jpg|jpeg)$", clean, re.I):
        clean += ".png"
    return f"{IMG_BASE}/sp/lobby/room_index/thumb/{clean}"


def quest_thumb_url(thumb_id: str) -> str:
    clean = str(thumb_id or "").strip().lstrip("/")
    if not clean:
        return ""
    if clean.startswith("http://") or clean.startswith("https://"):
        return clean
    if clean.startswith("sp/"):
        return f"{IMG_BASE}/{clean}"
    if not re.search(r"\.(?:png|jpg|jpeg)$", clean, re.I):
        clean += ".png"
    return f"{IMG_BASE}/sp/quest/assets/lobby/{clean}"


# ---------------- Win32 GDI+ JPG/PNG -> Resized PNG 转换 ----------------

_GDI_LOCK = threading.Lock()
_GDI_TOKEN: ctypes.c_void_p | None = None
_GDIP = None

if sys.platform == "win32" and wintypes is not None:
    class _GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    class _GdiplusStartupInput(ctypes.Structure):
        _fields_ = [
            ("GdiplusVersion", wintypes.UINT),
            ("DebugEventCallback", ctypes.c_void_p),
            ("SuppressBackgroundThread", wintypes.BOOL),
            ("SuppressExternalCodecs", wintypes.BOOL),
        ]

    # Windows GDI+ 内置 PNG Encoder CLSID: {557CF406-1A04-11D3-9A73-0000F81EF32E}
    _PNG_ENCODER_CLSID = _GUID(
        0x557CF406, 0x1A04, 0x11D3, (ctypes.c_ubyte * 8)(0x9A, 0x73, 0x00, 0x00, 0xF8, 0x1E, 0xF3, 0x2E)
    )
else:
    _GUID = None  # type: ignore[assignment,misc]
    _GdiplusStartupInput = None  # type: ignore[assignment,misc]
    _PNG_ENCODER_CLSID = None

_PIXEL_FORMAT_32BPP_ARGB = 0x0026200A
_INTERP_HIGH_QUALITY_BICUBIC = 7


def _ensure_gdiplus():
    global _GDI_TOKEN, _GDIP
    if sys.platform != "win32":
        return None
    with _GDI_LOCK:
        if _GDIP is not None:
            return _GDIP
        try:
            gdip = ctypes.windll.gdiplus
            gdip.GdiplusStartup.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(_GdiplusStartupInput), ctypes.c_void_p]
            gdip.GdiplusStartup.restype = ctypes.c_int

            gdip.GdipLoadImageFromFile.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
            gdip.GdipLoadImageFromFile.restype = ctypes.c_int

            gdip.GdipGetImageWidth.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.UINT)]
            gdip.GdipGetImageWidth.restype = ctypes.c_int

            gdip.GdipGetImageHeight.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.UINT)]
            gdip.GdipGetImageHeight.restype = ctypes.c_int

            gdip.GdipCreateBitmapFromScan0.argtypes = [
                ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
            ]
            gdip.GdipCreateBitmapFromScan0.restype = ctypes.c_int

            gdip.GdipGetImageGraphicsContext.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
            gdip.GdipGetImageGraphicsContext.restype = ctypes.c_int

            gdip.GdipSetInterpolationMode.argtypes = [ctypes.c_void_p, ctypes.c_int]
            gdip.GdipSetInterpolationMode.restype = ctypes.c_int

            gdip.GdipDrawImageRectI.argtypes = [
                ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            ]
            gdip.GdipDrawImageRectI.restype = ctypes.c_int

            gdip.GdipSaveImageToFile.argtypes = [
                ctypes.c_void_p, wintypes.LPCWSTR, ctypes.POINTER(_GUID), ctypes.c_void_p,
            ]
            gdip.GdipSaveImageToFile.restype = ctypes.c_int

            gdip.GdipDeleteGraphics.argtypes = [ctypes.c_void_p]
            gdip.GdipDeleteGraphics.restype = ctypes.c_int

            gdip.GdipDisposeImage.argtypes = [ctypes.c_void_p]
            gdip.GdipDisposeImage.restype = ctypes.c_int

            token = ctypes.c_void_p()
            si = _GdiplusStartupInput(1, None, False, False)
            if gdip.GdiplusStartup(ctypes.byref(token), ctypes.byref(si), None) != 0:
                return None
            _GDI_TOKEN = token
            _GDIP = gdip
            return _GDIP
        except Exception:  # noqa: BLE001
            return None


def _convert_to_png_macos_sips(raw_bytes: bytes, dst_png: Path, *, max_w: int = 48, max_h: int = 48) -> bool:
    """macOS 零依赖图片转码与缩放（使用系统内置 /usr/bin/sips）。"""
    sips = "/usr/bin/sips"
    if not os.path.exists(sips):
        return False
    dst_png.parent.mkdir(parents=True, exist_ok=True)
    tmp_src = None
    tmp_dst = dst_png.with_suffix(".tmp.png")
    try:
        fd, tmp_name = tempfile.mkstemp(prefix="hitosi_img_", suffix=".bin")
        tmp_src = Path(tmp_name)
        try:
            os.write(fd, raw_bytes)
        finally:
            os.close(fd)
        max_dim = max(1, min(max_w, max_h) if max_w == max_h else max(max_w, max_h))
        res = subprocess.run(
            [sips, "-s", "format", "png", "-Z", str(max_dim), str(tmp_src), "--out", str(tmp_dst)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
        if res.returncode == 0 and tmp_dst.exists() and tmp_dst.stat().st_size > 0:
            os.replace(tmp_dst, dst_png)
            return True
        return False
    except Exception:  # noqa: BLE001
        return False
    finally:
        if tmp_src is not None:
            try:
                tmp_src.unlink(missing_ok=True)
            except OSError:
                pass
        try:
            if tmp_dst.exists():
                tmp_dst.unlink(missing_ok=True)
        except OSError:
            pass


def convert_to_png_gdiplus(raw_bytes: bytes, dst_png: Path, *, max_w: int = 48, max_h: int = 48) -> bool:
    """将任意 JPG/PNG/GIF/BMP 字节流等比缩放并转码为标准 PNG 文件（Windows GDI+ / macOS sips）。"""
    gdip = _ensure_gdiplus()
    if gdip is None:
        if sys.platform == "darwin":
            if _convert_to_png_macos_sips(raw_bytes, dst_png, max_w=max_w, max_h=max_h):
                return True
        # 非 Windows 兜底：若本身已是 PNG 则直接落盘
        if raw_bytes[:8] == b"\x89PNG\r\n\x1a\n":
            dst_png.parent.mkdir(parents=True, exist_ok=True)
            dst_png.write_bytes(raw_bytes)
            return True
        return False

    dst_png.parent.mkdir(parents=True, exist_ok=True)
    tmp_src = None
    tmp_dst = dst_png.with_suffix(".tmp.png")
    src_img = ctypes.c_void_p()
    dst_bmp = ctypes.c_void_p()
    gfx = ctypes.c_void_p()
    try:
        fd, tmp_name = tempfile.mkstemp(prefix="hitosi_img_", suffix=".bin")
        tmp_src = Path(tmp_name)
        try:
            os.write(fd, raw_bytes)
        finally:
            os.close(fd)

        if gdip.GdipLoadImageFromFile(str(tmp_src), ctypes.byref(src_img)) != 0 or not src_img.value:
            return False

        w_u = wintypes.UINT(0)
        h_u = wintypes.UINT(0)
        gdip.GdipGetImageWidth(src_img, ctypes.byref(w_u))
        gdip.GdipGetImageHeight(src_img, ctypes.byref(h_u))
        sw, sh = max(1, int(w_u.value)), max(1, int(h_u.value))

        # 等比缩放到 max_w x max_h 内（保持清晰且不拉伸）
        scale = min(max_w / sw, max_h / sh, 1.0)
        dw = max(1, int(round(sw * scale)))
        dh = max(1, int(round(sh * scale)))

        if gdip.GdipCreateBitmapFromScan0(dw, dh, 0, _PIXEL_FORMAT_32BPP_ARGB, None, ctypes.byref(dst_bmp)) != 0:
            return False
        if gdip.GdipGetImageGraphicsContext(dst_bmp, ctypes.byref(gfx)) != 0:
            return False
        gdip.GdipSetInterpolationMode(gfx, _INTERP_HIGH_QUALITY_BICUBIC)
        gdip.GdipDrawImageRectI(gfx, src_img, 0, 0, dw, dh)

        st = gdip.GdipSaveImageToFile(dst_bmp, str(tmp_dst), ctypes.byref(_PNG_ENCODER_CLSID), None)
        if st != 0 or not tmp_dst.exists():
            return False
        os.replace(tmp_dst, dst_png)
        return True
    except Exception:  # noqa: BLE001
        return False
    finally:
        if gfx.value:
            gdip.GdipDeleteGraphics(gfx)
        if dst_bmp.value:
            gdip.GdipDisposeImage(dst_bmp)
        if src_img.value:
            gdip.GdipDisposeImage(src_img)
        if tmp_src is not None:
            try:
                tmp_src.unlink(missing_ok=True)
            except OSError:
                pass
        try:
            tmp_dst.unlink(missing_ok=True)
        except OSError:
            pass


# ---------------- 异步磁盘缓存队列 ----------------

class ImageCache:
    """线程安全的本地图片缓存（支持物品图标 + Boss 头像，命中即返、未命中后台拉取并回调 UI）。"""

    RETRY_COOLDOWN_S = 180.0

    def __init__(self, cache_dir: str | Path, logger: LogBus | None = None, *, workers: int = 2) -> None:
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.log = logger

        self._lock = threading.Lock()
        self._pending: set[str] = set()
        self._failed_at: dict[str, float] = {}
        self._callbacks: dict[str, list[Callable[[Path], None]]] = {}
        self._fail_callbacks: dict[str, list[Callable[[], None]]] = {}
        self._queue: queue.Queue[tuple[str, str, Path, int, int] | None] = queue.Queue()
        self._running = True
        self._workers: list[threading.Thread] = []

        for idx in range(max(1, workers)):
            t = threading.Thread(target=self._worker_loop, name=f"img-cache-{idx}", daemon=True)
            t.start()
            self._workers.append(t)

    def stop(self) -> None:
        self._running = False
        for _ in self._workers:
            try:
                self._queue.put_nowait(None)
            except queue.Full:
                pass

    def _cache_path(self, prefix: str, key: str, w: int, h: int) -> Path:
        safe = re.sub(r"[^a-zA-Z0-9._-]", "_", key)
        if len(safe) > 72:
            safe = safe[:48] + "_" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]
        return self.cache_dir / f"{prefix}_{safe}_{w}x{h}.png"

    def get_item_png(
        self,
        img_id: str,
        *,
        size: tuple[int, int] = (48, 48),
        on_ready: Callable[[Path], None] | None = None,
    ) -> Path | None:
        url = item_img_url(img_id)
        if not url:
            return None
        return self._get_or_fetch("item", img_id, url, size[0], size[1], on_ready)

    def get_boss_png(
        self,
        boss_img_id: str,
        *,
        size: tuple[int, int] = (44, 44),
        on_ready: Callable[[Path], None] | None = None,
    ) -> Path | None:
        url = boss_img_url(boss_img_id)
        if not url:
            return None
        return self._get_or_fetch("boss", boss_img_id, url, size[0], size[1], on_ready)

    def get_ability_png(
        self,
        icon_id: str,
        *,
        size: tuple[int, int] = (36, 36),
        on_ready: Callable[[Path], None] | None = None,
    ) -> Path | None:
        url = ability_img_url(icon_id)
        if not url:
            return None
        return self._get_or_fetch("ability", icon_id, url, size[0], size[1], on_ready)

    def get_group_png(
        self,
        thumb_id: str,
        *,
        size: tuple[int, int] = (116, 40),
        on_ready: Callable[[Path], None] | None = None,
    ) -> Path | None:
        url = group_thumb_url(thumb_id)
        if not url:
            return None
        return self._get_or_fetch("group", thumb_id, url, size[0], size[1], on_ready)

    def get_quest_png(
        self,
        thumb_id: str,
        *,
        size: tuple[int, int] = (58, 41),
        on_ready: Callable[[Path], None] | None = None,
        on_fail: Callable[[], None] | None = None,
    ) -> Path | None:
        url = quest_thumb_url(thumb_id)
        if not url:
            if on_fail is not None:
                try:
                    on_fail()
                except Exception:  # noqa: BLE001
                    pass
            return None
        return self._get_or_fetch("quest", thumb_id, url, size[0], size[1], on_ready, on_fail=on_fail)

    def get_url_png(
        self,
        url: str,
        *,
        size: tuple[int, int] = (204, 62),
        on_ready: Callable[[Path], None] | None = None,
    ) -> Path | None:
        clean = str(url or "").strip()
        if not clean or not (clean.startswith("http://") or clean.startswith("https://")):
            return None
        digest = hashlib.sha1(clean.encode("utf-8")).hexdigest()[:16]
        return self._get_or_fetch("banner", digest, clean, size[0], size[1], on_ready)

    def _get_or_fetch(
        self,
        prefix: str,
        key: str,
        url: str,
        w: int,
        h: int,
        on_ready: Callable[[Path], None] | None,
        *,
        on_fail: Callable[[], None] | None = None,
    ) -> Path | None:
        dst = self._cache_path(prefix, key, w, h)
        if dst.exists() and dst.stat().st_size > 0:
            return dst

        token = f"{prefix}:{key}:{w}x{h}"
        now = time.monotonic()
        with self._lock:
            last_fail = self._failed_at.get(token)
            if last_fail is not None and (now - last_fail) < self.RETRY_COOLDOWN_S:
                failed_cached = True
            else:
                failed_cached = False
                if on_ready is not None:
                    self._callbacks.setdefault(token, []).append(on_ready)
                if on_fail is not None:
                    self._fail_callbacks.setdefault(token, []).append(on_fail)
                if token in self._pending:
                    return None
                self._pending.add(token)

        if failed_cached:
            if on_fail is not None:
                try:
                    on_fail()
                except Exception:  # noqa: BLE001
                    pass
            return None

        self._queue.put((token, url, dst, w, h))
        return None

    def _worker_loop(self) -> None:
        while self._running:
            try:
                job = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if job is None:
                break
            token, url, dst, w, h = job
            ok = self._download_and_convert(url, dst, w, h)
            with self._lock:
                self._pending.discard(token)
                cbs = self._callbacks.pop(token, [])
                fail_cbs = self._fail_callbacks.pop(token, [])
                if not ok:
                    self._failed_at[token] = time.monotonic()
            if ok and cbs:
                for cb in cbs:
                    try:
                        cb(dst)
                    except Exception:  # noqa: BLE001
                        pass
            elif (not ok) and fail_cbs:
                for fcb in fail_cbs:
                    try:
                        fcb()
                    except Exception:  # noqa: BLE001
                        pass

    def _download_and_convert(self, url: str, dst: Path, w: int, h: int) -> bool:
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/130.0.0.0"},
            )
            with urllib.request.urlopen(req, timeout=8.0) as resp:
                raw = resp.read()
            if not raw:
                return False
            return convert_to_png_gdiplus(raw, dst, max_w=w, max_h=h)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            if self.log is not None:
                self.log.debug("Farm", f"图片缓存拉取失败 ({url}): {exc}")
            return False
