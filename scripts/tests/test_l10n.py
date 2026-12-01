import json
import os
import subprocess
import unittest
from pathlib import Path

from helpers import MMTest, base_config
from mmlib import l10n, run
from mmlib.run import Result

L10N = Path("frontend/lib/l10n")


class MergeArb(unittest.TestCase):
    def test_rules(self):
        base = {"@@locale": "en", "a": "A", "x": "X"}
        ours = {"@@locale": "en", "a": "A", "x": "X", "c": "C", "@c": {}}
        theirs = {"@@locale": "en", "a": "A2", "x": "X", "b": "B", "@b": {}}
        out, probs = l10n.merge_arb(base, ours, theirs)
        self.assertEqual(probs, [])
        self.assertEqual(list(out), ["@@locale", "a", "x", "c", "@c", "b", "@b"])
        self.assertEqual(out["a"], "A2")
        _, probs = l10n.merge_arb(base, {**ours, "a": "A1"}, theirs)
        self.assertEqual(probs, ["a"])
        out, probs = l10n.merge_arb(base, {k: v for k, v in ours.items() if k != "x"}, theirs)
        self.assertNotIn("x", out)  # deleted on our side, untouched on theirs
        _, probs = l10n.merge_arb(base, {k: v for k, v in ours.items() if k != "x"}, {**theirs, "x": "X9"})
        self.assertEqual(probs, ["x"])

    def test_splice_keeps_our_bytes(self):
        ours_t = '{\n  "@@locale": "en",\n  "a": "A",\n  "@a": {"description": "inline"},\n  "x": "X",\n  "@x": {}\n}\n'
        theirs_t = ('{\n  "@@locale": "en",\n  "a": "A",\n  "@a": {"description": "inline"},\n  "x": "X2",\n  "@x": {},\n'
                    '  "b": "B {n}",\n  "@b": {\n    "placeholders": {"n": {}}\n  }\n}\n')
        ours, theirs = json.loads(ours_t), json.loads(theirs_t)
        obj, probs = l10n.merge_arb(ours, ours, theirs)
        out = l10n.splice(obj, ours, ours_t, theirs_t)
        self.assertEqual(json.loads(out), obj)
        self.assertIn('  "@a": {"description": "inline"},\n', out)   # our inline style kept
        self.assertIn('  "x": "X2",\n', out)                          # their changed value
        self.assertTrue(out.endswith('  "@b": {\n    "placeholders": {"n": {}}\n  }\n}\n'))

    def test_serialize_keeps_indent_and_unicode(self):
        like = '{\n    "@@locale": "el",\n    "a": "γεια"\n}\n'
        self.assertEqual(l10n.serialize(json.loads(like), like), like)


def fake_gen(project):
    """Stand-in for `flutter gen-l10n`: one getter per key of app_en.arb."""
    keys = [k for k in json.loads((project / L10N.relative_to("frontend") / "app_en.arb").read_text(encoding="utf-8"))
            if not k.startswith("@")]
    body = "abstract class AppLocalizations {\n" + "".join(f"  String get {k};\n" for k in keys) + "}\n"
    (project / "lib" / "l10n" / "app_localizations.dart").write_text(body, encoding="utf-8", newline="\n")


class RealRebase(MMTest):
    def setUp(self):
        super().setUp()
        self.old_cwd = os.getcwd()
        os.chdir(self.repo)
        self.gen_calls = []

        def runner(args, cwd):
            if args[0] == "flutter":
                self.gen_calls.append(cwd)
                fake_gen(Path(cwd))
                return Result(0, "")
            p = subprocess.run(args, cwd=cwd, capture_output=True, text=True, encoding="utf-8")
            return Result(p.returncode, p.stdout, p.stderr)
        run.set_runner(runner)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "t@t")
        self.git("config", "user.name", "t")
        self.git("config", "core.autocrlf", "false")
        (self.repo / ".git" / "info" / "exclude").write_text(".missions/\n", encoding="utf-8")
        self.write_config(base_config(conflictResolver="flutter-l10n"))
        (self.repo / "frontend").mkdir()
        (self.repo / "frontend" / "l10n.yaml").write_text("arb-dir: lib/l10n\n", encoding="utf-8")
        (self.repo / "frontend" / "pubspec.yaml").write_text("name: app\n", encoding="utf-8")
        (self.repo / L10N).mkdir(parents=True)
        self.arbs({"a": "A"}, {"a": "α"})
        self.commit("base")

    def tearDown(self):
        os.chdir(self.old_cwd)
        super().tearDown()

    def git(self, *args):
        p = subprocess.run(["git", *args], cwd=self.repo, capture_output=True, text=True, encoding="utf-8")
        return p

    def arbs(self, en, he):
        for loc, data in (("en", en), ("el", he)):
            text = json.dumps({"@@locale": loc, **data}, ensure_ascii=False, indent=2) + "\n"
            (self.repo / L10N / f"app_{loc}.arb").write_text(text, encoding="utf-8", newline="\n")
        fake_gen(self.repo / "frontend")

    def commit(self, msg):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", msg)

    def diverge(self, branch_en, branch_he, main_en, main_he, extra=None):
        self.git("switch", "-q", "-c", "feat")
        self.arbs(branch_en, branch_he)
        if extra:
            (self.repo / "frontend" / "x.dart").write_text(extra[0], encoding="utf-8")
        self.commit("feat: strings")
        self.git("switch", "-q", "main")
        self.arbs(main_en, main_he)
        if extra:
            (self.repo / "frontend" / "x.dart").write_text(extra[1], encoding="utf-8")
        self.commit("feat: other strings")
        self.git("switch", "-q", "feat")
        r = self.git("rebase", "main")
        self.assertNotEqual(r.returncode, 0, "expected a conflict")

    def test_keeps_both_sides_and_finishes_rebase(self):
        self.diverge({"a": "A", "b": "B"}, {"a": "α", "b": "β"}, {"a": "A", "c": "C"}, {"a": "α", "c": "γ"})
        code, out = self.mm("l10n-resolve", "K-1")
        self.assertEqual(code, 0, out)
        self.assertIn("OK K-1: resolved", out)
        self.assertFalse(l10n.rebase_in_progress())
        en = json.loads((self.repo / L10N / "app_en.arb").read_text(encoding="utf-8"))
        he = json.loads((self.repo / L10N / "app_el.arb").read_text(encoding="utf-8"))
        self.assertEqual(list(en), ["@@locale", "a", "c", "b"])
        self.assertEqual(he["b"], "β")
        gen = (self.repo / L10N / "app_localizations.dart").read_text(encoding="utf-8")
        for k in "abc":
            self.assertIn(f"String get {k};", gen)
        log = self.git("log", "--format=%s", "--first-parent").stdout.split("\n")
        self.assertEqual(log[:3], ["feat: strings", "feat: other strings", "base"])
        self.assertEqual(self.git("status", "--porcelain").stdout.strip(), "")

    def test_same_key_different_values_is_not_mechanical(self):
        self.diverge({"a": "A", "b": "B1"}, {"a": "α"}, {"a": "A", "b": "B2"}, {"a": "α"})
        code, out = self.mm("l10n-resolve", "K-1")
        self.assertEqual(code, 1)
        self.assertIn("NOT-MECHANICAL", out)
        self.assertIn("b", out)
        self.assertTrue(l10n.rebase_in_progress())
        self.assertEqual(self.gen_calls, [])

    def test_other_file_conflict_is_not_mechanical(self):
        self.diverge({"a": "A", "b": "B"}, {"a": "α"}, {"a": "A", "c": "C"}, {"a": "α"}, extra=("one\n", "two\n"))
        code, out = self.mm("l10n-resolve", "K-1")
        self.assertEqual(code, 1)
        self.assertIn("NOT-MECHANICAL frontend/x.dart", out)

    def test_refuses_without_rebase(self):
        self.assertEqual(self.mm("l10n-resolve", "K-1")[0], 2)


if __name__ == "__main__":
    unittest.main()
