"""统一模型请求，并在本地追踪每次调用的提示词、响应与用量。"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from heapq import nlargest
from threading import Lock
from uuid import uuid4

from model_intent_adapter import load_config, read_api_key_env
from project_paths import LLM_LOGS_DIR


L0 = "L0_bare_text2sql"
L1 = "L1_metric_layer"
L2 = "L2_ontology_obda"
LAYERS = (L0, L1, L2)
LOG_STATUSES = ("success", "error")
_APPEND_LOCK = Lock()


def _redact(value, api_key: str | None):
    if not api_key:
        return value
    if isinstance(value, str):
        return value.replace(api_key, "[已隐藏凭据]")
    if isinstance(value, dict):
        return {_redact(key, api_key): _redact(item, api_key) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact(item, api_key) for item in value]
    return value


def _append_record(day: str, record: dict) -> None:
    line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8", errors="backslashreplace")
    with _APPEND_LOCK:
        LLM_LOGS_DIR.mkdir(parents=True, exist_ok=True)
        path = LLM_LOGS_DIR / f"{day}.jsonl"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "ab") as stream:
            stream.write(line)


def call_chat_completion_audited(
    caller_layer: str, question: str, system_prompt: str, user_prompt: str, config: dict | None = None,
) -> tuple[str, dict]:
    started = datetime.now(timezone.utc)
    timer = time.perf_counter()
    api_key = None
    record = {
        "call_id": uuid4().hex,
        "timestamp": started.isoformat(timespec="microseconds"),
        "caller_layer": caller_layer,
        "model": "",
        "question": question,
        "system_prompt": system_prompt,
        "user_prompt": user_prompt,
        "raw_response": None,
        "usage": None,
        "status": "error",
        "error": None,
    }
    try:
        config = load_config() if config is None else config
        record["model"] = config.get("model", "")
        key_env = config.get("api_key_env", "AI_QUERY_LAB_API_KEY")
        if not isinstance(key_env, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key_env):
            raise ValueError("模型配置需要有效的 API Key 环境变量名")
        api_key = read_api_key_env(key_env)
        if not api_key:
            raise RuntimeError("未配置模型 API Key")
        base_url = config.get("base_url", "").rstrip("/")
        if not base_url:
            raise ValueError("模型配置缺少 base_url")

        payload = {
            "model": record["model"],
            "temperature": 0,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        request = urllib.request.Request(
            f"{base_url}/chat/completions",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8", errors="backslashreplace"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=float(config.get("timeout_seconds", 45))) as response:
                raw = response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            with exc:
                record["raw_response"] = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"模型接口返回 HTTP {exc.code}") from None
        record["raw_response"] = raw
        body = json.loads(raw)
        record["raw_response"] = body
        if isinstance(body, dict):
            record["usage"] = body.get("usage")
        try:
            content = body["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise ValueError("模型接口响应缺少消息内容") from None
        if not isinstance(content, str) or not content.strip():
            raise ValueError("模型接口响应的消息内容为空或格式无效")

        record["status"] = "success"
        safe_body = _redact(body, api_key)
        return _redact(content, api_key), safe_body
    except Exception as exc:
        record["error"] = f"{type(exc).__name__}: {exc}"
        raise RuntimeError(_redact(record["error"], api_key)) from None
    finally:
        record["latency_ms"] = round((time.perf_counter() - timer) * 1000, 2)
        _append_record(started.date().isoformat(), _redact(record, api_key))


def _read_records(path, layer: str | None, status: str | None):
    with path.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(record, dict) or not isinstance(record.get("timestamp"), str):
                continue
            if (not layer or record.get("caller_layer") == layer) and (not status or record.get("status") == status):
                yield record


def load_recent_llm_logs(limit: int = 100, layer: str | None = None, status: str | None = None) -> list[dict]:
    if limit <= 0:
        return []
    layer = next((name for name in LAYERS if name.split("_", 1)[0] == layer), layer)
    logs = []
    for path in sorted(LLM_LOGS_DIR.glob("????-??-??.jsonl"), reverse=True):
        logs.extend(nlargest(limit - len(logs), _read_records(path, layer, status),
                             key=lambda record: record["timestamp"]))
        if len(logs) == limit:
            break
    return logs
