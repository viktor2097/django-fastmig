"""Run Django's own test suite with fastmig installed.

usage: DJANGO_SRC=/path/to/django-checkout python run_django_tests.py [--settings test_sqlite] migrations schema ...

Needs a checkout of Django's source (the tests are not in the wheel):
    git clone --depth 1 --branch 6.0.1 https://github.com/django/django.git
and that checkout installed into the venv (`pip install -e /path/to/django`).
"""
import os, sys, runpy
src = os.environ.get("DJANGO_SRC") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "django-src")
sys.path.insert(0, os.path.join(src, "tests"))
os.chdir(os.path.join(src, "tests"))
if not os.environ.get("FASTMIG_DISABLE"):
    import fastmig
    fastmig.install()
    print("fastmig installed:", fastmig.installed(), file=sys.stderr)
sys.argv = ["runtests.py", "--parallel", "1", *sys.argv[1:]]
runpy.run_path("runtests.py", run_name="__main__")
