"""
Stock vs fastmig `migrate` on a fresh PostgreSQL database for a real project.

usage: python bench_real.py <project_dir> <python> <settings_module> <pg_dbname> [runs]

Requirements: the project's own interpreter (<python>) must have fastmig
installed; the settings module must add "fastmig" to INSTALLED_APPS when the
FASTMIG env var is set (e.g. a small `settings_bench.py` that imports the
normal settings and does `if os.environ.get("FASTMIG"): INSTALLED_APPS =
["fastmig"] + INSTALLED_APPS`); any other env vars the settings need must be
set in the environment; `createdb`/`dropdb` must work.

Every statement the schema editor executes is logged and diffed between the
two runs (timezone.now()/uuid4() defaults that Django bakes into DDL are
normalised; statement *order* within one operation is hash-seed dependent
even in stock Django, so a pure reordering is reported, not failed).
"""
import difflib
import os
import re
import subprocess
import sys

if len(sys.argv) < 5:
    sys.exit(__doc__)
D, PY, SETTINGS, DBNAME = sys.argv[1:5]
runs = int(sys.argv[5]) if len(sys.argv) > 5 else 1

RUNNER = r'''
import os, sys, time, django
django.setup()
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
log = open(os.environ["SQL_LOG"], "w"); SQL_T = [0.0]
orig = BaseDatabaseSchemaEditor.execute
def execute(self, sql, params=()):
    log.write((str(sql) % tuple(map(repr, params)) if params else str(sql)) + "\n")
    t0 = time.perf_counter()
    try:
        return orig(self, sql, params)
    finally:
        SQL_T[0] += time.perf_counter() - t0
BaseDatabaseSchemaEditor.execute = execute
from django.core.management import call_command
t = time.perf_counter(); call_command("migrate", verbosity=0); dt = time.perf_counter() - t
try:
    import fastmig; print("FASTMIG_STATS", fastmig.installed(), fastmig.stats, file=sys.stderr)
except ImportError:
    pass
print(f"MIGRATE_SECONDS {dt:.3f}"); print(f"SQL_SECONDS {SQL_T[0]:.3f}")
'''


def run(fast):
    env = dict(os.environ, DJANGO_SETTINGS_MODULE=SETTINGS, PYTHONWARNINGS="ignore")
    env.pop("FASTMIG", None)
    if fast:
        env["FASTMIG"] = "1"
    log = f"/tmp/fastmig_real_{'fast' if fast else 'stock'}_sql.log"
    env["SQL_LOG"] = log
    subprocess.run(["dropdb", "--if-exists", DBNAME], check=True)
    subprocess.run(["createdb", DBNAME], check=True)
    r = subprocess.run([PY, "-c", RUNNER], cwd=D, env=env, capture_output=True, text=True)
    if r.returncode:
        print(r.stdout, r.stderr[-6000:])
        sys.exit(1)
    m = re.search(r"MIGRATE_SECONDS ([\d.]+)", r.stdout)
    q = re.search(r"SQL_SECONDS ([\d.]+)", r.stdout)
    st = re.search(r"FASTMIG_STATS (.*)", r.stderr)
    return float(m.group(1)), float(q.group(1)), log, (st.group(1) if st else "")


for i in range(runs):
    ts, qs, ls, _ = run(False)
    tf, qf, lf, stats = run(True)
    print(f"run {i}: stock {ts:.1f}s (sql {qs:.1f}s)  fastmig {tf:.1f}s (sql {qf:.1f}s)  "
          f"wall {ts/tf:.1f}x  state-handling {(ts-qs)/(tf-qf):.1f}x  {stats}")


def norm(lines):
    return [re.sub(r"'[0-9a-f]{32}'", "'<uuid>'",
                   re.sub(r"'\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(\.\d+)?\+00:00'", "'<now>'", l)) for l in lines]


s = norm(open(ls).read().splitlines())
f = norm(open(lf).read().splitlines())
if s == f:
    print(f"SQL identical: {len(s)} statements")
elif sorted(s) == sorted(f):
    print(f"SQL identical as multiset ({len(s)} statements); {sum(a != b for a, b in zip(s, f))} reordered")
else:
    print(f"SQL DIFFERS: {len(s)} vs {len(f)}")
    print("\n".join(list(difflib.unified_diff(s, f, "stock", "fastmig", lineterm="", n=1))[:60]))
    sys.exit(2)
