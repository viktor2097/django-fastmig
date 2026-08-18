"""
Relation graph over Django migration model states.

Nodes are (app_label, model_name) keys.  Directed edges:
  * rel     : A -> B  when A has a forward relational field (FK/O2O/M2M or an
              explicit `through`) that points at B.
  * typedep : subset of rel; A's referencing *column type* depends on a
              relational field of B (B's pk is itself an FK/O2O, MTI/proxy pk,
              or A's to_field targets a relational field), so a type change on
              B can change A's own column type.
  * base    : A -> B  when A inherits from / proxies B.

plan_reload(changed, strong, extra) computes which rendered classes must be
rebuilt ("render") and which merely need their forward pointers re-linked
("patch") after the model states in `changed` were mutated:

  weak reload (strong=False): the change cannot alter how anyone references
  us (forward field added/removed, brand-new model, plain scalar change).
  render = changed + transitive subclasses.

  strong reload: a referenced field / pk / relation may have changed and
  schema editors compare *old* vs *new* referencing fields, so direct
  predecessors must be distinct new classes too.  render additionally
  includes direct predecessors of every strong node; strength propagates
  through typedep and base edges (their own column types may change).

  extra: additional models to re-render weakly (targets of added/removed/
  altered relational fields).

  patch = predecessors(render) - render.
"""
from collections import deque


def _norm(k):
    return (k[0], k[1].lower())


class RelationGraph:
    __slots__ = ("rel_out", "rel_in", "typedep_out", "typedep_in", "base_out", "base_in", "nodes")

    def __init__(self):
        self.rel_out = {}
        self.rel_in = {}
        self.typedep_out = {}
        self.typedep_in = {}
        self.base_out = {}
        self.base_in = {}
        self.nodes = set()

    def _drop_out_edges(self, key):
        for out, inn in ((self.rel_out, self.rel_in), (self.typedep_out, self.typedep_in),
                         (self.base_out, self.base_in)):
            targets = out.pop(key, None)
            if targets:
                for t in targets:
                    s = inn.get(t)
                    if s is not None:
                        s.discard(key)

    def set_model(self, key, targets, typedep_targets, bases):
        key = _norm(key)
        self._drop_out_edges(key)
        self.nodes.add(key)
        for lst, out, inn in ((targets, self.rel_out, self.rel_in),
                              (typedep_targets, self.typedep_out, self.typedep_in),
                              (bases, self.base_out, self.base_in)):
            s = set()
            for t in lst:
                t = _norm(t)
                inn.setdefault(t, set()).add(key)
                s.add(t)
            out[key] = s

    def remove_model(self, key):
        key = _norm(key)
        self._drop_out_edges(key)
        self.nodes.discard(key)

    def __contains__(self, key):
        return _norm(key) in self.nodes

    def __len__(self):
        return len(self.nodes)

    def predecessors(self, key):
        return sorted(self.rel_in.get(_norm(key), ()))

    def successors(self, key):
        return sorted(self.rel_out.get(_norm(key), ()))

    def descendants(self, key):
        key = _norm(key)
        seen = set()
        q = deque([key])
        while q:
            k = q.popleft()
            for c in self.base_in.get(k, ()):
                if c not in seen:
                    seen.add(c)
                    q.append(c)
        seen.discard(key)
        return sorted(seen)

    def component(self, key):
        seen = set()
        q = deque([_norm(key)])
        maps = (self.rel_out, self.rel_in, self.base_out, self.base_in)
        while q:
            k = q.popleft()
            if k in seen:
                continue
            seen.add(k)
            for m in maps:
                for n in m.get(k, ()):
                    if n not in seen:
                        q.append(n)
        return sorted(seen)

    def plan_reload(self, changed, strong, extra=()):
        render = set()
        strong_set = set()
        q = deque()
        for c in changed:
            c = _norm(c)
            render.add(c)
            if strong:
                strong_set.add(c)
            q.append(c)
        for e in extra:
            e = _norm(e)
            if e not in render:
                render.add(e)
                q.append(e)
        base_in, rel_in, typedep_in = self.base_in, self.rel_in, self.typedep_in
        while q:
            k = q.popleft()
            k_strong = k in strong_set
            for c in base_in.get(k, ()):
                newly = c not in render
                render.add(c)
                upgraded = k_strong and c not in strong_set
                if upgraded:
                    strong_set.add(c)
                if newly or upgraded:
                    q.append(c)
            if k_strong:
                td = typedep_in.get(k, ())
                for p in rel_in.get(k, ()):
                    newly = p not in render
                    render.add(p)
                    upgraded = p in td and p not in strong_set
                    if upgraded:
                        strong_set.add(p)
                    if newly or upgraded:
                        q.append(p)
        patch = set()
        for k in render:
            for p in rel_in.get(k, ()):
                if p not in render:
                    patch.add(p)
        return sorted(render), sorted(patch)

    def clone_graph(self):
        g = RelationGraph.__new__(RelationGraph)
        g.rel_out = {k: set(v) for k, v in self.rel_out.items()}
        g.rel_in = {k: set(v) for k, v in self.rel_in.items()}
        g.typedep_out = {k: set(v) for k, v in self.typedep_out.items()}
        g.typedep_in = {k: set(v) for k, v in self.typedep_in.items()}
        g.base_out = {k: set(v) for k, v in self.base_out.items()}
        g.base_in = {k: set(v) for k, v in self.base_in.items()}
        g.nodes = set(self.nodes)
        return g

    def __repr__(self):
        return "<RelationGraph nodes=%d rel_edges=%d>" % (len(self.nodes), sum(map(len, self.rel_out.values())))
