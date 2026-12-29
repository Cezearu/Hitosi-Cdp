"""Telegram 通知（本地凭据文件热读取）、验证码截屏降级、PushDeer 并存及出货通知多通道单元测试。"""

from __future__ import annotations

import io
import json
import ssl
import sys
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.captcha import CaptchaGuard
from core.config import ConfigStore
from core.logger import LogBus
from core.network_bus import ApiJsonEvent
from core.notifier import RemoteNotifier, encode_multipart, load_telegram_credentials, redact_secret
from modules.farm_stats import FarmStatsModule


class _DummyResponse:
    def __init__(self, body: dict | str) -> None:
        raw = json.dumps(body) if isinstance(body, dict) else body
        self._data = raw.encode("utf-8")

    def read(self) -> bytes:
        return self._data

    def __enter__(self) -> "_DummyResponse":
        return self

    def __exit__(self, *_args) -> None:
        return None


class TelegramNotifyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.cfg = ConfigStore(self.tmp_dir / "config.json")
        self.log = LogBus(console=False)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_toml_secrets(
        self,
        path: Path | None = None,
        *,
        token: str = "999:FAKE_TOKEN_XYZ",
        owner_id: str | int = 424242,
        chat_id: str | None = None,
        proxy: str | None = None,
    ) -> Path:
        target = path or (self.tmp_dir / "secrets.toml")
        lines = ["[telegram]", f'bot_token = "{token}"']
        if chat_id is not None:
            lines.append(f'chat_id = "{chat_id}"')
        else:
            lines.append(f"owner_id = {owner_id}")
        if proxy:
            lines.append(f'proxy = "{proxy}"')
        target.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return target

    def test_multipart_and_redaction(self) -> None:
        body, ctype = encode_multipart(
            {"chat_id": "12345", "caption": "测试"},
            [("photo", "captcha.jpg", b"\xff\xd8\xffFAKEJPEG", "image/jpeg")],
        )
        self.assertTrue(ctype.startswith("multipart/form-data; boundary="))
        self.assertIn(b'name="chat_id"', body)
        self.assertIn(b"12345", body)
        self.assertIn(b'name="photo"; filename="captcha.jpg"', body)
        self.assertIn(b"\xff\xd8\xffFAKEJPEG", body)

        masked = redact_secret("https://api.telegram.org/bot123:SECRET_TOKEN/sendMessage failed", "123:SECRET_TOKEN")
        self.assertNotIn("SECRET_TOKEN", masked)
        self.assertIn("***", masked)

    def test_local_secrets_file_loading_and_status_masking(self) -> None:
        # 1. 未创建任何凭据文件时返回未找到
        notifier = RemoteNotifier(self.cfg, self.log)
        ok, desc = notifier.telegram_status_summary()
        self.assertFalse(ok)
        self.assertIn("未找到", desc)

        # 2. 兼容 VideoDL 格式的 secrets.toml（使用 owner_id 字段）
        self._write_toml_secrets(token="111:SECRET_ABC", owner_id=429421992, proxy="http://127.0.0.1:7890")
        creds = load_telegram_credentials(self.cfg)
        self.assertEqual(creds["token"], "111:SECRET_ABC")
        self.assertEqual(creds["chat_id"], "429421992")
        self.assertEqual(creds["proxy"], "http://127.0.0.1:7890")

        ok, desc = notifier.telegram_status_summary()
        self.assertTrue(ok)
        self.assertIn("secrets.toml", desc)
        self.assertIn("***1992", desc)
        self.assertNotIn("SECRET_ABC", desc)

        # 3. 显式指定 .json 凭据文件路径优先生效
        custom_json = self.tmp_dir / "custom_tg.json"
        custom_json.write_text(
            json.dumps({"bot_token": "222:JSON_TOKEN", "chat_id": "-100999888"}),
            encoding="utf-8",
        )
        self.cfg.set("tg_secrets_path", str(custom_json))
        creds2 = load_telegram_credentials(self.cfg)
        self.assertEqual(creds2["token"], "222:JSON_TOKEN")
        self.assertEqual(creds2["chat_id"], "-100999888")

    def test_telegram_send_photo_and_fallback_to_text(self) -> None:
        self._write_toml_secrets(token="999:FAKE_TOKEN_XYZ", owner_id=424242)
        self.cfg.set("tg_enabled", True)
        self.cfg.set("tg_proxy", "http://127.0.0.1:7890")
        notifier = RemoteNotifier(self.cfg, self.log)

        calls: list[tuple[str, str, bytes]] = []

        class _Opener:
            def open(self, req, timeout=10):
                calls.append((req.full_url, req.get_header("Content-type") or "", req.data or b""))
                if req.full_url.endswith("/sendPhoto"):
                    return _DummyResponse({"ok": True, "result": {"message_id": 1}})
                return _DummyResponse({"ok": True, "result": {"message_id": 2}})

        with patch("core.notifier._build_opener", return_value=_Opener()) as build_mock:
            ok, msg = notifier.send_telegram_sync(
                "[Hitosi-Loop]弹验证码啦！",
                photo=b"\xff\xd8\xffIMG",
                photo_filename="captcha.jpg",
                photo_mime="image/jpeg",
            )
            self.assertTrue(ok)
            self.assertIn("含截图", msg)
            build_mock.assert_called_once_with("http://127.0.0.1:7890")
            self.assertEqual(len(calls), 1)
            self.assertTrue(calls[0][0].endswith("/sendPhoto"))
            self.assertIn("multipart/form-data", calls[0][1])

        # sendPhoto 失败时自动降级为 sendMessage，且报错不泄漏 token
        calls.clear()

        class _FallbackOpener:
            def open(self, req, timeout=10):
                calls.append((req.full_url, req.get_header("Content-type") or "", req.data or b""))
                if req.full_url.endswith("/sendPhoto"):
                    raise urllib.error.HTTPError(
                        req.full_url,
                        400,
                        "Bad Request",
                        hdrs=None,  # type: ignore[arg-type]
                        fp=io.BytesIO(b'{"ok":false,"error_code":400,"description":"IMAGE_PROCESS_FAILED"}'),
                    )
                return _DummyResponse({"ok": True, "result": {"message_id": 3}})

        with patch("core.notifier._build_opener", return_value=_FallbackOpener()):
            ok, msg = notifier.send_telegram_sync(
                "[Hitosi-Loop]弹验证码啦！",
                photo=b"bad-image",
            )
            self.assertTrue(ok)
            self.assertIn("降级", msg)
            self.assertEqual(len(calls), 2)
            self.assertTrue(calls[0][0].endswith("/sendPhoto"))
            self.assertTrue(calls[1][0].endswith("/sendMessage"))
            payload = json.loads(calls[1][2].decode("utf-8"))
            self.assertEqual(payload["chat_id"], "424242")
            self.assertIn("弹验证码啦", payload["text"])

        # 检查历史日志不含明文 token
        for entry in self.log.snapshot():
            self.assertNotIn("FAKE_TOKEN_XYZ", entry.message)

    def test_pushdeer_and_telegram_coexist_independently(self) -> None:
        self._write_toml_secrets(token="888:TG_SECRET", chat_id="10001")
        self.cfg.set("pushdeer_enabled", True)
        self.cfg.set("pushdeer_key", "PDU_FAKE_KEY")
        self.cfg.set("tg_enabled", True)
        notifier = RemoteNotifier(self.cfg, self.log)

        class _TgOkOpener:
            def open(self, req, timeout=10):
                return _DummyResponse({"ok": True})

        # 模拟 PushDeer 失败、Telegram 成功 -> 整体仍成功且不互相阻塞
        with (
            patch("urllib.request.urlopen", side_effect=OSError("pushdeer timeout")),
            patch("core.notifier._build_opener", return_value=_TgOkOpener()),
        ):
            ok, summary = notifier.send_sync("[Hitosi] 双通道测试")
            self.assertTrue(ok)
            self.assertIn("PushDeer 推送失败", summary)
            self.assertIn("Telegram 推送成功", summary)
            self.assertNotIn("PDU_FAKE_KEY", summary)
            self.assertNotIn("TG_SECRET", summary)

    def test_captcha_guard_captures_screenshot_and_handles_capture_error(self) -> None:
        self.cfg.set("tg_enabled", True)
        self.cfg.set("tg_captcha_screenshot", True)

        done_evt = threading.Event()
        captured_calls: list[tuple[str, bytes | None]] = []

        def fake_push_sync(text, force=False, *, channels=None, photo=None, photo_filename="captcha.jpg", photo_mime="image/jpeg"):
            captured_calls.append((text, photo))
            done_evt.set()
            return True, "ok"

        guard = CaptchaGuard(
            self.cfg,
            self.log,
            screenshot_fn=lambda: (b"\xff\xd8\xffSHOT", "captcha.jpg", "image/jpeg"),
        )
        guard._push_sync = fake_push_sync  # type: ignore[method-assign]

        blocked = guard.update(
            url="https://game.granbluefantasy.jp/#quest/supporter/100",
            hash_str="#quest/supporter/100",
            captcha_visible=True,
            owner="Loop",
        )
        self.assertTrue(blocked)
        self.assertTrue(done_evt.wait(timeout=3.0))
        self.assertEqual(len(captured_calls), 1)
        self.assertIn("弹验证码啦", captured_calls[0][0])
        self.assertEqual(captured_calls[0][1], b"\xff\xd8\xffSHOT")

        # 截屏抛出异常时仍降级推送纯文本（photo=None）
        done_evt2 = threading.Event()
        captured_calls.clear()

        def failing_shot():
            raise RuntimeError("cdp busy")

        guard2 = CaptchaGuard(self.cfg, self.log, screenshot_fn=failing_shot)
        guard2._push_sync = lambda text, force=False, **kw: (captured_calls.append((text, kw.get("photo"))), done_evt2.set(), (True, "ok"))[2]  # type: ignore[method-assign]
        guard2.update(
            url="https://game.granbluefantasy.jp/#quest/supporter/101",
            hash_str="#quest/supporter/101",
            captcha_visible=True,
            owner="Autojoin",
        )
        self.assertTrue(done_evt2.wait(timeout=3.0))
        self.assertEqual(len(captured_calls), 1)
        self.assertIsNone(captured_calls[0][1])

    def test_farm_drop_notification_routes_telegram_and_pushdeer(self) -> None:
        guard = CaptchaGuard(self.cfg, self.log)
        push_mock = MagicMock()
        guard.push_async = push_mock  # type: ignore[method-assign]
        farm = FarmStatsModule(self.tmp_dir / "farm.json", self.cfg, self.log, guard)
        farm.add_watch_item(key="10_20004", img_id="item/evolution/m/20004", name="绯绯金")

        def make_ev(raid_id: str) -> ApiJsonEvent:
            return ApiJsonEvent(
                url=f"https://game.granbluefantasy.jp/resultmulti/content/index/{raid_id}",
                path=f"/resultmulti/content/index/{raid_id}",
                request_data=None,
                response_data={
                    "option": {
                        "result_data": {
                            "rewards": {
                                "reward_list": {
                                    "11": [{"type": "item/evolution", "id": 20004, "thumbnail_img": "20004", "name": "ヒヒイロカネ", "count": 1}]
                                }
                            }
                        }
                    }
                },
            )

        # 场景 1：仅启用 Telegram，关闭 PushDeer
        self.cfg.set("drop_notify_pushdeer_enabled", False)
        self.cfg.set("drop_notify_tg_enabled", True)
        self.cfg.set("tg_enabled", True)
        farm.on_api_json(make_ev("88001"))
        push_mock.assert_called_once()
        self.assertEqual(push_mock.call_args.kwargs.get("channels"), ("telegram",))

        # 场景 2：PushDeer + Telegram 同时开启 -> 单次调用包含双通道
        push_mock.reset_mock()
        self.cfg.set("drop_notify_pushdeer_enabled", True)
        farm.on_api_json(make_ev("88002"))
        push_mock.assert_called_once()
        self.assertEqual(push_mock.call_args.kwargs.get("channels"), ("pushdeer", "telegram"))

    def test_telegram_text_retries_on_transient_ssl_and_5xx(self) -> None:
        self._write_toml_secrets(token="777:RETRY_SECRET", chat_id="20002")
        self.cfg.set("tg_enabled", True)
        notifier = RemoteNotifier(self.cfg, self.log)

        # 1. 首次遭遇 SSL UNEXPECTED_EOF，第 2 次重试成功，日志不泄漏 token
        attempts = {"n": 0}

        class _FlakySslOpener:
            def open(self, req, timeout=10):
                attempts["n"] += 1
                if attempts["n"] == 1:
                    raise urllib.error.URLError(ssl.SSLEOFError(8, "EOF occurred in violation of protocol"))
                return _DummyResponse({"ok": True, "result": {"message_id": 10}})

        sleeps: list[float] = []
        with (
            patch("core.notifier._build_opener", return_value=_FlakySslOpener()),
            patch("core.notifier.time.sleep", side_effect=sleeps.append),
        ):
            ok, msg = notifier.send_telegram_sync("[Hitosi-出货] 26.12.27，大巴蓝箱出金，36蓝箱")
            self.assertTrue(ok)
            self.assertIn("Telegram 推送成功", msg)
            self.assertEqual(attempts["n"], 2)
            self.assertEqual(sleeps, [1.0])

        # 2. HTTP 502 / 429 也会重试，第 3 次成功
        attempts["n"] = 0
        sleeps.clear()

        class _Flaky5xxOpener:
            def open(self, req, timeout=10):
                attempts["n"] += 1
                if attempts["n"] == 1:
                    raise urllib.error.HTTPError(
                        req.full_url, 502, "Bad Gateway", hdrs=None, fp=io.BytesIO(b"Bad Gateway")  # type: ignore[arg-type]
                    )
                if attempts["n"] == 2:
                    raise urllib.error.HTTPError(
                        req.full_url, 429, "Too Many Requests", hdrs=None, fp=io.BytesIO(b'{"ok":false,"error_code":429,"description":"Too Many Requests"}')  # type: ignore[arg-type]
                    )
                return _DummyResponse({"ok": True})

        with (
            patch("core.notifier._build_opener", return_value=_Flaky5xxOpener()),
            patch("core.notifier.time.sleep", side_effect=sleeps.append),
        ):
            ok, msg = notifier.send_telegram_sync("[Hitosi-出货] 5xx恢复测试")
            self.assertTrue(ok)
            self.assertEqual(attempts["n"], 3)
            self.assertEqual(sleeps, [1.0, 2.0])

        # 3. 持续断流耗尽 3 次后返回失败
        attempts["n"] = 0
        sleeps.clear()

        class _AlwaysFailSslOpener:
            def open(self, req, timeout=10):
                attempts["n"] += 1
                raise urllib.error.URLError(ssl.SSLEOFError(8, "UNEXPECTED_EOF_WHILE_READING"))

        with (
            patch("core.notifier._build_opener", return_value=_AlwaysFailSslOpener()),
            patch("core.notifier.time.sleep", side_effect=sleeps.append),
        ):
            ok, msg = notifier.send_telegram_sync("[Hitosi-出货] 持续失败")
            self.assertFalse(ok)
            self.assertIn("Telegram 推送失败", msg)
            self.assertEqual(attempts["n"], 3)
            self.assertEqual(sleeps, [1.0, 2.0])

        # 4. 永久性 HTTP 401/403/400 不重试（仅请求 1 次）
        attempts["n"] = 0
        sleeps.clear()

        class _AuthFailOpener:
            def open(self, req, timeout=10):
                attempts["n"] += 1
                raise urllib.error.HTTPError(
                    req.full_url, 401, "Unauthorized", hdrs=None, fp=io.BytesIO(b'{"ok":false,"error_code":401,"description":"Unauthorized"}')  # type: ignore[arg-type]
                )

        with (
            patch("core.notifier._build_opener", return_value=_AuthFailOpener()),
            patch("core.notifier.time.sleep", side_effect=sleeps.append),
        ):
            ok, msg = notifier.send_telegram_sync("[Hitosi-出货] 鉴权错误")
            self.assertFalse(ok)
            self.assertEqual(attempts["n"], 1)
            self.assertEqual(sleeps, [])

        for entry in self.log.snapshot():
            self.assertNotIn("RETRY_SECRET", entry.message)

    def test_telegram_photo_retries_transient_ssl_before_fallback(self) -> None:
        self._write_toml_secrets(token="666:PHOTO_SECRET", chat_id="30003")
        self.cfg.set("tg_enabled", True)
        notifier = RemoteNotifier(self.cfg, self.log)

        calls: list[str] = []
        sleeps: list[float] = []

        class _FlakyPhotoOpener:
            def open(self, req, timeout=10):
                calls.append(req.full_url.rsplit("/", 1)[-1])
                if len(calls) == 1:
                    raise urllib.error.URLError(ssl.SSLEOFError(8, "UNEXPECTED_EOF_WHILE_READING"))
                return _DummyResponse({"ok": True})

        with (
            patch("core.notifier._build_opener", return_value=_FlakyPhotoOpener()),
            patch("core.notifier.time.sleep", side_effect=sleeps.append),
        ):
            ok, msg = notifier.send_telegram_sync("[Hitosi-Loop]弹验证码啦！", photo=b"\xff\xd8\xffIMG")
            self.assertTrue(ok)
            self.assertIn("含截图", msg)
            self.assertEqual(calls, ["sendPhoto", "sendPhoto"])
            self.assertEqual(sleeps, [1.0])

        # 图片连续 2 次瞬断后降级纯文本，且纯文本首次瞬断后重试成功
        calls.clear()
        sleeps.clear()

        class _PhotoFailThenFlakyTextOpener:
            def open(self, req, timeout=10):
                ep = req.full_url.rsplit("/", 1)[-1]
                calls.append(ep)
                if ep == "sendPhoto":
                    raise urllib.error.URLError(ssl.SSLEOFError(8, "UNEXPECTED_EOF_WHILE_READING"))
                if calls.count("sendMessage") == 1:
                    raise urllib.error.URLError(ssl.SSLEOFError(8, "UNEXPECTED_EOF_WHILE_READING"))
                return _DummyResponse({"ok": True})

        with (
            patch("core.notifier._build_opener", return_value=_PhotoFailThenFlakyTextOpener()),
            patch("core.notifier.time.sleep", side_effect=sleeps.append),
        ):
            ok, msg = notifier.send_telegram_sync("[Hitosi-Loop]弹验证码啦！", photo=b"\xff\xd8\xffIMG")
            self.assertTrue(ok)
            self.assertIn("降级", msg)
            self.assertEqual(calls, ["sendPhoto", "sendPhoto", "sendMessage", "sendMessage"])
            self.assertEqual(sleeps, [1.0, 1.0])

        for entry in self.log.snapshot():
            self.assertNotIn("PHOTO_SECRET", entry.message)


if __name__ == "__main__":
    unittest.main()
