#!/usr/bin/env python3
"""Audit a release tree without loading its adapters or any host configuration."""
import argparse
import ast
import base64
import csv
from fnmatch import fnmatch
import hashlib
import io
import stat
import tarfile
import tomllib
import json
from pathlib import Path
import re
import subprocess
import sys
from zipfile import ZipFile

import yaml

ROOT = Path(__file__).resolve().parents[1]
ADAPTERS = {'cortex_slack', 'cortex_qq'}
CORE = {'azimuthd_tools', 'cortex', 'cortex_harness', 'cortex_input', 'cortex_router'}
PUBLIC_TREES = ('src', 'packages', 'deploy', 'docs', 'examples', '.github')
PUBLIC_TESTS = (
    'test_claude_harness.py',
    'test_onboarding_and_mock.py',
    'test_update.py',
    'test_qq_local_gateway.py',
    'test_installed_service.py',
    'test_calibration.py',
    'test_self_help.py',
    'test_task_mcp_startup.py',
    'test_public_snapshot.py',
    'test_render_runtime_and_plugin.py',
    'test_policy_packs.py',
    'test_events_sdk.py',
    'test_plugins_sdk.py',
    'test_example_plugins.py',
    'test_bundled_cli_and_presets.py',
    'test_dreaming_engine.py',
    'test_release_audit.py',
    'test_routes_v3.py',
    'test_release_security_boundaries.py',
    'test_platform_registry.py',
    'test_slack_listener_boundary.py',
)
PUBLIC_FILES = (
    'bin/azimuth-claude-smoke',
    '.gitignore',
    '.dockerignore',
    'pyproject.toml',
    'LICENSE',
    'README.md',
    'README.zh.md',
    'llms.txt',
    'CONTRIBUTING.md',
    'SECURITY.md',
    'Dockerfile',
    'docker-compose.yml',
    'scripts/release_audit.py',
    'scripts/verify_publish_artifacts.py',
    'scripts/smoke_update.py',
    'scripts/smoke_qq_wheel.py',
    'tests/cortex/fixtures/scope_app_server.py',
    'bin/cortex-task-mcp.py',
    'scripts/export_public_snapshot.py',
    'tests/cortex/conftest.py',
    *(f'tests/cortex/{name}' for name in PUBLIC_TESTS),
)
_DIST_INFO = re.compile(r'azimuthd-[A-Za-z0-9_.+-]+\.dist-info')
# Generic checks remain usable in the public tree. The private deployment
# vocabulary is loaded at the source, and never belongs in the snapshot.
_site_pattern = ROOT / "scripts/release-private-pattern.txt"
_PLACEHOLDER_AUTHOR = r"release@example\.invalid"
_generic = r"/home/[A-Za-z0-9_.-]+/|(?<![A-Z0-9])[TCU]0C[A-Z0-9]{8}(?![A-Z0-9])"
_site = _site_pattern.read_text(encoding="utf-8").strip() if _site_pattern.is_file() else ""
PRIVATE = re.compile("|".join(filter(None, (_generic, _PLACEHOLDER_AUTHOR, _site))), re.I)


def public_path(path):
    if path.as_posix() == 'src/cortex/site_defaults.py':
        return False
    return (path.as_posix() in PUBLIC_FILES or
            (len(path.parts) > 1 and path.parts[0] in PUBLIC_TREES
             and not set(path.parts) & {'.git', '__pycache__', '.pytest_cache', 'node_modules'}))


def privacy_findings(rel, data):
    file = rel.as_posix()
    # The official example shares a name with a deployment label. Only its
    # own files, public guide links and fixture may use the plain name.
    review_example = "independent-" "review"
    portable = re.sub(r"^azimuthd-[^/]+/", "", file)
    official_example = portable in {
        "docs/writing-plugins.md", "docs/writing-plugins.zh.md",
        "examples/plugins/README.md", "tests/cortex/test_example_plugins.py",
    } or portable.startswith(f"examples/plugins/{review_example}/")

    def private(value):
        return any(not official_example or match.group().lower() != review_example
                   for match in PRIVATE.finditer(value))

    issues = [dict(kind="privacy", file=file, line=0)] if private(file) else []
    issues.extend(dict(kind="privacy", file=file, line=n)
                  for n, line in enumerate(data.decode("utf-8", "replace").splitlines(), 1)
                  if private(line))
    return issues


def workflow_yaml_findings(rel, data):
    try:
        workflow = yaml.safe_load(data)
    except (yaml.YAMLError, ValueError) as exc:
        mark = getattr(exc, 'problem_mark', None)
        return [dict(kind='workflow_yaml_syntax', file=rel.as_posix(),
                     line=mark.line + 1 if mark is not None else 0)]
    if not isinstance(workflow, dict):
        return [dict(kind='workflow_yaml_not_mapping', file=rel.as_posix(), line=0)]
    return []


def audit(root, scope='all', exclude_qq=False):
    findings = []
    trees = PUBLIC_TREES if scope == 'all' else ('src',)
    for tree in trees:
        tree_root = root / tree
        if tree_root.is_symlink():
            findings.append(dict(kind='non_regular', file=tree, line=0))
            continue
        if not tree_root.is_dir():
            continue
        for file in sorted(tree_root.rglob('*')):
            rel = file.relative_to(root)
            if not public_path(rel):
                continue
            if file.is_symlink():
                findings.append(dict(kind='non_regular', file=str(rel), line=0))
                continue
            if not file.is_file():
                continue
            pkg = rel.parts[1] if tree == 'src' else None
            if scope == 'core' and pkg not in CORE or scope in ('slack','qq') and pkg != 'cortex_'+scope:
                continue
            data = file.read_bytes()
            if not (exclude_qq and pkg == 'cortex_qq'):
                findings.extend(privacy_findings(rel, data))
            if rel.parent == Path('.github/workflows') and rel.suffix in {'.yml', '.yaml'}:
                findings.extend(workflow_yaml_findings(rel, data))
            if file.suffix != '.py' or pkg not in CORE | ADAPTERS:
                continue
            try:
                syntax = ast.parse(data, filename=str(rel))
            except SyntaxError as exc:
                findings.append(dict(kind='syntax', file=str(rel), line=exc.lineno))
                continue
            for node in ast.walk(syntax):
                if isinstance(node, ast.ImportFrom) and not node.level:
                    names = [node.module]
                elif isinstance(node, ast.Import):
                    names = [n.name for n in node.names]
                else:
                    continue
                for name in names:
                    target = name.partition('.')[0]
                    if target in ADAPTERS and target != pkg:
                        findings.append(dict(kind='import', file=str(rel), line=node.lineno, target=name))
    if scope == "all":
        seen = set()
        for rel_str in PUBLIC_FILES:
            file = root / rel_str
            if any(parent.is_symlink() for parent in (file, *file.parents) if parent.is_relative_to(root) and parent != root):
                findings.append(dict(kind='non_regular', file=rel_str, line=0))
            elif file.is_file():
                seen.add(rel_str)
                findings.extend(privacy_findings(Path(rel_str), file.read_bytes()))
        for file in sorted(root.glob("README*.md")):
            rel = file.relative_to(root)
            if rel.as_posix() in seen or rel.as_posix() in PUBLIC_FILES:
                continue
            if file.is_symlink():
                findings.append(dict(kind='non_regular', file=str(rel), line=0))
            elif file.is_file():
                findings.extend(privacy_findings(rel, file.read_bytes()))
    return findings


def archive_members(path, kind):
    files, issues, names = {}, [], set()

    def allowed(name, regular, directory):
        raw = name.rstrip('/') if directory else name
        parts = raw.split('/')
        if (not raw or any(part in {'', '.', '..'} for part in parts) or '\\' in raw
                or any(ord(char) < 32 for char in raw) or ':' in parts[0]):
            issues.append({'kind': f'{kind}_unsafe_entry', 'file': name})
            return False
        if raw in names:
            issues.append({'kind': f'{kind}_duplicate_entry', 'file': name})
            return False
        names.add(raw)
        if not (regular or directory):
            issues.append({'kind': f'{kind}_unsafe_entry', 'file': name})
            return False
        return regular

    if kind == 'wheel':
        with ZipFile(path) as archive:
            for item in archive.infolist():
                mode = stat.S_IFMT(item.external_attr >> 16)
                directory = item.is_dir() and mode in {0, stat.S_IFDIR}
                if allowed(item.orig_filename, not item.is_dir() and mode in {0, stat.S_IFREG}, directory):
                    files[item.filename] = archive.read(item)
    else:
        with tarfile.open(path, 'r:gz') as archive:
            for item in archive:
                if allowed(item.name, item.isreg(), item.isdir()):
                    with archive.extractfile(item) as source:
                        files[item.name] = source.read()
    return files, issues


def same_members(expected, actual, kind):
    return ([{'kind': f'{kind}_missing_entry', 'file': name} for name in sorted(expected.keys() - actual.keys())]
            + [{'kind': f'{kind}_unexpected_entry', 'file': name} for name in sorted(actual.keys() - expected.keys())]
            + [{'kind': f'{kind}_content_mismatch', 'file': name}
               for name in sorted(expected.keys() & actual.keys()) if expected[name] != actual[name]])


def public_contents(root):
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob('*')
            if path.is_file() and not path.is_symlink() and public_path(path.relative_to(root))}


def verify_wheel(root, path, exclude_qq=False):
    files, findings = archive_members(path, 'wheel')
    expected = {name.removeprefix('src/'): data for name, data in public_contents(root).items()
                if name.startswith('src/') and name.split('/')[1] in CORE | ADAPTERS}
    actual, metadata = {}, {}
    for name, data in files.items():
        top, _, rest = name.partition('/')
        if not (exclude_qq and top == 'cortex_qq'):
            findings.extend(privacy_findings(Path(name), data if rest != 'RECORD' else b''))
        if _DIST_INFO.fullmatch(top):
            metadata[name] = data
        else:
            actual[name] = data
    if exclude_qq:
        expected = {name: data for name, data in expected.items() if not name.startswith('cortex_qq/')}
        actual = {name: data for name, data in actual.items() if not name.startswith('cortex_qq/')}
    findings.extend(same_members(expected, actual, 'wheel'))

    dist_dirs = {name.split('/')[0] for name in metadata}
    for dist in dist_dirs:
        allowed = {'METADATA', 'WHEEL', 'entry_points.txt', 'licenses/LICENSE', 'RECORD'}
        name_set = {name.removeprefix(dist + '/') for name in metadata if name.startswith(dist + '/')}
        for name in name_set ^ allowed:
            findings.append({'kind': 'wheel_metadata_members', 'file': f'{dist}/{name}'})
        if (root/'LICENSE').is_file() and metadata.get(dist + '/licenses/LICENSE') != (root/'LICENSE').read_bytes():
            findings.append({'kind': 'wheel_content_mismatch', 'file': f'{dist}/licenses/LICENSE'})
    record_paths = [name for name in metadata if name.endswith('/RECORD')]
    if len(dist_dirs) != 1 or len(record_paths) != 1:
        findings.append({'kind': 'wheel_record_missing', 'file': str(path)})
        return findings
    record_path = record_paths[0]
    try:
        listed = set()
        for name, digest, length in csv.reader(io.StringIO(files[record_path].decode('utf-8'))):
            data = files[name]
            if name in listed:
                raise ValueError('duplicate record')
            listed.add(name)
            checksum = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip('=')
            want = ('', '') if name == record_path else (f'sha256={checksum}', str(len(data)))
            if (digest, length) != want:
                raise ValueError('incorrect member digest or size')
        if listed != files.keys():
            raise ValueError('incomplete record')
    except (KeyError, UnicodeError, ValueError, csv.Error):
        findings.append({'kind': 'wheel_invalid_record', 'file': record_path})
    return findings


def verify_tarball(root, path, *, npm=False, sdist=False):
    kind = 'npm' if npm else 'sdist' if sdist else 'source_tar'
    files, findings = archive_members(path, kind)
    if npm:
        package = root / 'packages/dsh-plugin-azimuthd'
        prefix = 'package/'
        manifest = json.loads((package / 'package.json').read_bytes())
        declared = manifest['files']
        expected = {}
        for file in package.rglob('*'):
            if not file.is_file() or file.is_symlink() or not public_path(file.relative_to(root)):
                continue
            rel = file.relative_to(package).as_posix()
            if rel == 'package.json' or any(fnmatch(rel, pattern) or rel.startswith(pattern.rstrip('/')+'/')
                                           for pattern in declared):
                expected[prefix + rel] = file.read_bytes()
        manifest_path = prefix + 'package.json'
        if manifest_path in files:
            try:
                files[manifest_path] = expected[manifest_path] if json.loads(files[manifest_path]) == manifest else files[manifest_path]
            except (ValueError, UnicodeError):
                pass
    else:
        version = tomllib.loads((root/'pyproject.toml').read_text())['project']['version']
        prefix = f'azimuthd-{version}/'
        expected = {prefix + name: data for name, data in public_contents(root).items()}
        if sdist:
            # Hatchling adds this file; the publisher validates Name and Version.
            metadata = prefix + 'PKG-INFO'
            expected[metadata] = files.get(metadata, b"")
    for name, data in files.items():
        findings.extend(privacy_findings(Path(name), data))
    findings.extend(same_members(expected, files, kind))
    return findings


def import_smoke(root):
    code = """
import importlib, sys
class Block:
    def find_spec(self, fullname, *args):
        if fullname.split('.')[0] in ('cortex_slack','cortex_qq','slack_sdk'):
            raise RuntimeError('unexpected adapter import: '+fullname)
sys.meta_path.insert(0,Block())
sys.path.insert(0,sys.argv[1])
for name in ('cortex','cortex.routes','cortex.egress.delivery','cortex.scheduling.unified','cortex.platform_registry'):
    importlib.import_module(name)
"""
    proc = subprocess.run([sys.executable, '-I', '-B', '-c', code, str(root/'src')], capture_output=True, text=True)
    return [{'kind':'isolated_import', 'detail':proc.stderr.strip()}] if proc.returncode else []


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--scope', choices=('all','core','slack','qq'), default='all')
    parser.add_argument('--exclude-qq', action='store_true')
    parser.add_argument("--wheel", type=Path, help="Also verify packaged data against this source tree")
    parser.add_argument('--tarball', type=Path, help='Verify a source archive against the public tree')
    parser.add_argument("--sdist", type=Path, help="Verify a Python source distribution against the public tree")
    parser.add_argument('--npm', type=Path, help='Verify a DSH npm archive against the public tree')
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--candidate', type=Path,
                        help='Statically audit a candidate checkout without importing its code')
    args = parser.parse_args()
    root = args.candidate.resolve(strict=True) if args.candidate else ROOT
    issues = audit(root, args.scope, args.exclude_qq)
    if not args.candidate:
        issues.extend(import_smoke(root))
    if args.wheel:
        issues.extend(verify_wheel(root, args.wheel, args.exclude_qq))
    if args.tarball:
        issues.extend(verify_tarball(root, args.tarball))
    if args.sdist:
        issues.extend(verify_tarball(root, args.sdist, sdist=True))
    if args.npm:
        issues.extend(verify_tarball(root, args.npm, npm=True))
    if args.json:
        print(json.dumps({'ok':not issues, 'findings':issues}))
    else:
        for issue in issues:
            print(' '.join(str(v) for v in issue.values()))
        print(f'{len(issues)} findings')
    sys.exit(int(bool(issues)))
