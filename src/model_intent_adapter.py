from __future__ import annotations

import json
import os
import re
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

if os.name == "nt":
    import winreg

from project_paths import PLATFORM_DATA_DIR, PROJECT_ROOT


CONFIG_PATH = PLATFORM_DATA_DIR / "model_provider.json"
EXAMPLE_CONFIG_PATH = PLATFORM_DATA_DIR / "model_provider.example.json"
DOTENV_PATH = PROJECT_ROOT / ".env"

_PLACEHOLDER_MODELS = frozenset({"your-cheap-model", "your-model", "your_model", "model-name"})
_PLACEHOLDER_HOSTS = frozenset({"your-provider.example.com", "example.com"})
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

MODEL_PROVIDER_PRESETS = (
    {
        "id": "deepseek",
        "label": "DeepSeek",
        "provider": "deepseek",
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
    },
    {
        "id": "dashscope",
        "label": "通义千问（DashScope）",
        "provider": "dashscope",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen-plus",
    },
    {
        "id": "zhipu",
        "label": "智谱 GLM",
        "provider": "zhipu",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "model": "glm-4-flash",
    },
    {
        "id": "moonshot",
        "label": "Moonshot Kimi",
        "provider": "moonshot",
        "base_url": "https://api.moonshot.cn/v1",
        "model": "moonshot-v1-8k",
    },
    {
        "id": "openai",
        "label": "OpenAI",
        "provider": "openai",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
    },
    {
        "id": "custom",
        "label": "自定义 OpenAI 兼容接口",
        "provider": "openai_compatible",
        "base_url": "",
        "model": "",
    },
)


def _is_placeholder_model(model: str) -> bool:
    text = (model or "").strip().lower()
    return not text or text in _PLACEHOLDER_MODELS or text.startswith("your-")


def _is_placeholder_url(base_url: str) -> bool:
    text = (base_url or "").strip()
    if not text:
        return True
    parsed = urlparse(text)
    return parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.hostname.lower() in _PLACEHOLDER_HOSTS


def mask_api_key(secret: str | None) -> str:
    if not secret:
        return ""
    if len(secret) <= 8:
        return "*" * len(secret)
    return f"{secret[:3]}****{secret[-4:]}"


def _atomic_write_private(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _read_dotenv_value(name: str) -> str | None:
    if not DOTENV_PATH.exists():
        return None
    for raw_line in DOTENV_PATH.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip() == name:
            val = v.strip().strip('"').strip("'")
            if val and not val.startswith("请把") and not val.startswith("YOUR_"):
                return val
    return None


def _upsert_dotenv_value(name: str, value: str) -> None:
    lines = DOTENV_PATH.read_text(encoding="utf-8").splitlines() if DOTENV_PATH.exists() else [
        "# 本地大模型 API Key（此文件已被 .gitignore 忽略，仅保留在本机）",
    ]
    updated = False
    output = []
    for raw_line in lines:
        stripped = raw_line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key, _ = stripped.split("=", 1)
            if key.strip() == name:
                if not updated:
                    output.append(f"{name}={value}")
                    updated = True
                continue
        output.append(raw_line)
    if not updated:
        output.append(f"{name}={value}")
    _atomic_write_private(DOTENV_PATH, "\n".join(output) + "\n")


def read_api_key_env(name: str) -> str | None:
    """读取当前进程变量；未设置时自动读取项目根目录 .env，Windows 下兼容用户级变量。"""
    value = os.environ.get(name)
    if value:
        return value
    dotenv_value = _read_dotenv_value(name)
    if dotenv_value:
        return dotenv_value
    if os.name == "nt":
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
                value, _ = winreg.QueryValueEx(key, name)
                return str(value) if value else None
        except (FileNotFoundError, OSError):
            return None
    return None


def load_config() -> dict:
    path = CONFIG_PATH if CONFIG_PATH.exists() else EXAMPLE_CONFIG_PATH
    return json.loads(path.read_text(encoding="utf-8"))


def config_status() -> dict:
    configured_file = CONFIG_PATH.exists()
    config = load_config()
    provider = str(config.get("provider", "") or "")
    key_env = config.get("api_key_env", "AI_QUERY_LAB_API_KEY")
    env_name_valid = isinstance(key_env, str) and bool(_ENV_NAME_RE.fullmatch(key_env))
    is_mock = provider == "mock"
    raw_model = str(config.get("model", "") or "").strip()
    raw_base_url = str(config.get("base_url", "") or "").strip()
    secret = read_api_key_env(key_env) if (not is_mock and env_name_valid) else None
    api_key_ready = True if is_mock else bool(secret)
    has_real_model = is_mock or (configured_file and not _is_placeholder_model(raw_model) and not _is_placeholder_url(raw_base_url))
    timeout_seconds = config.get("timeout_seconds", 45)
    if not isinstance(timeout_seconds, (int, float)) or not 5 <= float(timeout_seconds) <= 180:
        timeout_seconds = 45
    return {
        "provider": provider if configured_file or is_mock else "",
        "model": raw_model if has_real_model else "",
        "base_url": raw_base_url if (configured_file and not _is_placeholder_url(raw_base_url)) else "",
        "timeout_seconds": int(timeout_seconds),
        "configured_file": configured_file,
        "api_key_ready": api_key_ready,
        "api_key_masked": mask_api_key(secret),
        "ready": bool(has_real_model and api_key_ready),
        "api_key_env": key_env if env_name_valid else "<配置错误：这里应填写环境变量名>",
        "api_key_env_valid": env_name_valid,
        "is_mock": is_mock,
        "presets": list(MODEL_PROVIDER_PRESETS),
    }


def _validate_model_payload(payload: dict, *, require_key: bool) -> tuple[dict, str | None]:
    if not isinstance(payload, dict):
        raise ValueError("模型配置参数必须是 JSON 对象。")
    existing = load_config() if CONFIG_PATH.exists() else {}
    provider = str(payload.get("provider") or existing.get("provider") or "openai_compatible").strip()
    if not provider or len(provider) > 64 or any(ch in provider for ch in "\r\n"):
        raise ValueError("服务商标识格式无效。")

    base_url = str(payload.get("base_url", "") or "").strip().rstrip("/")
    if not base_url or any(ch.isspace() for ch in base_url) or _is_placeholder_url(base_url):
        raise ValueError("请填写有效的 http:// 或 https:// 模型接口地址（Base URL）。")

    model = str(payload.get("model", "") or "").strip()
    if not model or len(model) > 128 or any(ch in model for ch in "\r\n") or _is_placeholder_model(model):
        raise ValueError("请填写有效的模型名称（如 deepseek-chat、qwen-plus、gpt-4o-mini）。")

    raw_timeout = payload.get("timeout_seconds", existing.get("timeout_seconds", 45))
    if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)):
        raise ValueError("超时时间必须为 5 到 180 之间的数字。")
    timeout_seconds = int(round(float(raw_timeout)))
    if not 5 <= timeout_seconds <= 180:
        raise ValueError("超时时间必须在 5 到 180 秒之间。")

    key_env = str(payload.get("api_key_env") or existing.get("api_key_env") or "AI_QUERY_LAB_API_KEY").strip()
    if not _ENV_NAME_RE.fullmatch(key_env):
        raise ValueError("API Key 环境变量名仅允许字母、数字与下划线，且不能以数字开头。")

    raw_key = payload.get("api_key")
    api_key = None
    if raw_key is not None:
        if not isinstance(raw_key, str):
            raise ValueError("API Key 必须是字符串。")
        cleaned = raw_key.strip()
        if cleaned:
            if any(ch in cleaned for ch in "\r\n"):
                raise ValueError("API Key 不能包含换行符。")
            api_key = cleaned

    effective_key = api_key or read_api_key_env(key_env)
    if require_key and not effective_key:
        raise ValueError("请填写 API Key。")

    config = {
        "provider": provider,
        "base_url": base_url,
        "model": model,
        "api_key_env": key_env,
        "timeout_seconds": timeout_seconds,
    }
    return config, api_key


def save_model_config(payload: dict) -> dict:
    """保存模型配置到本地 model_provider.json 与 .env（热生效，无需重启）。"""
    config, api_key = _validate_model_payload(payload, require_key=True)
    _atomic_write_private(CONFIG_PATH, json.dumps(config, ensure_ascii=False, indent=2) + "\n")
    if api_key is not None:
        key_env = config["api_key_env"]
        _upsert_dotenv_value(key_env, api_key)
        if key_env in os.environ:
            os.environ[key_env] = api_key
    return config_status()


def test_model_connection(payload: dict | None = None) -> dict:
    """测试模型接口连通性（支持测试表单草稿或已保存配置，绝不回显密钥）。"""
    if payload:
        config, draft_key = _validate_model_payload(payload, require_key=True)
        api_key = draft_key or read_api_key_env(config["api_key_env"])
    else:
        status = config_status()
        if not status["ready"]:
            raise ValueError("当前尚未完成模型配置，请先填写接口地址、模型名称与 API Key。")
        config = load_config()
        api_key = read_api_key_env(config.get("api_key_env", "AI_QUERY_LAB_API_KEY"))

    base_url = config["base_url"].rstrip("/")
    model = config["model"]
    timeout = min(float(config.get("timeout_seconds", 45)), 20.0)
    body = {
        "model": model,
        "temperature": 0,
        "max_tokens": 8,
        "messages": [{"role": "user", "content": "请仅回复 OK"}],
    }
    request = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
        method="POST",
    )
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        code = exc.code
        if code in (401, 403):
            msg = f"API Key 认证失败（HTTP {code}），请检查密钥是否正确或是否已开通该模型权限。"
        elif code == 404:
            msg = "接口地址或模型名称不存在（HTTP 404），请检查 Base URL（通常以 /v1 结尾）和模型名称。"
        elif code == 429:
            msg = "模型接口触发限流或余额不足（HTTP 429），请检查账号额度或稍后再试。"
        else:
            msg = f"模型接口返回异常状态码（HTTP {code}），请检查服务商地址与模型名称。"
        return {"ok": False, "status_code": code, "message": msg}
    except urllib.error.URLError:
        return {"ok": False, "message": "无法连接到模型接口，请检查网络与 Base URL 是否可访问。"}
    except TimeoutError:
        return {"ok": False, "message": f"模型连接超时（超过 {int(timeout)} 秒），请检查网络或切换响应更快的模型。"}
    except OSError:
        return {"ok": False, "message": "网络连接异常，请检查本机网络与接口地址。"}

    latency_ms = round((time.perf_counter() - started) * 1000)
    try:
        parsed = json.loads(raw)
        choices = parsed.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ValueError("empty choices")
    except (ValueError, TypeError, AttributeError):
        return {"ok": False, "message": "接口已连通，但返回内容不符合 OpenAI 兼容格式，请确认 Base URL 与模型配置。"}
    actual_model = parsed.get("model") or model
    return {
        "ok": True,
        "latency_ms": latency_ms,
        "model": actual_model,
        "message": f"连接成功（{actual_model}，耗时 {latency_ms} ms），可以立即体验实时问数。",
    }


def parse_json(text: str) -> dict:
    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.IGNORECASE | re.DOTALL).strip()
    try:
        value = json.loads(cleaned)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
        if not match:
            raise ValueError("模型没有返回可解析的 JSON。")
        value = json.loads(match.group(0))
    if not isinstance(value, dict):
        raise ValueError("模型返回的 JSON 必须是对象。")
    return value
