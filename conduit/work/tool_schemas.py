"""Tool schemas and shared guidance for workstream links."""

from ... import directory_tool  # ty: ignore[import-not-found]
from . import work_coord, work_models, work_store

ASK_CHARS = work_store.GOAL_CHARS
ANSWER_CHARS = work_store.RESULT_CHARS

# A work link is Conduit's link, then Hermes Desktop's @session reference
# (_link). A model that writes the link in its own words drops the second,
# and on Desktop the workstream can't be opened (Eric 2026-11-04).
LINK_RULE = (
    "Put a work link in your reply's text as it is written, with the @session reference after it when it has one, "
    "never in a code block or reworded: Conduit opens the first part, Hermes Desktop the second."
)

_REF_SCHEMA = {"type": "string", "description": "The work's ref, as work_list shows it (W1, A1)."}
SCHEMAS: dict[str, dict] = {
    "work_list": {
        "name": "work_list",
        "description": (
            "List the work you coordinate as this bot, with status and latest results. "
            "That's your workstreams (W1, W2...) and asks between bots (A1...). Use it before starting something, to find "
            "work that's already on it. In a workstream: this bot's other workstreams, to read only. "
            + LINK_RULE
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "filter": {
                    "type": "string",
                    "enum": ["active", "recent", "all"],
                    "description": "active (default): still working, waiting, or ready for the user to "
                    "look at; recent: also finished; all: also closed.",
                },
                "query": {
                    "type": "string",
                    "description": "Only work whose title or goal has these words.",
                },
            },
            "required": [],
        },
    },
    "work_start": {
        "name": "work_start",
        "description": (
            "Start a workstream: a background chat of this bot's that does a task for you. "
            "It has this bot's tools, and you stay free to talk with the user meanwhile. Give it a short title and full "
            "instructions. Its result comes back to you as a work update; started from a group room, it's "
            "posted back in that room for you to pass on. If open work looks like the "
            "same task or covers part of it (the same files, most of the same words), it is returned "
            "first with why; send it there with work_send, or call again with new=true to start "
            "anyway. A "
            "workstream can't ask other bots: if it needs one, ask yourself with work_ask and for set "
            "to its ref, and don't tell it to use work_ask."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "title": {
                    "type": "string",
                    "description": "A few words the user will recognise, like Login bug.",
                },
                "instructions": {
                    "type": "string",
                    "description": "Everything the workstream needs to do the task.",
                },
                "cwd": {
                    "type": "string",
                    "description": (
                        "Optional folder to work in, one that exists. Left out, "
                        "it works where this bot's chats do."
                    ),
                },
                "worktree": {
                    "type": "boolean",
                    "description": (
                        "Work in a git worktree of its own, on a branch of "
                        "its own, made from the repository cwd is in: for a "
                        "coding task, above all when other work is in the "
                        "same repository."
                    ),
                },
                "ask": {
                    "type": "string",
                    "description": (
                        "When this is for an ask another bot sent you (A2): its "
                        "ref, so the user's message it carried goes along as theirs."
                    ),
                },
                "new": {
                    "type": "boolean",
                    "description": "Start even though similar open work exists.",
                },
                "model": {
                    "type": "string",
                    "description": (
                        "Only when the user's own words name a model for this work (what they said, their SOUL.md, "
                        "your notes): the model this one workstream runs on instead of the Workstream Model the user "
                        "set, as Hermes' /model takes it, like opus or anthropic:claude-opus-5-5. Never pick one "
                        "yourself; left out, it runs on the Workstream Model."
                    ),
                },
                "reasoning_effort": {
                    "type": "string",
                    "enum": list(work_models.REASONING),
                    "description": ("With model, only when the user's words name a level too."),
                },
            },
            "required": ["title", "instructions"],
        },
    },
    "work_send": {
        "name": "work_send",
        "description": (
            "Send a follow-up, a correction or more to do into one of your workstreams. how: auto "
            "(default: a new turn when it's idle, redirects it when it's working), add (adds to the turn "
            "it's working on without changing direction) or after (queued until it's done). Its next report "
            "goes where you send from: sent from a group room, it's posted in that room; from your Bot "
            "Chat, it comes back there. A workstream waiting on the user's answer to its question takes "
            "what you send, from a turn the user's own message started, as that answer: pass on what "
            "they said. An approval it waits on isn't answered this way."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "ref": _REF_SCHEMA,
                "text": {"type": "string", "description": "What to tell it."},
                "how": {"type": "string", "enum": ["auto", "add", "after"]},
                "ask": {
                    "type": "string",
                    "description": (
                        "When this is for an ask another bot sent you (A2): its "
                        "ref, so the user's message it carried goes along as theirs."
                    ),
                },
                "title": {
                    "type": "string",
                    "description": (
                        "A new title for it, a few words the user will recognise, like Login bug: when its title doesn't "
                        "say what it's doing, as one the plugin started from the user's first words."
                    ),
                },
            },
            "required": ["ref", "text"],
        },
    },
    "work_stop": {
        "name": "work_stop",
        "description": (
            "Stop the turn a workstream is working on, and the background agents it started. It stays "
            "open: work_send continues it."
        ),
        "parameters": {"type": "object", "properties": {"ref": _REF_SCHEMA}, "required": ["ref"]},
    },
    "work_read": {
        "name": "work_read",
        "description": (
            "Read a workstream: its status, its latest result and, if asked, its messages. "
            "With transcript=true it returns its latest messages. A workstream can read the bot's other workstreams this way, never change them. "
            + LINK_RULE
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "ref": _REF_SCHEMA,
                "transcript": {"type": "boolean", "description": "Also its latest messages."},
            },
            "required": ["ref"],
        },
    },
    "work_close": {
        "name": "work_close",
        "description": (
            "Mark work as done with: it moves to the user's Resolved list in Conduit. "
            "It leaves your work updates and the active list. Nothing is deleted: the user can reopen it, and "
            "work_send reopens it. Work the user pinned stays open until they resolve it, and a workstream they "
            "reopened until they resolve it or it runs again."
        ),
        "parameters": {"type": "object", "properties": {"ref": _REF_SCHEMA}, "required": ["ref"]},
    },
    "work_ask": {
        "name": "work_ask",
        "description": (
            "Ask another of the user's bots on this Hermes a question or for some work. "
            "That bot's coordinator does it its own way and answers; the answer comes back to you as a "
            "work update, or into the workstream named in for. Don't wait for it. The user's message "
            "you're answering goes along, quoted as theirs, so their go-ahead reaches that bot. Only you can ask: when "
            "one of your workstreams needs another bot, ask for it with for. A bot whose workstreams are off takes "
            "no asks: message it with message_agent."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "bot": {
                    "type": "string",
                    "description": "The bot to ask, by its name (Nahida) or its profile.",
                },
                "text": {
                    "type": "string",
                    "description": "The question or the work, with everything it needs.",
                },
                "for": {
                    "type": "string",
                    "description": (
                        "The ref of your workstream that needs the answer (W4), if "
                        "one does: the answer goes straight into it (to you instead while it's "
                        "interrupted, waiting on the user)."
                    ),
                },
                "about": {
                    "type": "string",
                    "description": (
                        "To ask the bot that asked you something back: the ref of "
                        "its open ask (A3) that you need this to answer. That ask "
                        "stays open; answer it with work_reply once you know."
                    ),
                },
                "entry": directory_tool.ENTRY_ASK_SCHEMA,
            },
            "required": ["bot", "text"],
        },
    },
    "work_reply": {
        "name": "work_reply",
        "description": (
            "Answer an ask another bot sent you (its ref, like A2). "
            "Answer in your words with text, or with one of your workstreams' reports with from (W7), "
            f"or both, up to {ANSWER_CHARS:,} characters together; put longer detail in a file and give "
            "its path. It goes back to the bot that asked and closes the ask: to ask that bot something "
            "first, use work_ask with about."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "ref": _REF_SCHEMA,
                "text": {"type": "string", "description": "Your answer."},
                "from": {
                    "type": "string",
                    "description": "A workstream whose report is the answer (W7).",
                },
                "entry_state": directory_tool.ENTRY_STATE_SCHEMA,
                "moved_to": {
                    "type": "string",
                    "description": "With entry_state moved: the bot that has it now.",
                },
            },
            "required": ["ref"],
        },
    },
    "work_tell": {
        "name": "work_tell",
        "description": (
            "Tell another of the user's bots on this Hermes something, with no answer owed. "
            "A status, a result or a heads-up reaches that bot's Bot Chat as a work update, without "
            "opening an ask. Only you can tell; for a question or work, use work_ask. A bot whose workstreams "
            "are off takes no notes: message it with message_agent."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "bot": {
                    "type": "string",
                    "description": "The bot to tell, by its name (Nahida) or its profile.",
                },
                "text": {
                    "type": "string",
                    "description": f"What to tell it, up to {ASK_CHARS:,} characters.",
                },
            },
            "required": ["bot", "text"],
        },
    },
}
SCHEMAS["work_note"] = {
    "name": "work_note",
    "description": (
        "Keep notes on the user's work that every new workstream of this bot reads. "
        "Facts and preferences every new workstream should know (their projects, how they like "
        "things done). how: add (default) adds a line, replace "
        "rewrites them all (up to 3,000 characters), clear empties them. Workstreams can't change them; when one reports "
        "something lasting, note it here."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "text": {
                "type": "string",
                "description": "The line to add, or all the notes for replace.",
            },
            "how": {"type": "string", "enum": ["add", "replace", "clear"]},
        },
    },
}
SCHEMAS["work_propose"] = work_coord.SCHEMA
SCHEMAS["work_directory"] = directory_tool.SCHEMA
SCHEMAS["work_progress"] = {
    "name": "work_progress",
    "description": (
        "Only in a workstream: your task checklist, which the user and coordinator see. "
        "Each call with steps replaces the whole list (up to 12 steps of a few words each). Mark a step done, doing or todo. Set ready=true when what "
        "you made is something the user should look at before it's used (a draft, a diff, a plan). Set screen "
        "when a step needs the user on the bot's screen (a sign-in, 2FA, a CAPTCHA, a payment). "
        "found, assumes and changed tell the coordinator, as you work, what other workstreams may "
        "need to know; they can be sent alone, without steps."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "steps": {
                "type": "array",
                "description": "The steps, in order.",
                "items": {
                    "type": "object",
                    "properties": {
                        "step": {"type": "string", "description": "A few words."},
                        # No enum: Hermes refuses the whole call for a state outside one,
                        # and models write "pending" or "in_progress" (_PROGRESS_ALSO).
                        "state": {"type": "string", "description": "done, doing or todo."},
                    },
                    "required": ["step", "state"],
                },
            },
            "ready": {
                "type": "boolean",
                "description": (
                    "Your result is for the user to look at. Left out, it stays "
                    "as you last set it this turn."
                ),
            },
            "screen": {
                "type": "string",
                "description": (
                    "What the user needs to do on the bot's screen before you can "
                    'go on ("Sign in to GitHub"), when a step needs them there '
                    "(a sign-in, 2FA, a CAPTCHA, a payment), on a Linux host with "
                    "a bot screen. End your turn after it; they tell you to "
                    "continue. Empty clears it."
                ),
            },
            "found": {
                "type": "string",
                "description": (
                    "Something you learned that other work may depend on, with "
                    'what showed it ("GET /v1/users now returns 410 Gone").'
                ),
            },
            "assumes": {
                "type": "string",
                "description": (
                    "Something you're building on that someone else could "
                    'change, or that what you write promises ("the export '
                    'stays CSV", "offline sync ships in 1.4").'
                ),
            },
            "changed": {
                "type": "string",
                "description": (
                    "Something shared you changed: an API, a schema, a file or a branch others use."
                ),
            },
            "holds": directory_tool.HOLDS_SCHEMA,
        },
        "required": [],
    },
}
EMOJI = {
    "work_list": "🗂️",
    "work_start": "🚀",
    "work_send": "✉️",
    "work_stop": "⏹️",
    "work_read": "📖",
    "work_close": "✅",
    "work_ask": "🤝",
    "work_reply": "↩️",
    "work_tell": "💬",
    "work_progress": "☑️",
    "work_note": "📝",
    "work_propose": "🙋",
    "work_directory": directory_tool.EMOJI,
}
