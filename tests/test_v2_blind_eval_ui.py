from __future__ import annotations

import io
import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import app
import blind_eval_runner as runner
import llm_audit
from pipeline_engine import PluginConfig

SENTINEL_Q = "绝密盲测题面_991827"
SENTINEL_SQL = "SELECT 42 AS secret_blind_col"
SENTINEL_ANS = "绝密盲测回答_776655"


class MemorySocket:
    def __init__(self, raw: bytes):
        self._rfile = io.BytesIO(raw)
        self._wfile = io.BytesIO()

    def makefile(self, mode, *args, **kwargs):
        return self._rfile if "r" in mode else self._wfile

    def sendall(self, data: bytes):
        self._wfile.write(data)

    def close(self):
        return None

    @property
    def response(self) -> bytes:
        return self._wfile.getvalue()


def _http_request(method: str, path: str, body: dict | None = None, *, headers: dict | None = None):
    raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else b""
    hdrs = {"Host": "127.0.0.1:8766", **(headers or {})}
    if body is not None:
        hdrs.setdefault("Content-Type", "application/json")
        hdrs["Content-Length"] = str(len(raw_body))
    lines = [f"{method} {path} HTTP/1.0", *(f"{k}: {v}" for k, v in hdrs.items()), "", ""]
    sock = MemorySocket("\r\n".join(lines).encode("utf-8") + raw_body)
    app.Handler(sock, ("127.0.0.1", 50000), None)
    head, _, payload = sock.response.partition(b"\r\n\r\n")
    status_line = head.splitlines()[0].decode("latin1")
    status_code = int(status_line.split()[1])
    header_map = {}
    for line in head.splitlines()[1:]:
        key, _, val = line.decode("latin1").partition(":")
        header_map[key.strip().lower()] = val.strip()
    return status_code, header_map, payload


def _sample_benchmark():
    return {
        "version": "2.0",
        "as_of": "2027-01-15",
        "categories": ["A_standard_metric", "E1_should_clarify"],
        "questions": [
            {
                "id": "T01",
                "category": "A_standard_metric",
                "question": SENTINEL_Q,
                "expected_behavior": "answer",
                "expected_status": "answered",
                "expected_answer_type": "scalar_number",
                "expected_value": 42,
                "tolerance": 0.01,
                "value_units": {"value": "count"},
                "ground_truth_sql": SENTINEL_SQL,
            },
            {
                "id": "T02",
                "category": "E1_should_clarify",
                "question": "=HYPERLINK(\"http://evil\") " + SENTINEL_Q,
                "expected_behavior": "clarify",
                "expected_status": "clarified",
                "value_units": {},
            },
        ],
    }


def _fake_run_query(question, plugins, as_of="2027-01-15", **kwargs):
    # 确保盲测调用一定传入无日志盲测模型调用器，不写审计日志。
    assert kwargs.get("model_caller") is runner._call_blind_model
    if "HYPERLINK" in question:
        return {
            "route_layer": "L4_guardrails",
            "status": "clarified",
            "answer_text": "请问您要按哪个日期口径统计？",
            "generated_sql": None,
            "value": None,
            "rows": None,
            "citations": [],
            "trace": [{"layer": "L4_guardrails", "status": "clarified"}],
            "total_latency_ms": 12.5,
            "llm_call_count": 0,
            "total_tokens": 0,
        }
    return {
        "route_layer": "L1_metric_layer",
        "status": "ok",
        "answer_text": SENTINEL_ANS,
        "generated_sql": SENTINEL_SQL,
        "value": 42,
        "rows": [{"secret_blind_col": 42}],
        "citations": [],
        "trace": [{"layer": "L1_metric_layer", "status": "ok"}],
        "total_latency_ms": 25.0,
        "llm_call_count": 1,
        "total_tokens": 120,
    }


class TestBlindEvalRunnerIsolation(unittest.TestCase):
    def test_multi_run_keeps_details_in_ram_and_sanitizes_disk_and_excel(self):
        with TemporaryDirectory() as tmp:
            runs_dir = Path(tmp) / "runs"
            logs_dir = Path(tmp) / "llm_logs"
            logs_dir.mkdir()
            manager = runner.BlindEvalManager(runs_dir=runs_dir)

            with patch.object(runner, "run_query", side_effect=_fake_run_query), \
                    patch.object(llm_audit, "LLM_LOGS_DIR", logs_dir):
                status = manager.start_job(
                    _sample_benchmark(),
                    PluginConfig(metric_layer=True, guardrails=True),
                    runs=2,
                    save_summary=True,
                    async_run=False,
                )

            self.assertEqual(status["state"], "completed")
            self.assertEqual(status["total_runs"], 2)
            self.assertEqual(status["total_questions"], 2)
            self.assertTrue(status["has_details"])
            self.assertEqual(status["summary"]["pass_rate_mean"], 1.0)
            self.assertEqual(status["summary"]["consistent_pass_count"], 2)

            # 1. 状态载荷绝不包含题面、标准 SQL 或回答原文。
            status_text = json.dumps(status, ensure_ascii=False)
            for secret in (SENTINEL_Q, SENTINEL_SQL, SENTINEL_ANS):
                self.assertNotIn(secret, status_text)

            # 2. 审计日志目录必须完全为空。
            self.assertEqual(list(logs_dir.iterdir()), [])

            # 3. 落盘汇总 JSON 必须仅含脱敏汇总、records 为空且不含任何敏感原文。
            saved_files = list(runs_dir.glob("blind_web_*.json"))
            self.assertEqual(len(saved_files), 1)
            disk_text = saved_files[0].read_text(encoding="utf-8")
            for secret in (SENTINEL_Q, SENTINEL_SQL, SENTINEL_ANS):
                self.assertNotIn(secret, disk_text)
            disk_json = json.loads(disk_text)
            self.assertTrue(disk_json["blind_mode"])
            self.assertEqual(disk_json["records"], [])
            self.assertEqual(disk_json["run_count"], 2)

            # 4. 脱敏汇总 Excel 不含任何题面或 SQL。
            summary_xlsx, summary_name = manager.export_excel_bytes(status["job_id"], "summary")
            self.assertTrue(summary_name.startswith("blind_summary_"))
            wb_sum = load_workbook(io.BytesIO(summary_xlsx))
            self.assertEqual(wb_sum.sheetnames, ["盲测汇总"])
            sum_cells = [str(cell.value) for row in wb_sum.active.iter_rows() for cell in row if cell.value is not None]
            sum_blob = "\n".join(sum_cells)
            for secret in (SENTINEL_Q, SENTINEL_SQL, SENTINEL_ANS):
                self.assertNotIn(secret, sum_blob)

            # 5. 考官逐题 Excel 包含明细且防御公式注入。
            detail_xlsx, detail_name = manager.export_excel_bytes(status["job_id"], "details")
            self.assertTrue(detail_name.startswith("proctor_blind_details_"))
            wb_det = load_workbook(io.BytesIO(detail_xlsx))
            self.assertEqual(wb_det.sheetnames, ["评测汇总", "考官逐题核验"])
            det_rows = list(wb_det["考官逐题核验"].iter_rows(values_only=True))
            self.assertEqual(len(det_rows), 1 + 4)  # 表头 + 2 轮 * 2 题
            q2_cell = det_rows[2][3]
            self.assertTrue(str(q2_cell).startswith("'="))

            # 6. 考官可查看内存明细，清空后立即不可再读或导出明细。
            details = manager.get_details(status["job_id"])
            self.assertEqual(len(details["runs"]), 2)
            self.assertEqual(details["runs"][0]["records"][0]["question"], SENTINEL_Q)
            cleared = manager.clear_details(status["job_id"])
            self.assertFalse(cleared["has_details"])
            with self.assertRaises(runner.BlindRunnerError):
                manager.get_details(status["job_id"])
            with self.assertRaises(runner.BlindRunnerError):
                manager.export_excel_bytes(status["job_id"], "details")

    def test_http_endpoints_enforce_local_header_and_serve_assets(self):
        # 静态资源可访问
        for asset, ctype in (("/blind_eval.js", "text/javascript"), ("/blind_eval.css", "text/css")):
            code, hdrs, body = _http_request("GET", asset)
            self.assertEqual(code, 200)
            self.assertIn(ctype, hdrs.get("content-type", ""))
            self.assertGreater(len(body), 100)

        # 缺少 X-Lab-Request 时写接口和明细/导出接口均返回 403
        for method, path, body in (
            ("POST", "/api/lab/blind-eval/start", {"benchmark": _sample_benchmark(), "runs": 1}),
            ("POST", "/api/lab/blind-eval/cancel", {}),
            ("POST", "/api/lab/blind-eval/clear", {}),
            ("GET", "/api/lab/blind-eval/details", None),
            ("GET", "/api/lab/blind-eval/export?mode=summary", None),
        ):
            code, _, _ = _http_request(method, path, body)
            self.assertEqual(code, 403, f"{method} {path} should reject without X-Lab-Request")

        # 携带合法本地请求头完整跑通 start -> status -> details -> export -> clear
        with TemporaryDirectory() as tmp:
            mgr = runner.BlindEvalManager(runs_dir=Path(tmp))
            hdr = {"X-Lab-Request": "1"}
            orig_start = mgr.start_job

            def sync_start(*args, **kwargs):
                kwargs["async_run"] = False
                return orig_start(*args, **kwargs)

            with patch.object(app, "BLIND_EVAL_MANAGER", mgr), \
                    patch.object(mgr, "start_job", side_effect=sync_start), \
                    patch.object(runner, "run_query", side_effect=_fake_run_query):
                code, _, raw = _http_request(
                    "POST",
                    "/api/lab/blind-eval/start",
                    {"benchmark": _sample_benchmark(), "runs": 1, "save_summary": False},
                    headers=hdr,
                )
                self.assertEqual(code, 200, raw.decode("utf-8", errors="ignore"))
                job_id = json.loads(raw)["job"]["job_id"]

                code, _, raw = _http_request("GET", f"/api/lab/blind-eval/status?job_id={job_id}")
                self.assertEqual(code, 200)
                self.assertNotIn(SENTINEL_Q, raw.decode("utf-8"))

                code, _, raw = _http_request("GET", f"/api/lab/blind-eval/details?job_id={job_id}", headers=hdr)
                self.assertEqual(code, 200)
                self.assertIn(SENTINEL_Q, raw.decode("utf-8"))

                code, hdrs, raw = _http_request("GET", f"/api/lab/blind-eval/export?job_id={job_id}&mode=summary", headers=hdr)
                self.assertEqual(code, 200)
                self.assertIn("spreadsheetml", hdrs.get("content-type", ""))
                self.assertGreater(len(raw), 500)

                code, _, raw = _http_request("POST", "/api/lab/blind-eval/clear", {"job_id": job_id}, headers=hdr)
                self.assertEqual(code, 200)
                self.assertFalse(json.loads(raw)["job"]["has_details"])


if __name__ == "__main__":
    unittest.main()
