"""SQLite schema and additive migrations for Pulse state."""

from __future__ import annotations

import sqlite3

# ``items.profile`` and ``watermarks.profile`` are "" for the profile the
# store belongs to, else the other profile's name (pulse_report.profile_homes).
# ``attempts.session_key`` holds the home chat's stored session id (the
# column kept its first name so a store from the first build still opens).
_SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS attempts (
    attempt_id TEXT PRIMARY KEY,
    item_id TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    kind TEXT NOT NULL,
    tag TEXT NOT NULL UNIQUE,
    text TEXT NOT NULL,
    session_key TEXT NOT NULL,
    state TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    turn_id TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    -- What its turn looked up (pulse_tools labels, JSON; "" for nothing).
    looked TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS attempts_state ON attempts(state);
CREATE TABLE IF NOT EXISTS outcomes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,
    session_id TEXT NOT NULL DEFAULT '',
    turn_id TEXT NOT NULL DEFAULT '',
    task_id TEXT NOT NULL DEFAULT '',
    tool_call_id TEXT NOT NULL DEFAULT '',
    tool TEXT NOT NULL,
    action TEXT NOT NULL DEFAULT '',
    label TEXT NOT NULL DEFAULT '',
    args_digest TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    error_type TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    ids_json TEXT NOT NULL DEFAULT '{}',
    duration_ms INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS outcomes_at ON outcomes(at);
CREATE TABLE IF NOT EXISTS report_ratings (
    attempt_id TEXT PRIMARY KEY,
    items_json TEXT NOT NULL,
    ratings_json TEXT NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS outcomes_session ON outcomes(session_id);
CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    profile TEXT NOT NULL,
    chat_id TEXT NOT NULL,
    message_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    -- The model's own words: only ``evidence`` is checked against the chat.
    text TEXT NOT NULL,
    evidence TEXT NOT NULL,
    explicit INTEGER NOT NULL,
    due TEXT NOT NULL DEFAULT '',
    due_at REAL,
    mentioned_at REAL NOT NULL,
    recorded_at REAL NOT NULL,
    valid_from REAL NOT NULL,
    valid_to REAL,
    superseded_at REAL,
    superseded_by INTEGER,
    status TEXT NOT NULL DEFAULT 'open',
    closed_by TEXT NOT NULL DEFAULT '',
    closed_at REAL,
    -- A fact about a date that comes back every year (pulse_dates): "MM-DD",
    -- or "YYYY-MM-DD" with the year it began; "" for none. Such a fact has
    -- no due date, so it never expires.
    every_year TEXT NOT NULL DEFAULT '',
    -- What that date is: birthday, anniversary or other.
    occasion TEXT NOT NULL DEFAULT '',
    -- A deadline memory found in the Shortcuts inbox (pulse_memory.read_inbox):
    -- the event it came from, "<device>/<event id>", and who that event is from;
    -- "" for what came from a chat.
    from_inbox TEXT NOT NULL DEFAULT '',
    sender TEXT NOT NULL DEFAULT '',
    -- A commitment or promise said for a place, not a time (pulse_places):
    -- the place's words as said ("Costco", "home"), and whether it's for
    -- arriving there or leaving ("arrive" or "leave"); "" for none.
    place_words TEXT NOT NULL DEFAULT '',
    place_on TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS items_status ON items(status, kind);
CREATE TABLE IF NOT EXISTS watermarks (
    profile TEXT NOT NULL,
    chat_id TEXT NOT NULL,
    message_id INTEGER NOT NULL,
    at REAL NOT NULL,
    failures INTEGER NOT NULL DEFAULT 0,
    retry_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (profile, chat_id)
);
-- Pulse follow-ups (pulse_followup): a check schedule per open promise and
-- the last decision, which `pulse followups` shows as the journal.
CREATE TABLE IF NOT EXISTS followups (
    item_id INTEGER PRIMARY KEY,
    next_check_at REAL,
    checks INTEGER NOT NULL DEFAULT 0,
    failures INTEGER NOT NULL DEFAULT 0,
    decision TEXT NOT NULL DEFAULT '',
    news TEXT NOT NULL DEFAULT '',
    why TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    -- When its news may push (pulse_followup.followup_timing, JSON; "" for
    -- nothing said): when it's useful, whether it's urgent, what held it.
    timing TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS followups_due ON followups(next_check_at);
-- What Pulse brought the user (pulse_learning), for Conduit's Pulse screen,
-- with the user's rating of each.
CREATE TABLE IF NOT EXISTS cards (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    item_id INTEGER,
    -- The loudness it went out at: push, screen or brief; or ``moment``
    -- (MOMENT) while it waits, off the screen, for an arrival or departure.
    level TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    quote TEXT NOT NULL DEFAULT '',
    news TEXT NOT NULL DEFAULT '',
    why TEXT NOT NULL DEFAULT '',
    profile TEXT NOT NULL DEFAULT '',
    chat_id TEXT NOT NULL DEFAULT '',
    chat_title TEXT NOT NULL DEFAULT '',
    message_id INTEGER,
    -- A report item's kind (pulse_report.KINDS) on a "noticed" card.
    topic TEXT NOT NULL DEFAULT '',
    -- The morning brief it went out in (that brief's attempt item id), on
    -- the brief's own card and the held cards it brought.
    brief TEXT NOT NULL DEFAULT '',
    -- Swiped away ("Not now"): off the list, nothing learned.
    dismissed_at REAL,
    -- Not now until a time (later today, tomorrow, next week): when the card
    -- comes back as new (pulse_followup.return_rested).
    rest_until REAL,
    created_at REAL NOT NULL,
    seen_at REAL,
    briefed_at REAL,
    rating TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    rated_at REAL,
    -- The biggest part learning played in bringing it up (pulse_prefs'
    -- Learned.factor, JSON; "" for none), for its Why?.
    learned TEXT NOT NULL DEFAULT '',
    -- Where it came from and how soon it was due as it came up
    -- (pulse_prefs.place and band), which its signals carry once the
    -- journal no longer has its candidate.
    place TEXT NOT NULL DEFAULT '',
    band TEXT NOT NULL DEFAULT '',
    -- Put back with Undo after Pulse marked it done: its chat isn't read
    -- again to mark it (pulse_followup.read_first, found_cards).
    put_back_at REAL,
    -- What the turn that brought it up looked up first (attempts.looked),
    -- for its Why?.
    looked TEXT NOT NULL DEFAULT '',
    -- A suggestion's card (kind "proposal"): its proposals row.
    proposal INTEGER,
    -- A look ahead's pick held for a place (pulse_places, JSON): the saved
    -- place, arrive or leave, until when, and once a moment reached it, when.
    moment TEXT NOT NULL DEFAULT '',
    -- Back once after a Do it that stalled (pulse_followup.come_back):
    -- "unsent" when Do it was left unsent or "not_done" when its checks
    -- found it not done ("" for a card never back) and when that Do it was
    -- tapped. No commas here: SQLite's DROP COLUMN takes one for the column's.
    back TEXT NOT NULL DEFAULT '',
    back_acted_at REAL
);
CREATE INDEX IF NOT EXISTS cards_created ON cards(created_at);
-- What Hermes said in a chat it had just done with a tool (pulse_claims), kept
-- to judge: "reminder", "event", "job" or "message", its words and when it
-- said them, its turn (from the user's message to their next, NULL while
-- there's none), the call that backed it ("" for none) and the turn's calls
-- as digest lines (JSON). One per message and action.
CREATE TABLE IF NOT EXISTS claims (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id TEXT NOT NULL,
    message_id INTEGER NOT NULL,
    action TEXT NOT NULL,
    text TEXT NOT NULL,
    evidence TEXT NOT NULL,
    said_at REAL NOT NULL,
    turn_from REAL NOT NULL,
    turn_to REAL,
    backed_by TEXT NOT NULL DEFAULT '',
    calls_json TEXT NOT NULL DEFAULT '[]',
    kept_at REAL NOT NULL,
    UNIQUE(chat_id, message_id, action)
);
-- Walking past (pulse_spots): each shop the phone said the user walked
-- into, the watch it was for, and how late iOS told the app (how far inside
-- the circle the fix was, and the estimate made from it). Kept 30 days, and
-- deleted with the moments (Pulse or Where you are off, a wipe).
CREATE TABLE IF NOT EXISTS spot_entries (
    id TEXT PRIMARY KEY,
    device TEXT NOT NULL,
    watch TEXT NOT NULL,
    query TEXT NOT NULL,
    name TEXT NOT NULL,
    at REAL NOT NULL,
    received_at REAL NOT NULL,
    distance_m REAL,
    accuracy_m REAL,
    speed_mps REAL,
    radius_m REAL,
    depth_m REAL,
    late_s REAL,
    -- The watch's intent (pulse_spots.INTENTS), and whether the fix said the
    -- user was close enough for it (an entry that wasn't makes no moment).
    intent TEXT NOT NULL DEFAULT 'opportunity',
    confirmed INTEGER NOT NULL DEFAULT 1,
    -- The moment it became ('' when its watch was gone).
    moment TEXT NOT NULL DEFAULT ''
);
-- What ratings taught Pulse (pulse_learning): each row changes what Pulse
-- does until it's undone.
CREATE TABLE IF NOT EXISTS lessons (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    what TEXT NOT NULL,
    value TEXT NOT NULL DEFAULT '',
    profile TEXT NOT NULL DEFAULT '',
    chat_id TEXT NOT NULL DEFAULT '',
    card_id INTEGER,
    cause TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    undone_at REAL
);
-- Cards the user marked done on the Pulse screen (pulse_learning.done),
-- with what the item and its checks were before, if one is behind the card,
-- so Undo puts them back.
CREATE TABLE IF NOT EXISTS card_done (
    card_id INTEGER PRIMARY KEY,
    done_at REAL NOT NULL,
    -- "user" (Done on the screen) or "pulse" (it saw the chat get it done after Do it).
    done_by TEXT NOT NULL DEFAULT 'user',
    prior_json TEXT NOT NULL DEFAULT '{}'
);
-- Do it on a card (pulse_followup.check_acts): once the chat has answered,
-- Pulse reads it and marks the card done if it got done.
CREATE TABLE IF NOT EXISTS card_acts (
    card_id INTEGER PRIMARY KEY,
    acted_at REAL NOT NULL,
    check_at REAL,
    checks INTEGER NOT NULL DEFAULT 0,
    outcome TEXT NOT NULL DEFAULT '',
    why TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS backfill_marks (
    profile TEXT NOT NULL,
    chat_id TEXT NOT NULL,
    message_id INTEGER NOT NULL,
    at REAL NOT NULL,
    failures INTEGER NOT NULL DEFAULT 0,
    retry_at REAL NOT NULL DEFAULT 0,
    window_from REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (profile, chat_id)
);
-- Everything a report's candidate list put in front of Pulse
-- (pulse_candidates), what it decided about each, and why: kept 30 days, so
-- "why didn't you tell me about X?" has an answer as well as "why that?".
CREATE TABLE IF NOT EXISTS candidates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    created_at REAL NOT NULL,
    -- "memory": a remembered item the report listed (or kept out);
    -- "model": something else the report's model found.
    origin TEXT NOT NULL,
    item_id INTEGER,
    kind TEXT NOT NULL,
    profile TEXT NOT NULL DEFAULT '',
    chat_id TEXT NOT NULL DEFAULT '',
    -- Where the model found it: chat, calendar, reminders, notes, jobs or tools.
    source TEXT NOT NULL DEFAULT '',
    area TEXT NOT NULL DEFAULT '',
    due_at REAL,
    actionable INTEGER,
    -- The model's guess at how useful it is now (1-5), its own pick under
    -- the user's bar, and its one-word reason to leave it out.
    value INTEGER,
    bring_up INTEGER NOT NULL DEFAULT 0,
    skip TEXT NOT NULL DEFAULT '',
    -- What it would tell the user (or the remembered item's own text).
    text TEXT NOT NULL DEFAULT '',
    -- Why now, and where it came from, in its words to the user: the card's Why?.
    why TEXT NOT NULL DEFAULT '',
    decision TEXT NOT NULL,
    rank INTEGER,
    card_id INTEGER,
    -- The user asked to be reminded of it (a found candidate's flag).
    asked INTEGER,
    -- How the router saw it (pulse_candidates.route): how soon it was due
    -- (pulse_prefs.band), where it came from (pulse_prefs.place), its score,
    -- the biggest part learning played in it (JSON, "" for none), whether it
    -- was a floor, and the loudness it came up at ("" when it didn't).
    band TEXT NOT NULL DEFAULT '',
    place TEXT NOT NULL DEFAULT '',
    score REAL,
    factor TEXT NOT NULL DEFAULT '',
    floor INTEGER NOT NULL DEFAULT 0,
    level TEXT NOT NULL DEFAULT '',
    -- What a look ahead's candidate is about (pulse_ahead): for a yearly
    -- date at a lead time, the date and the lead time, so each comes up
    -- once a year; "" for the rest.
    ref TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS candidates_run ON candidates(run_id);
CREATE INDEX IF NOT EXISTS candidates_created ON candidates(created_at);
-- What the user did with cards (pulse_prefs): one row per card and kind of
-- signal (a thumb, Do it by how far it got, Done), with the card's kind,
-- place and band as it came up, and when it was pushed if it was. Pulse's
-- learning is recomputed from these, so taking one back is exact.
CREATE TABLE IF NOT EXISTS signals (
    card_id INTEGER NOT NULL,
    what TEXT NOT NULL,
    at REAL NOT NULL,
    useful REAL NOT NULL DEFAULT 0,
    weight REAL NOT NULL DEFAULT 0,
    kind TEXT NOT NULL DEFAULT '',
    place TEXT NOT NULL DEFAULT '',
    band TEXT NOT NULL DEFAULT '',
    pushed REAL,
    PRIMARY KEY (card_id, what)
);
CREATE INDEX IF NOT EXISTS signals_at ON signals(at);
-- Pulse's suggestions (pulse_proposals): a calendar add a Pulse turn asked
-- for, checked and kept instead of made, which its card adds with one tap.
CREATE TABLE IF NOT EXISTS proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    attempt_id TEXT NOT NULL,
    -- add_event or add_reminder, and its fields as the phone gets them.
    kind TEXT NOT NULL,
    fields TEXT NOT NULL,
    -- The phone it goes to, and the profile whose phone store has it.
    device TEXT NOT NULL,
    profile TEXT NOT NULL DEFAULT '',
    -- What its card says, written by code from the fields.
    line TEXT NOT NULL,
    -- waiting, approved, dismissed or expired. Add's change and Undo's
    -- delete get their ids here before the phone store is asked for them,
    -- at decided_at and undo_at; asked_at once it has Add's.
    state TEXT NOT NULL DEFAULT 'waiting',
    change_id TEXT NOT NULL DEFAULT '',
    undo_id TEXT NOT NULL DEFAULT '',
    card_id INTEGER,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    decided_at REAL,
    asked_at REAL,
    undo_at REAL
);
CREATE INDEX IF NOT EXISTS proposals_attempt ON proposals(attempt_id);
-- Arrivals at and departures from the user's saved places, as the location
-- store told Pulse (pulse_places), kept a day: what each made due, or why
-- it made nothing. One from a phone that keeps no history keeps only its
-- id and when it was handled.
CREATE TABLE IF NOT EXISTS moments (
    id TEXT PRIMARY KEY,
    place_id TEXT NOT NULL DEFAULT '',
    place TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT '',
    -- "arrive" or "leave".
    event TEXT NOT NULL DEFAULT '',
    at REAL NOT NULL,
    received_at REAL NOT NULL,
    keep INTEGER NOT NULL DEFAULT 1,
    -- A shop walked into (pulse_spots): the narrowest intent the phone's fix
    -- was close enough for ('' for a saved place).
    reach TEXT NOT NULL DEFAULT '',
    handled_at REAL,
    -- What it did (pulse_places.handle, JSON): the items it made due, or why none.
    outcome TEXT NOT NULL DEFAULT ''
);
"""


# Card columns added after the first build, oldest first, with their types.
# Columns a table gained after stores existed, added to a store from before.
_ADDED_COLUMNS = (
    ("cards", "topic", "TEXT NOT NULL DEFAULT ''"),
    ("cards", "brief", "TEXT NOT NULL DEFAULT ''"),
    ("cards", "dismissed_at", "REAL"),
    ("cards", "rest_until", "REAL"),
    ("candidates", "why", "TEXT NOT NULL DEFAULT ''"),
    ("candidates", "asked", "INTEGER"),
    ("candidates", "band", "TEXT NOT NULL DEFAULT ''"),
    ("candidates", "place", "TEXT NOT NULL DEFAULT ''"),
    ("candidates", "score", "REAL"),
    ("candidates", "factor", "TEXT NOT NULL DEFAULT ''"),
    ("candidates", "floor", "INTEGER NOT NULL DEFAULT 0"),
    ("candidates", "level", "TEXT NOT NULL DEFAULT ''"),
    ("cards", "learned", "TEXT NOT NULL DEFAULT ''"),
    ("cards", "place", "TEXT NOT NULL DEFAULT ''"),
    ("cards", "band", "TEXT NOT NULL DEFAULT ''"),
    ("followups", "timing", "TEXT NOT NULL DEFAULT ''"),
    ("cards", "put_back_at", "REAL"),
    ("items", "every_year", "TEXT NOT NULL DEFAULT ''"),
    ("items", "occasion", "TEXT NOT NULL DEFAULT ''"),
    ("candidates", "ref", "TEXT NOT NULL DEFAULT ''"),
    ("items", "from_inbox", "TEXT NOT NULL DEFAULT ''"),
    ("items", "sender", "TEXT NOT NULL DEFAULT ''"),
    ("attempts", "looked", "TEXT NOT NULL DEFAULT ''"),
    ("cards", "looked", "TEXT NOT NULL DEFAULT ''"),
    ("cards", "proposal", "INTEGER"),
    ("items", "place_words", "TEXT NOT NULL DEFAULT ''"),
    ("items", "place_on", "TEXT NOT NULL DEFAULT ''"),
    ("cards", "moment", "TEXT NOT NULL DEFAULT ''"),
    ("cards", "back", "TEXT NOT NULL DEFAULT ''"),
    ("cards", "back_acted_at", "REAL"),
    ("moments", "reach", "TEXT NOT NULL DEFAULT ''"),
    ("attempts", "text_sha", "TEXT NOT NULL DEFAULT ''"),
    ("cards", "look", "TEXT NOT NULL DEFAULT ''"),
    ("cards", "subject", "TEXT NOT NULL DEFAULT ''"),
    ("cards", "updated_at", "REAL"),
    ("candidates", "pick", "TEXT NOT NULL DEFAULT ''"),
    ("candidates", "subject", "TEXT NOT NULL DEFAULT ''"),
    ("followups", "pick", "TEXT NOT NULL DEFAULT ''"),
    # The chat Do it used for a card from no chat, when the app named one
    # (a bot's Bot Chat, in the bot's profile): the act check reads it.
    ("card_acts", "chat_profile", "TEXT"),
    ("card_acts", "chat_id", "TEXT NOT NULL DEFAULT ''"),
    # Do it opened a new chat in place of the card's own (issue 3827): the act
    # check finds it by its subject and reads the card's chat with the others.
    ("card_acts", "new_chat", "INTEGER NOT NULL DEFAULT 0"),
    # Something the user asked Pulse to bring up (pulse_asks): where they
    # asked, "chat" or "screen"; "" for what memory found.
    ("items", "asked", "TEXT NOT NULL DEFAULT ''"),
)


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {
        row[1] for row in conn.execute(f"PRAGMA table_info({table})")
    }  # a table _ADDED_COLUMNS names
