import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "check_spec_test_drift.py"


def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        check=False,
    )


class CheckSpecTestDriftTest(unittest.TestCase):
    # spec:技能工程#AC-03
    def test_detects_covered_uncovered_manual_and_orphan_refs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec_dir = root / "docs" / "contexts" / "订单"
            spec_dir.mkdir(parents=True)
            (spec_dir / "订单-spec.md").write_text(
                "# 订单\n\n"
                "## 下单\n\n"
                "### 验收标准\n"
                "- [AC-01] 当用户提交有效订单，应返回订单号。\n"
                "- [AC-02] 当库存不足时，应拒绝下单并返回库存不足错误。\n"
                "- [AC-03] [manual] 当运维查看大盘，应看到告警恢复。\n",
                encoding="utf-8",
            )
            tests_dir = root / "tests"
            tests_dir.mkdir()
            (tests_dir / "test_order.py").write_text(
                f"# {'spec'}:订单#AC-01\n"
                "def test_create_order():\n"
                "    pass\n\n"
                f"# {'@spec'}(订单#AC-99)\n"
                "def test_deleted_behavior():\n"
                "    pass\n",
                encoding="utf-8",
            )

            proc = run_cli("--root", str(root), "--json", "--strict")
            self.assertEqual(proc.returncode, 1, proc.stderr)
            report = json.loads(proc.stdout)
            self.assertEqual(report["summary"]["spec_count"], 1)
            self.assertEqual(report["summary"]["ac_total"], 3)
            self.assertEqual(report["summary"]["manual_count"], 1)
            self.assertEqual(report["covered"], ["订单#AC-01"])
            self.assertEqual(report["uncovered"], ["订单#AC-02"])
            self.assertEqual(report["manual"], ["订单#AC-03"])
            self.assertEqual(len(report["orphan_refs"]), 1)
            self.assertEqual(report["orphan_refs"][0]["ref"], "订单#AC-99")

    # spec:技能工程#AC-03
    def test_strict_passes_when_all_non_manual_ac_covered_and_no_orphans(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec_dir = root / "docs" / "contexts" / "order"
            spec_dir.mkdir(parents=True)
            (spec_dir / "order-spec.md").write_text(
                "# order\n\n"
                "### 验收标准\n"
                "- [AC-01] 当用户下单，应创建订单。\n",
                encoding="utf-8",
            )
            tests_dir = root / "tests"
            tests_dir.mkdir()
            (tests_dir / "OrderTest.java").write_text(
                f'// @Tag("{"spec"}:order#AC-01")\nclass OrderTest {{}}\n',
                encoding="utf-8",
            )

            proc = run_cli("--root", str(root), "--json", "--strict")
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            report = json.loads(proc.stdout)
            self.assertEqual(report["covered"], ["order#AC-01"])
            self.assertEqual(report["uncovered"], [])
            self.assertEqual(report["orphan_refs"], [])

    # spec:技能工程#AC-04
    def test_duplicate_ac_id_in_same_context_exits_nonzero(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec_dir = root / "docs" / "contexts" / "billing"
            spec_dir.mkdir(parents=True)
            (spec_dir / "billing-spec.md").write_text(
                "# billing\n\n"
                "### 验收标准\n"
                "- [AC-01] 第一条。\n"
                "- [AC-01] 重复条。\n",
                encoding="utf-8",
            )
            (root / "tests").mkdir()

            proc = run_cli("--root", str(root), "--json")
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            report = json.loads(proc.stdout)
            self.assertEqual(report["duplicate_ids"], ["billing#AC-01"])

    # spec:技能工程#AC-04
    def test_missing_or_empty_specs_dir_exits_nonzero_instead_of_false_green(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_cli("--root", tmp, "--json")
            self.assertEqual(proc.returncode, 2)
            self.assertIn("error", proc.stderr.lower() + proc.stdout.lower())

            empty_specs = Path(tmp) / "docs" / "contexts"
            empty_specs.mkdir(parents=True)
            proc_empty = run_cli("--root", tmp, "--json")
            self.assertEqual(proc_empty.returncode, 2)
            self.assertIn("error", proc_empty.stderr.lower() + proc_empty.stdout.lower())

    # spec:技能工程#AC-03
    def test_git_diff_flags_modified_ac_whose_test_did_not_change_even_with_noprefix(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.name", "Tester"], cwd=root, check=True)
            subprocess.run(["git", "config", "diff.noprefix", "true"], cwd=root, check=True)

            spec_file = root / "docs" / "contexts" / "auth" / "auth-spec.md"
            spec_file.parent.mkdir(parents=True)
            spec_file.write_text(
                "# auth\n\n"
                "### 验收标准\n"
                "- [AC-01] 当密码错误 3 次，应锁定 5 分钟。\n"
                "- [AC-02] 当令牌过期，应返回 401。\n",
                encoding="utf-8",
            )
            test_file = root / "tests" / "test_auth.py"
            test_file.parent.mkdir(parents=True)
            test_file.write_text(
                f"# {'spec'}:auth#AC-01\ndef test_lock(): pass\n\n"
                f"# {'spec'}:auth#AC-02\ndef test_401(): pass\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "add", "."], cwd=root, check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)

            # Modify AC-01 text without touching test_auth.py
            spec_file.write_text(
                "# auth\n\n"
                "### 验收标准\n"
                "- [AC-01] 当密码错误 5 次，应锁定 15 分钟。\n"
                "- [AC-02] 当令牌过期，应返回 401。\n",
                encoding="utf-8",
            )

            proc = run_cli("--root", str(root), "--git-diff", "HEAD", "--json", "--strict")
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            report = json.loads(proc.stdout)
            self.assertEqual(len(report["potentially_stale"]), 1)
            self.assertEqual(report["potentially_stale"][0]["id"], "auth#AC-01")


if __name__ == "__main__":
    unittest.main()
