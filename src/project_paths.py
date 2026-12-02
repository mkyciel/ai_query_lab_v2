from pathlib import Path


SRC_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SRC_DIR.parent
BUSINESS_DATA_DIR = PROJECT_ROOT / "data" / "business"
DB_PATH = BUSINESS_DATA_DIR / "lending.db"
PLATFORM_DATA_DIR = PROJECT_ROOT / "data" / "platform"
METRICS_DIR = PLATFORM_DATA_DIR / "metrics"
ONTOLOGY_DIR = PLATFORM_DATA_DIR / "ontology"
KNOWLEDGE_DIR = PLATFORM_DATA_DIR / "knowledge"
GUARDRAILS_DIR = PLATFORM_DATA_DIR / "guardrails"
EVAL_DIR = PROJECT_ROOT / "eval"
EVAL_RUNS_DIR = EVAL_DIR / "runs"
LOGS_DIR = PROJECT_ROOT / "logs"
LLM_LOGS_DIR = LOGS_DIR / "llm_calls"
WEB_DIR = SRC_DIR / "web"

METRIC_REGISTRY_PATH = METRICS_DIR / "metric_registry.json"
BENCHMARK_PATH = EVAL_DIR / "benchmark_v1.json"
EVAL_HISTORY_PATH = EVAL_DIR / "eval_history.json"
