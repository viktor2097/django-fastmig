"""
fastmig tests.  Run with:  python -m unittest discover -s tests -v

* graph planning unit tests (pure Rust core)
* SQL parity: a hand-written sequence of migration operations covering the
  corner cases (MTI, proxy, O2O primary key, to_field FK, explicit through,
  RenameModel, RenameField of a referenced field, pk type change, RunPython)
  is applied on a fresh SQLite DB with and without fastmig; the executed DDL
  must be identical (as a multiset -- Django's own statement order for
  independent DDL within one operation is hash-seed dependent).
"""
import json
import os
import subprocess
import sys
import textwrap
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))


class GraphTests(unittest.TestCase):
    def setUp(self):
        from fastmig import RelationGraph

        g = RelationGraph()
        # x <- p (fk), p <- q (fk, typedep: q.pk is O2O to p), c(x) child, pr(c) proxy
        g.set_model(("a", "x"), [], [], [])
        g.set_model(("a", "p"), [("a", "x")], [], [])
        g.set_model(("a", "q"), [("a", "p")], [("a", "p")], [])
        g.set_model(("a", "c"), [], [], [("a", "x")])
        g.set_model(("a", "pr"), [], [], [("a", "c")])
        g.set_model(("a", "r"), [("a", "c")], [], [])
        self.g = g

    def test_weak(self):
        render, patch = self.g.plan_reload([("a", "x")], False)
        # x + its subclass closure; predecessors of the render set are patched
        self.assertEqual(render, [("a", "c"), ("a", "pr"), ("a", "x")])
        self.assertEqual(patch, [("a", "p"), ("a", "r")])

    def test_strong(self):
        render, patch = self.g.plan_reload([("a", "x")], True)
        # direct preds re-render (p, r via c); q only re-links: p's pk didn't
        # change (p->x is not type-dependent) -- wait, c is strong (child of a
        # strong node), so r (pred of c) renders; q is pred of p which is weak
        self.assertEqual(render, [("a", "c"), ("a", "p"), ("a", "pr"), ("a", "r"), ("a", "x")])
        self.assertEqual(patch, [("a", "q")])

    def test_strong_typedep_propagates(self):
        render, patch = self.g.plan_reload([("a", "p")], True)
        # q's pk type depends on p -> q strong -> q's preds would render too
        self.assertEqual(render, [("a", "p"), ("a", "q")])
        self.assertEqual(patch, [])

    def test_extra(self):
        render, patch = self.g.plan_reload([("a", "p")], False, [("a", "x")])
        self.assertEqual(render, [("a", "c"), ("a", "p"), ("a", "pr"), ("a", "x")])
        self.assertEqual(patch, [("a", "q"), ("a", "r")])

    def test_component_is_everything(self):
        self.assertEqual(len(self.g.component(("a", "q"))), 6)

    def test_remove_and_len(self):
        self.g.remove_model(("a", "r"))
        self.assertEqual(len(self.g), 5)
        self.assertNotIn(("a", "r"), self.g)
        self.assertEqual(self.g.predecessors(("a", "c")), [])  # r's outgoing edges dropped
        self.g.remove_model(("a", "x"))
        self.assertEqual(self.g.predecessors(("a", "x")), [("a", "p")])  # edges *into* x kept


SCENARIO = r'''
import os, sys, json, django
from django.conf import settings
settings.configure(
    INSTALLED_APPS=["django.contrib.contenttypes", "django.contrib.auth"] + (["fastmig"] if os.environ.get("FASTMIG") else []),
    DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": os.environ["DB"]}},
    DEFAULT_AUTO_FIELD="django.db.models.AutoField", USE_TZ=False, SECRET_KEY="x")
django.setup()
from django.db import connection, models, migrations
from django.db.migrations.state import ProjectState, ModelState
from django.db.migrations.migration import Migration
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
import fastmig
if os.environ.get("FASTMIG"): assert fastmig.installed()

log = []
orig = BaseDatabaseSchemaEditor.execute
def execute(self, sql, params=()):
    log.append(str(sql) % tuple(map(repr, params)) if params else str(sql)); return orig(self, sql, params)
BaseDatabaseSchemaEditor.execute = execute

def fwd(apps, schema_editor):
    # exercise the rendered graph like a data migration would
    for m in apps.get_app_config("t").get_models(include_auto_created=True):
        for f in m._meta.get_fields():
            getattr(m, f.name, None)
        m.objects.filter(pk=-1).count()

M = migrations
ops = [
 M.CreateModel("Base", [("id", models.AutoField(primary_key=True)), ("code", models.CharField(max_length=10, unique=True)), ("title", models.CharField(max_length=20))]),
 M.CreateModel("Child", [("base_ptr", models.OneToOneField("t.Base", models.CASCADE, parent_link=True, primary_key=True, auto_created=True, serialize=False)), ("extra", models.IntegerField(default=0))], bases=("t.base",)),
 M.CreateModel("Proxy", [], options={"proxy": True}, bases=("t.base",)),
 M.CreateModel("Tag", [("id", models.AutoField(primary_key=True)), ("name", models.CharField(max_length=10))]),
 M.CreateModel("Tagging", [("id", models.AutoField(primary_key=True)), ("item", models.ForeignKey("t.Base", models.CASCADE)), ("tag", models.ForeignKey("t.Tag", models.CASCADE))]),
 M.AddField("Base", "tags", models.ManyToManyField("t.Tag", through="t.Tagging", related_name="bases")),
 M.CreateModel("Profile", [("owner", models.OneToOneField("t.Base", models.CASCADE, primary_key=True)), ("bio", models.TextField(default=""))]),
 M.CreateModel("Ref", [("id", models.AutoField(primary_key=True)), ("by_code", models.ForeignKey("t.Base", models.CASCADE, to_field="code")),
                       ("child", models.ForeignKey("t.Child", models.CASCADE, null=True)), ("proxy", models.ForeignKey("t.Proxy", models.CASCADE, null=True)),
                       ("profile", models.ForeignKey("t.Profile", models.CASCADE, null=True)), ("parent", models.ForeignKey("self", models.SET_NULL, null=True)),
                       ("labels", models.ManyToManyField("t.Tag", related_name="refs"))]),
 M.CreateModel("Link", [("a", models.OneToOneField("t.Profile", models.CASCADE, primary_key=True)), ("b", models.ForeignKey("t.Ref", models.CASCADE))]),
 M.AddField("Child", "note", models.CharField(max_length=5, default="")),
 M.AddField("Tag", "owner", models.ForeignKey("t.Base", models.CASCADE, null=True, related_name="owned_tags")),
 M.AlterField("Base", "title", models.CharField(max_length=40)),
 M.RenameField("Base", "code", "sku"),                       # referenced via to_field
 M.RenameModel("Tag", "Label"),                              # referenced by FK, M2M-through, auto M2M
 M.RenameModel("Profile", "Account"),                        # O2O pk target + FK target
 M.AlterModelTable("Ref", "the_refs"),
 M.AlterField("Ref", "child", models.ForeignKey("t.Child", models.SET_NULL, null=True, related_name="refs")),
 M.RemoveField("Ref", "proxy"),
 M.RemoveField("Tag" if False else "Label", "owner"),
 M.AlterUniqueTogether("Ref", {("by_code", "child")}),
 M.AddIndex("Ref", models.Index(fields=["by_code"], name="ref_by_code_idx")),
 M.RunPython(fwd, M.RunPython.noop),
 M.AlterField("Base", "id", models.BigAutoField(primary_key=True)),   # pk type change -> child ptr, O2O pk chain, FKs
 M.AlterField("Ref", "id", models.BigAutoField(primary_key=True)),
 M.RenameField("Ref", "parent", "parent_ref"),
 M.RenameModel("Ref", "Reference"),
 M.AlterField("Label", "id", models.BigAutoField(primary_key=True)),  # through + auto m2m columns, after owner rename
 M.RunPython(fwd, M.RunPython.noop),
 M.DeleteModel("Link"),
 M.RemoveField("Base", "tags"),
 M.DeleteModel("Tagging"),
 M.AlterField("Base", "sku", models.CharField(max_length=12, unique=True)),   # referenced unique field type change
 M.RunPython(fwd, M.RunPython.noop),
]
mig = Migration("0001", "t"); mig.operations = ops
state = ProjectState(real_apps={"contenttypes", "auth"})
state.apps  # render
with connection.schema_editor(atomic=False) as se:
    state = mig.apply(state, se)
# final consistency: a fresh full render must equal the incrementally maintained registry
fresh = ProjectState({k: v.clone() for k, v in state.models.items()}, real_apps={"contenttypes", "auth"}).apps
inc = state.apps
def sig(apps):
    out = {}
    for m in apps.get_models(include_auto_created=True):
        out[m._meta.label] = sorted((f.name, type(f).__name__, getattr(getattr(f, "remote_field", None), "model", None) and f.remote_field.model._meta.label, getattr(f, "column", None)) for f in m._meta.get_fields(include_hidden=True))
    return out
a, b = sig(fresh), sig(inc)
if a != b:
    for k in sorted(set(a) | set(b)):
        if a.get(k) != b.get(k):
            print("DIFF", k, "\n  fresh:", a.get(k), "\n  incr: ", b.get(k), file=sys.stderr)
    raise AssertionError("incremental registry differs from fresh render (FASTMIG=%s)" % os.environ.get("FASTMIG"))
print(json.dumps({"sql": log, "stats": getattr(fastmig, "stats", {})}))
'''


class ParityTests(unittest.TestCase):
    def _run(self, fast):
        env = dict(os.environ)
        env.pop("FASTMIG", None)
        db = f"/tmp/fastmig_test_{'fast' if fast else 'stock'}.sqlite3"
        if os.path.exists(db):
            os.remove(db)
        env["DB"] = db
        if fast:
            env["FASTMIG"] = "1"
        r = subprocess.run([sys.executable, "-c", SCENARIO], env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr[-4000:])
        return json.loads(r.stdout.strip().splitlines()[-1])

    def test_sql_parity(self):
        stock = self._run(False)
        fast = self._run(True)
        self.assertGreater(len(stock["sql"]), 50)
        self.assertEqual(sorted(stock["sql"]), sorted(fast["sql"]))
        self.assertGreater(fast["stats"]["reloads"], 0)
        # we render far fewer classes than there are (models x operations)
        self.assertLess(fast["stats"]["rendered"], 8 * len(stock["sql"]))


if __name__ == "__main__":
    unittest.main()
