"""A second profile's plugin answers Conduit's first requests.

A gateway that serves several profiles runs each other profile's plugin in a
plugin host of its own, and the host loads the plugin's routes on the first
request it gets, on that request's thread (Hermes ``plugin_host_child.op_asgi``).
Conduit opens with several requests for a profile at once, and they all have
to be answered: before plugin 0.211.5 the loads threw each other's modules
out and the first requests after every gateway start came back 502.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from test_gateway_listener import SIBLING, listener  # noqa: F401

# What Conduit asks a profile for as it opens (the routes Eric's host logged as refused, 2026-11-29).
FIRST_REQUESTS = ("capabilities", "waiting", "chats/done", "notifications/muted-chats", "voice/tags", "capabilities")


def test_requests_arriving_together_for_a_second_profile_are_all_answered(listener):
    def ask(path: str) -> tuple:
        return (path, *listener.plugin_call(f"{path}?profile={SIBLING}", timeout=90))

    # First in this module, so the second profile's plugin host has loaded nothing yet.
    with ThreadPoolExecutor(len(FIRST_REQUESTS)) as pool:
        answers = list(pool.map(ask, FIRST_REQUESTS))
    unanswered = [(path, status, str(body)[:300]) for path, status, body in answers if status != 200]
    assert not unanswered, unanswered

    # Where they landed: in the second profile's plugin host, not in the launch profile's plugin. Each
    # load of the plugin's routes makes a boot id, so the host's is its own, and it is one for every
    # request: the ones that arrived together shared one load, which the host kept.
    status, launch = listener.plugin_call("capabilities")
    assert status == 200 and launch.get("boot_id"), (status, launch)
    status, later = listener.plugin_call(f"capabilities?profile={SIBLING}")
    assert status == 200 and isinstance(later.get("capabilities"), list), (status, later)
    hosts = {body["boot_id"] for path, _, body in answers if path == "capabilities"} | {later["boot_id"]}
    assert len(hosts) == 1 and launch["boot_id"] not in hosts, (hosts, launch["boot_id"])


def test_profile_host_uses_the_service_policy_and_refuses_when_it_is_missing(listener):
    policy = listener.managed / "conduit-policy.json"
    original = policy.read_text()
    paths = ("terminals/settings", f"terminals/settings?profile={SIBLING}")

    def assert_terminals(enabled):
        for path in paths:
            status, body = listener.plugin_call(path)
            assert status == 200 and body["enabled"] is enabled, (path, status, body)
            if not enabled:
                status, body = listener.plugin_call(path, {"enabled": True})
                assert status == 403 and "host administrator" in body, (path, status, body)

    try:
        policy.write_text('{"mode":"cloud","features":{"TERMINALS":true}}')
        assert_terminals(True)
        for query in ("", f"?profile={SIBLING}"):
            status, body = listener.plugin_call(f"terminals{query}", {"root": str(listener.home)})
            assert status == 403 and "hosted Hermes" in body, (query, status, body)
            status, body = listener.plugin_call(f"terminals/settings{query}", auth=False)
            assert status == 401, (query, status, body)
        policy.write_text('{"mode":"cloud"}')
        assert_terminals(False)
        for query in ("force=true", f"force=true&profile={SIBLING}"):
            status, body = listener.plugin_call(f"self/gateway-work/restart-now?{query}", {})
            assert status == 403 and "host administrator" in body, (query, status, body)
        policy.unlink()
        assert_terminals(False)
    finally:
        policy.write_text(original)
