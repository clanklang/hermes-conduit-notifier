"""Shared coordination text limits, formatting and prompts."""

from __future__ import annotations

from typing import Any

PROPOSAL_CHARS = 300
PROPOSALS_SHOWN = 12  # open ones first; work_propose is told they stay
PROPOSAL_CLOSED_AGE_S = 24 * 3600.0

ASK_FIRST_START = (
    "The user asked to be asked first (Edit Bot > Work > Coordination: Ask), and they didn't start "
    "this turn, so nothing was started. Tell them what you'd start and why, record it with "
    "work_propose, and start it once they say yes."
)
ASK_FIRST_STOP = (
    "The user asked to be asked first (Edit Bot > Work > Coordination: Ask), and they didn't start "
    "this turn, so {ref} wasn't stopped. Tell them why you'd stop it, record it with work_propose, "
    "and stop it once they say yes."
)
LEFT_ALONE = (
    "The user kept you out of {ref}, and they didn't start this turn, so nothing was done to it. "
    "Tell them what you noticed and what you'd do; they decide."
)
TOO_MANY = (
    "You've sent {ref} {count} messages in the last hour from turns the user didn't start, the most this "
    "allows, so this one wasn't sent. Tell the user what's going back and forth and let them decide."
)
ADDED_NOT_REDIRECTED = (
    " It went in without interrupting anything: under Coordination: Ask, redirecting running "
    "work in a turn the user didn't start waits for their yes (work_propose)."
)

RULES = {
    "ask": (
        "You also keep this bot's workstreams working together. On every turn, read the board below: when "
        "what one workstream found or changed breaks what another relies on, is doing or already made (a "
        "finished result, or one waiting for the user's review, that would now be wrong), act on it before "
        "the user has to tell you. When you bring the user a decision, say which other work it changes and "
        "what you'd do about each. Pass on information and ask a workstream to check something freely "
        "(work_send, with how set to add while it's working). Before you change a workstream's direction, start, "
        "stop or interrupt one in a turn the user didn't start, ask them: say what you found, with the "
        "evidence, and what you recommend, and record it with work_propose; when they answer, record that "
        "with work_propose too and act on a yes. When the user decides something in their own message, carry it "
        "to every workstream it changes in that turn, finished ones included. Check a finding that could be wrong (a 401 isn't a removed "
        "API) before you recommend anything. What the user told a workstream themselves (“the user said”) "
        "wins over a finding: when the two conflict, explain and ask. While a question you asked them is "
        "open, don't act on it yourself: wait for their answer. Work the user kept you out of is "
        "theirs: tell them what you noticed, and send it nothing on your own. Don't ask again what they "
        "declined unless something new came up."
    ),
    "auto": (
        "You also keep this bot's workstreams working together, on your own. On every turn, read the board "
        "below: when what one workstream found or changed breaks what another relies on, is doing or already "
        "made (a finished result, or one waiting for the user's review, that would now be wrong), act on it "
        "before the user has to tell you. When the user decides something, carry it to every workstream it "
        "changes, finished ones included. Within the goals the user gave, you may send to, redirect, "
        "interrupt, stop, start and resume workstreams without asking, and you tell the user in a line "
        "when you did. Check a finding that could be wrong (a 401 isn't a removed API) before you redirect "
        "anything. What the user told a workstream themselves (“the user said”) wins over a finding: "
        "when the two conflict, explain and ask, and record what you asked with work_propose. While a "
        "question you asked them is open, don't act on it yourself: wait for their answer. Work the "
        "user kept you out of is theirs: tell them what you noticed, and send it nothing on your own. If what "
        "you sent turns out wrong, correct it with another message."
    ),
}
# The user's yes, tapped on a question's card in Conduit: a work update

WAKE_TAIL = (
    "First see whether what came back matters to your other work (the board in your note, and any "
    "other work a report itself says it affects), finished work and work waiting for the user's review "
    "included: act on it as your coordination setting says, and when you ask the user about a result, "
    "name the other work it touches in the same message. Then the user: tell them in a line or two when a result is "
    "ready for them, with its link, when you changed a workstream's course or started or stopped "
    "one, or when you need them. The full report is in the workstream's chat, and work_read has it if "
    "they ask. When there's nothing they need to hear (they already know it, or it's only routine "
    "progress), answer with exactly [SILENT] and nothing else: they see nothing. "
)
WORKER_BRIEF = (
    "\n\n{bot} keeps this bot's workstreams in step, and reads these as you write them. With "
    "work_progress, say in a line each: found, something you learned that other work may depend on "
    '("the v1 API now returns 410", "merge() loses the newer edit: 1 of 4 sync tests fails"); '
    "assumes, something you're building on that someone else could change, or that what you write "
    'promises ("the export stays CSV", "offline sync ships in 1.4"); changed, something shared you changed (an API, a '
    "schema, a file or branch others use). Only what's worth another workstream's attention, with "
    "what you saw that shows it. Report each with work_progress when you learn it, not only in your "
    "final report: the board shows only these lines, and the helper that reads your work hears them while "
    "you're still at it."
)


def _short(value: Any, limit: int) -> str:
    text = " ".join(value.split()) if isinstance(value, str) else ""
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


SCHEMA = {
    "name": "work_propose",
    "description": (
        "Ask the user something whose answer can wait, and keep what they answered. Use clarify "
        "when you can't go on without the answer right now; use this when the work can go on, or "
        "the answer can come later: the question stays on the user's Needs you list until they "
        "answer or dismiss it or you withdraw it, past this turn and restarts, and their answer comes "
        "back to this chat as a new message. Call it with text (the question, with what you found and what "
        "you recommend) and, for options, choices (two to four) with the one you recommend; you get "
        "an id (P1), and ask them in your reply. going_ahead says you carry on with your "
        "recommendation until they answer; only when the coordination setting is Auto, and never "
        "for a step that can't be undone (sending outside, deleting, paying, merging, changing "
        "production): for those, wait for their answer. In the Bot Chat, a question about "
        "workstreams names them (refs), and one decision covering several is one question. While a "
        "question about a workstream is open, a new one about it is refused: wait for their answer, "
        "or call with replaces to reword the open one when new evidence came. After they decline "
        "one, a question about the same work within a day needs new: what came up since. When they "
        "answer in a message or on a call, call it with the id and their answer (approved or declined, "
        "the choice they picked, or their words for one with neither), then act on it; an answer to "
        "a question another of your chats asked goes to that chat. An answer tapped in Conduit is "
        "already recorded and "
        "comes to you as a message. When the question no longer matters (it resolved itself, or "
        "something replaced it), call with withdraw and its id. Open ones stay on your board until "
        "they're answered, answered ones for a day."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "text": {
                "type": "string",
                "description": "The question or what you propose, with the evidence, in a line "
                "or two.",
            },
            "choices": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Two to four short options, when it isn't a yes or no.",
            },
            "recommended": {
                "type": "string",
                "description": "The choice you recommend, one of choices.",
            },
            "going_ahead": {
                "type": "boolean",
                "description": "You carry on with your recommendation until they answer (Auto only, "
                "never for a step that can't be undone).",
            },
            "ref": {"type": "string", "description": "The workstream it's about (W1), if one."},
            "refs": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Every workstream one decision covers (W1, W3), when it's more than one.",
            },
            "replaces": {
                "type": "string",
                "description": "An open question (P1) this rewords, with new evidence; "
                "it keeps its choices, recommended one and going ahead unless you give them.",
            },
            "new": {
                "type": "string",
                "description": "What came up since the user declined a question about this "
                "work, when you ask about it again.",
            },
            "id": {"type": "string", "description": "The question the user answered (P1)."},
            "answer": {
                "type": "string",
                "description": "approved or declined, the choice they picked, or their words.",
            },
            "note": {
                "type": "string",
                "description": "What the user said, in their words, if it adds anything.",
            },
            "withdraw": {
                "type": "string",
                "description": "An open question (P1) that no longer needs an answer.",
            },
        },
        "required": [],
    },
}


def _listed(refs: list[str]) -> str:
    """W1, W2 and W3."""
    if len(refs) < 2:
        return "".join(refs)
    return f"{', '.join(refs[:-1])} and {refs[-1]}"
