"""在临时副本上验证元数据重建、防丢失门禁及 RDF 生成契约。"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from rdflib import Graph, Literal
from rdflib.namespace import OWL, RDF, SH

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import metric_governance_v2 as metrics
import ontology_governance_v2 as governance
from ontology_artifacts_v2 import (
    assert_rdf_semantics_equal, build_core_shapes_graph, check_catalog_preservation, check_mappings_preservation,
)
from project_paths import DEFAULT_AS_OF
from tools import build_v2_metadata_assets as builder
from validate_ontology_v2 import LEND, validate_ontology_v2

ASSET_PATHS = (
    "METRIC_CATALOG_V2_PATH", "METRIC_REFERENCE_V2_PATH", "MAPPINGS_V2_PATH",
    "ONTOLOGY_V2_PATH", "SHAPES_V2_PATH", "METRIC_EXPORT_V2_PATH",
)
CUSTOM_RULE = {
    "rule_id": "trial_asset_rule", "target_class": "DwdUserInfo", "name": "用户字段校验",
    "message": "请检查用户字段。", "kind": "required", "field": "first_loan_time", "params": {}, "enabled": False,
}
CUSTOM_RELATION = {
    "id": "trial_asset_link", "label": "用户授信关联", "source": "DwdUserInfo",
    "target": "DwdCreditApplication", "from_column": "user_id", "to_column": "user_id",
    "cardinality": "1:N", "relation_kind": "semantic_link", "fanout_risk": True,
    "description": "按用户编号关联。", "trigger_terms": ["申请记录"],
}


def _json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path, content):
    path.write_text(json.dumps(content, ensure_ascii=False, indent=2), encoding="utf-8")


class TestAssetLifecycle(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(TemporaryDirectory()))
        self.originals = {name: getattr(builder, name) for name in ASSET_PATHS}
        self.original_bytes = self.snapshot(self.originals)
        self.live = {}
        for name, path in self.originals.items():
            copy = self.root / "live" / path.relative_to(builder.PROJECT_ROOT)
            copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, copy)
            self.live[name] = copy
        guidance = self.originals["MAPPINGS_V2_PATH"].with_name("ontology_mappings_v2.json")
        self.guidance_path = Path(shutil.copy2(guidance, self.live["MAPPINGS_V2_PATH"].parent))
        self.live["guidance"] = self.guidance_path
        stack.enter_context(patch.multiple(builder, **{name: self.live[name] for name in ASSET_PATHS}))
        self.catalog_path = builder.METRIC_CATALOG_V2_PATH
        self.mappings_path = builder.MAPPINGS_V2_PATH
        self.lock_path = self.root / ".metadata_write.lock"
        stack.enter_context(patch.object(metrics, "_METADATA_LOCK_PATH", self.lock_path))

    @staticmethod
    def snapshot(paths):
        return {name: path.read_bytes() for name, path in paths.items()}

    def test_default_rebuild_preserves_formal_assets(self):
        catalog, mappings = _json(self.catalog_path), _json(self.mappings_path)
        catalog["revision"] = 4
        mappings["revision"] = 5
        catalog["metrics"][0]["as_of_mode"] = "current_only"
        custom = {**catalog["metrics"][0], "metric_id": "trial_asset_cnt", "name": "资产校验示例",
                  "conflict_group": None}
        catalog["metrics"].append(custom)
        mappings["classes"]["DwdUserInfo"]["fields"]["register_time"]["time_aliases"] = ["正式登记时点"]
        mappings["relations"].append(CUSTOM_RELATION)
        mappings["custom_rules"] = [CUSTOM_RULE]
        _write_json(self.catalog_path, catalog)
        _write_json(self.mappings_path, mappings)
        before = self.snapshot(self.live)

        output = self.root / "temporary_output"

        def make_output(prefix):
            self.assertEqual(prefix, "v2_metadata_rebuild_")
            output.mkdir()
            return str(output)

        with patch.object(builder, "mkdtemp", side_effect=make_output), redirect_stdout(StringIO()):
            self.assertEqual(builder.main(), output)
        rebuilt_catalog = _json(output / self.catalog_path.name)
        rebuilt_mappings = _json(output / self.mappings_path.name)
        notes = {item["metric_id"]: item["calculation_notes"] for item in catalog["metrics"][:-1]}
        self.assertEqual(len(notes), 95)
        self.assertTrue(all(notes.values()))
        self.assertEqual({metric["metric_id"]: metric["calculation_notes"]
                          for metric in rebuilt_catalog["metrics"] if metric["metric_id"] in notes}, notes)
        self.assertEqual(rebuilt_catalog["metrics"][-1], custom)
        self.assertEqual(rebuilt_catalog["revision"], 4)
        self.assertEqual(rebuilt_mappings["revision"], 5)
        self.assertEqual(rebuilt_mappings["custom_rules"], [CUSTOM_RULE])
        self.assertIn(CUSTOM_RELATION, rebuilt_mappings["relations"])
        user = rebuilt_mappings["classes"]["DwdUserInfo"]
        self.assertEqual(user["fields"]["register_time"]["time_aliases"], ["正式登记时点"])
        self.assertEqual(user["default_time_field"], "register_time")
        self.assertNotIn("field_relationships", user)
        self.assertNotIn("normalization_rules", user)
        self.assertFalse((output / builder.METRIC_REFERENCE_V2_PATH.name).exists())
        self.assertEqual(self.snapshot(self.live), before)
        self.assertEqual(self.snapshot(self.originals), self.original_bytes)

    def test_write_live_rejects_missing_maintained_values(self):
        catalog, mappings = _json(self.catalog_path), _json(self.mappings_path)
        catalog["revision"] = 3
        catalog["metrics"][0]["as_of_mode"] = "current_only"
        mappings["classes"]["DwdUserInfo"]["fields"]["register_time"]["time_aliases"] = ["正式登记时点"]
        _write_json(self.catalog_path, catalog)
        _write_json(self.mappings_path, mappings)
        before = self.snapshot(self.live)

        mutations = (
            ("calculation_notes", lambda c, m: c["metrics"][0].pop("calculation_notes")),
            ("enum_aliases", lambda c, m: m["enum_aliases"]["dwd_user_info.gender"]["male"].remove("Male")),
            ("修订号.*回退", lambda c, m: c.update(revision=1)),
            ("as_of_mode", lambda c, m: c["metrics"][0].pop("as_of_mode")),
            ("time_role", lambda c, m: m["classes"]["DwdUserInfo"]["fields"]["register_time"].pop("time_role")),
        )
        for expected, mutate in mutations:
            with self.subTest(field=expected), ExitStack() as stack:
                candidate_catalog, candidate_mappings = deepcopy(catalog), deepcopy(mappings)
                mutate(candidate_catalog, candidate_mappings)
                stack.enter_context(patch.object(builder, "merge_maintained_catalog", return_value=candidate_catalog))
                stack.enter_context(patch.object(builder, "merge_maintained_mappings", return_value=candidate_mappings))
                stack.enter_context(patch.object(builder, "build_catalog", return_value=catalog))
                stack.enter_context(patch.object(builder, "build_mappings", return_value=mappings))
                stack.enter_context(patch.object(builder, "_rebuild_maintained_metrics"))
                with self.assertRaisesRegex(ValueError, f"(?s)人工维护资产校验失败.*{expected}"):
                    builder.main(write_live=True)
                self.assertEqual(self.snapshot(self.live), before)

    def test_from_seed_cli_cannot_write_live(self):
        before = self.snapshot(self.live)
        error = StringIO()
        with patch.object(sys, "argv", ["build_v2_metadata_assets.py", "--from-seed", "--write-live"]):
            with redirect_stderr(error), self.assertRaises(SystemExit) as raised:
                builder._cli()
        self.assertEqual(raised.exception.code, 1)
        self.assertIn("人工维护资产校验失败，已拒绝写回", error.getvalue())
        self.assertIn("calculation_notes", error.getvalue())
        self.assertEqual(self.snapshot(self.live), before)

    def test_output_directory_cannot_bypass_write_live(self):
        before = self.snapshot(self.live)
        with self.assertRaisesRegex(ValueError, "指定输出目录会覆盖正式资产"):
            builder.main(out_dir=self.catalog_path.parent)
        self.assertEqual(self.snapshot(self.live), before)

    def test_write_live_publishes_validated_copies_and_keeps_seed(self):
        before = self.snapshot(self.live)
        with redirect_stdout(StringIO()):
            builder.main(write_live=True)
        after = self.snapshot(self.live)
        self.assertNotEqual(after["ONTOLOGY_V2_PATH"], before["ONTOLOGY_V2_PATH"])
        self.assertNotEqual(after["MAPPINGS_V2_PATH"], before["MAPPINGS_V2_PATH"])
        self.assertEqual(after["METRIC_REFERENCE_V2_PATH"], before["METRIC_REFERENCE_V2_PATH"])
        self.assertEqual(after["guidance"], before["guidance"])
        self.assertEqual(self.snapshot(self.originals), self.original_bytes)

    def test_rebuild_from_cli_preserves_governance_deletion_unless_seeds_are_requested(self):
        catalog = _json(self.catalog_path)
        referenced = {key for metric in catalog["metrics"] for key in metrics.direct_dependencies(metric)}
        seed = next(metric for metric in catalog["metrics"] if metric["metric_id"] not in referenced)
        metric_id = seed["metric_id"]
        admin = metrics.MetricGovernance(catalog_path=self.catalog_path)
        admin.delete(metric_id, expected_revision=catalog["revision"])
        output = self.root / "rebuild"
        for options, path, restored in (
            (["--out-dir", str(output)], output / self.catalog_path.name, False),
            (["--write-live"], self.catalog_path, False),
            (["--write-live", "--include-new-seeds"], self.catalog_path, True),
        ):
            with self.subTest(options=options), patch.object(
                sys, "argv", ["build_v2_metadata_assets.py", *options],
            ), redirect_stdout(StringIO()):
                builder._cli()
                self.assertEqual(any(item["metric_id"] == metric_id for item in _json(path)["metrics"]), restored)
        self.assertEqual(self.snapshot(self.originals), self.original_bytes)

    def test_metadata_write_lock_is_exclusive_across_processes(self):
        check_lock = """
import fcntl
import sys
with open(sys.argv[1], "a") as lock:
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit(1)
"""
        command = [sys.executable, "-c", check_lock, str(self.lock_path)]
        with metrics.metadata_write_lock():
            locked = subprocess.run(command, capture_output=True, text=True, timeout=10)
            self.assertEqual((locked.returncode, locked.stderr), (1, ""))
        released = subprocess.run(command, capture_output=True, text=True, timeout=10)
        self.assertEqual((released.returncode, released.stderr), (0, ""))

    def test_live_publication_rechecks_snapshot_after_an_export(self):
        export_path = self.live["METRIC_EXPORT_V2_PATH"]
        admin = metrics.MetricGovernance(catalog_path=self.catalog_path, export_path=export_path)
        rebuild = builder._rebuild_maintained_metrics

        def build_while_export_is_updated(*args):
            rebuild(*args)
            admin.export(write=True)

        before = self.snapshot(self.live)
        with patch.object(builder, "_rebuild_maintained_metrics", side_effect=build_while_export_is_updated):
            with self.assertRaisesRegex(ValueError, "重建期间正式资产已更新"):
                builder.main(write_live=True)
        after = self.snapshot(self.live)
        self.assertNotEqual(after.pop("METRIC_EXPORT_V2_PATH"), before.pop("METRIC_EXPORT_V2_PATH"))
        self.assertEqual(after, before)

    def test_preservation_distinguishes_new_aliases_from_lost_entries(self):
        catalog, mappings = _json(self.catalog_path), _json(self.mappings_path)
        mappings["custom_rules"] = [CUSTOM_RULE]
        mappings["relations"].append(CUSTOM_RELATION)
        updated_catalog, updated_mappings = deepcopy(catalog), deepcopy(mappings)
        metric = updated_catalog["metrics"][0]
        metric["aliases"].append("新增业务别名")
        updated_mappings["enum_aliases"]["dwd_user_info.gender"]["male"].append("新增枚举别名")
        self.assertEqual(check_catalog_preservation(catalog, updated_catalog), [])
        self.assertEqual(check_mappings_preservation(mappings, updated_mappings), [])

        updated_mappings["custom_rules"].clear()
        updated_mappings["relations"].pop()
        updated_mappings["classes"]["DwdUserInfo"]["fields"]["phone_masked"].update(
            status="active", exposed=True, sensitive=False,
        )
        issues = "\n".join(check_mappings_preservation(mappings, updated_mappings))
        for expected in (CUSTOM_RULE["rule_id"], CUSTOM_RELATION["id"], "phone_masked 丢失原有状态（status）",
                         "phone_masked 的 sensitive"):
            self.assertIn(expected, issues)

    def test_shared_artifacts_are_semantically_equal_and_validate(self):
        mappings = _json(self.mappings_path)
        mappings["relations"].append(CUSTOM_RELATION)
        mappings["custom_rules"] = [CUSTOM_RULE]
        ontology = builder.build_ontology(mappings)
        shapes = builder.build_shapes(mappings)
        mappings["r2rml_example"] = builder.render_r2rml_turtle(mappings)
        assert_rdf_semantics_equal(ontology, governance._ontology_source(mappings), label="OWL 本体")
        assert_rdf_semantics_equal(shapes, governance._shapes_source(mappings), label="SHACL 约束")
        assert_rdf_semantics_equal(mappings["r2rml_example"], governance._r2rml_source(mappings), label="R2RML 映射")
        report = validate_ontology_v2(mappings=mappings, ontology_source=ontology, shapes_source=shapes)
        self.assertTrue(report["ok"])
        graph = Graph().parse(data=ontology, format="turtle")
        functional_ids = {LEND[entry["id"]] for entry in mappings["relations"] if entry.get("inverse_id")
                          and entry.get("physical_cardinality") in ("1:1", "N:1")}
        self.assertTrue(functional_ids)
        self.assertEqual(set(graph.subjects(RDF.type, OWL.FunctionalProperty)), functional_ids)

    def test_core_shapes_use_observation_date_and_only_privacy_for_private_fields(self):
        mappings = _json(self.mappings_path)
        self.assertNotIn("as_of", mappings["business_period"])
        field = mappings["classes"]["DwdUserInfo"]["fields"]["age"]
        field.update(exposed=False, primary_key=1, enum={"0": ["未知"]}, unit_or_enum="元")
        date_shape = LEND.DwdRepaySchedule_paid_date_AsOf
        graph = build_core_shapes_graph(mappings)
        self.assertEqual(graph.value(date_shape, SH.maxInclusive), Literal(DEFAULT_AS_OF))
        self.assertEqual(graph.value(LEND.DwdUserInfo_age_Private, SH.maxCount), Literal(0))
        for suffix in ("Required", "Enum", "NonNegative"):
            self.assertNotIn((LEND[f"DwdUserInfo_age_{suffix}"], None, None), graph)
        override = build_core_shapes_graph(mappings, as_of="2027-01-16")
        self.assertEqual(override.value(date_shape, SH.maxInclusive), Literal("2027-01-16"))
        with self.assertRaisesRegex(ValueError, "约束的 RDF 语义不一致"):
            assert_rdf_semantics_equal(graph.serialize(format="turtle"), override.serialize(format="turtle"),
                                       label="约束")
