"""Build the descriptor and wheel consumed by normal Release discovery.

This module only prepares local files. Publishing is an explicit caller action.
"""
from __future__ import annotations

import argparse
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
from urllib.parse import quote


SUPPORTED_PROFILES = ['agy', 'codex', 'opencode']


def descriptor_for_wheel(repository: str, tag: str, target: str, wheel: Path) -> dict:
    if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repository):
        raise ValueError('repository must be owner/name')
    if not tag or not re.fullmatch(r'[0-9a-f]{40}', target):
        raise ValueError('release requires tag and exact source commit')
    if not wheel.is_file() or wheel.suffix != '.whl':
        raise ValueError('release requires a built wheel')
    return {
        'schema': 'qq-agent-controller.release-applicability.v1',
        'release': {'version': tag, 'release_class': 'formal', 'source': {
            'repository': repository, 'tag': tag, 'target_commit': target}},
        'target_profile_contract': {
            'selector': 'binding.agent', 'comparison': 'exact-string-membership',
            'supported_target_profiles': SUPPORTED_PROFILES.copy(),
            'profile_rewrite_permitted': False,
        },
        'install_contract': {'material': {
            'identity': 'github-release-wheel-at-exact-source', 'kind': 'wheel',
            'url': f'https://github.com/{repository}/releases/download/{quote(tag, safe="")}/{wheel.name}',
            'source_ref': target, 'sha256': sha256(wheel.read_bytes()).hexdigest(),
        }},
    }


def build_release_materials(source: Path, output: Path, *, repository: str,
                            tag: str, target: str, python: str = sys.executable) -> tuple[Path, Path]:
    """Export the specified Git object; working tree files never enter a release."""
    if not re.fullmatch(r'[0-9a-f]{40}', target):
        raise ValueError('release target must be an exact commit')
    source, output = source.resolve(), output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='release-build-', dir=output) as temporary:
        root = Path(temporary)
        archive_path, tree = root / 'source.tar', root / 'tree'
        tree.mkdir()
        subprocess.run(['git', 'archive', '--format=tar', '--output', str(archive_path), target],
                       cwd=source, check=True, capture_output=True, timeout=60)
        with tarfile.open(archive_path) as archive:
            archive.extractall(tree, filter='data')
        wheels = root / 'wheels'
        subprocess.run([python, '-m', 'pip', 'wheel', '--no-deps', '--wheel-dir', str(wheels), str(tree)],
                       check=True, capture_output=True, timeout=300)
        built = list(wheels.glob('*.whl'))
        if len(built) != 1:
            raise ValueError('release build did not produce exactly one wheel')
        wheel = output / built[0].name
        wheel.write_bytes(built[0].read_bytes())
    descriptor = descriptor_for_wheel(repository, tag, target, wheel)
    path = output / 'controller-release.json'
    path.write_text(json.dumps(descriptor, indent=2) + '\n')
    return path, wheel


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--repository', required=True)
    parser.add_argument('--tag', required=True)
    parser.add_argument('--target', required=True)
    parser.add_argument('--python', default=sys.executable)
    args = parser.parse_args()
    paths = build_release_materials(args.source, args.output, repository=args.repository,
                                   tag=args.tag, target=args.target, python=args.python)
    print(json.dumps({'descriptor': str(paths[0]), 'wheel': str(paths[1])}))


if __name__ == '__main__':
    main()
