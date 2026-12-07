from __future__ import annotations

import json
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import unicodedata
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))
from tools import generate_lending_data_v2 as generator
from tools import verify_v2_data_and_metrics as verifier
from metric_governance_v2 import read_business_period
from plugins.guardrails import GUARDRAIL_RULES_PATH, load_guardrail_rules, resolve_with_guardrails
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
        self.assertEqual(fields, 368)
        self.assertEqual(generator.SEED, 20261203)
        self.assertEqual(generator.AS_OF.isoformat(), "2027-01-15")

    def test_history_ranges_and_current_versions(self):
        verifier.verify_histories(self.connection)

    def test_masking_nulls_dirty_enums_and_late_arrivals(self):
        verifier.verify_data_quality(self.connection)

    def test_transaction_and_observation_consistency(self):
        verifier.verify_detail(self.connection)

    def test_pending_applications_concentrate_at_period_end(self):
        self.assertEqual(set(verifier.verify_pending_applications(self.connection)), {"credit", "loan"})
        corrupted = self.memory_copy()
        corrupted.execute("UPDATE dwd_loan_application SET decision_status = 'pending' WHERE loan_apply_id = 1")
        with self.assertRaisesRegex(verifier.VerificationError, "待审批须集中"):
            verifier.verify_pending_applications(corrupted)

    def test_daily_summary_is_explained_by_batch_cutoff(self):
        gaps = verifier.verify_daily_summary(self.connection)
        self.assertGreaterEqual(gaps["count_gap"], .004)
        self.assertLessEqual(gaps["amount_gap"], .009)

    def test_vintage_matches_independent_installment_reconstruction(self):
        self.assertGreater(verifier.verify_vintage(self.connection), 2000)

    def test_all_reference_sql_and_conflict_groups(self):
        values = verifier.verify_metrics(self.connection, self.catalog)
        self.assertEqual(len(values), 95)
        self.assertTrue(all(value > 0 for value in values.values()))
        self.assertNotEqual(values["credit_to_loan_user_rate"],
                            values["credit_to_loan_order_rate"])
        self.assertNotEqual(values["credit_high_risk_apply_rate"],
                            values["credit_high_risk_curr_rate"])

    def test_net_arrival_reference_counts_successful_funding_after_business_period(self):
        reference = json.loads(self.catalog.read_text(encoding="utf-8"))
        metric = next(item for item in reference["metrics"] if item["metric_id"] == "loan_net_arrival_amt")
        self.assertEqual(metric["base_where"], ["loan_status = 'disbursed'"])
        self.assertEqual(metric["default_time_field"], "dwd_loan_application.fund_arrival_time")
        period_end = "2027-01-01"
        total = verifier.scalar(self.connection, metric["reference_sql"])
        within_period = verifier.scalar(self.connection, """
            SELECT SUM(actual_transfer_amt) FROM dwd_loan_application
            WHERE loan_status = 'disbursed' AND fund_arrival_time < ?
        """, (period_end,))
        after_period = verifier.scalar(self.connection, """
            SELECT SUM(actual_transfer_amt) FROM dwd_loan_application
            WHERE loan_status = 'disbursed' AND fund_arrival_time >= ?
        """, (period_end,))
        self.assertGreater(after_period, 0)
        self.assertAlmostEqual(total, within_period + after_period, places=6)

    def test_regime_measures_on_real_transactions(self):
        self.assertEqual(set(verifier.verify_regimes(self.connection)),
                         {"loan_decision", "acquisition", "collection"})

    def test_fixed_seed_reproduces_every_primary_key_row_and_numeric_sum(self):
        self.assertEqual(verifier.verify_reproducibility(self.database), 20)

    def test_history_overlap_is_detected(self):
        corrupted = self.memory_copy()
        corrupted.execute("""
            UPDATE dwd_user_risk_level_hist SET valid_to=date(valid_to, '+1 day')
            WHERE (user_id,valid_from) = (
                SELECT user_id,valid_from FROM dwd_user_risk_level_hist WHERE is_current=0 LIMIT 1)
        """)
        with self.assertRaises(verifier.VerificationError):
            verifier.verify_histories(corrupted)

    def test_future_payment_is_detected(self):
        corrupted = self.memory_copy()
        corrupted.execute("""
            UPDATE dwd_repay_schedule SET paid_date='2027-01-16'
            WHERE repayment_id=(SELECT repayment_id FROM dwd_repay_schedule WHERE repayment_status='paid' LIMIT 1)
        """)
        with self.assertRaises(verifier.VerificationError):
            verifier.verify_detail(corrupted)

    def test_invalid_mask_is_detected(self):
        corrupted = self.memory_copy()
        corrupted.execute("UPDATE dwd_user_info SET email_masked='invalid-mask' WHERE user_id=1")
        with self.assertRaises(verifier.VerificationError):
            verifier.verify_data_quality(corrupted)

    def test_fabricated_summary_is_detected(self):
        corrupted = self.memory_copy()
        corrupted.execute("UPDATE dws_loan_summary_daily SET disbursed_amt=disbursed_amt+1")
        with self.assertRaises(verifier.VerificationError):
            verifier.verify_daily_summary(corrupted)

    def test_fabricated_vintage_is_detected(self):
        corrupted = self.memory_copy()
        corrupted.execute("UPDATE dws_risk_vintage_monthly SET m1_plus_cnt=m1_plus_cnt+1")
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

            unrelated = Path(directory) / "unrelated.db"
            with closing(sqlite3.connect(unrelated)) as conn:
                conn.execute("CREATE TABLE unrelated (id INTEGER PRIMARY KEY)")
            original = unrelated.read_bytes()
            with self.assertRaises(ValueError):
                generator.generate_database(unrelated, overwrite=True)
            self.assertEqual(unrelated.read_bytes(), original)

            existing_v2 = Path(directory) / "existing_v2.db"
            shutil.copy2(self.database, existing_v2)
            original_size = existing_v2.stat().st_size
            with patch.object(generator, "DAILY_SUMMARY_SQL", "INSERT INTO nonexistent_table VALUES (1)"):
                with self.assertRaises(sqlite3.OperationalError):
                    generator.generate_database(existing_v2, overwrite=True)
            self.assertEqual(existing_v2.stat().st_size, original_size)
            self.assertEqual(sorted(p.name for p in Path(directory).iterdir()),
                             ["existing_v2.db", "plain.db", "unrelated.db"])

    def test_v2_entrypoint_generates_database_and_rejects_existing_output(self):
        with tempfile.TemporaryDirectory(dir=PROJECT_ROOT) as directory:
            path = Path(directory) / "generated.db"
            command = [sys.executable, str(PROJECT_ROOT / "tools/generate_lending_data_v2.py"), "--out", str(path)]
            result = subprocess.run(command, capture_output=True, text=True, cwd=PROJECT_ROOT)
            self.assertEqual(result.returncode, 0, result.stderr)
            with closing(verifier.connect_readonly(path)) as conn:
                verifier.verify_schema(conn, path)
                self.assertEqual(verifier.scalar(conn, "SELECT COUNT(*) FROM dwd_repay_schedule"),
                                 verifier.scalar(self.connection, "SELECT COUNT(*) FROM dwd_repay_schedule"))
            repeated = subprocess.run(
                [sys.executable, "-m", "tools.generate_lending_data_v2", "--out", str(path)],
                capture_output=True, text=True, cwd=PROJECT_ROOT,
            )
            self.assertEqual(repeated.returncode, 2)
            self.assertIn("数据库已存在", repeated.stderr)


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
            "DWD 与 DWS 汇总差异": ("dws_loan_summary_daily", "T+1", "0.5%–0.6%", "dwd_loan_application"),
        }.items():
            with self.subTest(heading=heading):
                body = quality.split(f"### {heading}\n", 1)[1].split("\n### ", 1)[0]
                for term in terms:
                    self.assertIn(term, body)

    def test_three_metadata_sources_cover_governance_rules(self):
        source = self.handbook.read_text(encoding="utf-8")
        headings = re.findall(r"^## \[(DOC-\d+\.\d+)\] [^\n]+\n- 检索关键词：\S", source, re.M)
        chunks = chunk_handbook()
        chunk_ids = [chunk["doc_id"] for chunk in chunks]
        self.assertEqual(len(re.findall(r"^## ", source, re.M)), len(headings))
        self.assertEqual(chunk_ids, headings)
        self.assertGreaterEqual(len(chunks), 10)
        self.assertLessEqual(len(chunks), 14)
        self.assertEqual(chunk_ids, [f"DOC-1.{section}" for section in range(1, 13)])
        self.assertTrue(all(chunk["keywords"] and chunk["content"] for chunk in chunks))

        metrics_dir = PROJECT_ROOT / "data/platform/metrics"
        catalog = json.loads((metrics_dir / "metric_catalog_v2.json").read_text(encoding="utf-8"))
        reference = json.loads(verifier.METRIC_REFERENCE_V2_PATH.read_text(encoding="utf-8"))
        metrics = {metric["metric_id"]: metric for metric in catalog["metrics"]}
        handbook_titles = {chunk["title"] for chunk in chunks}
        self.assertEqual(len(metrics), 95)
        self.assertEqual(set(metrics), {metric["metric_id"] for metric in reference["metrics"]})
        self.assertTrue(handbook_titles.isdisjoint(metric["name"] for metric in metrics.values()))
        self.assertNotIn("跨部门冲突口径一览", handbook_titles)
        self.assertNotRegex(source, r"(?m)^- (?:分子为|分母为|默认时间字段为|业务域与部门为)")
        for metric in metrics.values():
            with self.subTest(metric=metric["metric_id"]):
                self.assertTrue(metric["aliases"])
                self.assertTrue(all(alias.strip() for alias in metric["aliases"]))
                self.assertTrue(metric["calculation_notes"].strip())
                self.assertLessEqual(len(metric["calculation_notes"]), 4000)
                self.assertTrue(metric["primary_tables"] and metric["default_time_field"])
                self.assertTrue(metric["business_definition"] and metric["compiled_sql"])

        expected_rules = {
            "mkt_reg_cost_avg_amt": ({"CAC"}, ("广告费", "渠道费")),
            "mkt_ad_click_rate": ({"CTR"}, ("曝光", "总量之比")),
            "mkt_coupon_redeem_rate": ({"发券核销率"}, ("发放时间", "全部已发券", "过期券")),
            "risk_fpd7_order_rate": ({"FPD7", "首逾率"}, ("首期应还日", "超过 7 天", "未成熟")),
            "risk_fpd30_amt_rate": ({"FPD30", "首逾率"}, ("超过 30 天", "原始放款本金")),
            "risk_roll_m0_m1_rate": ({"Roll Rate"}, ("次月结清", "起始分母")),
            "risk_roll_m1_m2_rate": ({"Roll Rate"}, ("次月结清", "起始分母")),
            "coll_ptp_kept_rate": ({"PTP履约率"}, ("承诺应还日", "部分履约", "只进分母", "待定排除")),
            "rev_loan_weighted_annual_rate": ({"加权年化利率"}, ("乘原放款本金", "成功放款本金")),
        }
        for metric_id, (aliases, terms) in expected_rules.items():
            with self.subTest(metric=metric_id):
                metric = metrics[metric_id]
                self.assertTrue(aliases <= set(metric["aliases"]))
                for term in terms:
                    self.assertIn(term, metric["calculation_notes"])

        groups = catalog["conflict_groups"]
        self.assertEqual(groups, reference["conflict_groups"])
        self.assertEqual(len(groups), 11)
        for group in groups:
            members = [metric for metric in metrics.values() if metric["conflict_group"] == group]
            self.assertGreaterEqual(len(members), 2, group)
            self.assertTrue(all(metric["department_owner"] and metric["aliases"] for metric in members), group)

        ontology_dir = PROJECT_ROOT / "data/platform/ontology"
        mappings = json.loads((ontology_dir / "obda_mappings_v2.json").read_text(encoding="utf-8"))["classes"]
        guidance = json.loads((ontology_dir / "ontology_mappings_v2.json").read_text(encoding="utf-8"))["classes"]
        self.assertEqual(len(mappings), 20)
        self.assertLessEqual(guidance.keys(), mappings.keys())
        required_fields = {
            "DwdLoanApplication": {"loan_amount", "loan_amt", "disbursed_amount", "service_fee",
                                   "upfront_fee", "principal_amt_v2", "actual_transfer_amt", "booked_amount"},
            "DwsLoanSummaryDaily": {"stat_date", "run_cutoff_time"},
            "DimMktCampaign": {"actual_spend", "reached_users", "clicked_users",
                               "attributed_credit_users", "attributed_loan_users"},
            "DwdUserRiskLevelHist": {"user_id", "valid_from", "valid_to", "risk_level"},
            "DwdUserCityLevelHist": {"user_id", "valid_from", "valid_to", "city_level"},
            "DwdCreditApplication": {"credit_apply_id"},
            "DwdRepaySchedule": {"loan_apply_id"},
            "DwdCollCase": {"loan_apply_id", "case_id"},
            "DwdCollAction": {"case_id", "action_id"},
        }
        required_normalization = {
            "DimMktCampaign": {"channel_code"},
            "DwdUserInfo": {"gender"},
            "DwdCollAction": {"action_type", "contact_channel"},
        }
        for class_id, entry in guidance.items():
            with self.subTest(entity=class_id):
                known_fields = mappings[class_id]["fields"].keys()
                relationships = entry.get("field_relationships", [])
                fields = {field for relationship in relationships for field in relationship["fields"]}
                self.assertLessEqual(fields, known_fields)
                self.assertTrue(all(item["title"] and item["rule"] and item["fields"] for item in relationships))
                for rule in entry.get("normalization_rules", []):
                    self.assertIn(rule["field"], known_fields)
                    self.assertTrue(rule["rule"] and rule["dirty_examples"] and rule["note"])
        for class_id, required in required_fields.items():
            fields = {field for item in guidance[class_id]["field_relationships"] for field in item["fields"]}
            self.assertLessEqual(required, fields, class_id)
        for class_id, required in required_normalization.items():
            fields = {rule["field"] for rule in guidance[class_id]["normalization_rules"]}
            self.assertLessEqual(required, fields, class_id)
        for class_id in ("DwdUserRiskLevelHist", "DwdUserCityLevelHist"):
            rule = guidance[class_id]["field_relationships"][0]["rule"]
            self.assertIn("valid_from <= date(业务时间) < valid_to", rule)
        for class_id in ("DwdCreditApplication", "DwdRepaySchedule", "DwdCollCase", "DwdCollAction"):
            self.assertTrue(any("1:N" in item["title"] for item in guidance[class_id]["field_relationships"]))
        for chapter_id, terms in {
            "DOC-1.9": ("固定队列", "次月结清", "部分履约"),
            "DOC-1.10": ("经营日报", "T+1", "迟到"),
            "DOC-1.11": ("全周期累计", "中英文", "规范字段"),
            "DOC-1.12": ("CAC", "CTR", "FPD", "M1+", "M3+", "PTP", "SCD2", "批下来的额度", "到卡金额"),
        }.items():
            chapter = next(chunk for chunk in chunks if chunk["doc_id"] == chapter_id)
            for term in terms:
                self.assertIn(term, chapter["title"] + chapter["content"])

    def test_guardrail_file_covers_v2_period_and_masked_columns(self):
        raw = json.loads(GUARDRAIL_RULES_PATH.read_text(encoding="utf-8"))
        self.assertEqual(raw["version"], 2)
        self.assertNotIn("data_period", raw)
        self.assertNotIn("sensitive_columns", raw)
        config = load_guardrail_rules()
        self.assertEqual(config["data_period"], read_business_period())
        masked_columns = {field.split(".")[1] for field in generator.SCHEMA_METADATA["masked_fields"]}
        self.assertCountEqual(config["sensitive_columns"], masked_columns)
        for field in (*masked_columns, "手机号", "身份证号", "银行卡号", "邮箱", "催收联系电话"):
            with self.subTest(field=field):
                decision = resolve_with_guardrails(f"导出{field}", config)
                self.assertEqual(decision["guardrail_rule"], "sensitive_column")
                self.assertEqual(decision["status"], "rejected")
        self.assertIsNone(resolve_with_guardrails("预估2026年12月放款金额", config))
        self.assertEqual(resolve_with_guardrails("预估2027年1月放款金额", config)["guardrail_rule"],
                         "forecast_outside_period")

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
