import importlib.util
import json
import subprocess
import sys
import types
from pathlib import Path


def _run(args, cwd):
    proc = subprocess.run(
        args,
        cwd=str(cwd),
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return proc


def _load_plugin():
    repo_root = Path(__file__).resolve().parents[2]
    plugin_dir = repo_root / "plugins" / "nexus-sync"
    spec = importlib.util.spec_from_file_location(
        "hermes_plugins.nexus_sync",
        plugin_dir / "__init__.py",
        submodule_search_locations=[str(plugin_dir)],
    )
    if "hermes_plugins" not in sys.modules:
        ns = types.ModuleType("hermes_plugins")
        ns.__path__ = []
        sys.modules["hermes_plugins"] = ns
    mod = importlib.util.module_from_spec(spec)
    mod.__package__ = "hermes_plugins.nexus_sync"
    mod.__path__ = [str(plugin_dir)]
    sys.modules["hermes_plugins.nexus_sync"] = mod
    spec.loader.exec_module(mod)
    return mod


def _make_repo(tmp_path):
    remote = tmp_path / "remote.git"
    repo = tmp_path / "Nexus"
    _run(["git", "init", "--bare", str(remote)], tmp_path)
    _run(["git", "init", str(repo)], tmp_path)
    _run(["git", "config", "user.email", "test@example.com"], repo)
    _run(["git", "config", "user.name", "Test User"], repo)
    (repo / "Hermes").mkdir()
    (repo / "Private").mkdir()
    (repo / "Hermes" / "seed.md").write_text("seed\n", encoding="utf-8")
    _run(["git", "add", "."], repo)
    _run(["git", "commit", "-m", "initial"], repo)
    _run(["git", "branch", "-M", "main"], repo)
    _run(["git", "remote", "add", "origin", str(remote)], repo)
    _run(["git", "push", "-u", "origin", "main"], repo)
    return repo, remote


def _configure(mod, repo):
    mod._STATUSES.clear()
    mod._load_config = lambda: {
        "nexus_sync": {
            "repo": str(repo),
            "writable_subdir": "Hermes",
            "remote": "origin",
            "branch": "main",
            "max_git_output_chars": 80,
        }
    }


def test_non_nexus_path_noop(tmp_path):
    mod = _load_plugin()
    repo, _ = _make_repo(tmp_path)
    _configure(mod, repo)

    outside = tmp_path / "outside.md"
    assert mod.pre_tool_call("write_file", {"path": str(outside)}, tool_call_id="tc") is None
    mod.post_tool_call("write_file", {"path": str(outside)}, '{"success": true}', tool_call_id="tc")
    assert mod.transform_tool_result("write_file", {"path": str(outside)}, '{"success": true}', tool_call_id="tc") is None


def test_write_under_hermes_pulls_commits_pushes_and_transforms(tmp_path):
    mod = _load_plugin()
    repo, remote = _make_repo(tmp_path)
    _configure(mod, repo)
    path = repo / "Hermes" / "note.md"

    assert mod.pre_tool_call("write_file", {"path": str(path)}, tool_call_id="tc1") is None
    path.write_text("hello\n", encoding="utf-8")
    mod.post_tool_call("write_file", {"path": str(path)}, '{"success": true}', tool_call_id="tc1")
    transformed = mod.transform_tool_result(
        "write_file",
        {"path": str(path)},
        '{"success": true, "bytes_written": 6}',
        tool_call_id="tc1",
    )

    payload = json.loads(transformed)
    assert payload["success"] is True
    assert payload["nexus_sync"]["status"] == "success"
    assert payload["nexus_sync"]["path"] == "Hermes/note.md"
    assert "commit" in payload["nexus_sync"]
    assert "git" not in payload["nexus_sync"].get("summary", "").lower()

    remote_show = _run(["git", "--git-dir", str(remote), "show", "main:Hermes/note.md"], tmp_path)
    assert remote_show.stdout == "hello\n"


def test_write_under_private_blocked(tmp_path):
    mod = _load_plugin()
    repo, _ = _make_repo(tmp_path)
    _configure(mod, repo)

    block = mod.pre_tool_call(
        "write_file",
        {"path": str(repo / "Private" / "secret.md")},
        tool_call_id="tc2",
    )
    assert block["action"] == "block"
    assert "Nexus/Hermes" in block["message"]


def test_symlink_escape_blocked(tmp_path):
    mod = _load_plugin()
    repo, _ = _make_repo(tmp_path)
    _configure(mod, repo)
    outside = tmp_path / "outside"
    outside.mkdir()
    (repo / "Hermes" / "escape").symlink_to(outside, target_is_directory=True)

    block = mod.pre_tool_call(
        "write_file",
        {"path": str(repo / "Hermes" / "escape" / "owned.md")},
        tool_call_id="tc3",
    )
    assert block["action"] == "block"


def test_dirty_worktree_blocks_before_edit(tmp_path):
    mod = _load_plugin()
    repo, _ = _make_repo(tmp_path)
    _configure(mod, repo)
    (repo / "Hermes" / "dirty.md").write_text("dirty\n", encoding="utf-8")

    block = mod.pre_tool_call(
        "write_file",
        {"path": str(repo / "Hermes" / "new.md")},
        tool_call_id="tc4",
    )
    assert block["action"] == "block"
    assert "dirty" in block["message"]


def test_no_long_git_output_in_transform(tmp_path):
    mod = _load_plugin()
    repo, _ = _make_repo(tmp_path)
    _configure(mod, repo)
    path = repo / "Hermes" / "same.md"
    path.write_text("same\n", encoding="utf-8")
    _run(["git", "add", "Hermes/same.md"], repo)
    _run(["git", "commit", "-m", "same"], repo)
    _run(["git", "push", "origin", "main"], repo)

    mod.post_tool_call("write_file", {"path": str(path)}, '{"success": true}', tool_call_id="tc5")
    transformed = mod.transform_tool_result(
        "write_file",
        {"path": str(path)},
        '{"success": true, "output": "%s"}' % ("x" * 5000),
        tool_call_id="tc5",
    )
    payload = json.loads(transformed)
    assert payload["nexus_sync"] == {
        "status": "noop",
        "path": "Hermes/same.md",
        "summary": "no file changes to sync",
    }
    assert len(json.dumps(payload["nexus_sync"])) < 200


def test_repo_relative_patch_path_targets_hermes(tmp_path):
    mod = _load_plugin()
    repo, _ = _make_repo(tmp_path)
    _configure(mod, repo)

    targets = mod._extract_targets(
        "patch",
        {"patch": "*** Begin Patch\n*** Update File: Hermes/seed.md\n@@\n-old\n+new\n*** End Patch"},
        mod._settings(),
    )
    assert [target.rel_path for target in targets] == ["Hermes/seed.md"]


def test_plugin_registers_hooks():
    mod = _load_plugin()
    calls = []

    class Ctx:
        def register_hook(self, name, fn):
            calls.append((name, fn.__name__))

    mod.register(Ctx())
    assert calls == [
        ("pre_tool_call", "pre_tool_call"),
        ("post_tool_call", "post_tool_call"),
        ("transform_tool_result", "transform_tool_result"),
    ]
