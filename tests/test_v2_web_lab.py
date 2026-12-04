from html.parser import HTMLParser
from pathlib import Path
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "src" / "web"
JSC = Path("/System/Library/Frameworks/JavaScriptCore.framework/Versions/A/Helpers/jsc")


class LabMarkup(HTMLParser):
    def __init__(self, source):
        super().__init__()
        self.elements = []
        self.inline_scripts = []
        self.in_inline_script = False
        self.feed(source)

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        self.elements.append((tag, attrs))
        if tag == "script":
            self.in_inline_script = "src" not in attrs

    def handle_endtag(self, tag):
        if tag == "script":
            self.in_inline_script = False

    def handle_data(self, data):
        if self.in_inline_script:
            self.inline_scripts.append(data)

    def select(self, attribute):
        return [attrs for _, attrs in self.elements if attribute in attrs]


class V2WebLabTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = (WEB / "index.html").read_text(encoding="utf-8")
        cls.js = (WEB / "v2_governance.js").read_text(encoding="utf-8")
        cls.markup = LabMarkup(cls.html)
        cls.by_id = {attrs["id"]: attrs for attrs in cls.markup.select("id")}

    def test_four_tabs_and_query_default(self):
        tabs = self.markup.select("data-tab")
        self.assertEqual([tab["data-tab"] for tab in tabs], ["query", "eval", "metadata", "logs"])
        panels = [attrs for attrs in self.markup.select("role") if attrs["role"] == "tabpanel"]
        self.assertEqual([panel["id"] for panel in panels], [tab["aria-controls"] for tab in tabs])
        for index, (tab, panel) in enumerate(zip(tabs, panels)):
            self.assertEqual(tab["aria-selected"], "true" if index == 0 else "false")
            self.assertEqual("hidden" in panel, index != 0)
            self.assertEqual(panel["aria-labelledby"], tab["id"])
        self.assertEqual(self.by_id["as-of"]["value"], "2027-01-15")
        self.assertIn("/api/model-status", self.html)

    def test_eval_views_keep_development_details_and_limit_blind_metrics(self):
        views = self.markup.select("data-eval-view")
        self.assertEqual([item["data-eval-view"] for item in views], ["dev", "test"])
        self.assertNotIn("hidden", self.by_id[views[0]["aria-controls"]])
        self.assertIn("hidden", self.by_id[views[1]["aria-controls"]])
        self.assertIn("data.dev_eval ?? data", self.html)
        self.assertIn("7 大题型", self.html)
        self.assertIn("question.ground_truth_sql", self.html)
        blind = self.html.split("function renderBlindEvaluation()", 1)[1].split("function displayTime", 1)[0]
        self.assertIn("overview.test_eval?.runs", blind)
        for key in ("overall_accuracy", "by_category", "coverage", "over_clarification_rate", "error_attribution", "latency_ms"):
            self.assertIn(key, blind)
        self.assertNotRegex(blind, r"\b(?:questions|records|ground_truth_sql|generated_sql)\b")

    def test_v2_metadata_and_ontology_actions(self):
        items = self.markup.select("data-metadata")
        self.assertEqual([item["data-metadata"] for item in items],
                         ["physical", "metrics", "dimensions", "ontology", "knowledge", "guardrails"])
        self.assertEqual([item["data-metadata"] for item in items if item.get("aria-current") == "true"], ["metrics"])
        for removed in ("panel-assets", "tab-assets", "renderAssets", "data-metadata-version",
                        "/api/lab/assets", "/api/lab/metadata", "encodedArchive"):
            self.assertNotIn(removed, self.html + self.js)
        for key in ("v2_knowledge", "v2_guardrails", "/discover", "/validate", "/rules/preview",
                    "/classes/", "fields: {[column]", "/relations", "/rules", "'X-Lab-Request': '1'",
                    "expected_revision: revision", "turtle", "obda_json", "shacl_turtle",
                    "shacl_turtle_snippet", "sample_violations"):
            self.assertIn(key, self.js)
        for key in ("clarification_policy", "default_metric_aliases", "relative_time_anchor", "冲突口径组"):
            self.assertIn(key, self.js)
        for action in ("edit-class", "edit-field", "create-relation", "edit-relation", "delete-relation",
                       "create-rule", "toggle-rule", "edit-rule", "delete-rule", "preview-rule"):
            self.assertIn(f'="{action}"', self.js)

    @unittest.skipUnless(JSC.is_file(), "JavaScriptCore CLI unavailable")
    def test_javascriptcore_syntax(self):
        self.assertEqual(len(self.markup.inline_scripts), 1)
        source = (
            'new Function(read("src/web/v2_governance.js"));\n'
            'const html = read("src/web/index.html");\n'
            'new Function(html.split("<script>")[1].split("</script>")[0]);\n'
            'print("JS_OK");'
        )
        result = subprocess.run([str(JSC), "-e", source], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("JS_OK", result.stdout)


if __name__ == "__main__":
    unittest.main()
