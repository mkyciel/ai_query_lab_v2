from pathlib import Path


SRC_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SRC_DIR.parent
BUSINESS_DATA_DIR = PROJECT_ROOT / "data" / "business"
DB_V2_PATH = BUSINESS_DATA_DIR / "lending_v2.db"
DB_PATH = DB_V2_PATH
DEFAULT_AS_OF = "2027-01-15"
PLATFORM_DATA_DIR = PROJECT_ROOT / "data" / "platform"
METRICS_DIR = PLATFORM_DATA_DIR / "metrics"
ONTOLOGY_DIR = PLATFORM_DATA_DIR / "ontology"
KNOWLEDGE_DIR = PLATFORM_DATA_DIR / "knowledge"
GUARDRAILS_DIR = PLATFORM_DATA_DIR / "guardrails"
ROUTER_DIR = PLATFORM_DATA_DIR / "router"
INTENT_EXAMPLES_PATH = ROUTER_DIR / "intent_examples.json"
EVAL_DIR = PROJECT_ROOT / "eval"
EVAL_RUNS_DIR = EVAL_DIR / "runs"
LOGS_DIR = PROJECT_ROOT / "logs"
LLM_LOGS_DIR = LOGS_DIR / "llm_calls"
WEB_DIR = SRC_DIR / "web"

METRIC_REFERENCE_V2_PATH = METRICS_DIR / "metric_reference_v2.json"
METRIC_CATALOG_V2_PATH = METRICS_DIR / "metric_catalog_v2.json"
METRIC_REGISTRY_PATH = METRIC_CATALOG_V2_PATH
ONTOLOGY_V2_PATH = ONTOLOGY_DIR / "lending_v2.ttl"
MAPPINGS_V2_PATH = ONTOLOGY_DIR / "obda_mappings_v2.json"
SHAPES_V2_PATH = ONTOLOGY_DIR / "lending_shapes_v2.ttl"
METRIC_EXPORT_V2_PATH = PROJECT_ROOT / "docs" / "metric_catalog_v2_export.md"
HANDBOOK_V2_PATH = KNOWLEDGE_DIR / "lending_policy_handbook_v2.md"
BENCHMARK_PATH = EVAL_DIR / "dev_benchmark_seed.json"
EVAL_HISTORY_PATH = EVAL_DIR / "eval_history.json"
