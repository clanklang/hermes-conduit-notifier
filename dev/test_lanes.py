"""Run a CI lane from the checkout, using the current Python environment."""

from __future__ import annotations

import argparse
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

PLUGIN_GROUPS = {
    "integration-1": [
        "bot_chat_adopt",
        "calls_routes",
        "checklists",
        "config_unset",
        "cross_process_locks",
        "delivery",
        "grok_live",
        "keep_alive",
        "limiter_scoping",
        "pulse_followup",
        "pulse_learning",
        "relay_urls",
        "room_asks",
        "room_copies",
        "room_invites",
        "room_rules",
        "screen_lock",
        "self_restart",
        "self_update",
        "speech_server",
        "unload",
        "voice_tools",
        "watch_jobs",
        "watch_tools",
        "windows_relaunch",
        "work",
        "workspace_git",
    ],
    "integration-2": [
        "artifacts",
        "clarify_relay_e2e",
        "history_page",
        "local_live",
        "location",
        "media_models",
        "pc_control",
        "phone",
        "predict",
        "present",
        "pulse_candidates",
        "pulse_hours",
        "pulse_picks",
        "pulse_spots",
        "push_proxy",
        "room_bridge_home",
        "room_bridge_member",
        "room_join",
        "room_mailbox",
        "room_setup",
        "voice_sessions",
        "watch_local_live",
        "work_coord",
        "work_watch",
    ],
    "integration-3": [
        "bot_plugin",
        "calls",
        "capabilities",
        "clarify_loop",
        "composed_cards",
        "context_baseline",
        "e2e",
        "gpt_live",
        "hermes_update",
        "install_scan",
        "personality",
        "pulse",
        "pulse_places",
        "pulse_proposals",
        "room_cleanup",
        "room_links",
        "room_wakeups",
        "session_takeover",
        "session_usage",
        "side_question",
        "terminals",
        "turn_surface",
        "upstream_contract",
        "watch_audio",
        "watch_audio_relay_e2e",
        "watch_tools_relay_e2e",
        "workspace_files",
        "workspace_preview",
    ],
    "personas": ["pulse_personas"],
}

CONTRACT_GROUPS = {
    "gateway": ["gateway_listener", "shared_browser"],
    "install": ["desktop_half", "git_install", "install_scan"],
    "workers": [
        "bot_work",
        "cron_bot_chat",
        "gateway_queue",
        "hidden_silence",
        "profile_plugin_host",
    ],
}


def file_owners(suite: str) -> dict[Path, str]:
    groups, default = (
        (PLUGIN_GROUPS, "unit") if suite == "tests" else (CONTRACT_GROUPS, "dashboard")
    )
    owners: dict[Path, str] = {}
    test_files = {
        path.relative_to(ROOT)
        for pattern in ("test_*.py", "*_test.py")
        for path in (ROOT / suite).rglob(pattern)
        if path.is_file()
    }
    for lane, names in groups.items():
        for name in names:
            path = Path(suite, f"test_{name}.py")
            if path not in test_files or path in owners:
                raise SystemExit(f"Unknown or multiply assigned test file: {path}")
            owners[path] = lane
    for path in sorted(test_files):
        owners.setdefault(path, default)
    return owners


def check_runtime_pins() -> None:
    lock = tomllib.loads((ROOT / "dev/uv.lock").read_text())
    locked = {package["name"]: package["version"] for package in lock["package"]}
    for line in (ROOT / "requirements-runtime.txt").read_text().splitlines():
        pin = line.partition("#")[0].strip()
        if not pin:
            continue
        name, version = pin.split("==")
        if locked.get(name) != version:
            raise SystemExit(f"Runtime pin {pin} does not match dev/uv.lock")
    print("Runtime pins match dev/uv.lock")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "lane",
        choices=["check-pins", "unit", *PLUGIN_GROUPS, "dashboard", *CONTRACT_GROUPS],
    )
    options, pytest_args = parser.parse_known_args(argv)
    lane = options.lane
    if lane == "check-pins":
        check_runtime_pins()
        return 0

    suite = "upstream" if lane in {"dashboard", *CONTRACT_GROUPS} else "tests"
    owners = file_owners(suite)
    # Keep the plugin modules' collection order: some install shared Hermes
    # stubs at import time. Personas already run in isolation.
    paths = [suite]
    if lane == "personas":
        paths = ["tests/test_pulse_personas.py"]
    else:
        for path, owner in sorted(owners.items()):
            if owner == "personas":
                paths.append(f"--ignore={path.as_posix()}")
            elif owner != lane:
                paths.append(f"--deselect={path.relative_to(suite).as_posix()}::")
    return subprocess.call(
        [sys.executable, "-m", "pytest", f"--rootdir={suite}", *paths, *pytest_args],
        cwd=ROOT,
    )


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
