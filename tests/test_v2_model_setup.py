from __future__ import annotations

import io
import json
import os
import stat
import sys
import unittest
import urllib.error
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import app
import model_intent_adapter as adapter


class _MemorySocket:
    def __init__(self, request_bytes: bytes):
        self._reader = io.BytesIO(request_bytes)
        self._writer = io.BytesIO()

    def makefile(self, mode, *args, **kwargs):
        return self._reader if "r" in mode else self._writer

    def sendall(self, data: bytes):
        self._writer.write(data)

    def close(self):
        pass

    def response(self) -> tuple[int, dict]:
        raw = self._writer.getvalue().decode("utf-8")
        head, _, body = raw.partition("\r\n\r\n")
        status = int(head.splitlines()[0].split()[1])
        return status, json.loads(body)


def _http_request(method: str, path: str, payload: dict | None = None, *, headers: dict | None = None) -> tuple[int, dict]:
    body = b"" if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    merged = {"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"}
    if payload is not None:
        merged["Content-Type"] = "application/json"
        merged["Content-Length"] = str(len(body))
    if headers:
        merged.update(headers)
    lines = [f"{method} {path} HTTP/1.1", *(f"{k}: {v}" for k, v in merged.items()), "", ""]
    sock = _MemorySocket("\r\n".join(lines).encode("utf-8") + body)
    app.Handler(sock, ("127.0.0.1", 50000), None)
    return sock.response()


class TestModelOnboardingAndCleanRelease(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.tmp = Path(stack.enter_context(TemporaryDirectory()))
        self.config_path = self.tmp / "model_provider.json"
        self.example_path = ROOT / "data" / "platform" / "model_provider.example.json"
        self.dotenv_path = self.tmp / ".env"
        stack.enter_context(patch.object(adapter, "CONFIG_PATH", self.config_path))
        stack.enter_context(patch.object(adapter, "EXAMPLE_CONFIG_PATH", self.example_path))
        stack.enter_context(patch.object(adapter, "DOTENV_PATH", self.dotenv_path))
        stack.enter_context(patch.dict(os.environ, {}, clear=False))
        os.environ.pop("AI_QUERY_LAB_API_KEY", None)

    def test_unconfigured_status_never_exposes_placeholder_model(self):
        status_code, data = _http_request("GET", "/api/model-status")
        self.assertEqual(status_code, 200)
        self.assertFalse(data["configured_file"])
        self.assertFalse(data["api_key_ready"])
        self.assertFalse(data["ready"])
        self.assertEqual(data["model"], "")
        self.assertEqual(data["base_url"], "")
        self.assertEqual(data["api_key_masked"], "")
        self.assertGreaterEqual(len(data["presets"]), 5)
        self.assertNotIn("your-cheap-model", json.dumps(data, ensure_ascii=False))

    def test_model_config_requires_local_write_guard(self):
        payload = {"base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat", "api_key": "sk-test-123456789"}
        status_no_header, _ = _http_request("POST", "/api/model-config", payload)
        self.assertEqual(status_no_header, 403)
        status_bad_origin, _ = _http_request(
            "POST", "/api/model-config", payload,
            headers={"X-Lab-Request": "1", "Origin": "https://evil.example"},
        )
        self.assertEqual(status_bad_origin, 403)
        status_test_no_header, _ = _http_request("POST", "/api/model-config/test", payload)
        self.assertEqual(status_test_no_header, 403)

    def test_save_model_config_writes_private_files_preserves_env_and_masks_key(self):
        self.dotenv_path.write_text("# 保留注释\nOTHER_FLAG=keep_me\n", encoding="utf-8")
        secret = "sk-demo-key-987654321"
        code, data = _http_request(
            "POST", "/api/model-config",
            {"provider": "deepseek", "base_url": "https://api.deepseek.com/v1/", "model": "deepseek-chat",
             "api_key": secret, "timeout_seconds": 60},
            headers={"X-Lab-Request": "1"},
        )
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])
        self.assertTrue(data["ready"])
        self.assertEqual(data["model"], "deepseek-chat")
        self.assertEqual(data["base_url"], "https://api.deepseek.com/v1")
        self.assertEqual(data["timeout_seconds"], 60)
        self.assertEqual(data["api_key_masked"], "sk-****4321")
        self.assertNotIn(secret, json.dumps(data, ensure_ascii=False))

        saved_env = self.dotenv_path.read_text(encoding="utf-8")
        self.assertIn("# 保留注释", saved_env)
        self.assertIn("OTHER_FLAG=keep_me", saved_env)
        self.assertIn(f"AI_QUERY_LAB_API_KEY={secret}", saved_env)
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(self.dotenv_path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(self.config_path.stat().st_mode), 0o600)

        # 修改模型名但留空 API Key 时保留既有密钥，不强制重填。
        code2, data2 = _http_request(
            "POST", "/api/model-config",
            {"provider": "dashscope", "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
             "model": "qwen-plus", "api_key": ""},
            headers={"X-Lab-Request": "1"},
        )
        self.assertEqual(code2, 200)
        self.assertTrue(data2["ready"])
        self.assertEqual(data2["model"], "qwen-plus")
        self.assertEqual(data2["api_key_masked"], "sk-****4321")

    def test_save_rejects_placeholder_and_malformed_inputs(self):
        for bad in (
            {"base_url": "https://api.deepseek.com/v1", "model": "your-cheap-model", "api_key": "sk-123456789"},
            {"base_url": "ftp://api.deepseek.com/v1", "model": "deepseek-chat", "api_key": "sk-123456789"},
            {"base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat", "api_key": ""},
            {"base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat", "api_key": "sk-bad\nkey"},
        ):
            with self.subTest(bad=bad):
                code, data = _http_request("POST", "/api/model-config", bad, headers={"X-Lab-Request": "1"})
                self.assertEqual(code, 400)
                self.assertFalse(data["ok"])

    def test_connection_probe_success_and_diagnostics(self):
        payload = {"base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat", "api_key": "sk-secret-value-0001"}
        ok_body = io.BytesIO(json.dumps({"model": "deepseek-chat", "choices": [{"message": {"content": "OK"}}]}).encode())
        with patch.object(adapter.urllib.request, "urlopen", return_value=ok_body):
            code, data = _http_request("POST", "/api/model-config/test", payload, headers={"X-Lab-Request": "1"})
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])
        self.assertIn("连接成功", data["message"])
        self.assertNotIn("sk-secret-value-0001", json.dumps(data, ensure_ascii=False))

        for http_code, expected_text in ((401, "认证失败"), (404, "不存在"), (429, "限流")):
            with self.subTest(http_code=http_code):
                err = urllib.error.HTTPError("https://api.deepseek.com/v1/chat/completions", http_code, "err", {}, None)
                with patch.object(adapter.urllib.request, "urlopen", side_effect=err):
                    code, data = _http_request("POST", "/api/model-config/test", payload, headers={"X-Lab-Request": "1"})
                self.assertEqual(code, 400)
                self.assertFalse(data["ok"])
                self.assertIn(expected_text, data["message"])
                self.assertNotIn("sk-secret-value-0001", json.dumps(data, ensure_ascii=False))

    def test_release_hygiene_removes_placeholder_and_interview_content(self):
        html = (ROOT / "src" / "web" / "index.html").read_text(encoding="utf-8")
        example = (ROOT / "data" / "platform" / "model_provider.example.json").read_text(encoding="utf-8")
        overview_tool = (ROOT / "tools" / "update_eval_overview.py").read_text(encoding="utf-8")
        roadmap = (ROOT / "docs" / "roadmap.md").read_text(encoding="utf-8")

        self.assertNotIn("your-cheap-model", html)
        self.assertNotIn("your-cheap-model", example)
        self.assertNotIn("面试", html)
        self.assertNotIn("学习小记", html)
        self.assertNotIn("面试", overview_tool)
        self.assertNotIn("面试", roadmap)
        self.assertIn('id="model-modal"', html)
        self.assertIn('id="model-onboarding"', html)
        self.assertIn('id="cfg-current-summary"', html)
        self.assertIn('id="cfg-template"', html)
        self.assertNotIn('id="cfg-presets"', html)
        self.assertIn('未配置模型 · 点击配置', html)


if __name__ == "__main__":
    unittest.main()
