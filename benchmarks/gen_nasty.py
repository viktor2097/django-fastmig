"""
Generate a demo project that exercises the migration-state corner cases:
MTI, proxies, O2O primary keys, to_field FKs, explicit m2m through, self FKs,
RenameModel, RenameField (incl. referenced fields), pk type changes,
AlterModelTable, constraints/indexes, RunPython.

usage: python gen_nasty.py <dir> --rounds 12
"""
import argparse, os, random, subprocess, sys, textwrap, shutil

p = argparse.ArgumentParser()
p.add_argument("dir"); p.add_argument("--rounds", type=int, default=12); p.add_argument("--seed", type=int, default=7)
p.add_argument("--groups", type=int, default=6)
a = p.parse_args(); random.seed(a.seed)
D = os.path.abspath(a.dir)
if os.path.exists(D): shutil.rmtree(D)
os.makedirs(D)
apps = ["core", "shop", "crm", "blog"]

os.makedirs(f"{D}/proj"); open(f"{D}/proj/__init__.py", "w").close()
open(f"{D}/proj/settings.py", "w").write(textwrap.dedent(f"""
    import os
    SECRET_KEY = "x"
    INSTALLED_APPS = (["fastmig"] if os.environ.get("FASTMIG") else []) + ["django.contrib.contenttypes", "django.contrib.auth"] + {apps!r}
    if os.environ.get("PG"):
        DATABASES = {{"default": {{"ENGINE": "django.db.backends.postgresql", "NAME": os.environ.get("PG"), "HOST": "localhost"}}}}
    else:
        DATABASES = {{"default": {{"ENGINE": "django.db.backends.sqlite3",
              "NAME": os.environ.get("DB_NAME", os.path.join(os.path.dirname(__file__), "..", "db.sqlite3"))}}}}
    USE_TZ = True
    DEFAULT_AUTO_FIELD = os.environ.get("AUTO_FIELD", "django.db.models.AutoField")
"""))
open(f"{D}/manage.py", "w").write(textwrap.dedent("""
    import os, sys
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "proj.settings")
    from django.core.management import execute_from_command_line
    execute_from_command_line(sys.argv)
"""))
# makemigrations wrapper that auto-answers "yes" to rename questions
open(f"{D}/mm.py", "w").write(textwrap.dedent("""
    import os, sys
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "proj.settings")
    import django; django.setup()
    from django.db.migrations import questioner as q
    q.NonInteractiveMigrationQuestioner.ask_rename = lambda self, *a, **k: True
    q.NonInteractiveMigrationQuestioner.ask_rename_model = lambda self, *a, **k: True
    from django.core.management import call_command
    call_command("makemigrations", "--noinput", "-n", sys.argv[1], verbosity=0)
"""))
for app in apps:
    os.makedirs(f"{D}/{app}/migrations"); open(f"{D}/{app}/__init__.py", "w").close()
    open(f"{D}/{app}/migrations/__init__.py", "w").close()

# ---- model "groups": each group is a cluster of related models with corner cases
# We keep a python structure and render it to models.py.
class M:
    def __init__(self, app, name, fields=None, bases="models.Model", meta=None):
        self.app, self.name, self.fields, self.bases, self.meta = app, name, list(fields or []), bases, dict(meta or {})
    def key(self): return f"{self.app}.{self.name}"

models = []
def add(m): models.append(m); return m
def find(key): return next(m for m in models if m.key() == key)

for g in range(a.groups):
    app = apps[g % len(apps)]
    base = add(M(app, f"Base{g}", [("title", "models.CharField(max_length=80)"), ("code", "models.CharField(max_length=20, unique=True)")]))
    child = add(M(app, f"Child{g}", [("extra", "models.IntegerField(default=0)")], bases=f"{base.name}"))
    grand = add(M(app, f"Grand{g}", [("more", "models.TextField(blank=True, default='')")], bases=f"{child.name}"))
    proxy = add(M(app, f"Proxy{g}", [], bases=f"{base.name}", meta={"proxy": True}))
    profile = add(M(app, f"Profile{g}", [("owner", f'models.OneToOneField("{app}.{base.name}", on_delete=models.CASCADE, primary_key=True)'), ("bio", "models.TextField(default='')")]))
    tag = add(M(app, f"Tag{g}", [("name", "models.CharField(max_length=30)")]))
    through = add(M(app, f"Tagging{g}", [("item", f'models.ForeignKey("{app}.{base.name}", on_delete=models.CASCADE)'), ("tag", f'models.ForeignKey("{app}.{tag.name}", on_delete=models.CASCADE)'), ("weight", "models.IntegerField(default=1)")]))
    other_app = apps[(g + 1) % len(apps)]
    ref = add(M(other_app, f"Ref{g}", [
        ("base_by_code", f'models.ForeignKey("{app}.{base.name}", to_field="code", on_delete=models.CASCADE, related_name="refs_by_code_{g}")'),
        ("child", f'models.ForeignKey("{app}.{child.name}", on_delete=models.CASCADE, null=True, related_name="refs_child_{g}")'),
        ("profile", f'models.ForeignKey("{app}.{profile.name}", on_delete=models.CASCADE, null=True, related_name="refs_profile_{g}")'),
        ("proxy", f'models.ForeignKey("{app}.{proxy.name}", on_delete=models.CASCADE, null=True, related_name="refs_proxy_{g}")'),
        ("parent", 'models.ForeignKey("self", on_delete=models.SET_NULL, null=True, blank=True)'),
        ("tags", f'models.ManyToManyField("{app}.{tag.name}", through="{app}.{through.name}", related_name="refs_{g}")' if False else f'models.ManyToManyField("{app}.{tag.name}", related_name="refs_{g}")'),
    ]))
    base.fields.append(("tags", f'models.ManyToManyField("{app}.{tag.name}", through="{app}.{through.name}", related_name="bases_{g}")'))
    if g > 0:
        prev = models[0]
        ref.fields.append(("prev_base", f'models.ForeignKey("{prev.key()}", on_delete=models.CASCADE, null=True, related_name="+")'))
        add(M(app, f"Link{g}", [("a", f'models.OneToOneField("{app}.{profile.name}", on_delete=models.CASCADE, primary_key=True)'), ("b", f'models.ForeignKey("{other_app}.{ref.name}", on_delete=models.CASCADE)')]))

def write_models():
    for app in apps:
        lines = ["from django.db import models", ""]
        for m in models:
            if m.app != app: continue
            lines.append(f"class {m.name}({m.bases}):")
            for fn, fd in m.fields: lines.append(f"    {fn} = {fd}")
            if m.meta:
                lines.append("    class Meta:")
                for k, v in m.meta.items(): lines.append(f"        {k} = {v if k == 'indexes' else repr(v)}")
            if not m.fields and not m.meta: lines.append("    pass")
            lines.append("")
        open(f"{D}/{app}/models.py", "w").write("\n".join(lines))

def makemigrations(name):
    r = subprocess.run([sys.executable, "mm.py", name], cwd=D, capture_output=True, text=True)
    if r.returncode: print(r.stdout, r.stderr); sys.exit(1)

write_models(); makemigrations("initial")

scalar = ["models.IntegerField(default=0)", "models.TextField(blank=True, default='')", "models.BooleanField(default=False)",
          "models.CharField(max_length=50, blank=True, default='')", "models.DateTimeField(null=True)"]
counter = 0
def rename_model(m, new):
    old_key = m.key(); m.name = new; new_key = m.key()
    for o in models:
        o.fields = [(fn, fd.replace(f'"{old_key}"', f'"{new_key}"')) for fn, fd in o.fields]
        if o.bases == old_key.split(".")[1] and o.app == m.app: o.bases = new
def rename_field(m, i):
    fn, fd = m.fields[i]; m.fields[i] = (fn + "_r", fd)
    if "unique_together" in m.meta:
        m.meta["unique_together"] = [tuple(fn + "_r" if n == fn else n for n in t) for t in m.meta["unique_together"]]
    if "indexes" in m.meta:
        m.meta["indexes"] = m.meta["indexes"].replace(f"['{fn}']", f"['{fn}_r']")
    # ripple: to_field references
    for o in models:
        o.fields = [(f, d.replace(f'to_field="{fn}"', f'to_field="{fn}_r"') if f'"{m.key()}"' in d else d) for f, d in o.fields]

for r in range(a.rounds):
    for m in random.sample(models, k=max(4, len(models) // 5)):
        counter += 1
        op = random.choice(["add", "add", "alter", "remove", "rename_field", "rename_model", "fk", "table", "unique", "index"])
        if op == "add": m.fields.append((f"f{counter}", random.choice(scalar)))
        elif op == "alter":
            for i, (fn, fd) in enumerate(m.fields):
                if fn.startswith("f") and fn[1:].rstrip("_r").isdigit(): m.fields[i] = (fn, random.choice(scalar)); break
        elif op == "remove":
            c = [i for i, (fn, _) in enumerate(m.fields) if fn.startswith("f")]
            if c: m.fields.pop(random.choice(c))
        elif op == "rename_field":
            c = [i for i, (fn, fd) in enumerate(m.fields) if not fn.startswith("owner") and "primary_key" not in fd and "OneToOne" not in fd and "through=" not in fd]
            if c and not m.meta.get("proxy"): rename_field(m, random.choice(c))
        elif op == "rename_model":
            if m.name.startswith(("Tag", "Grand", "Profile")) and not m.name.startswith("Tagging"): rename_model(m, m.name.rstrip("X") + "X" if not m.name.endswith("XX") else m.name)
        elif op == "fk":
            t = random.choice(models)
            if t is not m: m.fields.append((f"fk{counter}", f'models.ForeignKey("{t.key()}", on_delete=models.CASCADE, null=True, related_name="+")'))
        elif op == "table" and not m.meta.get("proxy"):
            m.meta["db_table"] = f"tbl_{m.name.lower()}_{counter}"
        elif op == "unique" and not m.meta.get("proxy"):
            names = [fn for fn, fd in m.fields if "ManyToMany" not in fd][:2]
            if len(names) == 2: m.meta["unique_together"] = [tuple(names)]
        elif op == "index" and not m.meta.get("proxy"):
            names = [fn for fn, fd in m.fields if "ManyToMany" not in fd][:1]
            if names: m.meta["indexes"] = f"[models.Index(fields={names!r}, name='ix_{m.name.lower()}_{counter}')]"
    write_models(); makemigrations(f"round{r}")
    if r % 4 == 3:
        app = random.choice(apps)
        migs = sorted(f for f in os.listdir(f"{D}/{app}/migrations") if f[0].isdigit()); last = migs[-1][:-3]; n = int(last[:4]) + 1
        first = next(m for m in models if m.app == app)
        open(f"{D}/{app}/migrations/{n:04d}_data{r}.py", "w").write(textwrap.dedent(f"""
            from django.db import migrations
            def fwd(apps, schema_editor):
                M = apps.get_model("{app}", "{first.name}")
                # touch reverse accessors / m2m to make sure the rendered graph is sane
                for f in M._meta.get_fields():
                    getattr(M, f.name, None)
                M.objects.filter(pk=-1).count()
            class Migration(migrations.Migration):
                dependencies = [("{app}", "{last}")]
                operations = [migrations.RunPython(fwd, migrations.RunPython.noop)]
        """))

# final round: switch DEFAULT_AUTO_FIELD -> pk type changes on every auto pk (AlterField on referenced pks)
os.environ["AUTO_FIELD"] = "django.db.models.BigAutoField"
open(f"{D}/proj/settings.py", "a").write('\nDEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"\n')
makemigrations("bigauto")
total = sum(len([f for f in os.listdir(f"{D}/{app}/migrations") if f[0].isdigit()]) for app in apps)
print(f"generated {len(models)} models, {total} migrations in {D}")
