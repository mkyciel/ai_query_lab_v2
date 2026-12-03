from __future__ import annotations

import json
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import unicodedata
from collections import Counter
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))
from tools import generate_lending_data_v2 as generator
from tools import verify_v2_data_and_metrics as verifier
from plugins.hybrid_rag import chunk_handbook


class TestPhaseADataV2(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.database = PROJECT_ROOT / "data/business/lending_v2.db"
        cls.catalog = PROJECT_ROOT / "data/platform/metrics/metric_reference_v2.json"

    def setUp(self):
        self.connection = verifier.connect_readonly(self.database)
        self.addCleanup(self.connection.close)

    def memory_copy(self):
        copy = sqlite3.connect(":memory:")
        self.connection.backup(copy)
        self.addCleanup(copy.close)
        return copy

    def test_schema_scale_and_metadata(self):
        fields, counts = verifier.verify_schema(self.connection, self.database)
        self.assertEqual(len(counts), 20)
        self.assertGreaterEqual(fields, 330)
        self.assertEqual(generator.SEED, 20261203)
        self.assertEqual(generator.AS_OF.isoformat(), "2027-01-15")

    def test_history_ranges_and_current_versions(self):
        verifier.verify_histories(self.connection)

    def test_masking_nulls_dirty_enums_and_late_arrivals(self):
        verifier.verify_data_quality(self.connection)

    def test_transaction_and_observation_consistency(self):
        verifier.verify_detail(self.connection)

    def test_daily_summary_is_explained_by_batch_cutoff(self):
        gaps = verifier.verify_daily_summary(self.connection)
        self.assertGreaterEqual(gaps["count_gap"], .004)
        self.assertLessEqual(gaps["amount_gap"], .009)

    def test_vintage_matches_independent_installment_reconstruction(self):
        self.assertGreater(verifier.verify_vintage(self.connection), 2000)

    def test_all_reference_sql_and_conflict_groups(self):
        values = verifier.verify_metrics(self.connection, self.catalog)
        self.assertEqual(len(values), 46)
        self.assertTrue(all(value > 0 for value in values.values()))
        self.assertNotEqual(values["v2_credit_funding_conversion_users"],
                            values["v2_credit_funding_conversion_applications"])
        self.assertNotEqual(values["v2_credit_high_risk_at_application"],
                            values["v2_credit_high_risk_current"])

    def test_regime_measures_on_real_transactions(self):
        self.assertEqual(set(verifier.verify_regimes(self.connection)),
                         {"loan_decision", "acquisition", "collection"})

    def test_fixed_seed_reproduces_every_primary_key_row_and_numeric_sum(self):
        self.assertEqual(verifier.verify_reproducibility(self.database), 20)

    def test_history_overlap_is_detected(self):
        corrupted = self.memory_copy()
        corrupted.execute("""
            UPDATE user_risk_level_hist SET valid_to=date(valid_to, '+1 day')
            WHERE (user_id,valid_from) = (
                SELECT user_id,valid_from FROM user_risk_level_hist WHERE is_current=0 LIMIT 1)
        """)
        with self.assertRaises(verifier.VerificationError):
            verifier.verify_histories(corrupted)

    def test_future_payment_is_detected(self):
        corrupted = self.memory_copy()
        corrupted.execute("""
            UPDATE repayment_plan SET paid_date='2027-01-16'
            WHERE repayment_id=(SELECT repayment_id FROM repayment_plan WHERE repayment_status='paid' LIMIT 1)
        """)
        with self.assertRaises(verifier.VerificationError):
            verifier.verify_detail(corrupted)

    def test_invalid_mask_is_detected(self):
        corrupted = self.memory_copy()
        corrupted.execute("UPDATE user SET email_masked='invalid-mask' WHERE user_id=1")
        with self.assertRaises(verifier.VerificationError):
            verifier.verify_data_quality(corrupted)

    def test_fabricated_summary_is_detected(self):
        corrupted = self.memory_copy()
        corrupted.execute("UPDATE dws_daily_loan_summary SET disbursed_amt=disbursed_amt+1")
        with self.assertRaises(verifier.VerificationError):
            verifier.verify_daily_summary(corrupted)

    def test_fabricated_vintage_is_detected(self):
        corrupted = self.memory_copy()
        corrupted.execute("UPDATE dws_monthly_vintage_risk SET m1_plus_cnt=m1_plus_cnt+1")
        with self.assertRaises(verifier.VerificationError):
            verifier.verify_vintage(corrupted)

    def test_invalid_metric_scalar_is_detected(self):
        for bad_sql in ("SELECT NULL", "SELECT 1"):
            catalog = json.loads(self.catalog.read_text())
            catalog["metrics"][0]["reference_sql"] = bad_sql
            with tempfile.TemporaryDirectory(dir=PROJECT_ROOT) as directory:
                invalid_catalog = Path(directory) / "invalid.json"
                invalid_catalog.write_text(json.dumps(catalog))
                with self.assertRaises(verifier.VerificationError):
                    verifier.verify_metrics(self.connection, invalid_catalog)

    def test_overwrite_requires_option_and_failure_preserves_existing_file(self):
        import shutil

        with tempfile.TemporaryDirectory(dir=PROJECT_ROOT) as directory:
            plain = Path(directory) / "plain.db"
            plain.write_bytes(b"existing-output")
            with self.assertRaises(FileExistsError):
                generator.generate_database(plain)
            with self.assertRaises(ValueError):
                generator.generate_database(plain, overwrite=True)
            self.assertEqual(plain.read_bytes(), b"existing-output")

            v1_copy = Path(directory) / "lending_v1_copy.db"
            shutil.copy2(generator.DB_PATH, v1_copy)
            with self.assertRaises(ValueError):
                generator.generate_database(v1_copy, overwrite=True)

            existing_v2 = Path(directory) / "existing_v2.db"
            shutil.copy2(self.database, existing_v2)
            original_size = existing_v2.stat().st_size
            with patch.object(generator, "DAILY_SUMMARY_SQL", "INSERT INTO nonexistent_table VALUES (1)"):
                with self.assertRaises(sqlite3.OperationalError):
                    generator.generate_database(existing_v2, overwrite=True)
            self.assertEqual(existing_v2.stat().st_size, original_size)
            self.assertEqual(sorted(p.name for p in Path(directory).iterdir()),
                             ["existing_v2.db", "lending_v1_copy.db", "plain.db"])

    def test_frozen_database_cannot_be_overwritten(self):
        with self.assertRaises(ValueError):
            generator.generate_database(generator.DB_PATH, overwrite=True)

    def test_v1_entrypoint_forwards_v2_and_preserves_default(self):
        with tempfile.TemporaryDirectory(dir=PROJECT_ROOT) as directory:
            path = Path(directory) / "forwarded.db"
            command = [sys.executable, str(PROJECT_ROOT / "tools/generate_lending_data.py"),
                       "--version", "v2", "--out", str(path)]
            result = subprocess.run(command, capture_output=True, text=True, cwd=PROJECT_ROOT)
            self.assertEqual(result.returncode, 0, result.stderr)
            with closing(verifier.connect_readonly(path)) as conn:
                verifier.verify_schema(conn, path)
                self.assertEqual(verifier.scalar(conn, "SELECT COUNT(*) FROM repayment_plan"),
                                 verifier.scalar(self.connection, "SELECT COUNT(*) FROM repayment_plan"))
            repeated = subprocess.run(command, capture_output=True, text=True, cwd=PROJECT_ROOT)
            self.assertNotEqual(repeated.returncode, 0)
            module_run = subprocess.run(
                [sys.executable, "-m", "tools.generate_lending_data", "--version", "v2", "--out", str(path)],
                capture_output=True, text=True, cwd=PROJECT_ROOT,
            )
            self.assertNotEqual(module_run.returncode, 0)
            self.assertNotIn("ModuleNotFoundError", module_run.stderr)
            default = subprocess.run(
                [sys.executable, str(PROJECT_ROOT / "tools/generate_lending_data.py")],
                capture_output=True, text=True, cwd=PROJECT_ROOT,
            )
            self.assertNotEqual(default.returncode, 0)
            self.assertIn("输出数据库已存在", default.stderr)


class TestPhaseADocumentationV2(unittest.TestCase):
    dictionary = PROJECT_ROOT / "docs/data_dictionary_v2.md"
    glossary = PROJECT_ROOT / "docs/business_glossary_v2.md"
    handbook = PROJECT_ROOT / "data/platform/knowledge/lending_policy_handbook_v2.md"

    def test_dictionary_covers_all_tables_fields_and_relationships(self):
        source = self.dictionary.read_text(encoding="utf-8")
        sections = re.split(r"^### `(\w+)`\n", source, flags=re.M)
        names = sections[1::2]
        documented = dict(zip(names, sections[2::2]))
        legacy = set(generator.SCHEMA_METADATA["legacy_fields"])
        masked = set(generator.SCHEMA_METADATA["masked_fields"])
        field_status = {}
        relationships = set()

        with closing(verifier.connect_readonly(generator.DB_V2_PATH)) as conn:
            schema = verifier.table_columns(conn)
            self.assertEqual(len(names), 20)
            self.assertCountEqual(names, schema)
            for table, columns in schema.items():
                with self.subTest(table=table):
                    block = re.split(r"^## ", documented[table], maxsplit=1, flags=re.M)[0]
                    rows = [row.strip(" |").split(" | ") for row in block.splitlines() if row.startswith("| `")]
                    self.assertTrue(all(len(row) == 7 for row in rows))
                    self.assertCountEqual([row[0].strip("`") for row in rows], [column[1] for column in columns])
                    details_by_field = {row[0].strip("`"): row[1:] for row in rows}
                    foreign_keys = {}
                    for _, _, parent, field, parent_field, *_ in conn.execute(f"PRAGMA foreign_key_list({table})"):
                        parent_field = parent_field or next(column[1] for column in schema[parent] if column[5] == 1)
                        foreign_keys[field] = f"{parent}.{parent_field}"
                        relationships.add((f"{table}.{field}", foreign_keys[field]))

                    composite = sum(bool(column[5]) for column in columns) > 1
                    for _, field, kind, required, _, primary in columns:
                        actual_type, nullable, keys, definition, unit, state = details_by_field[field]
                        with self.subTest(field=field):
                            full_name = f"{table}.{field}"
                            key_parts = []
                            if primary:
                                key_parts.append(f"PK {primary}" if composite else "PK")
                            if field in foreign_keys:
                                key_parts.append(f"FK → `{foreign_keys[field]}`")
                            self.assertEqual((actual_type, nullable, keys),
                                             (kind, "否" if required or primary else "是", "、".join(key_parts) or "—"))
                            self.assertTrue(definition.strip() and unit.strip())
                            expected_state = "已废弃" if full_name in legacy else "敏感脱敏" if full_name in masked else "现用"
                            self.assertEqual(state, expected_state)
                            field_status[full_name] = state

        relation_section = source.split("## 表间关系\n", 1)[1].split("\n## ", 1)[0]
        relationship_rows = re.findall(r"^\| `([\w.]+)` \| `([\w.]+)` \|$", relation_section, re.M)
        self.assertCountEqual(relationship_rows, relationships)
        self.assertEqual(len(field_status), 368)
        self.assertEqual({name for name, status in field_status.items() if status == "已废弃"}, legacy)
        self.assertEqual({name for name, status in field_status.items() if status == "敏感脱敏"}, masked)

    def test_dictionary_covers_field_disambiguation_and_data_quality(self):
        source = self.dictionary.read_text(encoding="utf-8")
        legacy_section = source.split("## 25 个已废弃字段及替代口径\n", 1)[1].split("\n## ", 1)[0]
        legacy_rows = re.findall(r"^\| `([\w.]+)` \| (.+?) \| (.+?) \|$", legacy_section, re.M)
        legacy_fields = generator.SCHEMA_METADATA["legacy_fields"]
        self.assertEqual(len(legacy_rows), 25)
        self.assertCountEqual([field for field, _, _ in legacy_rows], legacy_fields)
        for field, _, replacement in legacy_rows:
            with self.subTest(field=field):
                self.assertRegex(replacement, r"`\w+\.\w+`")
                self.assertNotIn(f"`{field}`", replacement)

        confusion_section = source.split("## 28 组易混淆字段\n", 1)[1].split("\n## ", 1)[0]
        confusion_rows = re.findall(r"^\| [^|]+ \| (`[^|]+) \| [^|]+ \|$", confusion_section, re.M)
        self.assertEqual(len(confusion_rows), 28)
        self.assertCountEqual(
            [frozenset(re.findall(r"`([\w.]+)`", row)) for row in confusion_rows],
            [frozenset(group[1:]) for group in generator.SCHEMA_METADATA["confusion_groups"]],
        )
        overview = source.split("\n## ", 1)[0]
        for sensitive_field in generator.SCHEMA_METADATA["masked_fields"]:
            self.assertIn(f"`{sensitive_field}`", overview)
        for boundary in ("valid_from <= 业务日期 < valid_to", "is_current = 1"):
            self.assertIn(boundary, source)
        quality = source.split("## 已知数据质量问题与标准处理方式\n", 1)[1]
        for heading, terms in {
            "空值": ("city_code", "4%", "bureau_score", "3%"),
            "脏枚举": ("CASE lower", "Male", "APP", "小程序", "PHONE", "短信"),
            "迟到数据": ("etl_load_time", "1–3 天", "业务"),
            "DWD 与 DWS 汇总差异": ("dws_daily_loan_summary", "T+1", "0.5%–0.6%", "loan_application"),
        }.items():
            with self.subTest(heading=heading):
                body = quality.split(f"### {heading}\n", 1)[1].split("\n### ", 1)[0]
                for term in terms:
                    self.assertIn(term, body)

    def test_handbook_chunks_cover_every_metric_and_conflict(self):
        source = self.handbook.read_text(encoding="utf-8")
        headings = re.findall(r"^## \[(DOC-\d+\.\d+)\] [^\n]+\n- 检索关键词：\S", source, re.M)
        chunks = chunk_handbook(self.handbook)
        chunk_ids = [chunk["doc_id"] for chunk in chunks]
        self.assertEqual(len(re.findall(r"^## ", source, re.M)), len(headings))
        self.assertEqual(chunk_ids, headings)
        self.assertEqual(len(set(chunk_ids)), len(chunk_ids))
        self.assertTrue(all(chunk["keywords"] and chunk["content"] for chunk in chunks))
        self.assertTrue({f"DOC-1.{section}" for section in range(1, 9)} <= set(chunk_ids))
        self.assertTrue(set(range(2, 9)) <= {int(chunk_id.split("-")[1].split(".")[0]) for chunk_id in chunk_ids})

        catalog = json.loads(verifier.METRIC_REFERENCE_V2_PATH.read_text(encoding="utf-8"))
        by_title = Counter(chunk["title"] for chunk in chunks)
        by_name = {chunk["title"]: chunk["content"] for chunk in chunks}
        self.assertEqual(len(catalog["metrics"]), 46)
        for metric in catalog["metrics"]:
            with self.subTest(metric=metric["name"]):
                self.assertEqual(by_title[metric["name"]], 1)
                content = by_name[metric["name"]]
                for term in (metric["domain"], metric["department_owner"], metric["default_time_field"], "分母",
                             *metric["primary_tables"]):
                    self.assertIn(term, content)

        labels = {
            "delinquency_grain": "逾期率（金额 vs 笔数）",
            "first_payment_default": "首逾率（FPD30 金额 vs FPD7 笔数）",
            "conversion_grain": "转化率（用户去重 vs 进件笔数）",
            "collection_recovery_grain": "催回率（金额 vs 案件数）",
            "customer_risk_asof": "风险等级（申请时点拉链 vs 当前最新等级）",
        }
        group_rows = re.findall(r"^\| ([^|]+（[^|]+）) \| (.+?) \| (.+?) \|$",
                                by_name["跨部门冲突口径一览"], re.M)
        self.assertEqual(set(labels), set(catalog["conflict_groups"]))
        self.assertCountEqual([name for name, _, _ in group_rows], labels.values())
        for group, name in labels.items():
            content = next(rule for label, rule, _ in group_rows if label == name)
            owners = {metric["department_owner"] for metric in catalog["metrics"] if metric["conflict_group"] == group}
            self.assertTrue(all(owner in content for owner in owners), name)

    def test_business_glossary_covers_core_terms_and_examples(self):
        source = self.glossary.read_text(encoding="utf-8")
        for term in ("获客", "授信准入", "净到账", "还款计划", "FPD7", "FPD30", "M4+", "DPD", "MOB", "Vintage",
                     "Roll Rate", "提前结清", "展期", "入催", "催回", "PTP", "SCD2", "DWD", "DWS", "channel",
                     "risk_level", "risk_grade", "amount", "time", "常见问法对照"):
            self.assertIn(term, source)

    def test_deliverable_docs_do_not_disclose_scenarios_or_source_code(self):
        adjustments = generator.REGIME_ADJUSTMENTS
        acquisition = adjustments["acquisition"]
        restricted = (
            acquisition["campaign"], "春季分期活动", "埋入事件", "剧透",
            "regime_adjustments", "generate_lending_data_v2.py", "def generate_", "随机种子",
        )
        scoped_periods = (
            (adjustments["loan_decision"]["month"], r"华东|east_china|partner_api"),
            (acquisition["start"][:7], r"春季|h5.*(?:分期|installment)|(?:分期|installment).*h5"),
            (acquisition["end"][:7], r"春季|h5.*(?:分期|installment)|(?:分期|installment).*h5"),
            (adjustments["collection"]["month"], re.escape(adjustments["collection"]["agency"])),
        )
        for path in (self.dictionary, self.glossary, self.handbook):
            with self.subTest(path=path.name):
                content = unicodedata.normalize("NFKC", path.read_text(encoding="utf-8")).casefold()
                for term in restricted:
                    self.assertNotIn(term.casefold(), content, f"{path.name} 出现受限内容")
                for month, segment in scoped_periods:
                    year, number = month.split("-")
                    date_pattern = rf"(?<!\d){year}\s*[-–—/.年]\s*0?{int(number)}(?!\d)"
                    for block in content.split("\n\n"):
                        if re.search(date_pattern, block):
                            self.assertNotRegex(block, segment, f"{path.name} 透露了受限期间的业务分组")
                self.assertNotRegex(content, r"(?m)^```(?:python|py)\b")


if __name__ == "__main__":
    unittest.main()
