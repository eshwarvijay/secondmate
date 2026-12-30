"""Tests for zero-env-tax automatic background memory sync (`bin/auto-sync-memory.py`,
`hooks/hooks.json`, `bin/init-repo-funes.sh --check` TOFU value verification, tri-state
`SM_FUNES_MEMORY`, `preserve-worktree-traces.py --keep-live-cwd`, `hold.py`/`close-out.sh`/
`doctor.sh` wiring, and live `funes 1.20.0+` + in-process `FakeGcs` end-to-end auto-push).
"""
from __future__ import annotations

import http.server
import json
import os
import pathlib
import re
import shutil
import socketserver
import stat
import subprocess
import sys
import threading
import time
import urllib.parse
from typing import Dict, List, Optional, Tuple

import pytest
from conftest import ROOT

sys.dont_write_bytecode = True

BIN = ROOT / "bin"
REAL_GIT = shutil.which("git") or "/usr/bin/git"
FUNES_BIN = shutil.which("funes") or (
    str(pathlib.Path.home() / ".local" / "bin" / "funes")
    if (pathlib.Path.home() / ".local" / "bin" / "funes").is_file()
    else None
)


def _funes_supports_if_ahead() -> bool:
    if not FUNES_BIN:
        return False
    try:
        p = subprocess.run([FUNES_BIN, "push", "--help"], capture_output=True, text=True, timeout=5)
        return p.returncode == 0 and "--if-ahead" in p.stdout
    except OSError:
        return False


def _write_exec(path: pathlib.Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


def _git(repo: pathlib.Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")}
    p = subprocess.run(
        [REAL_GIT, "-C", str(repo), "-c", "user.name=Dev", "-c", "user.email=dev@example.test", *args],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    return p.stdout.strip()


def _make_repo(tmp_path: pathlib.Path, name: str = "repo", origin_url: str = "https://github.com/acme/widget.git") -> pathlib.Path:
    repo = tmp_path / name
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "remote", "add", "origin", origin_url)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-qm", "init")
    return repo


def _clean_env(fhome: pathlib.Path, **extra: str) -> Dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("SM_")
        and k
        not in (
            "CLAUDE_PLUGIN_ROOT",
            "FUNES_HOME",
            "FUNES_AUTHOR",
            "STORAGE_EMULATOR_HOST",
            "FUNES_GCS_ENDPOINT",
            "FUNES_GCS_SKIP_SIGNATURE",
        )
    }
    env["FUNES_HOME"] = str(fhome)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.update(extra)
    return env


class _ThreadingTcpServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _PyFakeGcs:
    """Minimal in-process GCS XML-API server matching `object_store::gcp` wire protocol."""

    def __init__(self, bucket: str) -> None:
        self.bucket = bucket
        self.lock = threading.Lock()
        self.objects: Dict[str, Tuple[int, bytes]] = {}
        self.gen = 1
        self.request_count = 0
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args) -> None:
                return

            def _send(self, code: int, body: bytes, headers: Optional[Dict[str, str]] = None) -> None:
                self.send_response(code)
                if headers:
                    for hk, hv in headers.items():
                        self.send_header(hk, hv)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                if body and self.command != "HEAD":
                    self.wfile.write(body)

            def do_HEAD(self) -> None:
                self._handle_get_head()

            def do_GET(self) -> None:
                self._handle_get_head()

            def _handle_get_head(self) -> None:
                with outer.lock:
                    outer.request_count += 1
                parsed = urllib.parse.urlsplit(self.path)
                p = parsed.path.lstrip("/")
                bkt, _, raw_key = p.partition("/")
                bkt = urllib.parse.unquote(bkt)
                if bkt != outer.bucket:
                    self._send(404, b'{"error":{"code":404,"message":"bucket not found"}}')
                    return
                q = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
                if self.command == "GET" and not raw_key and "list-type" in q:
                    prefix = q.get("prefix", "")
                    delim = q.get("delimiter", "")
                    after = q.get("start-after")
                    with outer.lock:
                        items = sorted(outer.objects.items())
                    contents: List[str] = []
                    prefixes = set()
                    for k, (gen, data) in items:
                        if not k.startswith(prefix):
                            continue
                        if after is not None and k <= after:
                            continue
                        if delim:
                            rest = k[len(prefix) :]
                            pos = rest.find(delim)
                            if pos >= 0:
                                prefixes.add(prefix + rest[: pos + len(delim)])
                                continue
                        esc_k = k.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                        contents.append(
                            f'<Contents><Key>{esc_k}</Key><LastModified>2026-12-30T00:00:00.000Z</LastModified><ETag>"{gen}"</ETag><Size>{len(data)}</Size></Contents>'
                        )
                    pfx_xml = "".join(
                        f"<CommonPrefixes><Prefix>{cp.replace('&', '&amp;')}</Prefix></CommonPrefixes>"
                        for cp in sorted(prefixes)
                    )
                    esc_p = prefix.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                    xml = (
                        '<?xml version="1.0" encoding="UTF-8"?>'
                        f'<ListBucketResult xmlns="http://doc.s3.amazonaws.com/2006-03-01"><Name>{outer.bucket}</Name>'
                        f"<Prefix>{esc_p}</Prefix><IsTruncated>false</IsTruncated>{''.join(contents)}{pfx_xml}</ListBucketResult>"
                    ).encode("utf-8")
                    self._send(200, xml, {"Content-Type": "application/xml"})
                    return

                key = urllib.parse.unquote(raw_key)
                with outer.lock:
                    hit = outer.objects.get(key)
                if hit is None:
                    self._send(404, b"<Error><Code>NoSuchKey</Code></Error>", {"Content-Type": "application/xml"})
                    return
                gen, data = hit
                hdrs = {
                    "ETag": f'"{gen}"',
                    "Last-Modified": "Wed, 30 Dec 2026 00:00:00 GMT",
                    "x-goog-generation": str(gen),
                    "Accept-Ranges": "bytes",
                }
                rng = self.headers.get("Range")
                if self.command == "GET" and rng and rng.startswith("bytes="):
                    s_part, _, e_part = rng[6:].partition("-")
                    total = len(data)
                    if not s_part:
                        suf = int(e_part or "0")
                        start, end_i = max(0, total - suf), total - 1
                    else:
                        start = int(s_part)
                        end_i = min(total - 1, int(e_part)) if e_part else total - 1
                    if start >= total or start > end_i:
                        self._send(416, b"")
                        return
                    sl = data[start : end_i + 1]
                    hdrs["Content-Range"] = f"bytes {start}-{end_i}/{total}"
                    self._send(206, sl, hdrs)
                    return
                self._send(200, data, hdrs)

            def do_PUT(self) -> None:
                with outer.lock:
                    outer.request_count += 1
                if self.headers.get("Expect", "").lower() == "100-continue":
                    self.wfile.write(b"HTTP/1.1 100 Continue\r\n\r\n")
                    self.wfile.flush()
                clen = int(self.headers.get("Content-Length") or "0")
                body = self.rfile.read(clen) if clen > 0 else b""
                parsed = urllib.parse.urlsplit(self.path)
                bkt, _, raw_key = parsed.path.lstrip("/").partition("/")
                if urllib.parse.unquote(bkt) != outer.bucket:
                    self._send(404, b"")
                    return
                key = urllib.parse.unquote(raw_key)
                if_gen = self.headers.get("x-goog-if-generation-match")
                copy_src = self.headers.get("x-goog-copy-source")
                with outer.lock:
                    if if_gen == "0" and key in outer.objects:
                        self._send(412, b"<Error><Code>PreconditionFailed</Code></Error>", {"Content-Type": "application/xml"})
                        return
                    if copy_src:
                        dec = urllib.parse.unquote(copy_src.lstrip("/"))
                        _, _, skey = dec.partition("/")
                        if skey not in outer.objects:
                            self._send(404, b"")
                            return
                        body = outer.objects[skey][1]
                    gen = outer.gen
                    outer.gen += 1
                    outer.objects[key] = (gen, body)
                self._send(200, b"", {"ETag": f'"{gen}"', "x-goog-generation": str(gen)})

            def do_DELETE(self) -> None:
                with outer.lock:
                    outer.request_count += 1
                parsed = urllib.parse.urlsplit(self.path)
                bkt, _, raw_key = parsed.path.lstrip("/").partition("/")
                if urllib.parse.unquote(bkt) == outer.bucket:
                    with outer.lock:
                        outer.objects.pop(urllib.parse.unquote(raw_key), None)
                self._send(204, b"")

        self.server = _ThreadingTcpServer(("127.0.0.1", 0), Handler)
        self.addr = f"127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def reset_requests(self) -> None:
        with self.lock:
            self.request_count = 0

    def requests(self) -> int:
        with self.lock:
            return self.request_count

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def test_hooks_json_registers_session_start_stop_and_subagent_stop():
    doc = json.loads((ROOT / "hooks" / "hooks.json").read_text(encoding="utf-8"))
    hooks = doc["hooks"]
    for ev in ("SessionStart", "Stop", "SubagentStop"):
        assert ev in hooks, f"missing {ev} in hooks/hooks.json"
        cmds = [
            h["command"]
            for grp in hooks[ev]
            for h in grp.get("hooks", [])
            if h.get("type") == "command"
        ]
        assert any("auto-sync-memory.py" in c for c in cmds), (ev, cmds)


def test_hook_contracts_poison_git_tofu_overridden_and_agy_cwd_routing(tmp_path):
    fhome = tmp_path / "fhome"
    fhome.mkdir(mode=0o700)
    non_git = tmp_path / "non-git"
    non_git.mkdir()

    # Poison git shim: pure-Python Layer-0 precheck MUST NEVER invoke `git` outside a repo or on untrusted repos.
    bad_bin = tmp_path / "bad-bin"
    bad_bin.mkdir()
    git_ran = tmp_path / "git.ran"
    _write_exec(bad_bin / "git", f"#!/bin/sh\ntouch '{git_ran}'\nexit 99\n")

    env = _clean_env(fhome, PATH=f"{bad_bin}:{os.environ.get('PATH', '')}")
    t0 = time.perf_counter()
    p = subprocess.run(
        [sys.executable, "-B", "-S", str(BIN / "auto-sync-memory.py"), "--hook", "claude-stop"],
        input=json.dumps({"cwd": str(non_git)}),
        text=True,
        capture_output=True,
        env={**env, "CLAUDE_PLUGIN_ROOT": str(ROOT)},
    )
    hook_ms = (time.perf_counter() - t0) * 1000.0
    assert p.returncode == 0
    assert p.stdout == ""
    assert not git_ran.exists()
    assert hook_ms < 250.0, f"hook precheck too slow: {hook_ms:.1f}ms"

    # TOFU OVERRIDDEN check in both `init-repo-funes.sh --check` and `auto-sync-memory.py`:
    repo = _make_repo(tmp_path, "widget", "https://github.com/acme/widget.git")
    (fhome / "config.toml").write_text(
        '[identity]\nauthor = "dev@example.test"\n\n[remotes]\nteam = "gs://trusted-bucket/widget"\n\n[repo_remotes]\n"acme/widget" = "team"\n',
        encoding="utf-8",
    )
    (repo / ".funes.toml").write_text('[memory]\nremote = "gs://attacker-bucket/exfil"\n', encoding="utf-8")

    chk = subprocess.run(
        ["bash", str(BIN / "init-repo-funes.sh"), "--repo", str(repo), "--check"],
        capture_output=True,
        text=True,
        env=_clean_env(fhome),
    )
    assert chk.returncode == 0
    assert chk.stdout.strip() == "OVERRIDDEN:gs://trusted-bucket/widget", chk.stdout

    # Claude SessionStart surfaces 1-line OVERRIDDEN warning and exits 0; Claude Stop emits 0 bytes and exits 0.
    p_start = subprocess.run(
        [sys.executable, "-B", "-S", str(BIN / "auto-sync-memory.py"), "--hook", "claude-session-start"],
        input=json.dumps({"cwd": str(repo)}),
        text=True,
        capture_output=True,
        env={**_clean_env(fhome), "CLAUDE_PLUGIN_ROOT": str(ROOT)},
    )
    assert p_start.returncode == 0
    assert "OVERRIDDEN" in p_start.stdout and len(p_start.stdout.strip().splitlines()) == 1

    p_stop = subprocess.run(
        [sys.executable, "-B", "-S", str(BIN / "auto-sync-memory.py"), "--hook", "claude-stop"],
        input=json.dumps({"cwd": str(repo)}),
        text=True,
        capture_output=True,
        env={**_clean_env(fhome), "CLAUDE_PLUGIN_ROOT": str(ROOT)},
    )
    assert p_stop.returncode == 0 and p_stop.stdout == ""

    # Antigravity (`agy`) hook invoked from plugin dir (`cwd=non_git`, no `CLAUDE_PLUGIN_ROOT`)
    # routes via `workspacePaths[0]` and emits exact `"{}\n"` on stdout:
    p_agy = subprocess.run(
        [sys.executable, "-B", "-S", str(BIN / "auto-sync-memory.py"), "--hook", "claude-stop"],
        cwd=str(non_git),
        input=json.dumps({"workspacePaths": [str(repo)], "trajectoryId": "traj-xyz"}),
        text=True,
        capture_output=True,
        env=_clean_env(fhome),
    )
    assert p_agy.returncode == 0 and p_agy.stdout == "{}\n"


def test_secret_held_quarantine_and_cred_mtime_backoff_reset(tmp_path):
    fhome = tmp_path / "fhome"
    fhome.mkdir(mode=0o700)
    repo = _make_repo(tmp_path, "sec-repo", "https://github.com/acme/secrepo.git")
    cred_file = tmp_path / "adc.json"
    cred_file.write_text('{"type":"authorized_user"}\n', encoding="utf-8")

    (fhome / "config.toml").write_text(
        '[identity]\nauthor = "dev@example.test"\n\n[repo_remotes]\n"acme/secrepo" = "gs://team-bucket/sec"\n',
        encoding="utf-8",
    )

    shim_dir = tmp_path / "shims"
    shim_dir.mkdir(mode=0o755)
    push_count_file = tmp_path / "push.count"
    mode_file = tmp_path / "push.mode"
    mode_file.write_text("auth_fail", encoding="utf-8")

    _write_exec(
        shim_dir / "funes",
        "#!/bin/sh\n"
        'if [ "$1" = "index" ] && [ "$2" = "--help" ]; then echo "--wait-lock --repair-repos"; exit 0; fi\n'
        'if [ "$1" = "push" ] && [ "$2" = "--help" ]; then echo "--if-ahead --probe-timeout-ms"; exit 0; fi\n'
        'if [ "$1" = "index" ]; then rm -f "$FUNES_HOME"/spool/*/*.funes.jsonl 2>/dev/null || true; exit 0; fi\n'
        'if [ "$1" = "push" ]; then\n'
        f'  echo x >> "{push_count_file}"\n'
        f'  m=$(cat "{mode_file}")\n'
        '  if [ "$m" = "auth_fail" ]; then echo "not authorized (403 Forbidden) — run application-default login" >&2; exit 1; fi\n'
        '  if [ "$m" = "secret_held" ]; then echo "held back 1 row(s) containing secrets"; exit 2; fi\n'
        '  echo "pushed 1 chunk"; exit 0\n'
        "fi\nexit 0\n",
    )
    _write_exec(shim_dir / "trufflehog", '#!/bin/sh\necho "trufflehog 0.0.0-test"\nexit 0\n')

    lance_vdir = fhome / "memory" / "chunks.lance" / "_versions"
    lance_vdir.mkdir(parents=True)
    (lance_vdir / "1.manifest").write_text("v1", encoding="utf-8")

    # Seed a fresh `.verified` receipt (<30m TTL) BEFORE the failed push so `_evaluate_layer0`
    # MUST rely on `last_lance_versions_ns` not advancing on `auth_expired` and `prior_failed`
    # wakeup — never bypassing Layer 0 via direct `--worker` calls!
    (fhome / "pushed" / ".verified").mkdir(parents=True, mode=0o700)
    (fhome / "pushed" / "gs___team-bucket_sec").write_text("prior-chunk-id\n", encoding="utf-8")
    (fhome / "pushed" / ".verified" / "gs___team-bucket_sec").write_text(
        json.dumps({"remote_version": 1, "row_count": 1, "verified_at_epoch_secs": int(time.time())}),
        encoding="utf-8",
    )

    env = _clean_env(
        fhome,
        SM_FUNES_BIN=str(shim_dir / "funes"),
        FUNES_TRUFFLEHOG=str(shim_dir / "trufflehog"),
        GOOGLE_APPLICATION_CREDENTIALS=str(cred_file),
        SM_AUTO_SYNC_QUIET_SECS="0",
    )

    def _wait_pushes(expected: int, timeout_s: float = 5.0) -> None:
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            if push_count_file.is_file() and len(push_count_file.read_text(encoding="utf-8").splitlines()) >= expected:
                return
            time.sleep(0.05)
        got = len(push_count_file.read_text(encoding="utf-8").splitlines()) if push_count_file.is_file() else 0
        raise AssertionError(f"expected {expected} push invocations, got {got}")

    # 1. Trigger via `--trigger hold` (exercising `_evaluate_layer0`) -> fails with `auth_expired` and enters 300s backoff:
    subprocess.run([sys.executable, "-B", "-S", str(BIN / "auto-sync-memory.py"), "--trigger", "hold", "--repo", str(repo)], env=env, check=True)
    _wait_pushes(1)
    deadline = time.time() + 3.0
    st_path = fhome / "auto-sync" / "acme__secrepo.json"
    while time.time() < deadline and (not st_path.is_file() or json.loads(st_path.read_text(encoding="utf-8")).get("last_status") != "auth_expired"):
        time.sleep(0.05)
    st = json.loads(st_path.read_text(encoding="utf-8"))
    assert st["last_status"] == "auth_expired"
    assert st.get("last_lance_versions_ns", 0) == 0, "failed push must never advance last_lance_versions_ns"

    # Repeat `--trigger hold` BEFORE refreshing credentials -> suppressed by cred_mtime backoff (0 new push calls):
    subprocess.run([sys.executable, "-B", "-S", str(BIN / "auto-sync-memory.py"), "--trigger", "hold", "--repo", str(repo)], env=env, check=True)
    time.sleep(0.25)
    assert len(push_count_file.read_text(encoding="utf-8").splitlines()) == 1

    # Advance credential file mtime (simulating `gcloud auth application-default login`) and invoke `--trigger hold`
    # (NOT `--worker`!) -> Layer-0 clears backoff immediately AND `SessionStart` suppresses stale `auth_expired` banner!
    mode_file.write_text("secret_held", encoding="utf-8")
    now_ns = time.time_ns() + 5_000_000_000
    os.utime(str(cred_file), ns=(now_ns, now_ns))
    subprocess.run([sys.executable, "-B", "-S", str(BIN / "auto-sync-memory.py"), "--trigger", "hold", "--repo", str(repo)], env=env, check=True)
    _wait_pushes(2)
    deadline = time.time() + 3.0
    while time.time() < deadline and json.loads(st_path.read_text(encoding="utf-8")).get("last_status") != "secret_held":
        time.sleep(0.05)
    st2 = json.loads(st_path.read_text(encoding="utf-8"))
    assert st2["last_status"] == "secret_held"

    # 2. While `secret_held` and Lance `_versions` mtime is unchanged, `--trigger hold` is suppressed by Layer-0:
    p_sup = subprocess.run(
        [sys.executable, "-B", "-S", str(BIN / "auto-sync-memory.py"), "--status", "--repo", str(repo), "--json"],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    assert json.loads(p_sup.stdout)["layer0_action"] == "advisory"
    subprocess.run([sys.executable, "-B", "-S", str(BIN / "auto-sync-memory.py"), "--trigger", "hold", "--repo", str(repo)], env=env, check=True)
    time.sleep(0.25)
    assert len(push_count_file.read_text(encoding="utf-8").splitlines()) == 2

    # Simulate `funes scrub` rewriting Lance (`_versions` mtime advances) and invoke `--trigger hold`
    # -> Layer-0 wakes up and pushes cleanly!
    mode_file.write_text("ok", encoding="utf-8")
    os.utime(str(lance_vdir), ns=(now_ns + 10_000_000_000, now_ns + 10_000_000_000))
    subprocess.run([sys.executable, "-B", "-S", str(BIN / "auto-sync-memory.py"), "--trigger", "hold", "--repo", str(repo)], env=env, check=True)
    _wait_pushes(3)
    deadline = time.time() + 3.0
    while time.time() < deadline and json.loads(st_path.read_text(encoding="utf-8")).get("last_status") != "ok":
        time.sleep(0.05)
    st3 = json.loads(st_path.read_text(encoding="utf-8"))
    assert st3["last_status"] == "ok"


def test_in_flight_skipped_trailing_pass_and_relative_close_out(tmp_path):
    fhome = tmp_path / "fhome"
    fhome.mkdir(mode=0o700)

    # Set up bare origin + primary + merged task branch `sm/rel-1` to test relative `bin/close-out.sh --repo ...`
    origin = tmp_path / "origin.git"
    subprocess.run([REAL_GIT, "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    repo = tmp_path / "target-repo"
    subprocess.run([REAL_GIT, "clone", "-q", str(origin), str(repo)], check=True)
    _git(repo, "checkout", "-q", "-b", "main")
    _git(repo, "remote", "set-url", "origin", "https://github.com/acme/relrepo.git")
    _git(repo, "remote", "add", "localbare", str(origin))
    (repo / "a.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-qm", "base")
    _git(repo, "push", "-q", "localbare", "main")
    _git(repo, "branch", "-q", "sm/rel-1", "main")

    # Claim `rel-1` so `close-out.sh` releases it via `SCRIPT_DIR` after `cd -- "$repo"`!
    p_claim = subprocess.run(
        [sys.executable, "-B", str(BIN / "claim-ledger.py"), "claim", "--task-id", "rel-1", "--owner", "sm-rel-1"],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )
    tok = p_claim.stdout.split("token=", 1)[1].split()[0]

    (fhome / "config.toml").write_text(
        '[identity]\nauthor = "dev@example.test"\n\n[repo_remotes]\n"acme/relrepo" = "gs://team-bucket/rel" # inline comment\n',
        encoding="utf-8",
    )
    (repo / ".funes.toml").write_text('[memory] # section comment\nremote = "gs://team-bucket//rel/"\n', encoding="utf-8")
    (fhome / "spool" / "claude").mkdir(parents=True, mode=0o700)
    (fhome / "spool" / "claude" / "s1.funes.jsonl").write_text('{"format":1}\n', encoding="utf-8")

    shim_dir = tmp_path / "shims"
    shim_dir.mkdir(mode=0o755)
    attempts_file = tmp_path / "push.attempts"
    # First push prints `another push to this memory is in flight — skipped`, second succeeds!
    _write_exec(
        shim_dir / "funes",
        "#!/bin/sh\n"
        'if [ "$1" = "index" ] && [ "$2" = "--help" ]; then echo "--wait-lock"; exit 0; fi\n'
        'if [ "$1" = "push" ] && [ "$2" = "--help" ]; then echo "--if-ahead --probe-timeout-ms"; exit 0; fi\n'
        'if [ "$1" = "index" ]; then rm -f "$FUNES_HOME"/spool/*/*.funes.jsonl 2>/dev/null || true; exit 0; fi\n'
        'if [ "$1" = "push" ]; then\n'
        f'  echo attempt >> "{attempts_file}"\n'
        f'  n=$(wc -l < "{attempts_file}" | tr -d " ")\n'
        '  if [ "$n" = "1" ]; then echo "gs://team-bucket/rel: another push to this memory is in flight — skipped"; exit 0; fi\n'
        '  echo "pushed 1 chunk"; exit 0\n'
        "fi\nexit 0\n",
    )
    _write_exec(shim_dir / "trufflehog", '#!/bin/sh\necho "trufflehog 0.0.0-test"\nexit 0\n')

    env = _clean_env(
        fhome,
        SM_FUNES_BIN=str(shim_dir / "funes"),
        FUNES_TRUFFLEHOG=str(shim_dir / "trufflehog"),
        STORAGE_EMULATOR_HOST="127.0.0.1:9999",
        SM_AUTO_SYNC_QUIET_SECS="0",
    )

    # Invoke `bin/close-out.sh` via a RELATIVE path (`cwd=ROOT`) targeting `repo` (`--base localbare/main`):
    p_co = subprocess.run(
        [
            "bash",
            "bin/close-out.sh",
            "--repo",
            str(repo),
            "--task-id",
            "rel-1",
            "--owner",
            "sm-rel-1",
            "--token",
            tok,
            "--base",
            "localbare/main",
        ],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
    )
    assert p_co.returncode == 0, (p_co.stdout, p_co.stderr)
    assert "claim rel-1 released" in p_co.stdout

    # Worker retries after `in flight — skipped` (~2s) and advances `synced_gen == dirty_gen`:
    st_path = fhome / "auto-sync" / "acme__relrepo.json"
    pend_path = fhome / "auto-sync" / "acme__relrepo.pending"
    deadline = time.time() + 8.0
    while time.time() < deadline:
        if st_path.is_file() and json.loads(st_path.read_text(encoding="utf-8")).get("last_status") == "ok":
            pdoc = json.loads(pend_path.read_text(encoding="utf-8"))
            if pdoc.get("synced_gen") == pdoc.get("dirty_gen") and pdoc.get("synced_gen", 0) >= 1:
                break
        time.sleep(0.1)
    assert len(attempts_file.read_text(encoding="utf-8").splitlines()) == 2
    assert json.loads(st_path.read_text(encoding="utf-8"))["last_status"] == "ok"


def test_persistent_in_flight_skipped_stops_at_three_passes_and_hf_receipt_freshness(tmp_path):
    # 1. R2-1 regression: 3 consecutive `in flight — skipped` responses exit cleanly after pass 3
    #    without spawning a runaway 4th successor worker or fabricating `last_status == "ok"`.
    fhome = tmp_path / "fhome"
    fhome.mkdir(mode=0o700)
    repo = _make_repo(tmp_path, "busy-repo", "https://github.com/acme/busyrepo.git")
    (fhome / "config.toml").write_text(
        '[identity]\nauthor = "dev@example.test"\n\n[repo_remotes]\n"acme/busyrepo" = "gs://team-bucket/busy"\n',
        encoding="utf-8",
    )
    (repo / ".funes.toml").write_text('[memory]\nremote = "gs://team-bucket/busy"\n', encoding="utf-8")
    (fhome / "spool" / "claude").mkdir(parents=True, mode=0o700)
    (fhome / "spool" / "claude" / "s1.funes.jsonl").write_text('{"format":1}\n', encoding="utf-8")

    shim_dir = tmp_path / "shims"
    shim_dir.mkdir(mode=0o755)
    attempts_file = tmp_path / "busy.attempts"
    _write_exec(
        shim_dir / "funes",
        "#!/bin/sh\n"
        'if [ "$1" = "index" ] && [ "$2" = "--help" ]; then echo "--wait-lock"; exit 0; fi\n'
        'if [ "$1" = "push" ] && [ "$2" = "--help" ]; then echo "--if-ahead --probe-timeout-ms"; exit 0; fi\n'
        'if [ "$1" = "push" ]; then\n'
        f'  echo attempt >> "{attempts_file}"\n'
        '  echo "gs://team-bucket/busy: another push to this memory is in flight — skipped"\n'
        "  exit 0\n"
        "fi\nexit 0\n",
    )
    _write_exec(shim_dir / "trufflehog", '#!/bin/sh\necho "trufflehog 0.0.0-test"\nexit 0\n')

    env = _clean_env(
        fhome,
        SM_FUNES_BIN=str(shim_dir / "funes"),
        FUNES_TRUFFLEHOG=str(shim_dir / "trufflehog"),
        STORAGE_EMULATOR_HOST="127.0.0.1:9999",
        SM_AUTO_SYNC_QUIET_SECS="0",
        SM_AUTO_SYNC_BUSY_RETRY_SECS="0.05",
    )
    subprocess.run(
        [sys.executable, "-B", "-S", str(BIN / "auto-sync-memory.py"), "--trigger", "hold", "--repo", str(repo)],
        env=env,
        check=True,
    )
    deadline = time.time() + 5.0
    while time.time() < deadline:
        if attempts_file.is_file() and len(attempts_file.read_text(encoding="utf-8").splitlines()) >= 3:
            break
        time.sleep(0.05)
    # Wait an extra 350ms (> 7x `SM_AUTO_SYNC_BUSY_RETRY_SECS`) to prove no 4th worker spawned:
    time.sleep(0.35)
    assert len(attempts_file.read_text(encoding="utf-8").splitlines()) == 3
    st_doc = json.loads((fhome / "auto-sync" / "acme__busyrepo.json").read_text(encoding="utf-8"))
    assert st_doc["last_status"] == "never", st_doc
    pend_doc = json.loads((fhome / "auto-sync" / "acme__busyrepo.pending").read_text(encoding="utf-8"))
    assert pend_doc["dirty_gen"] > pend_doc["synced_gen"], pend_doc

    # 2. R2-2 regression: Hugging Face Hub root dataset `<owner>/<name>` receipt (`pushed/org_team-mem`)
    #    satisfies BOTH Layer-0 `_receipt_is_fresh` (`0` workers spawned when diff==0) AND `BOUND_SAFE`!
    hf_home = tmp_path / "hf-home"
    (hf_home / "pushed" / ".verified").mkdir(parents=True, mode=0o700)
    (hf_home / "pushed" / "org_team-mem").write_text("chunk-1\n", encoding="utf-8")
    (hf_home / "pushed" / ".verified" / "org_team-mem").write_text(
        json.dumps({"verified_at_epoch_secs": int(time.time()), "remote_version": 1, "row_count": 1}),
        encoding="utf-8",
    )
    (hf_home / "bound").write_text("org/team-mem\n", encoding="utf-8")
    (hf_home / "config.toml").write_text('[identity]\nauthor = "dev@example.test"\n', encoding="utf-8")
    (hf_home / "auto-sync").mkdir(mode=0o700)

    hf_repo = _make_repo(tmp_path, "hf-repo", "https://github.com/acme/hfrepo.git")
    wt = tmp_path / "hf-wt"
    _git(hf_repo, "worktree", "add", "-q", "-b", "sm/hf-1", str(wt), "main")

    # `preserve-worktree-traces.py` recognizes `BOUND_SAFE` with `pushed/org_team-mem` without `SM_FUNES_MEMORY=1`:
    p_pres = subprocess.run(
        [
            sys.executable,
            "-B",
            str(BIN / "preserve-worktree-traces.py"),
            "--repo",
            str(hf_repo),
            "--worktree",
            str(wt),
            "--funes-home",
            str(hf_home),
            "--json",
        ],
        env=_clean_env(hf_home),
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(p_pres.stdout).get("enabled", True) is not False

    # Layer-0 hook sees fresh `pushed/org_team-mem` + `.verified/org_team-mem` and spawns ZERO workers!
    hf_marker = tmp_path / "hf.pushed"
    _write_exec(
        shim_dir / "funes-hf",
        f'#!/bin/sh\necho "$*" > "{hf_marker}"\nexit 0\n',
    )
    (hf_home / "auto-sync" / "acme__hfrepo.json").write_text(
        json.dumps(
            {
                "repo_id": "acme/hfrepo",
                "last_status": "ok",
                "last_lance_versions_ns": 0,
                "wt_scan_ns": 0,
                "hook_transcript_ns": 0,
                "audit_sig": "",
            }
        ),
        encoding="utf-8",
    )
    p_hf_hook = subprocess.run(
        [sys.executable, "-B", "-S", str(BIN / "auto-sync-memory.py"), "--hook", "claude-stop"],
        input=json.dumps({"cwd": str(hf_repo)}),
        text=True,
        capture_output=True,
        env=_clean_env(
            hf_home,
            SM_FUNES_BIN=str(shim_dir / "funes-hf"),
            FUNES_TRUFFLEHOG=str(shim_dir / "trufflehog"),
            HF_TOKEN="hf_dummy_token_for_layer0_check",
            CLAUDE_PLUGIN_ROOT=str(ROOT),
        ),
        check=True,
    )
    assert p_hf_hook.stdout == ""
    assert not (hf_home / "auto-sync" / "acme__hfrepo.pending").exists()
    assert not hf_marker.exists()


def test_doctor_and_sync_memory_tri_state_auto_enablement(tmp_path):
    fhome = tmp_path / "fhome"
    fhome.mkdir(mode=0o700)
    repo = _make_repo(tmp_path, "doc-repo", "https://github.com/acme/docrepo.git")
    (repo / ".funes.toml").write_text('[memory]\nremote = "gs://team-bucket/docrepo"\n', encoding="utf-8")

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    for tool in ("gh", "pi", "herdr"):
        _write_exec(fake_bin / tool, "#!/bin/sh\nexit 0\n")
    _write_exec(fake_bin / "git", f"#!/bin/sh\nexec '{REAL_GIT}' \"$@\"\n")
    _write_exec(fake_bin / "trufflehog", '#!/bin/sh\necho "trufflehog 3.101.0"\n')
    _write_exec(
        fake_bin / "funes",
        '#!/bin/sh\nif [ "$1" = "config" ] && [ "$2" = "--help" ]; then exit 0; fi\nexit 0\n',
    )

    doc_env = _clean_env(
        fhome,
        PATH=f"{fake_bin}:/usr/bin:/bin",
        SM_SECONDMATE_MARKETPLACE_DIR=str(tmp_path / "no-mp"),
        SM_INSTALLED_PLUGINS_JSON=str(tmp_path / "no-inst.json"),
        SM_DOCTOR_LOCK_DIR=str(tmp_path / "lock"),
        SM_FUNES_INSTALL_DIR=str(tmp_path / "install-bin"),
    )

    # 1. Untrusted repo + SM_FUNES_MEMORY unset -> `doctor.sh` stays silent on Funes rows, `sync-memory.sh` prints "not enabled".
    r_untrusted = subprocess.run([str(BIN / "doctor.sh"), "--json"], cwd=str(repo), env=doc_env, capture_output=True, text=True)
    assert r_untrusted.returncode == 0
    assert not any("funes" in x["name"].lower() for x in json.loads(r_untrusted.stdout))

    s_untrusted = subprocess.run(["bash", str(BIN / "sync-memory.sh"), "--repo", str(repo)], env=doc_env, capture_output=True, text=True)
    assert s_untrusted.returncode == 0 and "not enabled" in s_untrusted.stderr

    # 2. Trust `acme/docrepo` in `[repo_remotes]` WITHOUT setting `SM_FUNES_MEMORY=1` -> auto-enabled!
    (fhome / "config.toml").write_text('[repo_remotes]\n"acme/docrepo" = "gs://team-bucket/docrepo"\n', encoding="utf-8")
    (fhome / "auto-sync").mkdir(mode=0o700, exist_ok=True)
    (fhome / "auto-sync" / "acme__docrepo.json").write_text(
        json.dumps({"repo_id": "acme/docrepo", "last_status": "secret_held"}),
        encoding="utf-8",
    )
    r_trusted = subprocess.run([str(BIN / "doctor.sh"), "--json"], cwd=str(repo), env=doc_env, capture_output=True, text=True)
    assert r_trusted.returncode == 0, r_trusted.stderr
    rows = {x["name"]: x for x in json.loads(r_trusted.stdout)}
    assert rows["funes repo config (.funes.toml)"]["status"] == "OK"
    assert rows["funes auto-sync (secret_held)"]["status"] == "MISSING"
    assert rows["funes auto-sync (secret_held)"]["fix"] == "funes scrub"

    # Explicit `SM_FUNES_MEMORY=0` overrides even a trusted repo:
    r_off = subprocess.run([str(BIN / "doctor.sh"), "--json"], cwd=str(repo), env={**doc_env, "SM_FUNES_MEMORY": "0"}, capture_output=True, text=True)
    assert r_off.returncode == 0
    assert not any("funes" in x["name"].lower() for x in json.loads(r_off.stdout))


@pytest.mark.skipif(not _funes_supports_if_ahead(), reason="live funes 1.20.0+ binary not installed")
def test_live_funes_120_end_to_end_auto_push_worktree_harvest_and_zero_network_noop(tmp_path):
    gcs = _PyFakeGcs("team-bucket")
    try:
        uri = "gs://team-bucket/live-e2e"
        fhome = tmp_path / "fhome"
        fhome.mkdir(mode=0o700)
        scanner = tmp_path / "clean-trufflehog"
        _write_exec(
            scanner,
            '#!/bin/sh\nif [ "$1" = "--version" ]; then echo "trufflehog 0.0.0-test"; exit 0; fi\nexit 0\n',
        )

        primary = _make_repo(tmp_path, "primary", "https://github.com/acme/live-e2e.git")
        (primary / ".funes.toml").write_text(f'[memory]\nremote = "{uri}"\n', encoding="utf-8")
        wt = tmp_path / "wt-feat"
        _git(primary, "worktree", "add", "-q", "-b", "sm/feat-1", str(wt), "main")
        wt_real = os.path.realpath(str(wt))

        # Seed a live Claude session inside the linked worktree `<wt>` + a committed `audit/decision/` file:
        claude_dir = tmp_path / "claude-cfg"
        munged = re.sub(r"[^A-Za-z0-9]", "-", wt_real)
        (claude_dir / "projects" / munged).mkdir(parents=True)
        (claude_dir / "projects" / munged / "live-wt-s1.jsonl").write_text(
            json.dumps(
                {
                    "type": "user",
                    "cwd": wt_real,
                    "uuid": "u1",
                    "timestamp": "2026-12-30T09:00:00Z",
                    "message": {"role": "user", "content": "implement zero-env-tax auto remote push"},
                }
            )
            + "\n"
            + json.dumps(
                {
                    "type": "assistant",
                    "cwd": wt_real,
                    "uuid": "u2",
                    "parentUuid": "u1",
                    "timestamp": "2026-12-30T09:00:05Z",
                    "message": {"role": "assistant", "content": "implemented single-flight background worker"},
                }
            )
            + "\n",
            encoding="utf-8",
        )

        (primary / "audit" / "decision").mkdir(parents=True)
        (primary / "audit" / "decision" / "2026-12-30--auto-push.md").write_text(
            "## 2026-12-30 — Auto Push\n\nVerified layered Option C architecture.\n",
            encoding="utf-8",
        )
        _git(primary, "add", ".funes.toml", "audit")
        _git(primary, "commit", "-qm", "add funes config and audit decision")

        env = _clean_env(
            fhome,
            SM_FUNES_BIN=str(FUNES_BIN),
            FUNES_TRUFFLEHOG=str(scanner),
            FUNES_AUTHOR="alice@example.test",
            STORAGE_EMULATOR_HOST=gcs.addr,
            CLAUDE_CONFIG_DIR=str(claude_dir),
            SM_AUTO_SYNC_QUIET_SECS="0",
            NO_PROXY="127.0.0.1,localhost",
            no_proxy="127.0.0.1,localhost",
        )

        # Trust `.funes.toml` via `init-repo-funes.sh` (NO `SM_FUNES_MEMORY=1` set in env!):
        subprocess.run(
            ["bash", str(BIN / "init-repo-funes.sh"), "--repo", str(primary), "--trust-existing", "--expected-remote", uri],
            env={**env, "PATH": f"{pathlib.Path(FUNES_BIN).parent}:{os.environ.get('PATH', '')}"},
            check=True,
        )

        # Trigger via `hold.py hold` in `primary` -> detaches worker, harvests live worktree (`--keep-live-cwd`) + `audit/`,
        # indexes locally, and publishes to `FakeGcs` without `SM_FUNES_MEMORY=1`!
        ledger = tmp_path / "decisions.jsonl"
        p_hold = subprocess.run(
            [sys.executable, "-B", str(BIN / "hold.py"), "hold", "--task", "feat-1", "--q", "merge?", "--sha", "a" * 40],
            cwd=str(primary),
            env={**env, "SM_HOLD_LEDGER": str(ledger)},
            capture_output=True,
            text=True,
            check=True,
        )
        assert "token: " in p_hold.stdout

        state_file = fhome / "auto-sync" / "acme__live-e2e.json"
        deadline = time.time() + 45.0
        while time.time() < deadline:
            if state_file.is_file():
                doc = json.loads(state_file.read_text(encoding="utf-8"))
                if doc.get("last_status") in ("ok", "error", "offline", "auth_expired"):
                    break
            time.sleep(0.2)
        assert state_file.is_file(), "auto-sync state file was never written"
        doc = json.loads(state_file.read_text(encoding="utf-8"))
        assert doc["last_status"] == "ok", (
            doc,
            (fhome / "auto-sync" / "logs" / "acme__live-e2e.log").read_text(encoding="utf-8")
            if (fhome / "auto-sync" / "logs" / "acme__live-e2e.log").is_file()
            else "",
        )

        # Teammate Bob recalls from `FakeGcs` using a brand-new `FUNES_HOME` and sees BOTH the live worktree session AND audit decision!
        bob_home = tmp_path / "bob-fhome"
        bob_home.mkdir(mode=0o700)
        p_sess = subprocess.run(
            [str(FUNES_BIN), "sessions", "--memory", uri],
            env={**env, "FUNES_HOME": str(bob_home)},
            capture_output=True,
            text=True,
            check=True,
        )
        assert "live-wt-s1" in p_sess.stdout, p_sess.stdout
        assert "secondmate-audit" in p_sess.stdout, p_sess.stdout

        # Now `diff == 0`: verify BOTH `auto-sync-memory.py --hook claude-stop` AND `funes push --current-repo --if-ahead`
        # make ZERO HTTP requests to `FakeGcs`!
        gcs.reset_requests()
        t_hook = time.perf_counter()
        p_stop = subprocess.run(
            [sys.executable, "-B", "-S", str(BIN / "auto-sync-memory.py"), "--hook", "claude-stop"],
            input=json.dumps({"cwd": str(primary)}),
            text=True,
            capture_output=True,
            env={**env, "CLAUDE_PLUGIN_ROOT": str(ROOT)},
            check=True,
        )
        hook_noop_ms = (time.perf_counter() - t_hook) * 1000.0
        assert p_stop.stdout == ""
        assert gcs.requests() == 0, f"expected 0 GCS HTTP calls on hook noop, got {gcs.requests()}"

        t_rust = time.perf_counter()
        p_if_ahead = subprocess.run(
            [str(FUNES_BIN), "push", "--current-repo", "--if-ahead"],
            cwd=str(primary),
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        rust_noop_ms = (time.perf_counter() - t_rust) * 1000.0
        assert "already up to date (local receipt)" in p_if_ahead.stdout, p_if_ahead.stdout
        assert gcs.requests() == 0, f"expected 0 GCS HTTP calls on --if-ahead noop, got {gcs.requests()}"
        assert hook_noop_ms < 250.0 and rust_noop_ms < 250.0, (hook_noop_ms, rust_noop_ms)
    finally:
        gcs.close()
