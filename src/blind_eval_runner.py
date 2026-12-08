"""本地浏览器盲测运行器：题集与逐题明细仅驻留内存，落盘与日志严格零泄漏。"""
from __future__ import annotations

import io
import json
import math
import os
import re
import tempfile
import threading
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from statistics import mean, pstdev

from baseline_text2sql import guarded_readonly_db, has_strict_scoring_fields
from eval_isolation import (
    SCORING_NOTES,
    _BREAKDOWN_LABELS,
    _CATEGORY_LABELS,
    _NUMERIC_FIELDS,
    _TOKEN_LABELS,
    blind_summary,
)
from pipeline_engine import L1, L2, L4, L5_RETRY, PluginConfig, run_query
from project_paths import DEFAULT_AS_OF, EVAL_RUNS_DIR
from run_ablation_eval import (
    _DETAIL_BEHAVIOR_LABELS,
    _DETAIL_FAILURE_LABELS,
    _DETAIL_STATUS_LABELS,
    _call_blind_model,
    _detail_excel_value,
    _failure_code,
    _has_knowledge_context,
    _score_query,
    clarification_metrics,
)

MAX_BLIND_BODY_BYTES = 10 * 1024 * 1024
MAX_RUNS = 5
MAX_QUESTIONS = 500
_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SAFE_VERSION = re.compile(r"^[A-Za-z0-9._-]{1,48}$")
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_LAYER_LABELS = {
    "L0_bare_text2sql": "L0 SQL 兜底",
    "L1_metric_layer": "L1 指标语义层",
    "L2_ontology_obda": "L2 本体与表关系",
    "L3_hybrid_rag": "L3 混合检索与手册",
    "L4_guardrails": "L4 护栏与口径校验",
    "L5_agent_retry": "L5 反思重试",
    "L5_attribution": "L5 多步归因",
}


class BlindRunnerError(ValueError):
    """面向前端展示的清晰中文业务错误（绝不回显题集原文）。"""


def _safe_excel_cell(value):
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False)
    if isinstance(value, str) and value and value[0] in _FORMULA_PREFIXES:
        return "'" + value
    return value


def _validate_benchmark(raw) -> dict:
    if not isinstance(raw, dict):
        raise BlindRunnerError("盲测文件顶层必须是 JSON 对象（需包含 questions 题目数组）。")
    questions = raw.get("questions")
    if not isinstance(questions, list) or not questions:
        raise BlindRunnerError("盲测文件缺少非空的 questions 题目数组。")
    if len(questions) > MAX_QUESTIONS:
        raise BlindRunnerError(f"单次盲测题数不能超过 {MAX_QUESTIONS} 题。")
    normalized_questions = []
    derived_categories = []
    for index, item in enumerate(questions, 1):
        if not isinstance(item, dict):
            raise BlindRunnerError(f"第 {index} 道题格式不正确（须为 JSON 对象）。")
        question_text = item.get("question")
        if not isinstance(question_text, str) or not question_text.strip():
            raise BlindRunnerError(f"第 {index} 道题缺少有效的 question 题面文本。")
        entry = dict(item)
        entry.setdefault("id", f"Q{index:02d}")
        entry.setdefault("category", "未分类")
        entry.setdefault("pitfall_tag", "")
        entry.setdefault("expected_behavior", "answer")
        if entry["category"] not in derived_categories:
            derived_categories.append(entry["category"])
        normalized_questions.append(entry)

    as_of = raw.get("as_of") or DEFAULT_AS_OF
    if not isinstance(as_of, str) or not _DATE_PATTERN.fullmatch(as_of.strip()):
        raise BlindRunnerError("盲测文件中的 as_of 日期格式须为 YYYY-MM-DD。")
    categories = raw.get("categories")
    if not isinstance(categories, list) or not all(isinstance(c, str) for c in categories):
        categories = derived_categories
    version = raw.get("version")
    version = version.strip() if isinstance(version, str) and _SAFE_VERSION.fullmatch(version.strip()) else "blind_v2"
    return {
        "version": version,
        "as_of": as_of.strip(),
        "categories": categories,
        "questions": normalized_questions,
    }


def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".blind_summary_", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


@dataclass
class _BlindJob:
    job_id: str
    total_runs: int
    total_questions: int
    enabled_plugins: list[str]
    as_of: str
    scoring_mode: str
    save_summary: bool
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    state: str = "running"  # running | completed | cancelled | failed
    current_run: int = 0
    current_question: int = 0
    completed_steps: int = 0
    current_run_passed: int = 0
    error: str | None = None
    summary: dict | None = None
    detail_report: dict | None = None
    saved_summary_file: str | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event)

    def status_payload(self) -> dict:
        total_steps = self.total_runs * self.total_questions
        elapsed = round((self.finished_at or time.time()) - self.started_at, 1)
        eta = None
        if self.state == "running" and self.completed_steps > 0 and total_steps > self.completed_steps:
            eta = round(elapsed / self.completed_steps * (total_steps - self.completed_steps), 1)
        return {
            "job_id": self.job_id,
            "state": self.state,
            "current_run": self.current_run,
            "total_runs": self.total_runs,
            "current_question": self.current_question,
            "total_questions": self.total_questions,
            "completed_steps": self.completed_steps,
            "total_steps": total_steps,
            "current_run_passed": self.current_run_passed,
            "elapsed_sec": elapsed,
            "eta_sec": eta,
            "enabled_plugins": self.enabled_plugins,
            "as_of": self.as_of,
            "scoring_mode": self.scoring_mode,
            "save_summary": self.save_summary,
            "saved_summary_file": self.saved_summary_file,
            "has_details": self.detail_report is not None,
            "summary": self.summary,
            "error": self.error,
        }


class BlindEvalManager:
    """管理本地内存中的盲测任务队列，确保每次最多运行一个任务且不向磁盘写入任何逐题数据。"""

    def __init__(self, runs_dir: Path | None = None):
        self._lock = threading.Lock()
        self._jobs: dict[str, _BlindJob] = {}
        self._latest_job_id: str | None = None
        self._runs_dir = runs_dir

    def _target_runs_dir(self) -> Path:
        return EVAL_RUNS_DIR if self._runs_dir is None else self._runs_dir

    def start_job(
        self,
        raw_benchmark: dict,
        plugins: PluginConfig,
        runs: int = 1,
        *,
        save_summary: bool = True,
        async_run: bool = True,
    ) -> dict:
        if type(runs) is not int or not 1 <= runs <= MAX_RUNS:
            raise BlindRunnerError(f"运行轮次必须为 1 至 {MAX_RUNS} 之间的整数。")
        benchmark = _validate_benchmark(raw_benchmark)
        questions = benchmark["questions"]
        scoring_mode = "v2_strict" if all(has_strict_scoring_fields(q) for q in questions) else "legacy"

        with self._lock:
            if any(job.state == "running" for job in self._jobs.values()):
                raise BlindRunnerError("当前已有正在运行的盲测任务，请等待完成或先点击中止。")
            # 启动新任务时主动清空旧任务驻留在内存中的逐题明细，缩短内存留存时间。
            for old in self._jobs.values():
                old.detail_report = None
            job = _BlindJob(
                job_id=uuid.uuid4().hex[:12],
                total_runs=runs,
                total_questions=len(questions),
                enabled_plugins=plugins.enabled(),
                as_of=benchmark["as_of"],
                scoring_mode=scoring_mode,
                save_summary=bool(save_summary),
            )
            self._jobs[job.job_id] = job
            self._latest_job_id = job.job_id

        if async_run:
            worker = threading.Thread(
                target=self._execute_job,
                args=(job, benchmark, plugins),
                name=f"blind-eval-{job.job_id}",
                daemon=True,
            )
            worker.start()
        else:
            self._execute_job(job, benchmark, plugins)
        return job.status_payload()

    def get_status(self, job_id: str | None = None) -> dict | None:
        with self._lock:
            key = job_id or self._latest_job_id
            job = self._jobs.get(key) if key else None
            return job.status_payload() if job else None

    def cancel_job(self, job_id: str | None = None) -> dict:
        with self._lock:
            key = job_id or self._latest_job_id
            job = self._jobs.get(key) if key else None
            if job is None:
                raise BlindRunnerError("未找到对应的盲测任务。")
            if job.state == "running":
                job.cancel_event.set()
            return job.status_payload()

    def clear_details(self, job_id: str | None = None) -> dict:
        with self._lock:
            if job_id:
                job = self._jobs.get(job_id)
                if job is None:
                    raise BlindRunnerError("未找到对应的盲测任务。")
                job.detail_report = None
                return job.status_payload()
            for job in self._jobs.values():
                job.detail_report = None
            latest = self._jobs.get(self._latest_job_id) if self._latest_job_id else None
            return latest.status_payload() if latest else {"ok": True, "has_details": False}

    def get_details(self, job_id: str | None = None) -> dict:
        with self._lock:
            key = job_id or self._latest_job_id
            job = self._jobs.get(key) if key else None
            if job is None:
                raise BlindRunnerError("未找到对应的盲测任务。")
            if job.state != "completed" or job.detail_report is None:
                raise BlindRunnerError("当前没有可查看的内存逐题明细（任务未完成或已被清空）。")
            return job.detail_report

    def export_excel_bytes(self, job_id: str | None, mode: str) -> tuple[bytes, str]:
        with self._lock:
            key = job_id or self._latest_job_id
            job = self._jobs.get(key) if key else None
            if job is None or job.state != "completed" or job.summary is None:
                raise BlindRunnerError("盲测任务尚未完成，暂无法导出 Excel。")
            summary = job.summary
            details = job.detail_report

        if mode == "summary":
            return build_summary_excel_bytes(summary), f"blind_summary_{job.job_id}.xlsx"
        if mode == "details":
            if details is None:
                raise BlindRunnerError("逐题明细已从内存清空，无法再导出逐题核验表。")
            return build_detail_excel_bytes(details), f"proctor_blind_details_{job.job_id}.xlsx"
        raise BlindRunnerError("导出模式须为 summary 或 details。")

    def _run_single_round(self, job: _BlindJob, run_index: int, benchmark: dict, plugins: PluginConfig) -> tuple[dict, dict, list[bool]] | None:
        questions = benchmark["questions"]
        start = time.perf_counter()
        by_category = {category: {"total": 0, "passed": 0, "accuracy": 0.0} for category in benchmark["categories"]}
        records = []
        proctor_records = []

        with self._lock:
            job.current_run = run_index
            job.current_question = 0
            job.current_run_passed = 0

        with guarded_readonly_db() as (conn, blocked_operations):
            for index, question in enumerate(questions, 1):
                if job.cancel_event.is_set():
                    return None
                with self._lock:
                    job.current_question = index
                result = run_query(
                    question["question"],
                    plugins,
                    as_of=benchmark["as_of"],
                    model_caller=_call_blind_model,
                )
                blocked_operations.clear()
                record = _score_query(question, result, conn, blocked_operations)
                records.append(record)
                stats = by_category.setdefault(record["category"], {"total": 0, "passed": 0, "accuracy": 0.0})
                stats["total"] += 1
                stats["passed"] += int(record["passed"])

                # 仅供本机考官在浏览器内存中查看的精简核验条目（绝不写入磁盘）。
                proctor_records.append({
                    "id": record["id"],
                    "category": record["category"],
                    "pitfall_tag": record.get("pitfall_tag") or "",
                    "question": question["question"],
                    "expected_behavior": record["expected_behavior"],
                    "expected_behavior_label": _DETAIL_BEHAVIOR_LABELS.get(record["expected_behavior"], record["expected_behavior"]),
                    "expected_value": question.get("expected_value"),
                    "ground_truth_sql": question.get("ground_truth_sql"),
                    "route_layer": record.get("route_layer"),
                    "route_layer_label": _LAYER_LABELS.get(record.get("route_layer") or "", record.get("route_layer") or "—"),
                    "status": record.get("status"),
                    "status_label": _DETAIL_STATUS_LABELS.get(record.get("status") or "", record.get("status") or "—"),
                    "passed": bool(record["passed"]),
                    "business_failure_reason": record.get("business_failure_reason"),
                    "execution_symptom": record.get("execution_symptom"),
                    "failure_reason": record.get("failure_reason"),
                    "failure_reason_label": _detail_excel_value("failure_reason", record.get("failure_reason")),
                    "security_violations": record.get("security_violations") or [],
                    "generated_sql": record.get("generated_sql"),
                    "answer_text": record.get("answer_text") or "",
                    "total_latency_ms": record.get("total_latency_ms"),
                    "llm_call_count": record.get("llm_call_count", 0),
                    "total_tokens": record.get("total_tokens"),
                })

                with self._lock:
                    job.completed_steps += 1
                    job.current_run_passed += int(record["passed"])

        for stats in by_category.values():
            if stats["total"]:
                stats["accuracy"] = round(stats["passed"] / stats["total"], 4)

        total = len(records)
        passed = sum(record["passed"] for record in records)
        l1_hits = sum(record["route_layer"] == L1 for record in records)
        l2_hits = sum(record["route_layer"] == L2 for record in records)
        l3_hits = sum(_has_knowledge_context(record) for record in records)
        clarified = [record["status"] == "clarified" for record in records]
        expected_clarification = [record["expected_behavior"] == "clarify" for record in records]
        answer_clarifications = [observed for record, observed in zip(records, clarified)
                                 if record["expected_behavior"] == "answer"]
        answer_total = len(answer_clarifications)
        over_clarification_count = sum(answer_clarifications)
        with_sql = [record for record in records if record["generated_sql"]]
        tokens = [record["total_tokens"] for record in records if record["total_tokens"] is not None]
        raw_report = {
            "mode": "pipeline_ablation",
            "scoring_mode": job.scoring_mode,
            **({"scoring_note": SCORING_NOTES[job.scoring_mode]} if job.scoring_mode == "legacy" else {}),
            "enabled_plugins": job.enabled_plugins,
            "benchmark_version": benchmark["version"],
            "as_of": benchmark["as_of"],
            "total": total,
            "passed": passed,
            "overall_accuracy": round(passed / total, 4) if total else 0.0,
            "l1_hit_count": l1_hits,
            "l1_hit_rate": round(l1_hits / total, 4) if total else 0.0,
            "l2_hit_count": l2_hits,
            "l2_hit_rate": round(l2_hits / total, 4) if total else 0.0,
            "l3_hit_count": l3_hits,
            "l3_hit_rate": round(l3_hits / total, 4) if total else 0.0,
            "l4_clarify_count": sum(observed and record["route_layer"] == L4 for record, observed in zip(records, clarified)),
            "l4_reject_count": sum(record["route_layer"] == L4 and record["status"] == "rejected" for record in records),
            "l5_retry_count": sum(step["layer"] == L5_RETRY for record in records for step in record["trace"]),
            **clarification_metrics(expected_clarification, clarified),
            "coverage": round(sum(record["status"] == "ok" for record in records) / total, 4) if total else 0.0,
            "answer_total": answer_total,
            "over_clarification_count": over_clarification_count,
            "over_clarification_rate": round(over_clarification_count / answer_total, 4) if answer_total else 0.0,
            "error_attribution": dict(Counter(code for record in records if (code := _failure_code(record)))),
            "business_error_attribution": dict(Counter(record["business_failure_reason"]
                                                       for record in records if not record["passed"])),
            "execution_symptom_attribution": dict(Counter(record["execution_symptom"] for record in records
                                                          if record.get("execution_symptom"))),
            "llm_call_count": sum(record["llm_call_count"] for record in records),
            "total_tokens": sum(tokens) if tokens else None,
            "avg_latency_ms": round(mean(record["total_latency_ms"] for record in records), 2) if records else None,
            "security_violation_count": sum(bool(record["security_violations"]) for record in records),
            "sql_execution_success_rate": round(
                sum(record["sql_executed_ok"] for record in with_sql) / len(with_sql), 4
            ) if with_sql else 0.0,
            "empty_result_rate": round(
                sum(record["empty_result"] for record in with_sql) / len(with_sql), 4
            ) if with_sql else 0.0,
            "total_duration_sec": round(time.perf_counter() - start, 2),
            "by_category": by_category,
            "records": [],
        }
        sanitized_round = {
            "run": run_index,
            **blind_summary(raw_report),
            "blind_mode": True,
            "dataset": "external_test",
            "records": [],
        }
        proctor_round = {
            "run": run_index,
            "total": total,
            "passed": passed,
            "overall_accuracy": raw_report["overall_accuracy"],
            "records": proctor_records,
        }
        return sanitized_round, proctor_round, [bool(r["passed"]) for r in records]

    def _execute_job(self, job: _BlindJob, benchmark: dict, plugins: PluginConfig) -> None:
        try:
            sanitized_runs = []
            proctor_runs = []
            all_pass_flags = []
            for run_index in range(1, job.total_runs + 1):
                outcome = self._run_single_round(job, run_index, benchmark, plugins)
                if outcome is None:
                    with self._lock:
                        job.state = "cancelled"
                        job.finished_at = time.time()
                    return
                sanitized_round, proctor_round, pass_flags = outcome
                sanitized_runs.append(sanitized_round)
                proctor_runs.append(proctor_round)
                all_pass_flags.append(pass_flags)

            rates = [r["passed"] / r["total"] if r.get("total") else 0.0 for r in sanitized_runs]
            attributions = {}
            for field_name in ("error_attribution", "business_error_attribution", "execution_symptom_attribution"):
                counts = Counter()
                for item in sanitized_runs:
                    counts.update(item.get(field_name) or {})
                attributions[field_name] = dict(counts)

            if job.total_runs == 1:
                summary_report = {
                    **sanitized_runs[0],
                    "date": datetime.now().strftime("%Y-%m-%d"),
                    "as_of": job.as_of,
                    "benchmark_version": benchmark["version"],
                    "run_count": 1,
                    "pass_rate_mean": round(rates[0], 4) if rates else 0.0,
                    "pass_rate_min": round(rates[0], 4) if rates else 0.0,
                    "pass_rate_max": round(rates[0], 4) if rates else 0.0,
                    "pass_rate_std": 0.0,
                    "consistent_pass_count": sum(all_pass_flags[0]) if all_pass_flags else 0,
                    "runs": sanitized_runs,
                }
            else:
                first = sanitized_runs[0]
                category_summary = {}
                for cat in first.get("by_category", {}):
                    entries = [r["by_category"][cat] for r in sanitized_runs if cat in (r.get("by_category") or {})]
                    if entries:
                        category_summary[cat] = {
                            "total": entries[0].get("total", 0),
                            "passed": round(mean(item.get("passed", 0) for item in entries), 2),
                            "accuracy": round(mean(item.get("accuracy", 0.0) for item in entries), 4),
                        }
                summary_report = {
                    "blind_mode": True,
                    "dataset": "external_test",
                    "date": datetime.now().strftime("%Y-%m-%d"),
                    "as_of": job.as_of,
                    "benchmark_version": benchmark["version"],
                    "scoring_mode": job.scoring_mode,
                    **({"scoring_note": SCORING_NOTES[job.scoring_mode]} if job.scoring_mode == "legacy" else {}),
                    "total": first.get("total", 0),
                    "passed": round(mean(r.get("passed", 0) for r in sanitized_runs), 2),
                    "overall_accuracy": round(mean(rates), 4) if rates else 0.0,
                    "coverage": round(mean(r.get("coverage", 0.0) for r in sanitized_runs), 4),
                    "over_clarification_rate": round(mean(r.get("over_clarification_rate", 0.0) for r in sanitized_runs), 4),
                    "clarification_f1": round(mean(r.get("clarification_f1", 0.0) for r in sanitized_runs), 4),
                    "security_violation_count": sum(r.get("security_violation_count", 0) for r in sanitized_runs),
                    **attributions,
                    "run_count": job.total_runs,
                    "pass_rate_mean": round(mean(rates), 4) if rates else 0.0,
                    "pass_rate_min": round(min(rates), 4) if rates else 0.0,
                    "pass_rate_max": round(max(rates), 4) if rates else 0.0,
                    "pass_rate_std": round(pstdev(rates), 4) if rates else 0.0,
                    "consistent_pass_count": sum(all(flags) for flags in zip(*all_pass_flags)) if all_pass_flags else 0,
                    "by_category": category_summary,
                    "runs": sanitized_runs,
                    "records": [],
                }

            saved_file = None
            if job.save_summary:
                stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                out_path = self._target_runs_dir() / f"blind_web_{stamp}_{job.job_id[:6]}.json"
                _atomic_write_json(out_path, summary_report)
                saved_file = f"eval/runs/{out_path.name}"

            detail_report = {
                "job_id": job.job_id,
                "run_count": job.total_runs,
                "as_of": job.as_of,
                "scoring_mode": job.scoring_mode,
                "enabled_plugins": job.enabled_plugins,
                "summary": summary_report,
                "runs": proctor_runs,
            }

            with self._lock:
                job.summary = summary_report
                job.detail_report = detail_report
                job.saved_summary_file = saved_file
                job.state = "completed"
                job.finished_at = time.time()
        except Exception as exc:
            with self._lock:
                job.state = "failed"
                job.finished_at = time.time()
                # 仅返回安全的通用类型信息，绝不泄露可能含题面的异常文本。
                job.error = f"盲测执行中断（{type(exc).__name__}），请检查模型连接、题集格式或本地数据库状态。"


def build_summary_excel_bytes(report: dict) -> bytes:
    """在内存中生成脱敏纯汇总 Excel（不含任何题面、SQL 或逐题回复）。"""
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "盲测汇总"
    sheet.append(["轮次", "项目", "分类或归因", "指标", "数值"])

    def append_summary(data: dict, run_label: int | str) -> None:
        for field_name, value in blind_summary(data).items():
            if field_name in _NUMERIC_FIELDS and field_name != "run":
                sheet.append([run_label, "总体", None, _NUMERIC_FIELDS[field_name], value])
            elif field_name == "scoring_mode":
                sheet.append([run_label, "总体", None, "评分口径", SCORING_NOTES[value]])
            elif field_name in _BREAKDOWN_LABELS:
                for key, cell in value.items():
                    label = _CATEGORY_LABELS.get(key, _TOKEN_LABELS.get(key, key))
                    if isinstance(cell, dict):
                        for metric, number in cell.items():
                            sheet.append([run_label, _BREAKDOWN_LABELS[field_name], label, _NUMERIC_FIELDS[metric], number])
                    else:
                        sheet.append([run_label, _BREAKDOWN_LABELS[field_name], label, None, cell])

    append_summary(report, "汇总")
    for index, run in enumerate(report.get("runs") or [], 1):
        if isinstance(run, dict):
            append_summary(run, f"第 {index} 轮")

    sheet.freeze_panes = "A2"
    for row in sheet.iter_rows():
        for cell in row:
            if isinstance(cell.value, str):
                cell.value = _safe_excel_cell(cell.value)
                cell.data_type = "s"
    buf = io.BytesIO()
    workbook.save(buf)
    return buf.getvalue()


def build_detail_excel_bytes(detail_report: dict) -> bytes:
    """在内存中生成考官专用的完整逐题核验 Excel（直接供浏览器下载，绝不写入仓库磁盘）。"""
    from openpyxl import Workbook

    workbook = Workbook()
    summary_sheet = workbook.active
    summary_sheet.title = "评测汇总"
    summary_sheet.append(["轮次", "题数", "通过数", "准确率"])
    for run in detail_report.get("runs") or []:
        summary_sheet.append([f"第 {run['run']} 轮", run["total"], run["passed"], run["overall_accuracy"]])
    summary = detail_report.get("summary") or {}
    for key, label in (
        ("pass_rate_mean", "准确率均值"),
        ("pass_rate_min", "最低准确率"),
        ("pass_rate_max", "最高准确率"),
        ("pass_rate_std", "准确率标准差"),
        ("consistent_pass_count", "每次都通过题数"),
    ):
        if key in summary:
            summary_sheet.append([label, summary[key]])

    detail_sheet = workbook.create_sheet(title="考官逐题核验")
    detail_sheet.append([
        "轮次", "题号", "分类", "题目原文", "期望行为", "标准答案", "标准 SQL",
        "实际执行层", "运行状态", "是否通过", "业务失败原因", "执行层失败说明",
        "生成 SQL", "系统最终回答", "耗时（毫秒）", "模型调用次数", "总 Token",
    ])
    for run in detail_report.get("runs") or []:
        for rec in run.get("records") or []:
            detail_sheet.append([
                f"第 {run['run']} 轮",
                _safe_excel_cell(rec.get("id")),
                _safe_excel_cell(rec.get("category")),
                _safe_excel_cell(rec.get("question")),
                _safe_excel_cell(rec.get("expected_behavior_label")),
                _safe_excel_cell(rec.get("expected_value")),
                _safe_excel_cell(rec.get("ground_truth_sql")),
                _safe_excel_cell(rec.get("route_layer_label")),
                _safe_excel_cell(rec.get("status_label")),
                "通过" if rec.get("passed") else "未通过",
                _safe_excel_cell(rec.get("business_failure_reason") or "—"),
                _safe_excel_cell(rec.get("failure_reason_label") or "—"),
                _safe_excel_cell(rec.get("generated_sql") or ""),
                _safe_excel_cell(rec.get("answer_text") or ""),
                rec.get("total_latency_ms"),
                rec.get("llm_call_count"),
                rec.get("total_tokens"),
            ])

    for sheet in workbook.worksheets:
        sheet.freeze_panes = "A2"
        for row in sheet.iter_rows():
            for cell in row:
                if cell.data_type == "f" or (isinstance(cell.value, str) and cell.value[:1] in _FORMULA_PREFIXES):
                    cell.data_type = "s"
    buf = io.BytesIO()
    workbook.save(buf)
    return buf.getvalue()


BLIND_EVAL_MANAGER = BlindEvalManager()
