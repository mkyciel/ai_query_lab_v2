from __future__ import annotations

import json
import os
import re

if os.name == "nt":
    import winreg

from project_paths import PLATFORM_DATA_DIR, PROJECT_ROOT


CONFIG_PATH = PLATFORM_DATA_DIR / "model_provider.json"
EXAMPLE_CONFIG_PATH = PLATFORM_DATA_DIR / "model_provider.example.json"
DOTENV_PATH = PROJECT_ROOT / ".env"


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
    config = load_config()
    provider = config.get("provider", "")
    key_env = config.get("api_key_env", "AI_QUERY_LAB_API_KEY")
    env_name_valid = isinstance(key_env, str) and bool(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key_env))
    return {
        "provider": provider,
        "model": config.get("model", ""),
        "configured_file": CONFIG_PATH.exists(),
        "api_key_ready": bool(read_api_key_env(key_env)) if provider != "mock" and env_name_valid else provider == "mock",
        "api_key_env": key_env if env_name_valid else "<配置错误：这里应填写环境变量名>",
        "api_key_env_valid": env_name_valid,
        "is_mock": provider == "mock",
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
