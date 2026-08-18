"""
fastmig -- faster Django migration state rendering.

Django re-renders ("fakes") model classes every time a migration operation
mutates the project state.  Stock Django re-renders the *whole connected
component* of related models for most relational changes, which is O(models)
per operation and dominates `migrate` on large projects.

fastmig replaces that with a relation graph over the lean ModelState objects
and re-renders only:

  * the mutated model(s),
  * models that inherit from them (their ``__bases__`` must change),
  * for changes that can alter a target column type / referenced field
    ("strong" reloads), the direct predecessors whose FK columns depend on it,

Every other model that merely *points at* a re-rendered class keeps its class
object; its forward relational fields are re-linked to the new class through
Django's own ``do_related_class`` machinery (the same code path that lazy
relation resolution uses).

Usage:  add ``"fastmig"`` to INSTALLED_APPS, or call ``fastmig.install()``
before running migrations.  ``FASTMIG_DISABLE=1`` turns it off.
"""
from __future__ import annotations

import os
from functools import cached_property as _fcached

from ._graph import RelationGraph

__all__ = ["install", "uninstall", "RelationGraph", "installed", "stats", "__version__"]
__version__ = "0.1.0"

_installed = False
_originals: dict = {}

#: counters, handy for benchmarks / diagnostics
stats = {"reloads": 0, "rendered": 0, "patched": 0, "patched_fields": 0, "strong": 0}


def installed() -> bool:
    return _installed


# --------------------------------------------------------------------------- #
# Graph construction from ModelState
# --------------------------------------------------------------------------- #
def _model_key(ref, app_label):
    """Normalise a 'app.Model' / 'Model' / model-class reference to a key."""
    if isinstance(ref, str):
        if ref == "self":
            return None
        app, _, name = ref.rpartition(".")
        return (app or app_label, name.lower())
    meta = getattr(ref, "_meta", None)
    if meta is None:
        return None
    return (meta.app_label, meta.model_name)


def _state_pk_is_relational(model_state):
    """Does the primary key column type of this model depend on another model?"""
    for f in model_state.fields.values():
        if getattr(f, "primary_key", False):
            return bool(getattr(f, "is_relation", False) and f.remote_field is not None)
    # Implicit pk: MTI child gets a parent_ptr O2O; a proxy shares its
    # concrete parent's pk.  Both depend on the base -> treat as relational.
    from django.db import models as dj_models

    for base in model_state.bases:
        if base is dj_models.Model or base is object:
            continue
        if isinstance(base, str) or (
            isinstance(base, type) and issubclass(base, dj_models.Model)
            and not base._meta.abstract
        ):
            return True
    return False


def _edges_of(state, model_state):
    """Return (rels, bases) for a ModelState.

    rels  : list of ((app, model), type_dependent) for every forward relation
            (FK/O2O/M2M target and explicit `through`).  ``type_dependent`` is
            True when the referencing column's DB type depends on the target's
            *relational* field (pk that is itself an FK, or to_field pointing at
            a relational field) -- i.e. a type change on the target can change
            our own column type.
    bases : list of (app, model) parent/proxied models.
    """
    app_label = model_state.app_label
    rels = []
    for f in model_state.fields.values():
        if not getattr(f, "is_relation", False) or f.remote_field is None:
            continue
        rf = f.remote_field
        tkey = _model_key(rf.model, app_label)
        if tkey is not None:
            typedep = False
            target = state.models.get(tkey)
            if target is not None:
                to_field = getattr(rf, "field_name", None)
                to_fields = getattr(f, "to_fields", None)
                if to_field is None and to_fields:
                    to_field = to_fields[0] if len(to_fields) == 1 else None
                if to_field is None:
                    typedep = _state_pk_is_relational(target)
                else:
                    tf = target.fields.get(to_field)
                    typedep = bool(
                        tf is not None and getattr(tf, "is_relation", False)
                        and tf.remote_field is not None
                    )
            rels.append((tkey, typedep))
        through = getattr(rf, "through", None)
        if through is not None:
            thkey = _model_key(through, app_label)
            if thkey is not None:
                rels.append((thkey, False))
    bases = []
    for base in model_state.bases:
        bkey = _model_key(base, app_label)
        if bkey is not None:
            bases.append(bkey)
    return rels, bases


def _graph(state) -> RelationGraph:
    g = state.__dict__.get("_fastmig_graph")
    if g is None:
        g = RelationGraph()
        for key, ms in state.models.items():
            rels, bases = _edges_of(state, ms)
            g.set_model(key, [t for t, _ in rels], [t for t, d in rels if d], bases)
        state.__dict__["_fastmig_graph"] = g
    return g


# --------------------------------------------------------------------------- #
# Re-linking rendered classes
# --------------------------------------------------------------------------- #
_cached_names: dict = {}


def _cached_property_names(cls):
    names = _cached_names.get(cls)
    if names is None:
        names = []
        for c in cls.__mro__:
            for name, attr in vars(c).items():
                if isinstance(attr, _fcached) or type(attr).__name__ == "cached_property":
                    names.append(name)
        _cached_names[cls] = names = tuple(set(names))
    return names


def _clear_cached(obj):
    """Drop every cached_property value stored on ``obj``."""
    d = obj.__dict__
    for name in _cached_property_names(type(obj)):
        d.pop(name, None)


_M2M_CACHES = (
    "_m2m_column_cache", "_m2m_reverse_column_cache", "_m2m_name_cache",
    "_m2m_reverse_name_cache", "_m2m_remote_field_cache",
    "_m2m_reverse_remote_field_cache",
)


def _registered(apps, key):
    try:
        return apps.all_models[key[0]][key[1]]
    except KeyError:
        return None


def _relinkable(field):
    """Only fields using Django's standard relation wiring can be re-linked
    in place; anything else (e.g. taggit's TaggableManager, which has its own
    lazy resolution side effects) forces a real re-render of its model."""
    return hasattr(field, "contribute_to_related_class") and hasattr(field, "do_related_class")


def _relink_model(apps, model, state_fields, seen):
    """
    Re-point every forward relational field of the rendered class ``model``
    whose ``remote_field.model`` / ``through`` is a stale (unregistered) class
    or an unresolved string to the class currently registered under that
    label, then re-run Django's ``do_related_class`` so descriptors and
    attributes on the new target are set up exactly as a fresh render would.

    Returns the number of fields re-linked.
    """
    if model in seen:
        return 0
    seen.add(model)
    from django.db.models.fields.reverse_related import ManyToOneRel

    n = 0
    opts = model._meta
    fields = [*opts.local_fields, *opts.local_many_to_many, *opts.private_fields]
    for f in fields:
        if not f.is_relation or f.remote_field is None:
            continue
        rel = f.remote_field
        target = rel.model
        tkey = _model_key(target, opts.app_label)
        if tkey is not None:
            cur = _registered(apps, tkey)
            if cur is not None and cur is not target:
                if not _relinkable(f):  # pragma: no cover - planner re-renders these
                    raise RuntimeError(f"fastmig: cannot re-link {f!r}")
                _clear_cached(f)
                _clear_cached(rel)
                for a in _M2M_CACHES:
                    f.__dict__.pop(a, None)
                rel.model = cur
                if isinstance(rel, ManyToOneRel):
                    sf = state_fields.get(f.name) if state_fields else None
                    wanted = getattr(getattr(sf, "remote_field", None), "field_name", None)
                    rel.field_name = wanted or cur._meta.pk.name
                f.do_related_class(cur, model)
                n += 1
        through = getattr(rel, "through", None)
        if through is not None:
            thkey = _model_key(through, opts.app_label)
            if thkey is not None:
                cur = _registered(apps, thkey)
                if cur is not None and cur is not through:
                    for a in _M2M_CACHES:
                        f.__dict__.pop(a, None)
                    rel.through = cur
                    if getattr(f, "through", None) is through:
                        f.through = cur
                    n += 1
                    through = cur
            if not isinstance(through, str):
                # auto-created (or explicit) through tables hold FKs to both
                # ends: relink them too.
                n += _relink_model(apps, through, None, seen)
    return n


def _auto_through_keys(model):
    """Registry keys of the auto-created M2M through classes owned by ``model``.
    They die with the class that declared them; a re-render creates fresh
    ones under the same names.  Stock Django drops them incidentally through
    its reverse-relation traversal; we do it explicitly."""
    keys = []
    for f in model._meta.local_many_to_many:
        through = getattr(f.remote_field, "through", None)
        if through is not None and not isinstance(through, str) and through._meta.auto_created:
            keys.append((through._meta.app_label, through._meta.model_name))
    return keys


def _unregister_with_throughs(apps, key):
    old = _registered(apps, key)
    if old is not None:
        for tkey in _auto_through_keys(old):
            apps.unregister_model(*tkey)
    apps.unregister_model(*key)


def _warm(model):
    """Populate _meta caches the way stock Django's reload path incidentally
    does before a class gets replaced -- schema editors compare the *old*
    class's reverse relations against the new one (e.g. RenameModel,
    AlterField on a referenced pk)."""
    opts = model._meta
    try:
        opts.get_fields(include_parents=True, include_hidden=True)
        opts.related_objects
        opts.fields_map
    except Exception:  # pragma: no cover - never fatal
        pass


def _field_state_differs(rendered, state_field):
    """True when a predecessor's *state* field was edited in place in a way a
    pointer re-link cannot reproduce.  ProjectState only ever does that for
    reference bookkeeping (rename_field fixes to_fields/from_fields/field_names
    of referencing fields; rename_model swaps the target, which is handled by
    re-linking), so compare exactly those, plus the field class."""
    if type(rendered) is not type(state_field):
        return True
    for attr in ("from_fields", "field_names"):
        if getattr(rendered, attr, None) != getattr(state_field, attr, None):
            return True
    r_to = getattr(rendered, "to_fields", None)
    s_to = getattr(state_field, "to_fields", None)
    if r_to != s_to and not (r_to and s_to and len(r_to) == len(s_to) == 1
                             and (r_to[0] is None or s_to[0] is None)):
        return True
    return False


# --------------------------------------------------------------------------- #
# The reload itself
# --------------------------------------------------------------------------- #
def _fast_reload(state, keys, strong, extra=()):
    """
    keys   : mutated model states (always re-rendered, + subclasses)
    strong : a referenced field / relation may have changed -> direct
             predecessors are re-rendered as well (see RelationGraph)
    extra  : targets of relational fields that were added/removed/altered.
             They are re-rendered too (weakly) so that the *from_state* class
             keeps its pre-change reverse relations, as stock Django
             guarantees (#24225 / #24573).
    """
    if "apps" not in state.__dict__:  # nothing rendered yet -> nothing to do
        return
    apps = state.apps
    graph = _graph(state)
    keys = [(a, n.lower()) for a, n in keys]
    for key in keys:
        ms = state.models.get(key)
        if ms is None:
            graph.remove_model(key)
        else:
            rels, bases = _edges_of(state, ms)
            graph.set_model(key, [t for t, _ in rels], [t for t, d in rels if d], bases)

    extra = [(a, n.lower()) for a, n in extra if (a, n.lower()) in state.models]

    # Plan; a predecessor whose *state* field was edited in place (e.g.
    # to_fields fixed by rename_field) needs a real re-render, not a pointer
    # fix -> promote it and re-plan (its subclasses / predecessors follow).
    promoted = []
    while True:
        render, patch = graph.plan_reload(keys, strong, extra + promoted)
        render = set(render)
        real_patch = []
        newly = []
        for pkey in patch:
            pms = state.models.get(pkey)
            pmodel = _registered(apps, pkey)
            if pms is None or pmodel is None:
                real_patch.append(pkey)
                continue
            rerender = False
            for f in [*pmodel._meta.local_fields, *pmodel._meta.local_many_to_many, *pmodel._meta.private_fields]:
                if not f.is_relation or f.remote_field is None:
                    continue
                fkey = _model_key(f.remote_field.model, pkey[0])
                thkey = _model_key(getattr(f.remote_field, "through", None), pkey[0])
                if fkey in render or thkey in render:
                    sf = pms.fields.get(f.name)
                    if sf is None or not _relinkable(f) or _field_state_differs(f, sf):
                        rerender = True
                        break
            if rerender:
                newly.append(pkey)
            else:
                real_patch.append(pkey)
        if not newly:
            break
        promoted += newly

    # Rendering is always partial now -> RunPython / post_migrate must get a
    # fresh full render (same contract as Django's delayed reloads).
    state.is_delayed = True

    # 1. Warm caches on the classes about to be replaced.  Only strong reloads
    #    (referenced field / relation changed) make schema editors compare the
    #    old class's reverse relations with the new one.
    if strong or extra:
        for key in render:
            old = _registered(apps, key)
            if old is not None:
                _warm(old)

    # 2. Unregister + render (mirrors ProjectState._reload).
    with apps.bulk_update():
        for key in sorted(render):
            _unregister_with_throughs(apps, key)
    states_to_render = [
        ms for ms in apps.real_models if (ms.app_label, ms.name_lower) in render
    ]
    for key in sorted(render):  # deterministic registration order
        ms = state.models.get(key)
        if ms is not None:
            states_to_render.append(ms)
    apps.render_multiple(states_to_render)

    # 3. Re-link predecessors to the freshly rendered classes.
    n_fields = 0
    if real_patch:
        seen = set()
        with apps.bulk_update():
            for pkey in real_patch:
                pmodel = _registered(apps, pkey)
                if pmodel is None:
                    continue
                pms = state.models.get(pkey)
                n_fields += _relink_model(apps, pmodel, pms.fields if pms else None, seen)

    stats["reloads"] += 1
    stats["rendered"] += len(states_to_render)
    stats["patched"] += len(real_patch)
    stats["patched_fields"] += n_fields
    stats["strong"] += bool(strong)


# --------------------------------------------------------------------------- #
# Monkey patches
# --------------------------------------------------------------------------- #
def _hint(state):
    """Hints are set by the patched mutation methods right before they call
    reload_model(); they describe *what* changed better than `delay` does.
    {"mode": "forward"|"pk"|None, "extra": [target keys]}"""
    return state.__dict__.pop("_fastmig_hint", None) or {}


def _field_targets(field, app_label):
    out = []
    if field is not None and getattr(field, "is_relation", False) and field.remote_field is not None:
        k = _model_key(field.remote_field.model, app_label)
        if k is not None:
            out.append(k)
        through = getattr(field.remote_field, "through", None)
        if through is not None:
            k = _model_key(through, app_label)
            if k is not None:
                out.append(k)
    return out


def _strong_from(delay, hint):
    mode = hint.get("mode")
    if mode == "pk":
        return True
    if mode == "forward":
        return False
    return not delay


def _reload_model(self, app_label, model_name, delay=False):
    hint = _hint(self)
    _fast_reload(self, [(app_label, model_name)], _strong_from(delay, hint), hint.get("extra", ()))


def _reload_models(self, models, delay=True):
    hint = _hint(self)
    _fast_reload(self, list(models), _strong_from(delay, hint), hint.get("extra", ()))


def _add_field(self, app_label, model_name, name, field, preserve_default):
    # Adding a *forward* relation changes nothing about how other models
    # point at us -> predecessors only need re-linking.  The new target is
    # re-rendered so from_state keeps its pre-change reverse relations.
    self.__dict__["_fastmig_hint"] = {
        "mode": "pk" if getattr(field, "primary_key", False) else "forward",
        "extra": _field_targets(field, app_label),
    }
    return _originals["add_field"](self, app_label, model_name, name, field, preserve_default)


def _remove_field(self, app_label, model_name, name):
    ms = self.models[(app_label, model_name)]
    f = ms.fields.get(name)
    self.__dict__["_fastmig_hint"] = {
        "mode": "pk" if getattr(f, "primary_key", False) else "forward",
        "extra": _field_targets(f, app_label),
    }
    return _originals["remove_field"](self, app_label, model_name, name)


def _alter_field(self, app_label, model_name, name, field, preserve_default):
    ms = self.models[(app_label, model_name)]
    old = ms.fields.get(name)
    self.__dict__["_fastmig_hint"] = {
        "mode": "pk" if getattr(field, "primary_key", False) or getattr(old, "primary_key", False) else None,
        "extra": _field_targets(old, app_label) + _field_targets(field, app_label),
    }
    return _originals["alter_field"](self, app_label, model_name, name, field, preserve_default)


def _add_model(self, model_state):
    # Brand-new model: there is no "old" class anyone can compare against.
    extra = []
    for f in model_state.fields.values():
        extra += _field_targets(f, model_state.app_label)
    self.__dict__["_fastmig_hint"] = {"mode": "forward", "extra": extra}
    return _originals["add_model"](self, model_state)


def _rename_model(self, app_label, old_name, new_name):
    # RenameModel.database_forwards() walks ``old_model._meta.related_objects``
    # on the *from_state* class.  Stock Django gets a pre-rename snapshot of
    # those relations only because its reload of the referencing models also
    # happens to unregister/re-render the target, freezing the original class's
    # ``_relation_tree`` before ``clear_cache`` runs.  Reproduce that
    # explicitly: warm the old class and take it out of the registry first.
    if "apps" in self.__dict__:
        apps = self.apps
        old = _registered(apps, (app_label, old_name.lower()))
        if old is not None:
            _warm(old)
            with apps.bulk_update():
                _unregister_with_throughs(apps, (app_label, old_name.lower()))
    return _originals["rename_model"](self, app_label, old_name, new_name)


def _remove_model(self, app_label, model_name):
    if "_fastmig_graph" in self.__dict__:
        self.__dict__["_fastmig_graph"].remove_model((app_label, model_name))
    if "apps" in self.__dict__:
        # Stock Django leaves the deleted model's auto-created through classes
        # in the registry; drop them so no stale reverse relation survives.
        old = _registered(self.apps, (app_label, model_name.lower()))
        if old is not None:
            for tkey in _auto_through_keys(old):
                self.apps.unregister_model(*tkey)
    return _originals["remove_model"](self, app_label, model_name)


def _modelstate_clone(self):
    """ModelState.clone() without re-running __init__'s sanity checks (the
    source state already passed them); otherwise identical."""
    from django.db import models as dj_models

    new = object.__new__(self.__class__)
    new.app_label = self.app_label
    new.name = self.name
    new.fields = dict(self.fields)
    new.options = dict(self.options)
    new.options.setdefault("indexes", [])
    new.options.setdefault("constraints", [])
    new.bases = self.bases or (dj_models.Model,)
    new.managers = list(self.managers) or []
    return new


def _stateapps_clone(self):
    """StateApps.clone() with a plain two-level dict copy instead of
    copy.deepcopy (model classes are atomic for deepcopy anyway)."""
    from django.db.migrations.state import AppConfigStub, StateApps

    clone = StateApps([], {})
    clone.all_models = type(self.all_models)(
        self.all_models.default_factory,
        {app: dict(models) for app, models in self.all_models.items()},
    )
    for app_label in self.app_configs:
        app_config = AppConfigStub(app_label)
        app_config.apps = clone
        app_config.import_models()
        clone.app_configs[app_label] = app_config
    clone.real_models = self.real_models
    return clone


def _clone(self):
    new = _originals["clone"](self)
    g = self.__dict__.get("_fastmig_graph")
    if g is not None and "apps" in new.__dict__:
        new.__dict__["_fastmig_graph"] = g.clone_graph()
    return new


def install():
    """Patch django.db.migrations.state.ProjectState in place."""
    global _installed
    if _installed or os.environ.get("FASTMIG_DISABLE"):
        return
    from django.db.migrations.state import ModelState, ProjectState, StateApps

    for name in ("reload_model", "reload_models", "add_field", "remove_field",
                 "alter_field", "add_model", "remove_model", "rename_model", "clone"):
        _originals[name] = getattr(ProjectState, name)
    _originals["ModelState.clone"] = ModelState.clone
    _originals["StateApps.clone"] = StateApps.clone
    ModelState.clone = _modelstate_clone
    StateApps.clone = _stateapps_clone
    ProjectState.reload_model = _reload_model
    ProjectState.reload_models = _reload_models
    ProjectState.add_field = _add_field
    ProjectState.remove_field = _remove_field
    ProjectState.alter_field = _alter_field
    ProjectState.add_model = _add_model
    ProjectState.remove_model = _remove_model
    ProjectState.rename_model = _rename_model
    ProjectState.clone = _clone
    _installed = True


def uninstall():
    global _installed
    if not _installed:
        return
    from django.db.migrations.state import ModelState, ProjectState, StateApps

    ModelState.clone = _originals.pop("ModelState.clone")
    StateApps.clone = _originals.pop("StateApps.clone")
    for name, fn in _originals.items():
        setattr(ProjectState, name, fn)
    _originals.clear()
    _installed = False

