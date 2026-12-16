"""config.suiteSelection: the full gate runs only the suites the diff touches."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from mmlib import worker  # noqa: E402

SEL = {"script": "t.ps1", "alwaysFull": r"^(t\.ps1$|ci/)", "neutral": r"^docs/|\.md$", "waiver": "w",
       "suites": [{"skipArg": "-SkipApi", "paths": r"^api/"},
                  {"skipArg": "-SkipUi", "paths": r"^ui/", "ownPathsOnly": True}]}
SCRIPT = "param([switch]$SkipApi, [switch]$SkipUi)"


class DiffSkips(unittest.TestCase):
    def skips(self, *files, script=SCRIPT):
        return worker.diff_skips(SEL, list(files), script)[0]

    def test_api_only_skips_ui(self):
        self.assertEqual(self.skips("api/a.py", "docs/x.md"), ["-SkipUi"])

    def test_ui_only_skips_api(self):
        self.assertEqual(self.skips("ui/a.ts"), ["-SkipApi"])

    def test_both_components_skip_nothing(self):
        self.assertEqual(self.skips("api/a.py", "ui/a.ts"), [])

    def test_docs_only_skips_every_suite(self):
        self.assertEqual(self.skips("README.md"), ["-SkipApi", "-SkipUi"])

    def test_gate_script_runs_everything(self):
        self.assertEqual(self.skips("api/a.py", "t.ps1"), [])

    def test_unknown_path_never_selects_an_own_paths_only_suite(self):
        self.assertEqual(self.skips("api/a.py", "infra/main.tf"), ["-SkipUi"])
        self.assertEqual(self.skips("infra/main.tf"), ["-SkipUi"])

    def test_missing_script_leaves_the_decision_to_the_caller(self):
        original = worker.changed_files
        worker.changed_files = lambda base: ["api/a.py"]
        try:
            self.assertIsNone(worker.select_suites({"suiteSelection": SEL}, "cmd", {}, "main"))
        finally:
            worker.changed_files = original

    def test_unknown_or_empty_diff_skips_nothing(self):
        self.assertEqual(self.skips(), [])
        self.assertEqual(worker.diff_skips(SEL, None, SCRIPT)[0], [])

    def test_switch_the_script_lacks_is_not_passed(self):
        self.assertEqual(self.skips("README.md", script="param([switch]$SkipApi)"), ["-SkipApi"])


if __name__ == "__main__":
    unittest.main()
