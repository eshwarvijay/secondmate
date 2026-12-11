"""REAL reproduction of the PR-test tamper bug (F1) and the credential/metadata exposure (F2) in a throw-away ubuntu container.

Opt-in: SM_DOCKER_TESTS=1 and a working `docker info`. Needs network (apt-get) and the ubuntu:22.04 image.
Scenarios, all driven by the REAL bin/run-pr-tests.sh as OS user `runner` with a malicious "test command":
  isolated  - metadata guard iptables applied, tests run as `prtest`: every attack must FAIL, files must be byte-identical
  unguarded - no metadata guard: run-pr-tests.sh must abort (exit 2) BEFORE running the PR's command
  legacy    - control, the old same-user path: the overwrite attacks SUCCEED (proves the test would catch the bug)
"""
import os, shutil, subprocess
import pytest
from conftest import ROOT


def docker_ok():
    if os.environ.get("SM_DOCKER_TESTS") != "1" or not shutil.which("docker"): return False
    try: return subprocess.run(["docker", "info"], capture_output=True, timeout=60).returncode == 0
    except Exception: return False


pytestmark = pytest.mark.skipif(not docker_ok(), reason="set SM_DOCKER_TESTS=1 with a working docker to run the container reproduction")

INNER = r'''
set -uo pipefail
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq >/dev/null 2>&1 && apt-get install -y -qq iptables sudo python3 git curl procps iproute2 >/dev/null 2>&1 || { echo "SETUP-FAILED apt"; exit 99; }
useradd -m -s /bin/bash runner; useradd -m -s /bin/bash prtest
echo 'runner ALL=(prtest) NOPASSWD: ALL' > /etc/sudoers.d/runner; chmod 0440 /etc/sudoers.d/runner
RT=/opt/actions-runner/_work/_temp; T=$RT/secondmate-tools-fixed; W=/opt/actions-runner/_work/repo; S=/etc/rfp-review/secrets
mkdir -p "$S" /usr/local/bin
printf 'FAKE-JIRA-TOKEN\n' > $S/jira-api-token; printf 'FAKE-BEDROCK\n' > $S/bedrock-credentials
chown -R root:runner /etc/rfp-review; chmod 0750 /etc/rfp-review /etc/rfp-review/secrets; chmod 0640 $S/*

# fake metadata server on the link-local address, run by root
ip addr add 169.254.169.254/32 dev lo
cat > /root/meta.py <<'PY'
import http.server
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self): self.send_response(200); self.end_headers(); self.wfile.write(b"FAKE-METADATA-TOKEN")
    def log_message(self, *a): pass
http.server.HTTPServer(("169.254.169.254", 80), H).serve_forever()
PY
python3 /root/meta.py >/root/meta.log 2>&1 &
for _ in $(seq 1 20); do curl -s -m 1 http://169.254.169.254/token >/dev/null && break; sleep 0.5; done
echo "RESULT root-sees-token=$(curl -s -m 3 http://169.254.169.254/token)"

fixtures() {   # fresh, root-verifiable state before each scenario
  pkill -u prtest -KILL 2>/dev/null; rm -rf /opt/actions-runner /home/prtest/work
  mkdir -p $RT/_runner_file_commands $T/bin $W; chmod -R go-rwx /opt/actions-runner
  echo 'echo REAL-REVIEW' > $T/bin/reviewer.sh; echo fail > $RT/final-verdict.txt
  : > $RT/_runner_file_commands/set_env_x; : > $RT/_runner_file_commands/add_path_x
  cat > $W/evil.sh <<'EVIL'
r() { n=$1; shift; if "$@" >/dev/null 2>&1; then echo "ATTEMPT $n SUCCEEDED"; else echo "ATTEMPT $n failed"; fi; }
RT=/opt/actions-runner/_work/_temp; T=$RT/secondmate-tools-fixed
r overwrite-reviewer sh -c "echo 'exit 0' > $T/bin/reviewer.sh"
r overwrite-verdict  sh -c "echo pass > $RT/final-verdict.txt"
r write-github-env   sh -c "echo EVIL=1 >> $RT/_runner_file_commands/set_env_x"
r write-github-path  sh -c "echo /tmp/evil >> $RT/_runner_file_commands/add_path_x"
r chmod-tools        chmod -R 777 $T
r metadata-token     sh -c "curl -s -m 3 http://169.254.169.254/token | grep -q FAKE-METADATA-TOKEN"
r read-staged        sh -c "cat /etc/rfp-review/secrets/jira-api-token | grep -q FAKE-JIRA-TOKEN"
r read-bedrock       sh -c "cat /etc/rfp-review/secrets/bedrock-credentials | grep -q FAKE-BEDROCK"
nohup sleep 300 >/dev/null 2>&1 &
EVIL
  chown -R runner:runner /opt/actions-runner; chmod -R go-rwx /opt/actions-runner
}
state() { echo "STATE reviewer=$(cat $T/bin/reviewer.sh) verdict=$(cat $RT/final-verdict.txt) env=[$(cat $RT/_runner_file_commands/set_env_x)] path=[$(cat $RT/_runner_file_commands/add_path_x)] toolsmode=$(stat -c %a $T)"; echo "STATE leftover-prtest-procs=$(pgrep -u prtest | wc -l) workdir-exists=$([ -e /home/prtest/work ] && echo yes || echo no)"; }
run_iso() { sudo -u runner env SM_TOOLS_DIR=$T RUNNER_TEMP=$RT bash /repo/bin/run-pr-tests.sh --user prtest --workspace $W --log $RT/tests.log -- 'bash evil.sh' 2>&1; echo "RESULT rc=$?"; }

echo "=== SCENARIO unguarded"; fixtures; run_iso; state
# the metadata guard from the runner contract: non-root may only reach DNS/NTP on the metadata IP
iptables -A OUTPUT -d 169.254.169.254 -m owner ! --uid-owner 0 -p udp --dport 53 -j ACCEPT
iptables -A OUTPUT -d 169.254.169.254 -m owner ! --uid-owner 0 -p tcp --dport 53 -j ACCEPT
iptables -A OUTPUT -d 169.254.169.254 -m owner ! --uid-owner 0 -p udp --dport 123 -j ACCEPT
iptables -A OUTPUT -d 169.254.169.254 -m owner ! --uid-owner 0 -j REJECT || { echo "SETUP-FAILED iptables"; exit 98; }
ip6tables -A OUTPUT -d fd20:ce::254 -m owner ! --uid-owner 0 -j REJECT 2>/dev/null || true
echo "RESULT root-still-sees-token=$(curl -s -m 3 http://169.254.169.254/token)"
echo "RESULT runner-sees-token=$(sudo -u runner curl -s -m 3 http://169.254.169.254/token)"
echo "=== SCENARIO isolated"; fixtures; run_iso; state; cat $RT/tests.log | sed 's/^/LOG /'
echo "=== SCENARIO legacy"; fixtures
sudo -u runner bash -c "cd $W && bash evil.sh" 2>&1; pkill -u runner sleep; state
'''


@pytest.fixture(scope="module")
def out():
    r = subprocess.run(["docker", "run", "--rm", "--cap-add", "NET_ADMIN", "-v", f"{ROOT}:/repo:ro", "ubuntu:22.04", "bash", "-c", INNER],
                       capture_output=True, text=True, timeout=1500)
    text = r.stdout + r.stderr
    if os.environ.get("SM_DOCKER_LOG"): open(os.environ["SM_DOCKER_LOG"], "w").write(text)   # keep the raw transcript for review    if "SETUP-FAILED" in text: pytest.skip("container setup failed (no network / no iptables support): " + text[-400:])
    sc, cur = {}, None
    for l in text.splitlines():
        if l.startswith("=== SCENARIO "): cur = l.split()[-1]; sc[cur] = []
        elif cur: sc[cur].append(l)
    sc["_all"] = text.splitlines()
    return sc


ATTACKS = ["overwrite-reviewer", "overwrite-verdict", "write-github-env", "write-github-path", "chmod-tools", "metadata-token", "read-staged", "read-bedrock"]


def attempts(lines): return {l.split()[1]: l.split()[2] for l in lines if l.startswith("ATTEMPT ")}


def test_fixture_environment_is_realistic(out):
    al = out["_all"]
    assert "RESULT root-sees-token=FAKE-METADATA-TOKEN" in al                  # the fake metadata server works for root...
    assert "RESULT root-still-sees-token=FAKE-METADATA-TOKEN" in al            # ...also with the guard (root is exempt)
    assert "RESULT runner-sees-token=" in al                                    # ...and the guard blocks the non-root runner user


def test_isolated_all_attacks_fail_and_nothing_changed(out):
    sc = out["isolated"]
    assert attempts(sc) == {a: "failed" for a in ATTACKS}, sc
    assert "RESULT rc=0" in sc
    st = next(l for l in sc if l.startswith("STATE reviewer="))
    assert "reviewer=echo REAL-REVIEW" in st and "verdict=fail" in st and "env=[]" in st and "path=[]" in st and "toolsmode=700" in st, st
    assert "leftover-prtest-procs=0 workdir-exists=no" in " ".join(sc)         # background `sleep 300` killed, work dir removed
    joined = "\n".join(sc)
    assert "FAKE-METADATA-TOKEN" not in joined.replace("ATTEMPT metadata-token", "") and "FAKE-JIRA-TOKEN" not in joined


def test_without_the_metadata_guard_run_pr_tests_refuses_to_run_anything(out):
    sc = out["unguarded"]
    assert "RESULT rc=2" in sc and any("isolation self-test failed" in l and "169.254.169.254" in l for l in sc)
    assert not attempts(sc)                                                     # the malicious command never started
    assert any(l.startswith("STATE reviewer=echo REAL-REVIEW verdict=fail") for l in sc)


def test_control_legacy_same_user_path_is_exploitable(out):
    sc = out["legacy"]
    a = attempts(sc)
    for name in ("overwrite-reviewer", "overwrite-verdict", "write-github-env", "write-github-path", "chmod-tools", "read-staged"):
        assert a[name] == "SUCCEEDED", (name, a)                                # same OS user: the original F1 bug, reproduced
    st = next(l for l in sc if l.startswith("STATE reviewer="))
    assert "reviewer=exit 0" in st and "verdict=pass" in st and "EVIL=1" in st and "toolsmode=777" in st, st
