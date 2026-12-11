"""Automated AST import-boundary and cycle guard for src/yt_playlist (#2240).

Walks every Python source file (including lazy function/method-level imports and
relative imports) to enforce:
  1. Zero non-migration strongly connected components (import cycles).
  2. Strict package-to-package dependency boundaries across layers.
  3. Zero direct SQLite connection execution/transaction calls in web/.
"""
from __future__ import annotations

import ast
from collections import defaultdict
from pathlib import Path

SRC_ROOT = Path(__file__).resolve().parents[2] / 'src' / 'yt_playlist'

# Allowed cross-package targets for each package (self-imports are always allowed).
# `core.migrations` is tracked separately because historical schema migrations
# intentionally interact with repository helpers.
ALLOWED_DEPENDENCIES: dict[str, frozenset[str]] = {
    'util': frozenset(),
    'core': frozenset({'util'}),
    'core.migrations': frozenset({'core', 'repos', 'util'}),
    'egress': frozenset({'core', 'util'}),
    'integrations': frozenset({'core', 'egress', 'util'}),
    'repos': frozenset({'core', 'util'}),
    'providers': frozenset({'core', 'integrations', 'util'}),
    'enrich': frozenset({'controllers', 'core', 'integrations', 'providers', 'util'}),
    'model_catalog': frozenset({'core', 'rec', 'util'}),
    'controllers': frozenset({
        'core', 'enrich', 'integrations', 'library', 'model_catalog',
        'providers', 'rec', 'repos', 'util',
    }),
    'library': frozenset({
        'composition', 'controllers', 'core', 'integrations',
        'providers', 'rec', 'repos', 'util',
    }),
    'rec': frozenset({
        'composition', 'controllers', 'core', 'egress', 'integrations',
        'library', 'providers', 'repos', 'util',
    }),
    'composition': frozenset({
        'controllers', 'core', 'egress', 'enrich', 'integrations',
        'library', 'model_catalog', 'providers', 'rec', 'repos', 'util',
    }),
    'web': frozenset({
        'composition', 'controllers', 'core', 'egress', 'enrich',
        'integrations', 'library', 'model_catalog', 'providers', 'rec', 'util',
    }),
    'mcp_server': frozenset({'core', 'util'}),
    'macos': frozenset({'__main__', 'composition', 'core', 'util'}),
    '__main__': frozenset({'<root>', 'composition', 'core', 'egress', 'util', 'web'}),
    '<root>': frozenset({'core', 'util'}),
}

_FORBIDDEN_WEB_CONN_ATTRS = frozenset({'execute', 'executemany', 'executescript', 'atomic'})


def _module_name(path: Path) -> str:
    rel = path.relative_to(SRC_ROOT).with_suffix('')
    parts = list(rel.parts)
    if parts[-1] == '__init__':
        parts = parts[:-1]
    return '.'.join(parts) if parts else '<root>'


def _layer_key(module: str) -> str:
    if module == 'core.migrations' or module.startswith('core.migrations.'):
        return 'core.migrations'
    if module == '<root>':
        return '<root>'
    return module.split('.')[0]


def _target_package(module: str) -> str:
    if module == '<root>':
        return '<root>'
    return module.split('.')[0]


def _build_graph():
    modules: dict[str, Path] = {}
    packages: set[str] = set()
    for path in sorted(SRC_ROOT.rglob('*.py')):
        mod = _module_name(path)
        modules[mod] = path
        if path.name == '__init__.py':
            packages.add(mod)

    edges: dict[str, list[tuple[int, str]]] = defaultdict(list)

    for mod, path in modules.items():
        tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
        is_pkg = mod in packages
        pkg_parts = mod.split('.') if (is_pkg and mod != '<root>') else (
            mod.split('.')[:-1] if '.' in mod else []
        )

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    name = alias.name
                    if name == 'yt_playlist':
                        edges[mod].append((node.lineno, '<root>'))
                    elif name.startswith('yt_playlist.'):
                        target = name[len('yt_playlist.'):]
                        if target in modules:
                            edges[mod].append((node.lineno, target))
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0:
                    if not node.module:
                        continue
                    if node.module == 'yt_playlist':
                        base = ''
                    elif node.module.startswith('yt_playlist.'):
                        base = node.module[len('yt_playlist.'):]
                    else:
                        continue
                else:
                    up = node.level - 1
                    prefix = pkg_parts[:len(pkg_parts) - up] if up else list(pkg_parts)
                    base = '.'.join([*prefix, *(node.module.split('.') if node.module else [])])

                resolved_children = False
                for alias in node.names:
                    if alias.name == '*':
                        continue
                    candidate = f'{base}.{alias.name}' if base else alias.name
                    if candidate in modules:
                        edges[mod].append((node.lineno, candidate))
                        resolved_children = True
                if not resolved_children:
                    target = base or '<root>'
                    if target in modules:
                        edges[mod].append((node.lineno, target))

    return modules, edges


def _strongly_connected_components(nodes, adj):
    index = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    components: list[list[str]] = []

    for root in sorted(nodes):
        if root in indices:
            continue
        call_stack: list[tuple[str, list[str], int]] = [(root, sorted(adj.get(root, ())), 0)]
        indices[root] = lowlink[root] = index
        index += 1
        stack.append(root)
        on_stack.add(root)

        while call_stack:
            v, neighbors, pos = call_stack[-1]
            if pos < len(neighbors):
                call_stack[-1] = (v, neighbors, pos + 1)
                w = neighbors[pos]
                if w not in indices:
                    indices[w] = lowlink[w] = index
                    index += 1
                    stack.append(w)
                    on_stack.add(w)
                    call_stack.append((w, sorted(adj.get(w, ())), 0))
                elif w in on_stack:
                    lowlink[v] = min(lowlink[v], indices[w])
            else:
                call_stack.pop()
                if call_stack:
                    parent = call_stack[-1][0]
                    lowlink[parent] = min(lowlink[parent], lowlink[v])
                if lowlink[v] == indices[v]:
                    comp = []
                    while True:
                        w = stack.pop()
                        on_stack.remove(w)
                        comp.append(w)
                        if w == v:
                            break
                    if len(comp) > 1:
                        components.append(sorted(comp))
    return components


def test_zero_non_migration_import_cycles():
    modules, edges = _build_graph()
    runtime_nodes = {m for m in modules if _layer_key(m) != 'core.migrations'}
    adj = {
        m: {target for _, target in edges.get(m, ()) if target in runtime_nodes and target != m}
        for m in runtime_nodes
    }
    sccs = _strongly_connected_components(runtime_nodes, adj)
    assert sccs == [], 'Runtime import cycles detected:\n' + '\n'.join(
        f'  cycle ({len(comp)} modules): {", ".join(comp)}' for comp in sccs
    )


def test_cross_package_import_boundaries():
    modules, edges = _build_graph()
    violations: list[str] = []
    for mod in sorted(modules):
        src_layer = _layer_key(mod)
        assert src_layer in ALLOWED_DEPENDENCIES, f'Unclassified package layer: {src_layer} ({mod})'
        allowed = ALLOWED_DEPENDENCIES[src_layer]
        src_pkg = _target_package(mod)
        for lineno, target in edges.get(mod, ()):
            tgt_pkg = _target_package(target)
            if tgt_pkg == src_pkg:
                continue
            if tgt_pkg not in allowed:
                violations.append(f'  {mod}:{lineno} -> {target} ({src_layer} -> {tgt_pkg} forbidden)')
    assert violations == [], 'Cross-layer import boundary violations:\n' + '\n'.join(violations)


def test_web_layer_executes_no_raw_sql():
    web_root = SRC_ROOT / 'web'
    violations: list[str] = []
    for path in sorted(web_root.rglob('*.py')):
        tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in _FORBIDDEN_WEB_CONN_ATTRS
                    and isinstance(node.func.value, ast.Attribute)
                    and node.func.value.attr == 'conn'):
                rel = path.relative_to(SRC_ROOT.parent)
                violations.append(f'  {rel}:{node.lineno} calls .conn.{node.func.attr}(...)')
    assert violations == [], 'Direct SQLite access in web/ is forbidden:\n' + '\n'.join(violations)
