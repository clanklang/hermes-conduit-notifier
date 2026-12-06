"""Pulse's own state: its settings, every delivery attempt, the outcome ledger and memory.

Pulse (designs/proactivity.md) sends messages as turns in one home chat. This
store keeps what Pulse decided and tried; what Hermes actually did is read
back from Hermes's own state.db (``pulse_hermes``) and written here only as
the attempt's derived state. SQLite in the profile's Hermes home, so the
gateway process (hooks, the probe thread) and the CLI share it.

Never raises into a hook: callers wrap it. Off unless ``enabled`` is set.
"""

from __future__ import annotations

from pathlib import Path

from .store_attempts import AttemptStore
from .store_attempts import in_flight_attempts as in_flight_attempts
from .store_candidate_rows import _brought_rows as _brought_rows
from .store_candidate_rows import _came_up as _came_up
from .store_candidate_rows import _came_up_rows as _came_up_rows
from .store_candidate_rows import _card_open as _card_open
from .store_candidate_rows import _insert_candidates as _insert_candidates
from .store_candidate_rows import _thing_since as _thing_since
from .store_candidate_rows import same_text as same_text
from .store_candidate_rows import same_thing as same_thing
from .store_candidate_rows import things as things
from .store_card_actions import CardActionStore
from .store_cards import CardStore
from .store_file import _STOCK_NOTICED_WHY as _STOCK_NOTICED_WHY
from .store_file import _STOCK_REPORT_WHY as _STOCK_REPORT_WHY
from .store_file import STOCK_WHY_CLEARED as STOCK_WHY_CLEARED
from .store_file import _Closing as _Closing
from .store_followups import FollowupStore
from .store_item_rows import MAX_CHAIN as MAX_CHAIN
from .store_item_rows import _current as _current
from .store_item_rows import _keep as _keep
from .store_item_rows import _mark_cards_done as _mark_cards_done
from .store_item_rows import _prior as _prior
from .store_journal import JournalStore
from .store_learning import LearningStore
from .store_memory import MemoryStore
from .store_moments import MomentStore
from .store_proposals import ProposalStore
from .store_records import _PROPOSAL_MOVES as _PROPOSAL_MOVES
from .store_records import CANDIDATE_COLUMNS as CANDIDATE_COLUMNS
from .store_records import CARD_COLUMNS as CARD_COLUMNS
from .store_records import DELIVERED as DELIVERED
from .store_records import FAILED as FAILED
from .store_records import FINAL as FINAL
from .store_records import IN_FLIGHT as IN_FLIGHT
from .store_records import INCIDENT as INCIDENT
from .store_records import ITEM_COLUMNS as ITEM_COLUMNS
from .store_records import LATE_BY as LATE_BY
from .store_records import LESSON_COLUMNS as LESSON_COLUMNS
from .store_records import MARKS as MARKS
from .store_records import MOMENT as MOMENT
from .store_records import NOT_ADMITTED as NOT_ADMITTED
from .store_records import NOTICED as NOTICED
from .store_records import PULSE as PULSE
from .store_records import QUEUED as QUEUED
from .store_records import REFUSED as REFUSED
from .store_records import RESET as RESET
from .store_records import RUNNING as RUNNING
from .store_records import SUBMITTED as SUBMITTED
from .store_records import UNKNOWN_DIGEST as UNKNOWN_DIGEST
from .store_records import USER as USER
from .store_records import WRONG_TIME as WRONG_TIME
from .store_records import _check_columns as _check_columns
from .store_records import _check_marks as _check_marks
from .store_records import _listed as _listed
from .store_records import _proposal as _proposal
from .store_records import _same_host as _same_host
from .store_records import card_moment as card_moment
from .store_records import close_time as close_time
from .store_records import looked_labels as looked_labels
from .store_records import text_digest as text_digest
from .store_schema import _ADDED_COLUMNS as _ADDED_COLUMNS
from .store_schema import _SCHEMA as _SCHEMA
from .store_schema import _columns as _columns
from .store_settings import BUSY_TIMEOUT_S as BUSY_TIMEOUT_S
from .store_settings import DB_NAME as DB_NAME
from .store_settings import DEFAULTS as DEFAULTS
from .store_settings import INBOX_FORGET_S as INBOX_FORGET_S
from .store_settings import INBOX_MARK as INBOX_MARK
from .store_settings import INBOX_SETTING as INBOX_SETTING
from .store_settings import LEADER as LEADER
from .store_settings import LOOK_SETTING as LOOK_SETTING
from .store_settings import MOMENTS_KEEP_S as MOMENTS_KEEP_S
from .store_settings import SPLIT_ITEMS as SPLIT_ITEMS
from .store_settings import SPLIT_REPORTS as SPLIT_REPORTS
from .store_settings import WHERE_SETTING as WHERE_SETTING
from .store_signal_rows import LEARNED_FOR_S as LEARNED_FOR_S
from .store_signal_rows import OLD_SCORES as OLD_SCORES
from .store_signal_rows import SIGNALS_BACKFILLED as SIGNALS_BACKFILLED
from .store_signal_rows import STEPPED_CAUSES as STEPPED_CAUSES
from .store_signal_rows import _learned as _learned
from .store_signal_rows import _lock as _lock
from .store_signal_rows import _put_signal as _put_signal
from .store_signal_rows import _signal_attrs as _signal_attrs
from .store_signal_rows import _signal_gaps as _signal_gaps
from .store_signal_rows import _sync_signals as _sync_signals


class PulseStore(
    FollowupStore,
    MomentStore,
    CardStore,
    CardActionStore,
    LearningStore,
    JournalStore,
    AttemptStore,
    MemoryStore,
    ProposalStore,
):
    pass


def open_store(home: Path) -> PulseStore:
    return PulseStore(Path(home) / DB_NAME)
