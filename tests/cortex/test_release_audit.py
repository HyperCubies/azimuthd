from io import BytesIO
import tarfile
import runpy
from pathlib import Path
from zipfile import ZipFile

audit = runpy.run_path(str(Path(__file__).resolve().parents[2]/'scripts/release_audit.py'))


def test_flags_lazy_imports_and_private_deployment_text(tmp_path):
    pkg = tmp_path/'src/cortex'
    pkg.mkdir(parents=True)
    (pkg/'module.py').write_text('def bind():\n    from cortex_slack.bindings import SlackBindings\n')
    dep = tmp_path/'deploy'
    dep.mkdir()
    (dep/'unit.example').write_text('Home=/home/' 'operator/example\n')
    gh = tmp_path/'.github/workflows'
    gh.mkdir(parents=True)
    (gh/'ci.yml').write_text('run: /home/' 'operator/ci\n')
    (tmp_path/'Dockerfile').write_text('ENV X=/home/' 'operator/docker\n')
    issues = audit['audit'](tmp_path)
    assert [(i['kind'], i['file'], i['line']) for i in issues] == [
        ('import', 'src/cortex/module.py', 2),
        ('privacy', 'deploy/unit.example', 1),
        ('privacy', '.github/workflows/ci.yml', 1),
        ('privacy', 'Dockerfile', 1),
    ]


def test_workflow_audit_rejects_plain_run_with_colon_but_accepts_block(tmp_path):
    workflows = tmp_path/'.github/workflows'
    workflows.mkdir(parents=True)
    header = 'on: push\njobs:\n  smoke:\n    runs-on: ubuntu-latest\n    steps:\n'
    command = "echo 'expected: value'"
    (workflows/'bad.yml').write_text(f'{header}      - run: {command}\n')
    (workflows/'good.yaml').write_text(f'{header}      - run: |-\n          {command}\n')
    assert audit['audit'](tmp_path) == [
        {'kind': 'workflow_yaml_syntax', 'file': '.github/workflows/bad.yml', 'line': 6},
    ]


def test_workflow_audit_rejects_non_mapping_document(tmp_path):
    workflows = tmp_path/'.github/workflows'
    workflows.mkdir(parents=True)
    (workflows/'list.yaml').write_text('- not a mapping\n')
    assert audit['audit'](tmp_path) == [
        {'kind': 'workflow_yaml_not_mapping', 'file': '.github/workflows/list.yaml', 'line': 0},
    ]


def test_verify_wheel_audits_privacy_and_unexpected_entries(tmp_path):
    (tmp_path/'src/cortex').mkdir(parents=True)
    (tmp_path/'src/cortex/data.json').write_text('{}')
    wheel = tmp_path/'azimuthd-0.1.0-py3-none-any.whl'
    with ZipFile(wheel, 'w') as zf:
        zf.writestr('cortex/data.json', '{}')
        zf.writestr('cortex/leak.py', 'PATH = "/home/' 'operator/secret"\n')
        zf.writestr('stray_top/debug.txt', 'hello\n')
        zf.writestr('azimuthd-0.1.0.dist-info/METADATA', 'Name: azimuthd\n')
    issues = audit['verify_wheel'](tmp_path, wheel)
    assert {(i['kind'], i['file']) for i in issues} >= {
        ('privacy', 'cortex/leak.py'),
        ('wheel_unexpected_entry', 'stray_top/debug.txt'),
        ('wheel_unexpected_entry', 'cortex/leak.py'),
    }


def test_core_imports_without_adapters():
    assert audit['import_smoke'](audit['ROOT']) == []


def test_repository_tree_has_zero_release_audit_findings():
    assert audit['audit'](audit['ROOT']) == []
def test_optional_site_patterns_loaded_from_export_root(tmp_path):
    scripts = tmp_path / 'scripts'
    scripts.mkdir()
    script = scripts / 'release_audit.py'
    script.write_bytes((audit['ROOT'] / 'scripts/release_audit.py').read_bytes())
    label = 'acme-internal'
    sample = Path(label + '.txt')
    assert not runpy.run_path(str(script))['privacy_findings'](sample, label.encode())
    (scripts / 'release-private-pattern.txt').write_text(
        r'(?<![A-Za-z0-9])acme-internal(?![A-Za-z0-9])')
    findings = runpy.run_path(str(script))['privacy_findings']
    assert [f['line'] for f in findings(sample, label.upper().encode())] == [0, 1]
    assert not findings(Path('notacme-internalized'), b'notacme-internalized')


def test_verify_sdist_rejects_missing_module_even_with_valid_pkg_info(tmp_path):
    prefix = 'azimuthd-0.2.1/'
    project = b'[project]\nname = "azimuthd"\nversion = "0.2.1"\n'
    metadata = b'Metadata-Version: 2.4\nName: azimuthd\nVersion: 0.2.1\n'
    path = 'src/cortex/example.py'
    module = b'answer = 42\n'
    (tmp_path / path).parent.mkdir(parents=True)
    (tmp_path / path).write_bytes(module)
    (tmp_path / 'pyproject.toml').write_bytes(project)
    sdist = tmp_path / 'azimuthd-0.2.1.tar.gz'

    def package(extra):
        with tarfile.open(sdist, 'w:gz') as tar:
            entries = {'pyproject.toml': project, 'PKG-INFO': metadata, **extra}
            for name, data in entries.items():
                item = tarfile.TarInfo(prefix + name)
                item.size = len(data)
                tar.addfile(item, BytesIO(data))
        return audit['verify_tarball'](tmp_path, sdist, sdist=True)

    assert package({path: module}) == []
    assert package({}) == [{'kind': 'sdist_missing_entry', 'file': prefix + path}]
    assert package({path: b'answer = 0\n'}) == [
        {'kind': 'sdist_content_mismatch', 'file': prefix + path},
    ]


def test_public_example_name_does_not_exempt_deployment_markers():
    path = Path('examples/plugins/independent-' 'review/PLUGIN.md')
    assert not audit['privacy_findings'](path, b'azimuth-independent-' b'review')
    assert audit['privacy_findings'](path, b'/home/' b'operator/tools/independent-' b'review')
    if audit['_site_pattern'].is_file():
        assert audit['privacy_findings'](path, b'#' b'independent-' b'review')
        assert audit['privacy_findings'](path, b'independent' b'_review')
