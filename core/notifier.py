"""远程通知通道（PushDeer + Telegram Bot 单向推送，纯标准库零依赖）。

设计要点：
  1. 严格零第三方依赖，仅使用 urllib.request / json / uuid；
  2. PushDeer 与 Telegram 可独立启用或同时并存，单个通道异常互不影响；
  3. Telegram 支持可选代理（如 http://127.0.0.1:7890，留空走系统代理/TUN）；
  4. Telegram 支持纯文本（sendMessage）与附带图片（sendPhoto multipart/form-data），
     遇 TLS/网络瞬断（如 SSL UNEXPECTED_EOF）或 429/5xx 自动短退避重试，
     图片发送失败时自动降级为纯文本推送，确保告警不丢失；
  5. 所有日志与返回消息均自动对 Bot Token / PushDeer Key 脱敏。
"""

from __future__ import annotations

import http.client
import json
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Iterable

try:
    import tomllib
except ImportError:  # pragma: no cover - Python < 3.11 兜底
    tomllib = None  # type: ignore[assignment]

from .config import ConfigStore
from .logger import LogBus

__all__ = ["RemoteNotifier", "encode_multipart", "load_telegram_credentials", "redact_secret"]


def redact_secret(text: str, *secrets: str) -> str:
    """将日志或报错字符串中的敏感凭据替换为 ***。"""
    out = str(text or "")
    for sec in secrets:
        s = str(sec or "").strip()
        if s:
            out = out.replace(s, "***")
    return out


def encode_multipart(
    fields: dict[str, str],
    files: list[tuple[str, str, bytes, str]],
) -> tuple[bytes, str]:
    """纯标准库构造 multipart/form-data 请求体，返回 (body_bytes, content_type)。"""
    boundary = f"----HitosiCdpBoundary{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    b_boundary = boundary.encode("ascii")

    for name, value in fields.items():
        chunks.append(b"--" + b_boundary + b"\r\n")
        chunks.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8"))
        chunks.append(str(value).encode("utf-8") + b"\r\n")

    for field_name, filename, data, content_type in files:
        safe_filename = str(filename or "image.jpg").replace('"', "_")
        chunks.append(b"--" + b_boundary + b"\r\n")
        chunks.append(
            f'Content-Disposition: form-data; name="{field_name}"; filename="{safe_filename}"\r\n'.encode("utf-8")
        )
        chunks.append(f"Content-Type: {content_type}\r\n\r\n".encode("utf-8"))
        chunks.append(data + b"\r\n")

    chunks.append(b"--" + b_boundary + b"--\r\n")
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def _build_opener(proxy_url: str) -> urllib.request.OpenerDirector:
    proxy = str(proxy_url or "").strip()
    if proxy:
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy})
        )
    return urllib.request.build_opener()


_RETRYABLE_HTTP_CODES = frozenset({408, 429, 500, 502, 503, 504})


def _is_retryable_tg_error(exc: Exception) -> bool:
    """判断 Telegram 请求异常是否属于可重试的瞬态网络/服务端故障。"""
    if isinstance(exc, urllib.error.HTTPError):
        return int(getattr(exc, "code", 0) or 0) in _RETRYABLE_HTTP_CODES
    return isinstance(
        exc,
        (
            urllib.error.URLError,
            ssl.SSLError,
            http.client.HTTPException,
            TimeoutError,
            ConnectionError,
            OSError,
        ),
    )


def _extract_tg_error(raw: str) -> str:
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict) and obj.get("description"):
            code = obj.get("error_code")
            desc = str(obj["description"])
            return f"HTTP {code}: {desc}" if code else desc
    except Exception:  # noqa: BLE001
        pass
    return raw[:180]


def _parse_secrets_file(path: Path) -> dict:
    raw = path.read_text(encoding="utf-8-sig")
    if path.suffix.lower() == ".json":
        obj = json.loads(raw)
    else:
        if tomllib is None:
            raise RuntimeError("当前 Python 版本不支持 tomllib，请使用 Python 3.11+ 或改用 .json 凭据文件")
        obj = tomllib.loads(raw)
    if not isinstance(obj, dict):
        return {}
    return obj


def _candidate_secret_paths(config: ConfigStore) -> list[Path]:
    """按优先级返回 Telegram 凭据候选路径（绝不自动落盘复制敏感值）。"""
    explicit = str(config.get("tg_secrets_path", "") or "").strip()
    if explicit:
        p = Path(explicit)
        if not p.is_absolute():
            # 相对路径优先相对项目根目录（config.path 通常在 <project>/data/config.json）
            p = config.path.parent.parent / p
        return [p]

    data_dir = config.path.parent
    project_dir = data_dir.parent
    cands = [
        data_dir / "secrets.toml",
        data_dir / "telegram.toml",
        data_dir / "telegram.json",
    ]
    # 兼容直接复用上级工作区（如 VideoDL）的 secrets.toml（仅当位于实际项目目录而非临时单测目录）
    if data_dir.name.lower() == "data":
        for ancestor in (project_dir, project_dir.parent, project_dir.parent.parent):
            cand = ancestor / "secrets.toml"
            if cand not in cands:
                cands.append(cand)
    return cands


def load_telegram_credentials(config: ConfigStore) -> dict[str, str]:
    """从本地凭据文件热读取 Telegram Bot Token / Chat ID（兼容 VideoDL secrets.toml）。

    返回字典字段：
      - token: Bot Token（空串表示未找到）
      - chat_id: 目标 Chat ID（优先 chat_id，缺省回退 owner_id）
      - proxy: 文件内可选代理（供全局 tg_proxy 为空时兜底）
      - source: 命中的凭据文件路径（或空串）
      - error: 解析失败时的错误提示（无敏感信息）
    """
    candidates = _candidate_secret_paths(config)
    for path in candidates:
        if not path.is_file():
            continue
        try:
            doc = _parse_secrets_file(path)
        except Exception as exc:  # noqa: BLE001
            return {
                "token": "",
                "chat_id": "",
                "proxy": "",
                "source": str(path),
                "error": f"解析凭据文件失败 ({path.name}): {exc}",
            }
        section = doc.get("telegram") if isinstance(doc.get("telegram"), dict) else doc
        token = str(section.get("bot_token") or section.get("token") or "").strip()
        chat_raw = section.get("chat_id")
        if chat_raw is None or str(chat_raw).strip() == "":
            chat_raw = section.get("owner_id")
        chat_id = str(chat_raw).strip() if chat_raw is not None else ""
        proxy = str(section.get("proxy") or "").strip()
        return {
            "token": token,
            "chat_id": chat_id,
            "proxy": proxy,
            "source": str(path),
            "error": "",
        }
    return {"token": "", "chat_id": "", "proxy": "", "source": "", "error": ""}


class RemoteNotifier:
    """统一远程通知分发器（PushDeer + Telegram）。"""

    TG_TEXT_RETRY_DELAYS: tuple[float, ...] = (1.0, 2.0)
    TG_PHOTO_RETRY_DELAYS: tuple[float, ...] = (1.0,)

    def __init__(self, config: ConfigStore, logger: LogBus) -> None:
        self.config = config
        self.log = logger

    def send_pushdeer_sync(self, text: str, *, force: bool = False) -> tuple[bool, str]:
        enabled = bool(self.config.get("pushdeer_enabled", False))
        key = str(self.config.get("pushdeer_key", "") or "").strip()

        if not force and not enabled:
            self.log.debug("Notify", "PushDeer 开关未开启，跳过推送")
            return False, "PushDeer 开关未开启"
        if not key:
            msg = "PushDeer Key 为空，跳过推送"
            self.log.warn("Notify", msg)
            return False, msg

        url = (
            "https://api2.pushdeer.com/message/push?"
            f"pushkey={urllib.parse.quote(key)}&text={urllib.parse.quote(text)}"
        )
        try:
            with urllib.request.urlopen(url, timeout=8) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
            if isinstance(data, dict) and data.get("code") == 0:
                self.log.info("Notify", f"PushDeer 推送成功: {text}")
                return True, "PushDeer 推送成功"
            msg = redact_secret(f"PushDeer 返回异常: {raw[:160]}", key)
            self.log.warn("Notify", msg)
            return False, msg
        except Exception as exc:  # noqa: BLE001
            msg = redact_secret(f"PushDeer 推送失败: {exc}", key)
            self.log.error("Notify", msg)
            return False, msg

    def _tg_post_message(
        self,
        opener: urllib.request.OpenerDirector,
        token: str,
        chat_id: str,
        text: str,
        timeout: float = 10.0,
        retry_delays: Iterable[float] | None = None,
    ) -> tuple[bool, str]:
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        payload = json.dumps(
            {
                "chat_id": chat_id,
                "text": text,
                "disable_web_page_preview": True,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        delays = tuple(self.TG_TEXT_RETRY_DELAYS if retry_delays is None else retry_delays)
        total_attempts = 1 + len(delays)

        for attempt in range(1, total_attempts + 1):
            req = urllib.request.Request(
                url,
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with opener.open(req, timeout=timeout) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                data = json.loads(raw or "{}")
                if isinstance(data, dict) and data.get("ok") is True:
                    if attempt > 1:
                        return True, f"Telegram 推送成功（第 {attempt} 次重试恢复）"
                    return True, "Telegram 推送成功"
                return False, redact_secret(f"Telegram 返回异常: {_extract_tg_error(raw)}", token)
            except urllib.error.HTTPError as exc:
                body = ""
                try:
                    body = exc.read().decode("utf-8", errors="replace")
                except Exception:  # noqa: BLE001
                    pass
                finally:
                    try:
                        exc.close()
                    except Exception:  # noqa: BLE001
                        pass
                detail = _extract_tg_error(body) if body else str(exc)
                err_msg = redact_secret(f"Telegram 推送失败: {detail}", token)
                if attempt < total_attempts and _is_retryable_tg_error(exc):
                    delay = max(0.0, float(delays[attempt - 1]))
                    self.log.warn("Notify", f"{err_msg}，{delay:.1f}s 后重试（{attempt}/{total_attempts}）")
                    if delay > 0:
                        time.sleep(delay)
                    continue
                return False, err_msg
            except Exception as exc:  # noqa: BLE001
                err_msg = redact_secret(f"Telegram 推送失败: {exc}", token)
                if attempt < total_attempts and _is_retryable_tg_error(exc):
                    delay = max(0.0, float(delays[attempt - 1]))
                    self.log.warn("Notify", f"{err_msg}，{delay:.1f}s 后重试（{attempt}/{total_attempts}）")
                    if delay > 0:
                        time.sleep(delay)
                    continue
                return False, err_msg
        return False, "Telegram 推送失败"

    def _tg_post_photo(
        self,
        opener: urllib.request.OpenerDirector,
        token: str,
        chat_id: str,
        caption: str,
        photo: bytes,
        filename: str = "captcha.jpg",
        mime: str = "image/jpeg",
        timeout: float = 15.0,
        retry_delays: Iterable[float] | None = None,
    ) -> tuple[bool, str]:
        url = f"https://api.telegram.org/bot{token}/sendPhoto"
        body, content_type = encode_multipart(
            fields={
                "chat_id": chat_id,
                "caption": caption[:1024],
            },
            files=[("photo", filename, photo, mime)],
        )
        delays = tuple(self.TG_PHOTO_RETRY_DELAYS if retry_delays is None else retry_delays)
        total_attempts = 1 + len(delays)

        for attempt in range(1, total_attempts + 1):
            req = urllib.request.Request(
                url,
                data=body,
                headers={"Content-Type": content_type},
                method="POST",
            )
            try:
                with opener.open(req, timeout=timeout) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                data = json.loads(raw or "{}")
                if isinstance(data, dict) and data.get("ok") is True:
                    if attempt > 1:
                        return True, f"Telegram 推送成功（含截图，第 {attempt} 次重试恢复）"
                    return True, "Telegram 推送成功（含截图）"
                return False, redact_secret(f"Telegram 图片推送异常: {_extract_tg_error(raw)}", token)
            except urllib.error.HTTPError as exc:
                body_text = ""
                try:
                    body_text = exc.read().decode("utf-8", errors="replace")
                except Exception:  # noqa: BLE001
                    pass
                finally:
                    try:
                        exc.close()
                    except Exception:  # noqa: BLE001
                        pass
                detail = _extract_tg_error(body_text) if body_text else str(exc)
                err_msg = redact_secret(f"Telegram 图片推送失败: {detail}", token)
                if attempt < total_attempts and _is_retryable_tg_error(exc):
                    delay = max(0.0, float(delays[attempt - 1]))
                    self.log.warn("Notify", f"{err_msg}，{delay:.1f}s 后重试（{attempt}/{total_attempts}）")
                    if delay > 0:
                        time.sleep(delay)
                    continue
                return False, err_msg
            except Exception as exc:  # noqa: BLE001
                err_msg = redact_secret(f"Telegram 图片推送失败: {exc}", token)
                if attempt < total_attempts and _is_retryable_tg_error(exc):
                    delay = max(0.0, float(delays[attempt - 1]))
                    self.log.warn("Notify", f"{err_msg}，{delay:.1f}s 后重试（{attempt}/{total_attempts}）")
                    if delay > 0:
                        time.sleep(delay)
                    continue
                return False, err_msg
        return False, "Telegram 图片推送失败"

    def telegram_status_summary(self) -> tuple[bool, str]:
        """返回用于 UI 展示的脱敏凭据状态（绝不包含明文 Token）。"""
        creds = load_telegram_credentials(self.config)
        if creds["error"]:
            return False, creds["error"]
        if not creds["source"]:
            return False, "未找到凭据文件（请放置 data/secrets.toml 或填写凭据文件路径）"
        src_name = Path(creds["source"]).name
        parent_name = Path(creds["source"]).parent.name
        loc = f"{parent_name}/{src_name}" if parent_name else src_name
        if not creds["token"] or not creds["chat_id"]:
            return False, f"凭据文件缺少 bot_token 或 chat_id/owner_id（{loc}）"
        cid = creds["chat_id"]
        masked_cid = f"***{cid[-4:]}" if len(cid) > 4 else "***"
        return True, f"已从本地文件加载（{loc} · chat={masked_cid}）"

    def send_telegram_sync(
        self,
        text: str,
        *,
        force: bool = False,
        photo: bytes | None = None,
        photo_filename: str = "captcha.jpg",
        photo_mime: str = "image/jpeg",
    ) -> tuple[bool, str]:
        enabled = bool(self.config.get("tg_enabled", False))
        if not force and not enabled:
            self.log.debug("Notify", "Telegram 开关未开启，跳过推送")
            return False, "Telegram 开关未开启"

        creds = load_telegram_credentials(self.config)
        if creds["error"]:
            self.log.error("Notify", creds["error"])
            return False, creds["error"]
        token = creds["token"]
        chat_id = creds["chat_id"]
        proxy = str(self.config.get("tg_proxy", "") or "").strip() or creds["proxy"]

        if not token or not chat_id:
            if creds["source"]:
                msg = f"本地凭据文件（{Path(creds['source']).name}）缺少 bot_token 或 chat_id/owner_id，跳过推送"
            else:
                msg = "未找到 Telegram 本地凭据文件（data/secrets.toml 或工作区 secrets.toml），跳过推送"
            self.log.warn("Notify", msg)
            return False, msg

        opener = _build_opener(proxy)

        if photo:
            ok, msg = self._tg_post_photo(
                opener, token, chat_id, text, photo, filename=photo_filename, mime=photo_mime
            )
            if ok:
                self.log.info("Notify", f"Telegram 推送成功（含截图）: {text}")
                return True, msg
            self.log.warn("Notify", f"{msg}，自动降级为纯文本推送")
            fb_ok, fb_msg = self._tg_post_message(opener, token, chat_id, text)
            if fb_ok:
                self.log.info("Notify", f"Telegram 降级纯文本推送成功: {text}")
                return True, "Telegram 图片失败，已降级纯文本推送"
            self.log.error("Notify", fb_msg)
            return False, fb_msg

        ok, msg = self._tg_post_message(opener, token, chat_id, text)
        if ok:
            self.log.info("Notify", f"Telegram 推送成功: {text}")
        else:
            self.log.error("Notify", msg)
        return ok, msg

    def send_sync(
        self,
        text: str,
        *,
        force: bool = False,
        channels: Iterable[str] | None = None,
        photo: bytes | None = None,
        photo_filename: str = "captcha.jpg",
        photo_mime: str = "image/jpeg",
    ) -> tuple[bool, str]:
        target_channels = tuple(channels) if channels is not None else ("pushdeer", "telegram")
        results: list[tuple[bool, str]] = []
        for ch in target_channels:
            if ch == "pushdeer":
                results.append(self.send_pushdeer_sync(text, force=force))
            elif ch == "telegram":
                results.append(
                    self.send_telegram_sync(
                        text,
                        force=force,
                        photo=photo,
                        photo_filename=photo_filename,
                        photo_mime=photo_mime,
                    )
                )

        if not results:
            return False, "未指定任何通知通道"
        any_ok = any(ok for ok, _ in results)
        summary = "；".join(msg for _, msg in results if msg)
        return any_ok, summary
