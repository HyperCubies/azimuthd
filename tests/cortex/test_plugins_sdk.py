import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
import pytest

from cortex.plugins.manifest import Manifest
from cortex.plugins.registry import Registry
from cortex.plugins.projection import sync, verify
from cortex.plugins.isolation import PolicyEvaluator, is_public_or_bridge_context
from cortex.cli import main
from cortex.plugins.admin_cli import sync as sync_host


def test_cli_host_projection_keeps_both_task_names(tmp_path):
    from shutil import which

    repo = Path(__file__).resolve().parents[2]
    # The public export intentionally omits deployment-only checkout
    # launchers. Use its installed console scripts to exercise the same links.
    task = repo / "bin" / "cortex-task"
    admin = repo / "bin" / "azimuthctl"
    if not task.is_file():
        task = Path(which("cortex-task") or "cortex-task")
        admin = Path(which("azimuthctl") or "azimuthctl")
    args = SimpleNamespace(
        policy=tmp_path / "no-policy.json", routes=tmp_path / "routes.json",
        workspace_filter=None, no_workspaces=True, bin_root=tmp_path / "bin",
        ingress_registry=tmp_path / "no-ingress", ingress_src=None,
        task_entry=task, admin_entry=admin,
        index=tmp_path / "index.json", dry_run=False,
    )
    args.routes.write_text("{}")
    for _ in range(2):  # a subsequent sync atomically replaces the launcher tree
        sync_host(args, [])
        public = args.bin_root / "public"
        assert {p.name for p in public.iterdir()} == {"cortex-task", "azimuth-task"}
        for name in ("cortex-task", "azimuth-task"):
            assert (public / name).resolve() == args.task_entry.resolve()
            help_output = subprocess.check_output([str(public / name), "--help"], text=True)
            assert help_output.startswith(f"usage: {name} ")


def test_filtered_card_refresh_keeps_other_scoped_launchers(tmp_path, monkeypatch):
    from cortex.plugins import admin_cli, workspace_index

    focus, other = tmp_path / "focus", tmp_path / "other"
    all_routes = {focus: {("qq:1", "public")}, other: {("qq:2", "public")}}
    monkeypatch.setattr(workspace_index, "workspace_routes", lambda _: all_routes)
    monkeypatch.setattr(workspace_index, "cards", lambda *_: {})
    monkeypatch.setattr(admin_cli, "read_policy", lambda _: {})
    monkeypatch.setattr(admin_cli, "host_links", lambda *_, controllers, **__:
                        {controller: tier for controller, tier in controllers})
    executable = tmp_path / "executable"
    executable.write_text("")
    executable.chmod(0o700)
    args = SimpleNamespace(policy=None, routes=None, workspace_filter=focus, no_workspaces=False,
                           task_entry=executable, admin_entry=executable, index=None, dry_run=True)
    result = sync_host(args, [])
    assert result["links"] == {"qq:1": "public", "qq:2": "public"}
    assert result["workspaces"] == [str(focus)]


def plugin(root, **kwargs):
    p = root / "tools" / "notes" / "plugin.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        json.dumps(dict(name="notes", command="notes", access="public", **kwargs))
    )
    return p


def test_intersection_and_runtime_authorization(tmp_path):
    plugin(
        tmp_path,
        aliases=["n"],
        operations={
            "find": {"subcommand": "search", "access": "public"},
            "modify": {"subcommand": "edit", "access": "private"},
        },
    )
    reg = Registry.scan(tmp_path / "tools")
    private, public = ("owner", "private"), ("guest", "public")
    catalog = reg.catalog([private, public])
    assert [r["invocation"] for r in catalog["notes"]["commands"]] == ["notes search"]

    def check(cmd, args, tier):
        return reg.authorize(cmd, args, access_tier=tier, controller_id="guest")

    for cmd, args in [
        ("n", ["search"]),
        ("notes", []),
        ("notes", ["edit"]),
        ("unknown", []),
    ]:
        with pytest.raises(PermissionError, match="^Operation unavailable$"):
            check(cmd, args, "public")
    assert check("notes", ["edit"], "private").name == "notes"
    sync(tmp_path, reg.catalog([private]))
    sync(tmp_path, catalog)
    assert verify(tmp_path, catalog)
    card = tmp_path / ".cortex/plugins/notes.md"
    assert "edit" not in card.read_text()
    sync(tmp_path, {})
    assert not card.exists()


def test_scoped_and_deny_wins():
    manifest = Manifest(
        name="x",
        command="get",
        access="scoped",
        operations={"read": {"subcommand": "read", "access": "public"}},
    )
    policy = PolicyEvaluator(
        controllers={
            "granted": {"allow": ["x:read"]},
            "denied": {"allow": ["x"], "deny": ["x:read"]},
        }
    )
    registry = Registry([manifest], policy)
    assert registry.catalog([("granted", "public")])
    for identity in ("denied", "unknown"):
        assert not registry.catalog([(identity, "private")])


@pytest.mark.parametrize("doc", ["../outside", "/tmp/outside", "link"])
def test_doc_confined(tmp_path, doc):
    p = plugin(tmp_path, doc=doc)
    (p.parent / "link").symlink_to(p.parents[2] / "outside")
    (p.parents[2] / "outside").touch()
    with pytest.raises((OSError, ValueError)):
        Registry.scan(tmp_path / "tools")


def test_semi_public_and_private_grant_boundaries(tmp_path):
    private_plain = Manifest(
        name="vault",
        command="vault",
        access="private",
        allowed_controllers=("guest",),
    )
    mixed = Manifest(
        name="notes",
        command="notes",
        access="public",
        operations={
            "find": {"subcommand": "search", "access": "public"},
            "modify": {"subcommand": "edit", "access": "private"},
        },
    )
    policy = PolicyEvaluator(
        controllers={"guest": {"allow": ["vault", "notes:modify"]}}
    )
    reg = Registry([private_plain, mixed], policy)

    # semi_public is strictly non-private: private plugins and private subcommands are excluded.
    semi_cat = reg.catalog([("guest", "semi_public")])
    assert "vault" not in semi_cat
    assert [r["invocation"] for r in semi_cat["notes"]["commands"]] == ["notes search"]

    # Shared workspace intersection with semi_public must not leak private tools into projection.
    shared_cat = reg.catalog([("owner", "private"), ("guest", "semi_public")])
    assert "vault" not in shared_cat
    assert [r["invocation"] for r in shared_cat["notes"]["commands"]] == ["notes search"]
    sync(tmp_path, shared_cat)
    assert verify(tmp_path, shared_cat)
    assert "vault" not in (tmp_path / ".cortex/plugins/INDEX.md").read_text()
    assert "edit" not in (tmp_path / ".cortex/plugins/notes.md").read_text()

    # Controller grants cannot promote access="private" into public or semi_public.
    for tier in ("public", "semi_public"):
        with pytest.raises(PermissionError, match="^Operation unavailable$"):
            reg.authorize("vault", [], access_tier=tier, controller_id="guest")
        with pytest.raises(PermissionError, match="^Operation unavailable$"):
            reg.authorize("notes", ["edit"], access_tier=tier, controller_id="guest")
        assert reg.authorize("notes", ["search"], access_tier=tier, controller_id="guest").name == "notes"

    # Private tier retains full access.
    assert reg.authorize("vault", [], access_tier="private", controller_id="guest").name == "vault"
    assert reg.authorize("notes", ["edit"], access_tier="private", controller_id="guest").name == "notes"


def test_bridge_and_cli(tmp_path, capsys):
    assert not is_public_or_bridge_context({})
    assert is_public_or_bridge_context({"CORTEX_PUBLIC_SESSION": "1"})
    assert is_public_or_bridge_context({"CORTEX_SEMI_PUBLIC_SESSION": "1"})
    assert is_public_or_bridge_context({"CORTEX_PLUGIN_WORKSPACE": "work"})
    plugin(tmp_path)
    flags = [
        "--workspace",
        str(tmp_path),
        "--plugins-dir",
        str(tmp_path / "tools"),
        "--controller-id",
        "guest",
        "--access-tier",
        "public",
        "--json",
    ]
    for action in ("list", "sync", "verify"):
        main(["plugins", action, *flags])
    assert "verified" in capsys.readouterr().out
    assert verify(
        tmp_path, Registry.scan(tmp_path / "tools").catalog([("guest", "public")])
    )


def test_deployed_registry_projection_intersects_legacy_tiers(tmp_path):
    from cortex.plugins.admin_cli import exchange
    from cortex.plugins.host_registry import authorize_plugin, scan
    from cortex.plugins.workspace_index import cards, publish

    tools = tmp_path / "tools"
    tool = tools / "fixture"
    tool.mkdir(parents=True)
    runner = tool / "run"
    runner.write_text("#!/bin/sh\nexit 0\n")
    runner.chmod(0o755)
    (tool / "plugin.json").write_text(json.dumps({
        "schema_version": 1, "name": "fixture", "access": "public",
        "enabled": True, "runtime": {"kind": "oneshot"},
        "commands": [{"bin": "cortex-fixture", "entrypoint": "run",
                      "aliases": ["fixture"], "summary": "Fixture operations"}],
        "operations": {
            "read": {"command": "cortex-fixture", "subcommand": "read", "access": "public"},
            "write": {"command": "cortex-fixture", "subcommand": "write", "access": "private"},
        },
    }))
    plugins = scan(tools)
    policy = {"controllers": {"qq:2": {"deny": ["fixture:read"], "allow": ["fixture:write"]}}}
    private = ("qq:1", "private")
    semi = ("qq:2", "semi_public")
    public = ("qq:3", "public")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    for identities, expected in [
        ({private, semi}, {"write"}),
        ({private, public}, {"read"}),
        ({private, semi, public}, set()),
    ]:
        files = cards(plugins, identities, policy)
        publish(workspace, files, exchange=exchange)
        for op in ("read", "write"):
            allowed = all(authorize_plugin(
                plugins[0], controller_id=identity, tier=tier,
                command="cortex-fixture", args=[op], policy=policy,
            )[0] for identity, tier in identities)
            assert allowed == (op in expected)
        projected = workspace / ".cortex/plugins"
        assert {path.name for path in projected.iterdir()} == files.keys()
        if expected:
            card = (projected / "fixture.md").read_text()
            assert all(f'"{op}"' in card for op in expected)
            assert all(f'"{op}"' not in card for op in {"read", "write"} - expected)
            assert "fixture.md" in (projected / "INDEX.md").read_text()
        else:
            assert "fixture.md" not in (projected / "INDEX.md").read_text()
        assert not authorize_plugin(plugins[0], controller_id=semi[0], tier=semi[1],
                                    command="fixture", args=["write"], policy=policy)[0]
