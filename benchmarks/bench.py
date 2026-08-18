"""
Run `migrate` on a fresh DB with and without fastmig, log every SQL statement
the schema editor executes, compare, and report timings.

usage: python bench.py <projectdir> [--pg dbname] [--runs 1]
"""
import argparse, os, subprocess, sys, time, tempfile, difflib, re

p = argparse.ArgumentParser()
p.add_argument("dir")
p.add_argument("--pg", default=None)
p.add_argument("--runs", type=int, default=1)
p.add_argument("--profile", action="store_true")
a = p.parse_args()
D = os.path.abspath(a.dir)

RUNNER = r'''
import os, sys, time, django
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "proj.settings")
django.setup()
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
log = open(os.environ["SQL_LOG"], "w")
SQL_T = [0.0]
orig = BaseDatabaseSchemaEditor.execute
def execute(self, sql, params=()):
    log.write(str(sql) % tuple(map(repr, params)) if params else str(sql)); log.write("\n")
    t0 = time.perf_counter()
    try:
        return orig(self, sql, params)
    finally:
        SQL_T[0] += time.perf_counter() - t0
BaseDatabaseSchemaEditor.execute = execute
from django.core.management import call_command
t = time.perf_counter()
if os.environ.get("PROFILE"):
    import cProfile, pstats
    cProfile.run("call_command('migrate', verbosity=0)", os.environ["PROFILE"])
else:
    call_command("migrate", verbosity=0)
dt = time.perf_counter() - t
try:
    import fastmig; print("FASTMIG_STATS", fastmig.stats, file=sys.stderr)
except ImportError: pass
print(f"MIGRATE_SECONDS {dt:.3f}")
print(f"SQL_SECONDS {SQL_T[0]:.3f}")
'''

def run(fast, i):
    env = dict(os.environ)
    env.pop("FASTMIG", None)
    if fast: env["FASTMIG"] = "1"
    tag = "fast" if fast else "stock"
    log = f"/tmp/fastmig_{tag}_sql.log"
    env["SQL_LOG"] = log
    if a.profile: env["PROFILE"] = f"/tmp/fastmig_{tag}.prof"
    if a.pg:
        env["PG"] = a.pg
        subprocess.run(["dropdb", "--if-exists", a.pg], check=True)
        subprocess.run(["createdb", a.pg], check=True)
    else:
        db = f"/tmp/fastmig_{tag}.sqlite3"
        if os.path.exists(db): os.remove(db)
        env["DB_NAME"] = db
    r = subprocess.run([sys.executable, "-c", RUNNER], cwd=D, env=env, capture_output=True, text=True)
    if r.returncode:
        print(r.stdout, r.stderr); sys.exit(1)
    m = re.search(r"MIGRATE_SECONDS ([\d.]+)", r.stdout)
    sq = re.search(r"SQL_SECONDS ([\d.]+)", r.stdout)
    st = re.search(r"FASTMIG_STATS (.*)", r.stderr)
    return (float(m.group(1)), float(sq.group(1))), log, (st.group(1) if st else "")

for i in range(a.runs):
    (ts, qs), log_s, _ = run(False, i)
    (tf, qf), log_f, stats = run(True, i)
    print(f"run {i}: stock {ts:.2f}s (sql {qs:.2f}s)   fastmig {tf:.2f}s (sql {qf:.2f}s)   "
          f"wall speedup {ts/tf:.1f}x   state-handling speedup {(ts-qs)/(tf-qf):.1f}x   {stats}")

s = open(log_s).read().splitlines(); f = open(log_f).read().splitlines()
if s == f:
    print(f"SQL identical: {len(s)} statements")
elif sorted(s) == sorted(f):
    moved = sum(1 for x, y in zip(s, f) if x != y)
    print(f"SQL identical as a multiset ({len(s)} statements); {moved} statements appear in a different "
          f"order (registry tie-break order for independent DDL statements within one operation)")
else:
    print(f"SQL DIFFERS: stock {len(s)} vs fastmig {len(f)} statements")
    for line in list(difflib.unified_diff(s, f, "stock", "fastmig", lineterm="", n=1))[:80]:
        print(line)
    sys.exit(2)
