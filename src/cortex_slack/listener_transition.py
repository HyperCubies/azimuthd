"""Recognize the pure credentials extraction for a still-running legacy listener.

Only needed while a pre-extraction Socket Mode process remains alive. Do not
ignore a changed path just because a listener was healthy before deployment.
"""
import ast
from copy import copy

LISTENER = 'cortex_slack.listener'
OLD = 'cortex.configuration'
NEW = 'cortex.credentials'


def equivalent_extraction(before, after, entries):
    """Return comparison paths, or None to use the conservative normal planner."""
    if set(entries) != {'cortex_input.daemon', LISTENER}:
        return None
    if NEW in before.modules or NEW not in after.modules:
        return None
    old_listener = before.sources.get(LISTENER, b'')
    original = b'from cortex.configuration import credentials\n'
    moved = b'from cortex.credentials import credentials\n'
    if old_listener.count(original) != 1 or old_listener.replace(original, moved) != after.sources.get(LISTENER):
        return None

    # The entire new leaf (including imports and function bodies) must match
    # the original definitions and their two standard-library bindings.
    names = {'credentials', '_strip_outer_quotes'}
    old_tree = ast.parse(before.sources[OLD])
    leaf = [n for n in old_tree.body if
            (isinstance(n, ast.FunctionDef) and n.name in names) or
            ast.unparse(n) in ('from pathlib import Path', 'import json')]
    if len(leaf) != 4 or ast.dump(ast.Module(body=leaf, type_ignores=[])) != ast.dump(ast.parse(after.sources[NEW])):
        return None

    # Recompute the OLD graph with just that proven move. An alternative path
    # into configuration/Store still counts, as do old-only/deleted dependencies.
    normalized = copy(before)
    normalized.modules = {**before.modules, NEW: after.modules[NEW]}
    normalized.sources = {**before.sources, LISTENER: after.sources[LISTENER], NEW: after.sources[NEW]}
    normalized.edges, normalized.resources = {}, {}
    paths = normalized.closure(entries) | after.closure(entries)
    return paths - {before.modules[LISTENER], after.modules[NEW]}
