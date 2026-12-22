#!/usr/bin/env python3
# ============================================================
#  >>> DESTINATION: TheMostLocal/TRAPP2-CREDIT
#  >>> FILE PATH:   tests/test_credit_gate.py
#  z253: credit.yml's Eastern-time gate, run as bash with `date` and `git` stubbed. On 12-22 GitHub started the 0630 ET
#  twin at 1304 ET (the old gate skipped it - it matched the cron, not the clock) and the 0730 ET twin not by 1331 ET:
#  no ratings that day. Now the first scheduled start at or after 0730 ET runs, unless today's data is committed.
# ============================================================
import os
import re
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WF = (ROOT / ".github" / "workflows" / "credit.yml").read_text(encoding="utf-8")


def gate_script():
    m = re.search(r"name: Eastern-time gate[^\n]*\n\s+run: \|\n(.*?)\n\n", WF, re.S)
    assert m, "no gate step"
    return "\n".join(line[10:] if line.startswith(" " * 10) else line for line in m.group(1).split("\n"))


def run_gate(event, cron, now_hhmm, today, commits):
    d = Path(tempfile.mkdtemp())
    (d / "date").write_text(f"#!/bin/bash\ncase \"$*\" in *%H%M*) echo {now_hhmm};; *%Y-%m-%d*) echo {today};; *) /bin/date \"$@\";; esac\n")
    (d / "git").write_text("#!/bin/bash\ncat <<'X'\n" + "\n".join(commits) + "\nX\n")
    for f in ("date", "git"):
        (d / f).chmod((d / f).stat().st_mode | stat.S_IEXEC)
    out = d / "out"
    sh = gate_script().replace("${{ github.event_name }}", event).replace("${{ github.event.schedule }}", cron)
    r = subprocess.run(["bash", "-c", sh], capture_output=True, text=True,
                       env={**os.environ, "PATH": f"{d}:{os.environ['PATH']}", "GITHUB_OUTPUT": str(out)})
    got = out.read_text() if out.exists() else ""
    return ("run=true" in got), r.stdout.strip()


ok = fail = 0


def T(name, cond, extra=""):
    global ok, fail
    if cond:
        ok += 1
        print(f"PASS {name}")
    else:
        fail += 1
        print(f"FAIL {name} {extra}")


old = ["credit: 2026-12-19 1232 ET [skip ci]", "Merge pull request #1 from TheMostLocal/z240"]
r, msg = run_gate("schedule", "30 11 * * 2-6", "1304", "2026-12-22", old)
T("12-22: the 0630 ET twin starting at 1304 ET runs (the old gate skipped it)", r, msg)
r, msg = run_gate("schedule", "30 12 * * 2-6", "1640", "2026-12-22", old + ["credit: 2026-12-22 1346 ET [skip ci]"])
T("a later start the same day stands down once today's data is committed", not r and "already committed" in msg, msg)
r, msg = run_gate("schedule", "30 11 * * 2-6", "0630", "2026-12-23", old)
T("an on-time 0630 ET twin (winter) waits for the 0730 one", not r and "before 0730" in msg, msg)
r, msg = run_gate("schedule", "30 12 * * 2-6", "0731", "2026-12-23", old)
T("the 0730 ET start runs", r, msg)
r, msg = run_gate("workflow_dispatch", "", "0300", "2026-12-23", old + ["credit: 2026-12-23 0745 ET [skip ci]"])
T("a hand run always runs", r, msg)
r, msg = run_gate("schedule", "30 11 * * 2-6", "0745", "2026-07-08", ["credit: 2026-07-07 0731 ET [skip ci]"])
T("summer: the 0730 EDT twin runs (yesterday's commit doesn't count)", r, msg)
T("the gate checks out the history it reads", "fetch-depth: 50" in WF and WF.index("fetch-depth: 50") < WF.index("Eastern-time gate"))
print(f"\n{ok} passed, {fail} failed")
sys.exit(1 if fail else 0)
