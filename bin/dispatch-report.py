#!/usr/bin/env python3
# ponytail: three+2 anchored line-prefix tags, last line wins, plain sys.argv -- no argparse, no classes.
"""dispatch-report.py -- read a sub-supervisor's final output, extract its completion tag, branch
deterministically.

  dispatch-report.py [FILE]   # FILE or stdin = sub-supervisor's final text; prints the matched tag line
                              # exit: 0=SM_DONE_MERGED  1=SM_REFUSED  2=SM_STUCK_NEED_HUMAN
                              #       3=no tag found     4=SM_READY_UNMERGED  6=SM_DONE_REPORT
  dispatch-report.py selfcheck

Exit code 5 is reserved by spawn-sub-sup.sh for subprocess crashes; zero-diff verified research/audit
runs (`spike` / `audit-only` checked via `launch-checker.sh --artifact`) emit `SM_DONE_REPORT:<id>`
and exit 6, never colliding with `SM_DONE_MERGED:<40-hex-sha>` (exit 0) or `SM_READY_UNMERGED:<40-hex-sha>` (exit 4).
"""
import re, sys

sys.dont_write_bytecode = True

_TAG_RE = re.compile(
    r"^(SM_DONE_MERGED|SM_STUCK_NEED_HUMAN|SM_REFUSED|SM_READY_UNMERGED|SM_DONE_REPORT):(.+)$",
    re.MULTILINE,
)
EXIT = {
    "SM_DONE_MERGED": 0,
    "SM_REFUSED": 1,
    "SM_STUCK_NEED_HUMAN": 2,
    "SM_READY_UNMERGED": 4,
    "SM_DONE_REPORT": 6,
}


def read_report(text):
    matches = list(_TAG_RE.finditer(text))
    if not matches:
        return "malformed", 3
    m = matches[-1]  # last matching line wins
    return m.group(0), EXIT[m.group(1)]


def main(argv):
    if argv and argv[0] in ("selfcheck", "--selfcheck"):
        rr = read_report
        assert rr("SM_DONE_MERGED:1a2b3c4d\n") == ("SM_DONE_MERGED:1a2b3c4d", 0)
        assert rr("SM_REFUSED:claim-failed\n") == ("SM_REFUSED:claim-failed", 1)
        assert rr("SM_STUCK_NEED_HUMAN:checker keeps flip-flopping\n") == ("SM_STUCK_NEED_HUMAN:checker keeps flip-flopping", 2)
        assert rr("SM_READY_UNMERGED:cafef00d\n") == ("SM_READY_UNMERGED:cafef00d", 4)
        assert rr("SM_DONE_REPORT:spike-auth-adr\n") == ("SM_DONE_REPORT:spike-auth-adr", 6)
        assert len(set(EXIT.values())) == len(EXIT) and 5 not in EXIT.values(), (
            "all completion tags must have distinct exit codes and keep 5 reserved for crash")
        assert rr("SM_DONE_MERGED:1a2b3c4d5e6f7890abcdef1234567890abcdef12\n") == \
            ("SM_DONE_MERGED:1a2b3c4d5e6f7890abcdef1234567890abcdef12", 0)
        assert rr("SM_REFUSED:cannot merge: conflict in path/to/file.py\n") == \
            ("SM_REFUSED:cannot merge: conflict in path/to/file.py", 1)
        assert rr("SM_REFUSED:first-attempt\nSM_DONE_MERGED:deadbeef\n") == ("SM_DONE_MERGED:deadbeef", 0)
        assert rr("SM_DONE_MERGED:deadbeef\nSM_STUCK_NEED_HUMAN:changed my mind\n") == \
            ("SM_STUCK_NEED_HUMAN:changed my mind", 2)
        assert rr("SM_READY_UNMERGED:aaa111\nSM_DONE_MERGED:bbb222\n") == ("SM_DONE_MERGED:bbb222", 0)
        assert rr("SM_STUCK_NEED_HUMAN:earlier\nSM_DONE_REPORT:audit-sec-01\n") == ("SM_DONE_REPORT:audit-sec-01", 6)
        assert rr("just some prose with no completion tag anywhere") == ("malformed", 3)
        assert rr("The prompt told it to emit SM_DONE_MERGED:abc123 as its final line.") == ("malformed", 3)
        assert rr("Example SM_DONE_REPORT:foo mid-line does not count.") == ("malformed", 3)
        assert rr("Your instructions said to end with SM_STUCK_NEED_HUMAN:example-only if stuck.\n"
                   "SM_DONE_MERGED:cafebabe\n") == ("SM_DONE_MERGED:cafebabe", 0)
        print("ok"); return
    text = open(argv[0]).read() if argv else sys.stdin.read()
    v, code = read_report(text)
    print(v)
    sys.exit(code)


if __name__ == "__main__":
    main(sys.argv[1:])
