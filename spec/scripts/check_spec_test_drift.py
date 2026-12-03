#!/usr/bin/env python3
"""Scan spec acceptance criteria IDs ([AC-NN]) and test back-references for drift.

Zero third-party dependencies. Read-only against the target repository.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any


AC_LINE_RE = re.compile(r"^\s*[-*]\s+\[(AC-\d+)\]\s*(.*)$")
MANUAL_MARK_RE = re.compile(r"(\[manual\]|\(manual\)|（人工验证）|\[人工验证\])", re.IGNORECASE)
TEST_REF_RE = re.compile(
    r"""(?:@spec\(\s*["']?|spec:\s*)(?:([^\s#)"'`,;:]+)\s*#\s*)?(AC-\d+)\b"""
)

SKIP_DIRS = {
    ".git",
    "node_modules",
    "target",
    "dist",
    "build",
    ".worktrees",
    ".agent-artifacts",
    "__pycache__",
    ".venv",
    "venv",
    ".idea",
    ".vscode",
}

TEST_DIR_NAMES = {"test", "tests", "__tests__", "spec", "specs"}
TEST_FILE_RE = re.compile(
    r"(^test_.*|.*_test\.[^.]+$|.*\.test\.[^.]+$|.*\.spec\.[^.]+$|.*Test\.[^.]+$|.*Spec\.[^.]+$)"
)


def _context_name(spec_file: Path, specs_root: Path) -> str:
    rel = spec_file.relative_to(specs_root)
    if len(rel.parts) >= 2:
        return rel.parts[0]
    stem = spec_file.stem
    idx = stem.find("-spec")
    return stem[:idx] if idx > 0 else stem


def _scan_specs(specs_root: Path, repo_root: Path) -> tuple[dict[str, dict[str, Any]], list[str], int]:
    spec_files = sorted(
        p for p in specs_root.rglob("*-spec*.md") if p.is_file() and not any(part in SKIP_DIRS for part in p.parts)
    )
    ac_map: dict[str, dict[str, Any]] = {}
    duplicates: list[str] = []

    for spec_file in spec_files:
        ctx = _context_name(spec_file, specs_root)
        rel_path = spec_file.relative_to(repo_root).as_posix()
        for lineno, line in enumerate(spec_file.read_text(encoding="utf-8").splitlines(), start=1):
            match = AC_LINE_RE.match(line)
            if not match:
                continue
            ac_id, body = match.group(1), match.group(2).strip()
            full_id = f"{ctx}#{ac_id}"
            if full_id in ac_map:
                if full_id not in duplicates:
                    duplicates.append(full_id)
                continue
            ac_map[full_id] = {
                "id": full_id,
                "context": ctx,
                "ac_id": ac_id,
                "file": rel_path,
                "line": lineno,
                "manual": bool(MANUAL_MARK_RE.search(body)),
                "text": body,
            }
    return ac_map, sorted(duplicates), len(spec_files)


def _is_candidate_test_file(path: Path, repo_root: Path, explicit_dirs: bool) -> bool:
    if not path.is_file():
        return False
    if path.suffix.lower() in {".png", ".jpg", ".jpeg", ".gif", ".pdf", ".zip", ".jar", ".pyc", ".class", ".so", ".dylib"}:
        return False
    rel = path.relative_to(repo_root)
    if any(part in SKIP_DIRS for part in rel.parts):
        return False
    if explicit_dirs:
        return True
    if rel.parts and rel.parts[0] == "docs":
        return False
    if any(part.lower() in TEST_DIR_NAMES for part in rel.parts[:-1]):
        return True
    return bool(TEST_FILE_RE.match(path.name))


def _scan_tests(
    repo_root: Path, tests_dirs: list[str], ac_map: dict[str, dict[str, Any]]
) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]], int]:
    short_to_full: dict[str, list[str]] = {}
    for full_id, info in ac_map.items():
        short_to_full.setdefault(info["ac_id"], []).append(full_id)

    roots: list[Path]
    explicit = bool(tests_dirs)
    if explicit:
        roots = [repo_root / d for d in tests_dirs]
    else:
        roots = [repo_root]

    refs_by_id: dict[str, list[dict[str, Any]]] = {}
    orphans: list[dict[str, Any]] = []
    scanned_files = 0
    seen_files: set[Path] = set()

    for scan_root in roots:
        if not scan_root.exists():
            continue
        for path in sorted(scan_root.rglob("*")):
            if path in seen_files or not _is_candidate_test_file(path, repo_root, explicit):
                continue
            seen_files.add(path)
            try:
                raw = path.read_bytes()
            except OSError:
                continue
            if b"\x00" in raw:
                continue
            content = raw.decode("utf-8", errors="replace")

            scanned_files += 1
            rel_path = path.relative_to(repo_root).as_posix()
            for lineno, line in enumerate(content.splitlines(), start=1):
                for match in TEST_REF_RE.finditer(line):
                    ctx_part, ac_id = match.group(1), match.group(2)
                    if ctx_part:
                        ref = f"{ctx_part}#{ac_id}"
                        if ref in ac_map:
                            refs_by_id.setdefault(ref, []).append({"file": rel_path, "line": lineno})
                        else:
                            orphans.append({"ref": ref, "file": rel_path, "line": lineno, "reason": "not_in_spec"})
                    else:
                        candidates = short_to_full.get(ac_id, [])
                        if len(candidates) == 1:
                            ref = candidates[0]
                            refs_by_id.setdefault(ref, []).append({"file": rel_path, "line": lineno})
                        elif len(candidates) > 1:
                            orphans.append(
                                {
                                    "ref": ac_id,
                                    "file": rel_path,
                                    "line": lineno,
                                    "reason": f"ambiguous_short_id:{','.join(sorted(candidates))}",
                                }
                            )
                        else:
                            orphans.append({"ref": ac_id, "file": rel_path, "line": lineno, "reason": "not_in_spec"})

    return refs_by_id, orphans, scanned_files


def _git_modified_acs(
    repo_root: Path,
    specs_dir: str,
    base_ref: str,
    ac_map: dict[str, dict[str, Any]],
    refs_by_id: dict[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    specs_root = repo_root / specs_dir
    diff_proc = subprocess.run(
        [
            "git",
            "-C",
            str(repo_root),
            "diff",
            "-U0",
            "--src-prefix=a/",
            "--dst-prefix=b/",
            base_ref,
            "--",
            specs_dir,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if diff_proc.returncode != 0:
        raise RuntimeError(f"git diff failed: {diff_proc.stderr.strip()}")

    names_proc = subprocess.run(
        ["git", "-C", str(repo_root), "diff", "--name-only", base_ref],
        capture_output=True,
        text=True,
        check=False,
    )
    if names_proc.returncode != 0:
        raise RuntimeError(f"git diff --name-only failed: {names_proc.stderr.strip()}")
    changed_files = {line.strip() for line in names_proc.stdout.splitlines() if line.strip()}

    untracked_proc = subprocess.run(
        ["git", "-C", str(repo_root), "ls-files", "--others", "--exclude-standard"],
        capture_output=True,
        text=True,
        check=False,
    )
    if untracked_proc.returncode == 0:
        changed_files.update(line.strip() for line in untracked_proc.stdout.splitlines() if line.strip())

    current_file: str | None = None
    removed_ids: set[str] = set()
    added_ids: set[str] = set()

    for line in diff_proc.stdout.splitlines():
        if line.startswith("+++ "):
            target = line[4:].strip()
            if target == "/dev/null":
                current_file = None
            else:
                current_file = target[2:] if target.startswith("b/") else target
            continue
        if not current_file:
            continue
        spec_path = repo_root / current_file
        try:
            ctx = _context_name(spec_path, specs_root)
        except ValueError:
            continue
        if line.startswith("-") and not line.startswith("---"):
            m = AC_LINE_RE.match(line[1:])
            if m:
                removed_ids.add(f"{ctx}#{m.group(1)}")
        elif line.startswith("+") and not line.startswith("+++"):
            m = AC_LINE_RE.match(line[1:])
            if m:
                added_ids.add(f"{ctx}#{m.group(1)}")

    modified_ids = sorted(removed_ids & added_ids)
    potentially_stale: list[dict[str, Any]] = []
    for full_id in modified_ids:
        if full_id not in ac_map or ac_map[full_id]["manual"]:
            continue
        ref_entries = refs_by_id.get(full_id, [])
        if not ref_entries:
            continue
        ref_files = sorted({entry["file"] for entry in ref_entries})
        if not any(f in changed_files for f in ref_files):
            potentially_stale.append({"id": full_id, "test_files": ref_files})
    return potentially_stale


def _format_text(report: dict[str, Any]) -> str:
    s = report["summary"]
    lines = [
        f"Specs scanned: {s['spec_count']}, ACs: {s['ac_total']} "
        f"(covered: {s['covered_count']}, uncovered: {s['uncovered_count']}, manual: {s['manual_count']})",
        f"Test files scanned: {s['test_files_scanned']}, orphan refs: {s['orphan_count']}, "
        f"duplicate IDs: {s['duplicate_count']}, potentially stale: {s['potentially_stale_count']}",
    ]
    if report["duplicate_ids"]:
        lines.append("\n[ERROR] Duplicate AC IDs:")
        for item in report["duplicate_ids"]:
            lines.append(f"  - {item}")
    if report["uncovered"]:
        lines.append("\n[DRIFT] Uncovered ACs:")
        for item in report["uncovered"]:
            lines.append(f"  - {item}")
    if report["orphan_refs"]:
        lines.append("\n[DRIFT] Orphan test references:")
        for item in report["orphan_refs"]:
            lines.append(f"  - {item['ref']} ({item['file']}:{item['line']}, {item['reason']})")
    if report["potentially_stale"]:
        lines.append("\n[STALE] Modified ACs with untouched tests:")
        for item in report["potentially_stale"]:
            lines.append(f"  - {item['id']} -> {', '.join(item['test_files'])}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check Spec [AC-NN] coverage, orphan test references, and git-diff drift."
    )
    parser.add_argument("--root", default=".", help="Target repository root directory.")
    parser.add_argument("--specs-dir", default="docs/contexts", help="Specs directory relative to --root.")
    parser.add_argument(
        "--tests-dir",
        action="append",
        default=[],
        help="Test directory relative to --root (repeatable). Defaults to auto-detecting test files.",
    )
    parser.add_argument(
        "--git-diff",
        dest="git_diff",
        default=None,
        help="Git base ref (e.g. HEAD, main) to flag modified ACs whose linked tests did not change.",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit 1 when uncovered ACs, orphan refs, or potentially stale ACs are found.",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit machine-readable JSON report.")
    args = parser.parse_args(argv)

    repo_root = Path(args.root).resolve()
    specs_root = repo_root / args.specs_dir
    if not repo_root.is_dir():
        print(f"error: root directory does not exist: {repo_root}", file=sys.stderr)
        return 2
    if not specs_root.is_dir():
        print(f"error: specs directory does not exist: {specs_root}", file=sys.stderr)
        return 2

    ac_map, duplicate_ids, spec_count = _scan_specs(specs_root, repo_root)
    if spec_count == 0:
        print(f"error: no *-spec*.md files found under {specs_root}", file=sys.stderr)
        return 2

    refs_by_id, orphan_refs, scanned_test_files = _scan_tests(repo_root, args.tests_dir, ac_map)

    covered: list[str] = []
    uncovered: list[str] = []
    manual: list[str] = []
    for full_id in sorted(ac_map):
        if ac_map[full_id]["manual"]:
            manual.append(full_id)
        elif full_id in refs_by_id:
            covered.append(full_id)
        else:
            uncovered.append(full_id)

    potentially_stale: list[dict[str, Any]] = []
    if args.git_diff:
        try:
            potentially_stale = _git_modified_acs(repo_root, args.specs_dir, args.git_diff, ac_map, refs_by_id)
        except RuntimeError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    report = {
        "summary": {
            "spec_count": spec_count,
            "ac_total": len(ac_map),
            "covered_count": len(covered),
            "uncovered_count": len(uncovered),
            "manual_count": len(manual),
            "test_files_scanned": scanned_test_files,
            "duplicate_count": len(duplicate_ids),
            "orphan_count": len(orphan_refs),
            "potentially_stale_count": len(potentially_stale),
        },
        "duplicate_ids": duplicate_ids,
        "covered": covered,
        "uncovered": uncovered,
        "manual": manual,
        "orphan_refs": orphan_refs,
        "potentially_stale": potentially_stale,
    }

    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(_format_text(report))

    if duplicate_ids:
        return 1
    if args.strict and (uncovered or orphan_refs or potentially_stale):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
