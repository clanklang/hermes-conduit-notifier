from __future__ import annotations

import json
import subprocess
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from conftest import (
    PLUGIN,
    ROOT,
    TOKEN,
    FakeSpeechServer,
    _hermes_bin,
    _set_config,
    running_dashboard,
)


def _git(cwd: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True, timeout=120
    )
    return out.stdout.strip()


class Install:
    def __init__(self, scratch: Path, revision: str) -> None:
        self.cwd = scratch / "outside"
        self.home = scratch / "home"
        self.remote = scratch / "notifier.git"
        self.target = self.home / "plugins" / PLUGIN
        self.cwd.mkdir()
        self.home.mkdir()
        managed = scratch / "managed"
        managed.mkdir()
        (managed / "conduit-policy.json").write_text('{"mode":"personal"}')
        self.env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(scratch),
            "HERMES_HOME": str(self.home),
            "HERMES_MANAGED_DIR": str(managed),
            "HERMES_DASHBOARD_SESSION_TOKEN": TOKEN,
            "NO_COLOR": "1",
        }
        _git(scratch, "clone", "--bare", str(ROOT), str(self.remote))
        _git(self.remote, "symbolic-ref", "HEAD", "refs/heads/compat")
        self.publish(revision)

    def publish(self, revision: str) -> None:
        _git(self.remote, "update-ref", "HEAD", revision)

    def run(self, *args: str) -> str:
        out = subprocess.run(
            args,
            cwd=self.cwd,
            env=self.env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=180,
        )
        output = out.stdout + out.stderr
        assert out.returncode == 0, output
        return output

    def hermes(self, *args: str) -> str:
        return self.run(_hermes_bin(), *args)

    def install(self, revision: str) -> None:
        output = self.hermes("plugins", "install", self.remote.as_uri(), "--enable")
        assert "declares Python dependencies" not in output, output
        self.assert_directory(revision)

    def assert_directory(self, revision: str) -> None:
        assert self.target.is_dir() and not self.target.is_symlink()
        assert (self.target / ".git").is_dir()
        assert _git(self.target, "rev-parse", "HEAD") == revision
        assert not (self.target / ".venv").exists()
        self.run(sys.executable, "-c", DIRECTORY_PROBE, str(self.target))


DIRECTORY_PROBE = """
import sys
from pathlib import Path

from pm.plugin_declarations import needs_workspace_member, read_python_declaration
from pm.workspace import enabled_member_dirs, enabled_plugin_dirs

target = Path(sys.argv[1]).resolve()
assert target in enabled_plugin_dirs(), "not enabled"
assert not needs_workspace_member(read_python_declaration(target)), "declares Python install inputs"
assert target not in enabled_member_dirs(), "admitted as a Python workspace member"
"""


RUNTIME_PROBE = """
import sys
from importlib import import_module, util
from pathlib import Path

from hermes_cli.desktop_plugin_halves import materialize_desktop_half
from hermes_cli.plugins import get_plugin_manager
from tools.registry import registry

target, app_root = map(Path, sys.argv[1:])
manager = get_plugin_manager()
manager.discover_and_load()
plugin = manager._plugins[target.name]
assert plugin.module is not None, plugin.error
assert Path(plugin.module.__file__).resolve().is_relative_to(target)
assert "conduit-push" in manager._cli_commands
assert "conduit_show" in registry.get_all_tool_names()
assert plugin.module._pre_tool_call in manager._hooks["pre_tool_call"]

package = plugin.module.__name__
schema = import_module(f"{package}.card_schema")
templates = import_module(f"{package}.card_templates")
assert schema is import_module(f"{package}.conduit.cards.schema")
assert templates is import_module(f"{package}.conduit.cards.templates")
assert schema.SCHEMA_PATH == target / "cards" / "card-schema.json"
card = {"type": "callout", "callout": {"text": "Installed card"}}
assert schema.normalize_cards([card]) == [card]
assert schema.fallback_markdown([card]) == "> **Note:** Installed card"
spec = util.spec_from_file_location("installed_card_schema_probe", target / "card_schema.py")
standalone = util.module_from_spec(spec)
spec.loader.exec_module(standalone)
assert standalone.SCHEMA_PATH == schema.SCHEMA_PATH
assert standalone.normalize_cards([card]) == [card]
assert standalone.fallback_markdown([card]) == schema.fallback_markdown([card])

present = import_module(f"{package}.present_store")
assert present is import_module(f"{package}.conduit.presentation.store")
spec = util.spec_from_file_location("installed_present_store_probe", target / "present_store.py")
standalone = util.module_from_spec(spec)
spec.loader.exec_module(standalone)
store = standalone.PresentStore(app_root / "presentation-probe")
phone = {"installation_id": "test-phone", "features": ["show-cards", "board-cards"]}
assert store.exchange(phone) == {"prompts": []}
shown = present.PresentStore(store.path.parent).show("Installed", "A note", cards=[card])
assert shown["cards"] == [card]
assert store.exchange(phone)["cards"] == [shown]

assert manager.unload(target.name)
assert "conduit-push" not in manager._cli_commands
assert "conduit_show" not in registry.get_all_tool_names()
assert plugin.module._pre_tool_call not in manager._hooks.get("pre_tool_call", [])

desktop = materialize_desktop_half(target, app_root, target.name)
assert desktop is not None
entry = (desktop / "plugin.js").read_bytes()
assert entry and entry == (target / "desktop/plugin.js").read_bytes()
"""


@pytest.fixture
def speech():
    server = FakeSpeechServer()
    server.start()
    try:
        yield server
    finally:
        server.stop()


def _request(board, path: str, *, method: str = "GET") -> tuple[int, bytes]:
    req = urllib.request.Request(
        f"http://127.0.0.1:{board.port}/{path}",
        method=method,
        headers={"X-Hermes-Session-Token": TOKEN},
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def _assert_dashboard(board, target: Path) -> None:
    def status(profile):
        return board.get("local-live/status", conduit_profile=profile)

    with ThreadPoolExecutor(max_workers=3) as pool:
        enabled, also_enabled, disabled = pool.map(status, ("second", "second", "disabled"))
    for code, body in (enabled, also_enabled):
        assert code == 200, (code, body)
        assert body["speech_server"]["url"] == board.speech.url("second"), body
    assert disabled[0] in (401, 403, 404), disabled
    assert board.get("local-live/status", auth=False, conduit_profile="second")[0] in (401, 403)
    asset = f"dashboard-plugins/{PLUGIN}/dist/index.js"
    code, body = _request(board, asset)
    assert code == 200 and body and body == (target / "dashboard/dist/index.js").read_bytes()
    assert _request(board, f"{asset}?profile=disabled")[0] == 404


def test_git_install_current_tree_without_dependency_consent(tmp_path):
    current = _git(ROOT, "rev-parse", "HEAD")
    install = Install(tmp_path, current)
    install.install(current)
    assert "Bot workstreams:" in install.hermes("conduit-push", "work", "status")
    install.run(sys.executable, "-c", RUNTIME_PROBE, str(install.target), str(tmp_path / "desktop"))


def test_noninteractive_update_preserves_profiles_and_data(tmp_path, speech):
    prior, current = _git(ROOT, "rev-parse", "HEAD^", "HEAD").splitlines()
    install = Install(tmp_path, prior)
    install.install(prior)
    _set_config(install.home / "config.yaml", True, speech.url("launch"))
    for name in ("second", "disabled"):
        install.hermes("profile", "create", name)
        profile = install.home / "profiles" / name
        (profile / "plugins").mkdir(exist_ok=True)
        (profile / "plugins" / PLUGIN).symlink_to(install.target, target_is_directory=True)
        _set_config(profile / "config.yaml", name == "second", speech.url(name))

    with running_dashboard(install.home, install.env, speech, cwd=install.cwd) as board:
        _assert_dashboard(board, install.target)
        code, body = board.request(
            "POST",
            "chats/done",
            body={"ids": ["chat-before-update"], "done": True},
            profile="second",
        )
        assert code == 200 and body["mark"]["ids"] == ["chat-before-update"], (code, body)
        expected = body["mark"]
        install.publish(current)
        # Conduit's one-tap update uses this endpoint without a terminal or consent overrides.
        code, body = _request(board, f"api/dashboard/agent-plugins/{PLUGIN}/update", method="POST")
        assert code == 200, body
        result = json.loads(body)
        assert result["ok"] and not result["unchanged"], result

    install.assert_directory(current)
    with running_dashboard(install.home, install.env, speech, cwd=install.cwd) as board:
        _assert_dashboard(board, install.target)
        code, body = board.get("chats/done", profile="second")
        assert code == 200 and body["done"] == [expected], (code, body)
        code, body = board.get("chats/done")
        assert code == 200 and body["done"] == [], (code, body)
