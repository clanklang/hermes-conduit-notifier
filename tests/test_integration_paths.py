"""Unit tests for conduit.integration paths, lifecycle, and registration."""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import shutil
import sys
import threading
import types
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load_integration_module(name: str, rel_path: str) -> Any:
    if name in sys.modules:
        return sys.modules[name]
    pkg_parts = name.split(".")[:-1]
    for i in range(1, len(pkg_parts) + 1):
        pkg_name = ".".join(pkg_parts[:i])
        if pkg_name not in sys.modules:
            pkg = types.ModuleType(pkg_name)
            pkg.__path__ = [str(ROOT / Path(*pkg_parts[1:i]))]
            sys.modules[pkg_name] = pkg
    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


paths = _load_integration_module(
    "conduit_push.conduit.integration.paths", "conduit/integration/paths.py"
)
lifecycle = _load_integration_module(
    "conduit_push.conduit.integration.lifecycle", "conduit/integration/lifecycle.py"
)


def test_checkout_paths_point_to_plugin_root() -> None:
    root = paths.plugin_root()
    assert root == ROOT
    assert paths.manifest_path().is_file()
    assert paths.card_schema_path().is_file()
    assert paths.word_list_path().is_file()
    assert paths.dashboard_dir().is_dir()
    assert paths.desktop_dir().is_dir()
    assert paths.skill_path("calling-the-user").is_file()


@pytest.fixture
def hermes_constants(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if "hermes_constants" not in sys.modules:
        constants: Any = types.ModuleType("hermes_constants")
        constants.get_hermes_home = lambda: tmp_path
        monkeypatch.setitem(sys.modules, "hermes_constants", constants)


def test_room_shim_uses_packaged_module() -> None:
    packaged = importlib.import_module("conduit_push.conduit.rooms.room_choices")
    legacy = importlib.import_module("conduit_push.room_choices")

    assert legacy is packaged


@pytest.mark.parametrize("name", ["schema", "templates"])
def test_card_shim_uses_packaged_module(name: str) -> None:
    legacy = importlib.import_module(f"conduit_push.card_{name}")
    packaged = importlib.import_module(f"conduit_push.conduit.cards.{name}")

    assert legacy is packaged


def test_card_schema_path_reload_reads_updated_definition(tmp_path: Path) -> None:
    shutil.copy2(ROOT / "card_schema.py", tmp_path)
    shutil.copytree(ROOT / "conduit/cards", tmp_path / "conduit/cards")
    shutil.copytree(ROOT / "conduit/integration", tmp_path / "conduit/integration")
    schema_path = tmp_path / "cards/card-schema.json"
    schema_path.parent.mkdir()
    shutil.copy2(ROOT / "cards/card-schema.json", schema_path)

    def load_schema() -> Any:
        spec = importlib.util.spec_from_file_location(
            "dashboard_card_schema", tmp_path / "card_schema.py"
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    cards = [{"type": "callout", "callout": {"text": text}} for text in ("First", "Second")]
    initial = load_schema()
    assert initial.normalize_cards(cards) == cards
    definition = json.loads(schema_path.read_text())
    definition["max_cards"] = 1
    schema_path.write_text(json.dumps(definition))

    assert load_schema().normalize_cards(cards) == cards[:1]
    assert initial.normalize_cards(cards) == cards


def test_presentation_imports_share_existing_version_one_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    legacy = importlib.import_module("conduit_push.present_store")
    packaged = importlib.import_module("conduit_push.conduit.presentation.store")
    spec = importlib.util.spec_from_file_location(
        "dashboard_present_store", ROOT / "present_store.py"
    )
    assert spec is not None and spec.loader is not None
    dashboard: Any = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, dashboard)
    spec.loader.exec_module(dashboard)

    assert legacy is packaged
    assert sys.modules[spec.name] is dashboard
    assert dashboard.PresentStore is not legacy.PresentStore
    assert dashboard.VERSION == legacy.VERSION == 1

    def clock() -> float:
        return 1000.0

    agent = legacy.PresentStore(tmp_path, clock)
    phone = dashboard.PresentStore(tmp_path, clock)
    prompt = {
        "id": "existing-prompt",
        "title": "Send it?",
        "preview": "A note",
        "action_label": "Send",
        "session_id": "chat/session",
        "spoken_yes": [],
        "created_at": 999,
        "expires_at": 2799,
    }
    install = "phone-installation"
    features = ["show-cards"]
    body = {
        "installation_id": install,
        "device": "Phone",
        "app_version": "2.4",
        "features": features,
    }
    card = {
        "id": "existing-card",
        "title": "Notes",
        "markdown": "A card",
        "session_id": "chat/session",
        "created_at": 999,
        "expires_at": 1599,
    }
    raw = {
        "version": 1,
        "devices": {
            install: {
                "name": "Phone",
                "app_version": "2.4",
                "features": features,
                "seen_at": 1000.0,
            }
        },
        "prompts": [{**prompt, "status": "waiting", "reported": False}],
        "asked": [999.0],
        "room_asked": {},
        "cards": [card],
        "shown": [999.0],
    }
    path = tmp_path / "conduit-present.json"
    original = json.dumps(raw, indent=2)
    path.write_text(original, encoding="utf-8")

    assert agent.path == phone.path == path
    assert phone.exchange(body) == {"prompts": [prompt], "cards": [card]}
    assert path.read_text(encoding="utf-8") == original
    assert phone.exchange({**body, "results": [{"id": prompt["id"], "outcome": "confirmed"}]}) == {
        "prompts": [],
        "cards": [card],
    }
    [answer] = agent.status()
    assert answer["id"] == prompt["id"] and answer["status"] == "confirmed"
    assert agent.status() == []
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved == {
        **raw,
        "prompts": [
            {
                **prompt,
                "status": "confirmed",
                "reported": True,
                "via": "tap",
                "device": install,
                "finished_at": 1000,
            }
        ],
    }


@pytest.mark.parametrize(
    "name",
    [
        "work_broker",
        "work_coord",
        "work_models",
        "work_store",
        "work_tool",
        "work_trees",
        "work_watch",
        "workspace_files",
        "workspace_git",
    ],
)
@pytest.mark.usefixtures("hermes_constants")
def test_work_shim_uses_packaged_module(name: str) -> None:
    packaged = importlib.import_module(f"conduit_push.conduit.work.{name}")
    legacy = importlib.import_module(f"conduit_push.{name}")

    assert legacy is packaged


@pytest.mark.parametrize("name", ["call_tool", "call_watches", "calls", "calls_store"])
@pytest.mark.usefixtures("hermes_constants")
def test_calls_shim_uses_packaged_module(name: str) -> None:
    packaged = importlib.import_module(f"conduit_push.conduit.calls.{name}")
    legacy = importlib.import_module(f"conduit_push.{name}")

    assert legacy is packaged


def test_manifest_version_reads_yaml_and_rejects_missing(tmp_path: Path) -> None:
    assert paths.manifest_version()
    (tmp_path / "plugin.yaml").write_text(
        'name: conduit_push\nversion: "1.2.3"\n', encoding="utf-8"
    )
    assert paths.manifest_version(tmp_path) == "1.2.3"

    (tmp_path / "plugin.yaml").write_text("name: conduit_push\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="declares no version"):
        paths.manifest_version(tmp_path)


def test_shipped_python_files_and_build_stamp_cover_nested_conduit(tmp_path: Path) -> None:
    (tmp_path / "__init__.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "conduit" / "integration").mkdir(parents=True)
    nested = tmp_path / "conduit" / "integration" / "paths.py"
    nested.write_text("y = 1\n", encoding="utf-8")
    (tmp_path / "dashboard").mkdir()
    (tmp_path / "dashboard" / "plugin_api.py").write_text("z = 1\n", encoding="utf-8")

    for skipped_dir in ("tests", "dev", "upstream", "probes", "scripts", "__pycache__", ".venv"):
        folder = tmp_path / skipped_dir
        folder.mkdir()
        (folder / "ignored.py").write_text("ignored = True\n", encoding="utf-8")

    rels = [p.relative_to(tmp_path).as_posix() for p in paths.shipped_python_files(tmp_path)]
    assert rels == ["__init__.py", "conduit/integration/paths.py", "dashboard/plugin_api.py"]

    before = paths.build_stamp(tmp_path)
    (tmp_path / "tests" / "ignored.py").write_text("ignored = False\n", encoding="utf-8")
    assert paths.build_stamp(tmp_path) == before

    nested.write_text("y = 222222\n", encoding="utf-8")
    os.utime(nested, ns=(nested.stat().st_atime_ns, nested.stat().st_mtime_ns + 1_000_000))
    assert paths.build_stamp(tmp_path) != before


def test_lifecycle_install_and_unload_order() -> None:
    events: list[str] = []

    def _guard(name: str) -> Any:
        return types.SimpleNamespace(
            install=lambda: events.append(f"install:{name}"),
            uninstall=lambda: events.append(f"uninstall:{name}"),
        )

    cancelled: list[str] = []
    runtime_attrs: dict[str, Any] = {
        "_pending_lock": threading.Lock(),
        "_pending_ready": {("s1", "t1"): (None, True, "timer-1", None)},
        "_unnamed_ends": {"s2": (object(), "timer-2", None)},
        "_cancel": lambda timer: cancelled.append(timer),
        "_quietly": lambda fn, *args: fn(*args),
        "client": types.SimpleNamespace(
            start=lambda: events.append("start:client"),
            stop=lambda timeout=None: events.append("stop:client"),
        ),
        "calls": types.SimpleNamespace(
            start=lambda: events.append("start:calls"),
            stop=lambda: events.append("stop:calls"),
        ),
        "pulse": types.SimpleNamespace(stop=lambda: events.append("stop:pulse")),
        "work_tool": types.SimpleNamespace(stop=lambda: events.append("stop:work_tool")),
        "bot_chat_adopt": types.SimpleNamespace(stop=lambda: events.append("stop:bot_chat_adopt")),
        "room_rules": types.SimpleNamespace(forget=lambda: events.append("forget:room_rules")),
        "live_activity": types.SimpleNamespace(
            reporter=types.SimpleNamespace(
                start=lambda: events.append("start:live_activity"),
                stop=lambda timeout=None: events.append("stop:live_activity"),
            ),
            compacted_from="lineage-fn",
        ),
        "live_steps": types.SimpleNamespace(
            lineage=None,
            forget=lambda: events.append("forget:live_steps"),
        ),
    }
    for name in (
        *lifecycle.INSTALL_GUARDS,
        "browser_look",
    ):
        runtime_attrs[name] = _guard(name)

    runtime = types.SimpleNamespace(**runtime_attrs)

    lifecycle.start_workers(runtime)
    lifecycle.install_guards(runtime)
    assert runtime.live_steps.lineage == "lineage-fn"
    assert events[:3] == ["start:client", "start:calls", "start:live_activity"]
    assert events[3:] == [f"install:{name}" for name in lifecycle.INSTALL_GUARDS]

    events.clear()
    lifecycle.unload(runtime)
    assert cancelled == ["timer-1", "timer-2"]
    assert runtime._pending_ready == {}
    assert runtime._unnamed_ends == {}
    assert events == [
        "stop:calls",
        "stop:pulse",
        "stop:work_tool",
        "stop:bot_chat_adopt",
        *(f"uninstall:{name}" for name in lifecycle.UNLOAD_GUARDS_BEFORE_ROOM_RULES),
        "forget:room_rules",
        *(f"uninstall:{name}" for name in lifecycle.UNLOAD_GUARDS_AFTER_ROOM_RULES),
        "stop:live_activity",
        "forget:live_steps",
        "stop:client",
    ]


def test_thin_root_entrypoint_registers_and_unloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = "conduit_push_thin_entry_test"
    if "hermes_constants" not in sys.modules:
        constants: Any = types.ModuleType("hermes_constants")
        constants.get_hermes_home = lambda: tmp_path
        monkeypatch.setitem(sys.modules, "hermes_constants", constants)
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "__init__.py", submodule_search_locations=[str(ROOT)]
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
        hooks: list[tuple[str, Any]] = []
        tools: list[str] = []
        skills: list[tuple[str, Path]] = []
        cli_commands: list[str] = []
        middleware: list[str] = []
        aux_tasks: list[str] = []
        unloads: list[Any] = []
        ctx = types.SimpleNamespace(
            profile_name="default",
            register_hook=lambda hook_name, fn: hooks.append((hook_name, fn)),
            register_tool=lambda name, **kwargs: tools.append(name),
            register_skill=lambda skill_name, path: skills.append((skill_name, Path(path))),
            register_middleware=lambda kind, fn: middleware.append(kind),
            register_cli_command=lambda name, **kwargs: cli_commands.append(name),
            register_auxiliary_task=lambda key, **kwargs: aux_tasks.append(key),
            on_unload=unloads.append,
        )
        module.register(ctx)
        try:
            assert module.PREDICT_TASK == "conduit_predict"
            assert "conduit_predict" in aux_tasks
            assert "conduit-push" in cli_commands
            assert "conduit_show" in tools
            assert middleware == ["tool_execution"]
            assert ("pre_tool_call", module._pre_tool_call) in hooks
            assert unloads == [module._unload]
            assert skills and all(path.is_file() for _, path in skills)
            hooks_mod = sys.modules[f"{name}.plugin_hooks"]
            events_mod = sys.modules[f"{name}.events"]
            cron_mod = sys.modules[f"{name}.cron_bot_chat"]
            monkeypatch.setattr(
                hooks_mod,
                "_compaction_ancestors",
                lambda sid: ["s1", "s0"] if sid == "s2" else [],
            )
            assert events_mod.chat_root("s2") == "s0"
            monkeypatch.setattr(hooks_mod, "_job_runs", {"job-1": "run-latest"})
            monkeypatch.setattr(hooks_mod, "_run_chats", {"cron:job-1:exec-1": "run-exec-1"})
            assert cron_mod._run_chat({"id": "job-1", "execution_id": "exec-1"}) == "run-exec-1"
            assert cron_mod._run_chat({"id": "job-1"}) == "run-latest"
            monkeypatch.setattr(hooks_mod, "_current_profile", lambda: "custom-profile")
            assert cron_mod._load_profile() == "custom-profile"
        finally:
            for fn in unloads:
                fn()
    finally:
        for mod_name in [n for n in list(sys.modules) if n == name or n.startswith(name + ".")]:
            del sys.modules[mod_name]


@pytest.mark.parametrize("name", ["answer_match", "skip_words", "store_limits"])
def test_calls_store_keeps_public_names_of_its_parts(name: str) -> None:
    part = importlib.import_module(f"conduit_push.conduit.calls.{name}")
    store = importlib.import_module("conduit_push.conduit.calls.calls_store")
    public = [
        n
        for n, value in vars(part).items()
        if not n.startswith("_")
        and (n.isupper() or getattr(value, "__module__", "") == part.__name__)
    ]

    assert [n for n in public if not hasattr(store, n)] == []


@pytest.mark.parametrize(
    "name",
    [
        "pulse",
        "pulse_ahead",
        "pulse_asks",
        "pulse_brief",
        "pulse_candidates",
        "pulse_claims",
        "pulse_control",
        "pulse_dates",
        "pulse_delivery",
        "pulse_evidence",
        "pulse_followup",
        "pulse_hermes",
        "pulse_host",
        "pulse_hours",
        "pulse_learning",
        "pulse_memory",
        "pulse_ledger",
        "pulse_picks",
        "pulse_places",
        "pulse_prefs",
        "pulse_proposals",
        "pulse_push",
        "pulse_quiet",
        "pulse_report",
        "pulse_spots",
        "pulse_store",
        "pulse_tools",
    ],
)
@pytest.mark.usefixtures("hermes_constants")
def test_pulse_shim_uses_packaged_module(name: str) -> None:
    packaged = importlib.import_module(f"conduit_push.conduit.pulse.{name}")
    legacy = importlib.import_module(f"conduit_push.{name}")

    assert legacy is packaged
