"""
Generate a demo Django project with many inter-related models and a long
migration history, mimicking a big real-world project.

Usage: python gen_project.py <dir> --apps 8 --models 15 --rounds 30
"""
import argparse, os, random, subprocess, sys, textwrap, shutil

p = argparse.ArgumentParser()
p.add_argument("dir")
p.add_argument("--apps", type=int, default=8)
p.add_argument("--models", type=int, default=15)
p.add_argument("--rounds", type=int, default=30)
p.add_argument("--seed", type=int, default=42)
a = p.parse_args()
random.seed(a.seed)

D = os.path.abspath(a.dir)
if os.path.exists(D):
    shutil.rmtree(D)
os.makedirs(D)
apps = [f"app{i}" for i in range(a.apps)]

os.makedirs(f"{D}/proj")
open(f"{D}/proj/__init__.py", "w").close()
open(f"{D}/proj/settings.py", "w").write(textwrap.dedent(f"""
    import os
    SECRET_KEY = "x"
    DEBUG = True
    INSTALLED_APPS = (["fastmig"] if os.environ.get("FASTMIG") else []) + ["django.contrib.contenttypes", "django.contrib.auth"] + {apps!r}
    if os.environ.get("PG"):
        DATABASES = {{"default": {{"ENGINE": "django.db.backends.postgresql", "NAME": os.environ.get("PG"), "HOST": "localhost"}}}}
    else:
        DATABASES = {{"default": {{"ENGINE": "django.db.backends.sqlite3",
                  "NAME": os.environ.get("DB_NAME", os.path.join(os.path.dirname(__file__), "..", "db.sqlite3"))}}}}
    USE_TZ = True
    DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
"""))
open(f"{D}/manage.py", "w").write(textwrap.dedent("""
    import os, sys
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "proj.settings")
    from django.core.management import execute_from_command_line
    execute_from_command_line(sys.argv)
"""))

# model schema: {app: {Model: [(fieldname, fielddef)]}}
schema = {}
all_models = []
for app in apps:
    os.makedirs(f"{D}/{app}/migrations")
    open(f"{D}/{app}/__init__.py", "w").close()
    open(f"{D}/{app}/migrations/__init__.py", "w").close()
    schema[app] = {}
    for m in range(a.models):
        name = f"{app.capitalize()}Model{m}"
        schema[app][name] = [("name", "models.CharField(max_length=100)"),
                             ("created", "models.DateTimeField(auto_now_add=True)")]
        all_models.append((app, name))

def add_fk(app, model):
    tapp, tmodel = random.choice(all_models)
    if (tapp, tmodel) == (app, model):
        return
    fname = f"rel_{tmodel.lower()}_{len(schema[app][model])}"
    kind = random.choice(["fk", "fk", "fk", "m2m", "o2o"])
    if kind == "fk":
        d = f'models.ForeignKey("{tapp}.{tmodel}", on_delete=models.CASCADE, related_name="+", null=True)'
    elif kind == "m2m":
        d = f'models.ManyToManyField("{tapp}.{tmodel}", related_name="+", blank=True)'
    else:
        d = f'models.OneToOneField("{tapp}.{tmodel}", on_delete=models.CASCADE, related_name="+", null=True)'
    schema[app][model].append((fname, d))

# initial relations: ~2 per model
for app, model in all_models:
    for _ in range(2):
        add_fk(app, model)

def write_models():
    for app in apps:
        lines = ["from django.db import models", ""]
        for model, fields in schema[app].items():
            lines.append(f"class {model}(models.Model):")
            for fn, fd in fields:
                lines.append(f"    {fn} = {fd}")
            lines.append("")
        open(f"{D}/{app}/models.py", "w").write("\n".join(lines))

def makemigrations(name):
    r = subprocess.run([sys.executable, "manage.py", "makemigrations", "--noinput", "-n", name],
                       cwd=D, capture_output=True, text=True)
    if r.returncode:
        print(r.stdout, r.stderr); sys.exit(1)

write_models()
makemigrations("initial")

scalar_defs = [
    "models.IntegerField(default=0)",
    "models.TextField(blank=True, default='')",
    "models.BooleanField(default=False)",
    "models.DecimalField(max_digits=10, decimal_places=2, default=0)",
    "models.CharField(max_length=50, blank=True, default='')",
]
counter = 0
for r in range(a.rounds):
    # each round: touch a random subset of models with add/alter/remove/fk ops
    for app, model in random.sample(all_models, k=max(3, len(all_models) // 6)):
        fields = schema[app][model]
        op = random.choice(["add", "add", "alter", "fk", "remove", "rename"])
        counter += 1
        if op == "add":
            fields.append((f"f{counter}", random.choice(scalar_defs)))
        elif op == "alter":
            # type-compatible alters only (PostgreSQL can't cast text->bool)
            for i, (fn, fd) in enumerate(fields):
                if fn.startswith("f") and fn[1:].isdigit():
                    if fd.startswith("models.IntegerField"):
                        fields[i] = (fn, "models.BigIntegerField(default=0)")
                    elif fd.startswith("models.CharField"):
                        fields[i] = (fn, f"models.CharField(max_length={random.randint(60, 200)}, blank=True, default='')")
                    elif fd.startswith("models.TextField"):
                        fields[i] = (fn, "models.TextField(blank=True, default='', db_index=True)")
                    elif fd.startswith("models.BooleanField"):
                        fields[i] = (fn, "models.BooleanField(default=True)")
                    elif fd.startswith("models.DecimalField"):
                        fields[i] = (fn, "models.DecimalField(max_digits=12, decimal_places=3, default=0)")
                    break
        elif op == "fk":
            add_fk(app, model)
        elif op == "remove":
            cands = [i for i, (fn, _) in enumerate(fields) if fn.startswith("f")]
            if cands: fields.pop(random.choice(cands))
        elif op == "rename":
            cands = [i for i, (fn, _) in enumerate(fields) if fn.startswith("f")]
            if cands:
                i = random.choice(cands); fields[i] = (fields[i][0] + "x", fields[i][1])
    # occasionally add a RunPython data migration to some app
    write_models()
    makemigrations(f"round{r}")
    if r % 5 == 4:
        app = random.choice(apps)
        migs = sorted(f for f in os.listdir(f"{D}/{app}/migrations") if f[0].isdigit())
        last = migs[-1][:-3]
        n = int(last[:4]) + 1
        open(f"{D}/{app}/migrations/{n:04d}_data{r}.py", "w").write(textwrap.dedent(f"""
            from django.db import migrations
            def fwd(apps, schema_editor):
                M = apps.get_model("{app}", "{list(schema[app])[0]}")
                M.objects.filter(name="__never__").update(name="x")
            class Migration(migrations.Migration):
                dependencies = [("{app}", "{last}")]
                operations = [migrations.RunPython(fwd, migrations.RunPython.noop)]
        """))

total = sum(len([f for f in os.listdir(f"{D}/{app}/migrations") if f[0].isdigit()]) for app in apps)
print(f"generated {len(all_models)} models, {total} migrations in {D}")
