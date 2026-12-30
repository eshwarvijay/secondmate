#!/usr/bin/env python3
"""diff-mutants.py -- diff-scoped negative-control micro-mutant verifier.

Copies `--repo` into an isolated `0700` temporary directory (archiving symlinks
without dereferencing, NEVER mutating `--repo` in place), verifies that
`--test-cmd` passes on the unmutated baseline, generates up to `--max-mutants`
syntax-validated single-point micro-mutants strictly on lines added or modified
in `base..HEAD`, and reports `killed` vs `survived` mutants.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import ast
import json
import os
import pathlib
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import time
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

GIT_ENV_UNSET = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")
HUNK_HDR_RE = re.compile(r"^@@ -[0-9]+(?:,[0-9]+)? \+([0-9]+)(?:,([0-9]+))? @@")
TEST_OR_DOC_RE = re.compile(
    r"(^|/)(tests?|__tests__|spec|evals|docs)/"
    r"|(^|/)test_[^/]+"
    r"|[^/]+_test\.[A-Za-z0-9]+$"
    r"|\.(test|spec)\.[A-Za-z0-9]+$"
    r"|\.(md|rst|txt|json|ya?ml|toml|lock)$",
    re.IGNORECASE,
)
STRING_SPAN_RE = re.compile(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|`(?:\\.|[^`\\])*`')
LOG_LINE_RE = re.compile(r"^\s*(logger\.|logging\.|console\.|log\.|println!|eprintln!|fmt\.Print)")

NON_PY_SWAPS: List[Tuple[str, str, str]] = [
    ("===", "!==", "flip strict equality === to !=="),
    ("!==", "===", "flip strict inequality !== to ==="),
    ("==", "!=", "flip equality == to !="),
    ("!=", "==", "flip inequality != to =="),
    ("<=", ">", "flip <= to >"),
    (">=", "<", "flip >= to <"),
    ("&&", "||", "flip logical && to ||"),
    ("||", "&&", "flip logical || to &&"),
    ("true", "false", "flip boolean true to false"),
    ("false", "true", "flip boolean false to true"),
]


def _clean_git_env() -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in GIT_ENV_UNSET}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["LC_ALL"] = "C"
    return env


def _validate_repo_root(repo_arg: str) -> pathlib.Path:
    if not repo_arg or "\x00" in repo_arg:
        raise ValueError("invalid --repo path")
    p = pathlib.Path(repo_arg)
    try:
        st = os.lstat(str(p))
    except OSError as exc:
        raise ValueError(f"--repo does not exist: {repo_arg} ({exc})") from exc
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f"--repo must not be a symlink: {repo_arg}")
    if not stat.S_ISDIR(st.st_mode):
        raise ValueError(f"--repo is not a directory: {repo_arg}")
    return p.resolve()


def _validate_git_ref(ref: str, flag: str) -> str:
    if not ref or "\x00" in ref or "\n" in ref or "\r" in ref:
        raise ValueError(f"invalid {flag}")
    if ref.startswith("-"):
        raise ValueError(f"invalid {flag} {ref!r}: must not start with '-'")
    if ".." in ref or "@{" in ref:
        raise ValueError(f"invalid {flag} {ref!r}: pass a single commit-ish")
    return ref


def _copy_tree_isolated(src_repo: pathlib.Path, dst_dir: pathlib.Path) -> None:
    """Copy `src_repo` into `dst_dir` via system `tar` pipe without following symlinks,
    then sever any linked-worktree `.git` file pointer back to the live repository."""
    e1_fd, e1_path = tempfile.mkstemp(prefix="sm-tar-pack-", suffix=".err")
    e2_fd, e2_path = tempfile.mkstemp(prefix="sm-tar-unpack-", suffix=".err")
    try:
        with os.fdopen(e1_fd, "wb") as e1_fh, os.fdopen(e2_fd, "wb") as e2_fh:
            p_pack = subprocess.Popen(
                ["tar", "-C", str(src_repo), "-cf", "-", "."],
                stdout=subprocess.PIPE,
                stderr=e1_fh,
            )
            assert p_pack.stdout is not None
            p_unpack = subprocess.Popen(
                ["tar", "-C", str(dst_dir), "-xf", "-"],
                stdin=p_pack.stdout,
                stdout=subprocess.DEVNULL,
                stderr=e2_fh,
            )
            p_pack.stdout.close()
            rc_unpack = p_unpack.wait()
            rc_pack = p_pack.wait()
        if rc_pack != 0 or rc_unpack != 0:
            p_err = pathlib.Path(e1_path).read_bytes()[:1024].decode("utf-8", "replace")
            u_err = pathlib.Path(e2_path).read_bytes()[:1024].decode("utf-8", "replace")
            raise RuntimeError(f"isolated tree copy failed (pack={rc_pack}, unpack={rc_unpack}): {p_err} {u_err}")
    finally:
        for ep in (e1_path, e2_path):
            try:
                os.unlink(ep)
            except OSError:
                pass

    # Detach linked-worktree `.git` pointer file so git commands inside `dst_dir` never mutate live `<src_repo>` gitdir!
    dst_dot_git = dst_dir / ".git"
    try:
        st_git = os.lstat(str(dst_dot_git))
        if stat.S_ISREG(st_git.st_mode) or stat.S_ISLNK(st_git.st_mode):
            os.unlink(str(dst_dot_git))
    except FileNotFoundError:
        pass


def _changed_lines_by_file(repo: pathlib.Path, base_sha: str) -> Dict[str, Set[int]]:
    cmd = [
        "git",
        "-C",
        str(repo),
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.quotePath=false",
        "diff",
        "--no-renames",
        "--no-ext-diff",
        "--no-textconv",
        "--src-prefix=a/",
        "--dst-prefix=b/",
        "-U0",
        base_sha,
        "HEAD",
        "--",
    ]
    proc = subprocess.run(cmd, env=_clean_git_env(), capture_output=True, text=True)
    if proc.returncode != 0:
        raise ValueError(f"git diff failed: {proc.stderr.strip()}")

    changed: Dict[str, Set[int]] = {}
    cur_file: Optional[str] = None
    for line in proc.stdout.splitlines():
        if line.startswith("+++ "):
            rhs = line[4:].strip()
            if rhs == "/dev/null":
                cur_file = None
            elif rhs.startswith("b/"):
                cand = rhs[2:]
                cur_file = cand if not TEST_OR_DOC_RE.search(cand) else None
            else:
                cur_file = None
            continue
        if cur_file is None:
            continue
        m = HUNK_HDR_RE.match(line)
        if m:
            start = int(m.group(1))
            count = int(m.group(2)) if m.group(2) is not None else 1
            if count > 0:
                changed.setdefault(cur_file, set()).update(range(start, start + count))
    return changed


def _safe_read_copy_file(root: pathlib.Path, rel_path: str) -> Optional[str]:
    parts = rel_path.split("/")
    cur = root
    for seg in parts[:-1]:
        cur = cur / seg
        try:
            st = os.lstat(str(cur))
        except OSError:
            return None
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            return None
    target = cur / parts[-1]
    try:
        st_f = os.lstat(str(target))
    except OSError:
        return None
    if not stat.S_ISREG(st_f.st_mode) or st_f.st_size > 1024 * 1024:
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(target), flags)
    with os.fdopen(fd, "rb") as fh:
        raw = fh.read()
    if b"\x00" in raw:
        return None
    return raw.decode("utf-8", "replace")


def _safe_write_copy_file(root: pathlib.Path, rel_path: str, content: str) -> None:
    parts = rel_path.split("/")
    cur = root
    for seg in parts[:-1]:
        cur = cur / seg
        st = os.lstat(str(cur))
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise RuntimeError(f"refusing write through non-directory/symlink: {cur}")
    target = cur / parts[-1]
    st_t = os.lstat(str(target))
    if not stat.S_ISREG(st_t.st_mode):
        raise RuntimeError(f"refusing write to non-regular file: {target}")
    orig_mode = stat.S_IMODE(st_t.st_mode)
    fd, tmp_path = tempfile.mkstemp(dir=str(cur), prefix=".mutant.", suffix=".tmp")
    try:
        os.fchmod(fd, orig_mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        now = time.time() + 2.0
        os.utime(tmp_path, (now, now))
        os.replace(tmp_path, str(target))
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _docstring_lines(tree: ast.AST) -> Set[int]:
    lines: Set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                start = getattr(first, "lineno", 0)
                end = getattr(first, "end_lineno", start)
                lines.update(range(start, end + 1))
    return lines


def _annotation_lines(tree: ast.AST) -> Set[int]:
    lines: Set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.AnnAssign) and node.value is None:
            start = getattr(node, "lineno", 0)
            end = getattr(node, "end_lineno", start)
            lines.update(range(start, end + 1))
    return lines


def _mask_strings_and_comments_py(line: str) -> str:
    chars = list(line)
    for m in STRING_SPAN_RE.finditer(line):
        for i in range(m.start(), m.end()):
            chars[i] = " "
    masked = "".join(chars)
    hash_pos = masked.find("#")
    if hash_pos >= 0:
        masked = masked[:hash_pos] + (" " * (len(masked) - hash_pos))
    return masked


def _generate_python_mutants(rel_path: str, source: str, changed_lines: Set[int]) -> List[Dict[str, Any]]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []

    skip_lines = _docstring_lines(tree) | _annotation_lines(tree)
    src_lines = source.splitlines(keepends=True)
    candidates: List[Dict[str, Any]] = []

    py_swaps: List[Tuple[re.Pattern[str], str, str]] = [
        (re.compile(r"(?<![=!<>])==(?!=)"), "!=", "flip == to !="),
        (re.compile(r"!="), "==", "flip != to =="),
        (re.compile(r"<="), ">", "flip <= to >"),
        (re.compile(r">="), "<", "flip >= to <"),
        (re.compile(r"(?<![<>=!])<(?![<=])"), ">=", "flip < to >="),
        (re.compile(r"(?<![<>=!-])>(?![>=])"), "<=", "flip > to <="),
        (re.compile(r"\bis\s+not\b"), "is", "flip 'is not' to 'is'"),
        (re.compile(r"\bis\b(?!\s+not\b)"), "is not", "flip 'is' to 'is not'"),
        (re.compile(r"\bnot\s+in\b"), "in", "flip 'not in' to 'in'"),
        (re.compile(r"(?<!\bnot\s)\bin\b"), "not in", "flip 'in' to 'not in'"),
        (re.compile(r"\band\b"), "or", "flip 'and' to 'or'"),
        (re.compile(r"\bor\b"), "and", "flip 'or' to 'and'"),
        (re.compile(r"\bTrue\b"), "False", "flip True to False"),
        (re.compile(r"\bFalse\b"), "True", "flip False to True"),
    ]

    # Only mutate lines that correspond to executable AST statement/expression nodes
    executable_lines: Set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.If, ast.While, ast.Return, ast.Compare, ast.BoolOp, ast.UnaryOp, ast.Assign)):
            ln = getattr(node, "lineno", 0)
            if ln in changed_lines and ln not in skip_lines:
                executable_lines.add(ln)

    for lineno in sorted(executable_lines):
        if lineno < 1 or lineno > len(src_lines):
            continue
        orig_line = src_lines[lineno - 1]
        stripped = orig_line.strip()
        if not stripped or stripped.startswith(("#", "@", "def ", "async def ", "class ", "import ", "from ")):
            continue
        if LOG_LINE_RE.match(orig_line):
            continue
        # Skip `for x in y:` loops when matching `\bin\b`
        is_for_header = bool(re.match(r"^\s*(?:async\s+)?for\s+", orig_line))
        masked = _mask_strings_and_comments_py(orig_line)

        for rx, repl, desc in py_swaps:
            if is_for_header and "in" in desc:
                continue
            m = rx.search(masked)
            if not m:
                continue
            mut_line = orig_line[: m.start()] + repl + orig_line[m.end() :]
            if mut_line == orig_line:
                continue
            mut_lines = list(src_lines)
            mut_lines[lineno - 1] = mut_line
            mut_source = "".join(mut_lines)
            try:
                ast.parse(mut_source)
            except SyntaxError:
                continue
            candidates.append({
                "file": rel_path,
                "line": lineno,
                "description": desc,
                "before": orig_line.rstrip("\r\n").strip()[:160],
                "after": mut_line.rstrip("\r\n").strip()[:160],
                "mutated_source": mut_source,
            })
            break  # at most 1 clean mutant per changed line so coverage spreads across lines
    return candidates


def _mask_strings_and_comments_cstyle(line: str) -> str:
    chars = list(line)
    for m in STRING_SPAN_RE.finditer(line):
        for i in range(m.start(), m.end()):
            chars[i] = " "
    masked = "".join(chars)
    sl = masked.find("//")
    if sl >= 0:
        masked = masked[:sl] + (" " * (len(masked) - sl))
    return masked


def _generate_cstyle_mutants(rel_path: str, source: str, changed_lines: Set[int]) -> List[Dict[str, Any]]:
    src_lines = source.splitlines(keepends=True)
    candidates: List[Dict[str, Any]] = []
    for lineno in sorted(changed_lines):
        if lineno < 1 or lineno > len(src_lines):
            continue
        orig_line = src_lines[lineno - 1]
        stripped = orig_line.strip()
        if not stripped or stripped.startswith(("//", "/*", "*", "import ", "export type ", "export interface ", "type ")):
            continue
        if LOG_LINE_RE.match(orig_line):
            continue
        masked = _mask_strings_and_comments_cstyle(orig_line)
        for token, repl, desc in NON_PY_SWAPS:
            if token in ("true", "false"):
                m = re.search(rf"\b{token}\b", masked)
            elif token == "==":
                m = re.search(r"(?<![=!<>])==(?!=)", masked)
            elif token == "!=":
                m = re.search(r"!=(?!=)", masked)
            elif token == "<=":
                m = re.search(r"(?<![<>])<=(?!=)", masked)
            elif token == ">=":
                m = re.search(r"(?<![<>])>=(?!=)", masked)
            else:
                pos = masked.find(token)
                m = re.match(r".*", "") if pos < 0 else None
                if pos >= 0:
                    mut_line = orig_line[:pos] + repl + orig_line[pos + len(token) :]
                    mut_lines = list(src_lines)
                    mut_lines[lineno - 1] = mut_line
                    candidates.append({
                        "file": rel_path,
                        "line": lineno,
                        "description": desc,
                        "before": orig_line.rstrip("\r\n").strip()[:160],
                        "after": mut_line.rstrip("\r\n").strip()[:160],
                        "mutated_source": "".join(mut_lines),
                    })
                    break
                continue
            if m is not None:
                mut_line = orig_line[: m.start()] + repl + orig_line[m.end() :]
                mut_lines = list(src_lines)
                mut_lines[lineno - 1] = mut_line
                candidates.append({
                    "file": rel_path,
                    "line": lineno,
                    "description": desc,
                    "before": orig_line.rstrip("\r\n").strip()[:160],
                    "after": mut_line.rstrip("\r\n").strip()[:160],
                    "mutated_source": "".join(mut_lines),
                })
                break
    return candidates


def _run_test_cmd(cwd: pathlib.Path, test_cmd: str, timeout_sec: int) -> Tuple[int, bool, str]:
    """Run `test_cmd` in a dedicated process group; kill entire pgid on timeout."""
    env = dict(os.environ)
    for k in GIT_ENV_UNSET:
        env.pop(k, None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"

    out_fd, out_path = tempfile.mkstemp(prefix="sm-mutant-log-", suffix=".txt")
    proc: Optional[subprocess.Popen[bytes]] = None
    timed_out = False
    try:
        with os.fdopen(out_fd, "wb") as log_fh:
            proc = subprocess.Popen(
                ["/bin/bash", "-c", test_cmd],
                cwd=str(cwd),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            try:
                rc = proc.wait(timeout=timeout_sec)
            except subprocess.TimeoutExpired:
                timed_out = True
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                rc = proc.wait()
        raw = pathlib.Path(out_path).read_bytes()[:4096].decode("utf-8", "replace")
        return rc, timed_out, raw
    finally:
        if proc is not None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                proc.wait(timeout=2)
            except Exception:
                pass
        try:
            os.unlink(out_path)
        except OSError:
            pass


def run_diff_mutants(
    repo: pathlib.Path,
    base_ref: str,
    test_cmd: str,
    max_mutants: int = 5,
    timeout_sec: int = 60,
) -> Dict[str, Any]:
    if not test_cmd or not test_cmd.strip() or "\x00" in test_cmd:
        raise ValueError("--test-cmd must be a non-empty command string")
    if type(max_mutants) is not int or max_mutants < 1 or max_mutants > 50:
        raise ValueError("--max-mutants must be an integer in 1..50")
    if type(timeout_sec) is not int or timeout_sec < 1 or timeout_sec > 1800:
        raise ValueError("--timeout must be an integer in 1..1800")

    b_clean = _validate_git_ref(base_ref, "--base")
    rb = subprocess.run(
        ["git", "-C", str(repo), "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "rev-parse", "--verify", "-q", f"{b_clean}^{{commit}}"],
        env=_clean_git_env(),
        capture_output=True,
        text=True,
    )
    if rb.returncode != 0:
        raise ValueError(f"cannot resolve --base commit {b_clean!r} in {repo}")
    base_sha = rb.stdout.strip()

    changed_map = _changed_lines_by_file(repo, base_sha)
    sandbox_root = pathlib.Path(tempfile.mkdtemp(prefix="sm-mutants-"))
    os.chmod(str(sandbox_root), 0o700)
    work_copy = sandbox_root / "tree"
    work_copy.mkdir(mode=0o700)

    try:
        _copy_tree_isolated(repo, work_copy)

        # 1. Baseline gate: unmutated copy MUST pass `--test-cmd` first!
        base_rc, base_to, base_out = _run_test_cmd(work_copy, test_cmd, timeout_sec)
        if base_to or base_rc != 0:
            return {
                "baseline_passed": False,
                "baseline_exit_code": base_rc,
                "baseline_timed_out": base_to,
                "baseline_output_tail": base_out[-1000:],
                "base_sha": base_sha,
                "total_mutants": 0,
                "killed_count": 0,
                "survived_count": 0,
                "mutation_score": 0.0,
                "mutants": [],
            }

        # 2. Collect syntax-validated micro-mutants strictly on changed lines
        all_candidates: List[Dict[str, Any]] = []
        originals: Dict[str, str] = {}
        for rel_path in sorted(changed_map.keys()):
            lines_set = changed_map[rel_path]
            if not lines_set:
                continue
            orig_src = _safe_read_copy_file(work_copy, rel_path)
            if orig_src is None:
                continue
            originals[rel_path] = orig_src
            if rel_path.endswith(".py"):
                all_candidates.extend(_generate_python_mutants(rel_path, orig_src, lines_set))
            elif rel_path.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".go", ".rs")):
                all_candidates.extend(_generate_cstyle_mutants(rel_path, orig_src, lines_set))

        selected = all_candidates[:max_mutants]
        results: List[Dict[str, Any]] = []
        killed_count = 0
        survived_count = 0

        for idx, cand in enumerate(selected, start=1):
            rel = cand["file"]
            orig_src = originals[rel]
            try:
                _safe_write_copy_file(work_copy, rel, cand["mutated_source"])
                rc, timed_out, _out = _run_test_cmd(work_copy, test_cmd, timeout_sec)
            finally:
                _safe_write_copy_file(work_copy, rel, orig_src)

            if timed_out:
                status = "timeout"
                killed_count += 1
            elif rc != 0:
                status = "killed"
                killed_count += 1
            else:
                status = "survived"
                survived_count += 1

            results.append({
                "id": f"M-{idx:02d}",
                "file": rel,
                "line": cand["line"],
                "description": cand["description"],
                "before": cand["before"],
                "after": cand["after"],
                "status": status,
                "exit_code": rc,
            })

        total = len(results)
        score = round((killed_count / float(total)) if total > 0 else 1.0, 4)
        return {
            "baseline_passed": True,
            "baseline_exit_code": 0,
            "baseline_timed_out": False,
            "base_sha": base_sha,
            "total_mutants": total,
            "killed_count": killed_count,
            "survived_count": survived_count,
            "mutation_score": score,
            "mutants": results,
        }
    finally:
        shutil.rmtree(str(sandbox_root), ignore_errors=True)


def _run_selfcheck() -> int:
    tmp = tempfile.mkdtemp(prefix="sm-diff-mutants-sc-")
    try:
        repo = pathlib.Path(tmp) / "repo"
        repo.mkdir(mode=0o700)
        subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True, env=_clean_git_env())
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True, env=_clean_git_env())
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True, env=_clean_git_env())

        (repo / "billing.py").write_text("def can_charge(amount: int) -> bool:\n    return False\n", encoding="utf-8")
        (repo / "test_billing.py").write_text(
            "from billing import can_charge\nassert can_charge(10) is False\n", encoding="utf-8"
        )
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, env=_clean_git_env())
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "base"], check=True, env=_clean_git_env())

        # Commit a real change with a REAL test (kills mutant) + an UNTESTED branch (survives mutant)
        (repo / "billing.py").write_text(
            "def can_charge(amount: int, waived: bool = False) -> bool:\n"
            "    if waived is True:\n"
            "        return False\n"
            "    return amount > 0\n",
            encoding="utf-8",
        )
        # Symlink inside repo must never be dereferenced or corrupt source repo
        outside_file = pathlib.Path(tmp) / "outside.txt"
        outside_file.write_text("UNTOUCHED", encoding="utf-8")
        os.symlink(str(outside_file), str(repo / "dangling_or_ext_link"))
        (repo / "test_billing.py").write_text(
            "from billing import can_charge\n"
            "assert can_charge(10) is True\n"
            "assert can_charge(0) is False\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "-C", str(repo), "add", "billing.py", "test_billing.py"], check=True, env=_clean_git_env())
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "feat"], check=True, env=_clean_git_env())

        before_billing = (repo / "billing.py").read_text(encoding="utf-8")
        py_cmd = f"{sys.executable} -B test_billing.py"
        rep = run_diff_mutants(repo, "HEAD~1", py_cmd, max_mutants=5, timeout_sec=15)
        assert rep["baseline_passed"] is True, f"baseline failed: {rep}"
        assert rep["total_mutants"] >= 2, f"expected >=2 mutants: {rep}"
        assert rep["killed_count"] >= 1, f"expected >=1 killed mutant: {rep}"
        assert rep["survived_count"] >= 1, f"expected >=1 survived mutant on untested 'waived' branch: {rep}"
        assert (repo / "billing.py").read_text(encoding="utf-8") == before_billing, "source repo was mutated!"
        assert outside_file.read_text(encoding="utf-8") == "UNTOUCHED", "external symlink target was modified!"

        # Failing baseline must fail closed (`baseline_passed: False`)
        rep_bad = run_diff_mutants(repo, "HEAD~1", "exit 1", max_mutants=2, timeout_sec=10)
        assert rep_bad["baseline_passed"] is False
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("OK (diff-mutants selfcheck)")
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv in (["--selfcheck"], ["selfcheck"]):
        return _run_selfcheck()

    parser = argparse.ArgumentParser(
        description="Diff-scoped negative-control micro-mutant verifier (isolated temp copy)."
    )
    parser.add_argument("--repo", "--worktree", dest="repo", default=".", help="Target git repository/worktree (never mutated)")
    parser.add_argument("--base", dest="base_ref", required=True, help="Base git commit-ish for diff-scoped lines")
    parser.add_argument("--test-cmd", "--test", dest="test_cmd", required=True, help="Test command executed inside isolated temp copy")
    parser.add_argument("--max-mutants", type=int, default=5, help="Maximum micro-mutants to evaluate (default: 5)")
    parser.add_argument("--timeout", type=int, default=60, help="Per-run timeout in seconds (default: 60)")
    parser.add_argument("--json", action="store_true", help="Emit JSON report")
    parser.add_argument("--selfcheck", action="store_true", help="Run built-in hermetic selfcheck")
    args = parser.parse_args(raw_argv)

    if args.selfcheck:
        return _run_selfcheck()

    try:
        repo = _validate_repo_root(args.repo)
        report = run_diff_mutants(
            repo=repo,
            base_ref=args.base_ref,
            test_cmd=args.test_cmd,
            max_mutants=args.max_mutants,
            timeout_sec=args.timeout,
        )
    except (ValueError, RuntimeError) as exc:
        print(f"diff-mutants: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        if not report["baseline_passed"]:
            print(
                f"diff-mutants: baseline test command FAILED (exit={report['baseline_exit_code']}, "
                f"timed_out={report['baseline_timed_out']})",
                file=sys.stderr,
            )
            return 2
        print(
            f"diff-mutants: {report['killed_count']}/{report['total_mutants']} killed, "
            f"{report['survived_count']} survived (score={report['mutation_score']:.2f})"
        )
        for m in report["mutants"]:
            print(f"  [{m['status'].upper()}] {m['id']} {m['file']}:{m['line']} ({m['description']}): {m['before']} -> {m['after']}")

    if not report["baseline_passed"]:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
