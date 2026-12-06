"""A call watch's tool names, schemas and limits."""

from __future__ import annotations

from typing import Any

SETUP_TOOL = "conduit_call_watch"


REPORT_TOOL = "conduit_watch_report"


# The report as a tool_call batch, for a run where the tool is behind Tool Search.
REPORT_EXAMPLE = (
    f'tool_call {{"calls": [{{"name": "{REPORT_TOOL}", "arguments": {{"happening": false, '
    '"saw": "One short sentence of what you saw"}}]}'
)


# Said right after the example (Furina's report, 2026-11-21: step-3.7-flash put
# the fields under "parameters", which tool_call drops, or named the wrapper
# "call_tool", and resent the same call when told an argument was missing).
REPORT_SHAPE = (
    f'Copy that shape exactly: the wrapper tool is named tool_call (never "call" or "call_tool"), '
    f'the inner name is exactly {REPORT_TOOL}, and the fields sit under arguments, never "parameters".'
)


REPORT_RETRY = (
    "If its answer says an argument is missing, the shape was wrong, not the value: don't resend the "
    "same call. Send it again with the fields under arguments, exactly as in the example."
)


TOOLSET = "conduit"


NAME_PREFIX = "Call watch: "


# Watches set up before 0.17.0 load the calling skill.
OLDER_SKILL = "conduit_push:calling-the-user"


SETTINGS_LINK = "[Calls from Hermes](conduit://settings/calls)"


# Which run_prompt a watch's job carries. Raise it when run_prompt changes:
# each watch's next run puts the new one on its job (run_note).
PROMPT_VERSION = 4


MAX_WATCHES = 20


MAX_WHAT_CHARS = 60


MAX_HOW_CHARS = 600


MAX_UNLESS_CHARS = 300


MAX_SAW_CHARS = 200


MAX_FOR_MINUTES = 24 * 60


EVERY_BOUNDS = (5, 24 * 60)


# An incident no run has seen for this long (and three checks) starts over.
STALE_S = 30 * 60


# What the store keeps of a watch.
CONFIG_KEYS = ("what", "how", "for_minutes", "every_minutes", "hours", "unless", "once")


# What counts as happening: a change to one starts an open incident over.
EVENT_KEYS = ("what", "how", "for_minutes", "hours", "unless")


_WATCH_FIELDS: dict[str, Any] = {
    "id": {"type": "string", "description": "To change an existing watch: its id, from list."},
    "what": {
        "type": "string",
        "description": (
            'A few words naming what\'s watched ("homelab down"). The job is named "Call watch: " and '
            "these words; the same words always mean the same watch."
        ),
    },
    "how": {
        "type": "string",
        "description": (
            "How a run checks it, on its own: the command, address or page, and what counts as "
            'happening ("ping 192.168.1.10; down when none of 3 pings answer").'
        ),
    },
    "for_minutes": {
        "type": "integer",
        "description": (
            'How long it must keep happening before the call: 10 for "down for more than 10 '
            'minutes". 0 calls on the first check that sees it.'
        ),
    },
    "hours": {
        "type": "string",
        "description": (
            'When calls are allowed, local time, as HH:MM-HH:MM: "09:00-24:00" for "never before '
            '9 am", "08:00-22:00" for "not at night". Leave it out for any time.'
        ),
    },
    "unless": {
        "type": "string",
        "description": (
            'Other limits the user gave, in their words ("not during planned maintenance"). A run '
            "that sees one of these doesn't count it."
        ),
    },
    "once": {
        "type": "boolean",
        "description": (
            'true for something that comes once and then stays true: a time ("call me at 12:46"), '
            "results being certified, a parcel arriving. The watch stops after its call, so a run "
            "that reads it differently later can't ring again. Leave it out for something that can "
            "happen again (an outage), which calls again each time it stops and starts over."
        ),
    },
    "every_minutes": {
        "type": "integer",
        "description": (
            "How often to check, 5 or more. Leave it out for something that can happen any minute "
            '(it follows from for_minutes). For something slow, check every few hours ("results '
            'certified": 240).'
        ),
    },
}


SETUP_SCHEMA: dict[str, Any] = {
    "name": SETUP_TOOL,
    "description": (
        "Phone the user later through Conduit, when something happens: call watches. "
        'A call watch is a scheduled check that calls the user when what it watches happens ("call me '
        'if the homelab is down for more than 10 minutes"), or a one-time event or time comes ("call me '
        'when the results are certified", "call me at 12:46": set once, so it stops after its call). Use it '
        "whenever the user wants a call about something after this turn, rather than a job that only sends a "
        "message (for arriving at or leaving a place, use a place rule with a call). This tool writes and keeps the scheduled jobs; you "
        "only describe each watch. action set: add one watch, or change it (the same `what` is the same "
        "watch, never a second one). action sync: when the user sends their What's worth a call note, pass "
        "every watch the note describes, each with the note's limits that apply to it; it changes the ones "
        "that exist, adds the missing ones, and lists the ones the note no longer mentions. action list: "
        "the watches. action remove: stop one, only after the user says yes. If you don't know how to check "
        "something (which address, which page), ask the user first. Never a way to call now: for a call "
        'about this turn ("call me", "call me when it\'s done"), use conduit_call_user.'
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["list", "set", "sync", "remove"]},
            "watch": {
                "type": "object",
                "description": "For set: the watch.",
                "properties": _WATCH_FIELDS,
                "required": ["what", "how"],
            },
            "watches": {
                "type": "array",
                "description": "For sync: every watch the note describes.",
                "items": {
                    "type": "object",
                    "properties": _WATCH_FIELDS,
                    "required": ["what", "how"],
                },
            },
            "id": {"type": "string", "description": "For remove: the watch's id, from list."},
        },
        "required": ["action"],
    },
}


REPORT_SCHEMA: dict[str, Any] = {
    "name": REPORT_TOOL,
    "description": (
        "Only in a run of a call watch: report what this check found. The plugin keeps track of how long it "
        "has been happening, the hours the user allows calls and whether you already called, places the call "
        "when it's time, and tells you exactly what to reply. Call it once per run, after checking."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "happening": {
                "type": "boolean",
                "description": "True if the watched thing is happening right now.",
            },
            "saw": {
                "type": "string",
                "description": (
                    "Give it on every report, happening or not: one short spoken sentence of what you "
                    "saw, said first if this calls the user, "
                    "so never tell them to pick up (\"The homelab doesn't answer pings; the router "
                    'is down too."). No markdown, links or secrets.'
                ),
            },
        },
        # None required: Hermes refuses a call that leaves out a required
        # argument before this plugin sees it, with an answer that names the
        # schema's "parameters", and a model that put its fields under
        # "parameters" (tool_call drops them) resent the same call (Furina's
        # report, 2026-11-21). Missing, happening gets this plugin's own
        # answer with the call to copy (_report); a missing saw is filled in.
        "required": [],
    },
}
