"""防止开发集题号和题面进入运行时代码及平台资产。"""
import json
from pathlib import Path
import re
import unicodedata
import unittest


ROOT = Path(__file__).resolve().parents[1]
MIN_OVERLAP = 12


def _normalize(text, *, strip_punctuation):
    return "".join(
        char for char in unicodedata.normalize("NFKC", text).casefold()
        if not char.isspace() and not (strip_punctuation and unicodedata.category(char).startswith("P"))
    )


def _windows(text):
    return {text[index:index + MIN_OVERLAP] for index in range(len(text) - MIN_OVERLAP + 1)}


class TestNoBenchmarkLeakage(unittest.TestCase):
    def test_runtime_sources_exclude_development_questions(self):
        items = []
        for path, key in (("dev_benchmark_v2.json", "questions"), ("dev_attribution_probes_v2.json", "probes")):
            items.extend(json.loads((ROOT / "eval" / path).read_text(encoding="utf-8"))[key])
        ids = "|".join(re.escape(item["id"]) for item in items)
        # 仅以 ASCII 标识符字符为边界，中文紧邻题号也应发现。
        id_pattern = re.compile(rf"(?<![a-z0-9_])(?:{ids})(?![a-z0-9_])", re.IGNORECASE | re.ASCII)
        indexes = {}
        for strip_punctuation in (False, True):
            index = {}
            for item in items:
                question = _normalize(item["question"], strip_punctuation=strip_punctuation)
                for window in _windows(question):
                    index.setdefault(window, set()).add(item["id"])
            indexes[strip_punctuation] = index

        assets = (ROOT / "data" / "platform").rglob("*")
        # 系统目录索引是二进制缓存，不属于平台资产。
        files = sorted([*(ROOT / "src").rglob("*.py"),
                        *(path for path in assets if path.is_file() and path.name != ".DS_Store")])
        failures = []
        for path in files:
            relative = path.relative_to(ROOT)
            self.assertTrue(path.resolve().is_relative_to(ROOT), f"{relative} 指向仓库之外")
            source = path.read_text(encoding="utf-8")
            found_ids = set(id_pattern.findall(unicodedata.normalize("NFKC", source)))
            if found_ids:
                failures.append(f"{relative} 包含开发集题号 {'、'.join(sorted(found_ids))}")
            found_questions = set()
            for strip_punctuation, index in indexes.items():
                content = _normalize(source, strip_punctuation=strip_punctuation)
                for window in _windows(content) & index.keys():
                    found_questions.update(index[window])
            if found_questions:
                failures.append(f"{relative} 与开发集题面 {'、'.join(sorted(found_questions))} 连续重合至少 {MIN_OVERLAP} 字")
        self.assertEqual(failures, [])
