"""Workstream coordination: reports, boards and questions for the user."""

from . import (
    coord_board,
    coord_ledger,
    coord_proposals,
    coord_question_policy,
    coord_question_views,
    coord_questions,
    coord_text,
    coord_turns,
)

LCM_SUMMARY_HEADER = coord_turns.LCM_SUMMARY_HEADER
_HERMES_ROWS = coord_turns._HERMES_ROWS
_carries_ask = coord_turns._carries_ask
_turn_prompts = coord_turns._turn_prompts
ask_wake_sent = coord_turns.ask_wake_sent
ask_wake_unsent = coord_turns.ask_wake_unsent
hermes_own = coord_turns.hermes_own
mode = coord_turns.mode
self_started = coord_turns.self_started
user_wrote = coord_turns.user_wrote
DELIVERY_WATCH_S = coord_ledger.DELIVERY_WATCH_S
OWN_SENDS_PER_HOUR = coord_ledger.OWN_SENDS_PER_HOUR
REPORT_ITEMS = coord_ledger.REPORT_ITEMS
check_deliveries = coord_ledger.check_deliveries
read_user_words = coord_ledger.read_user_words
report = coord_ledger.report
reports = coord_ledger.reports
sent = coord_ledger.sent
too_many_own_sends = coord_ledger.too_many_own_sends
BOARD_AGE_S = coord_board.BOARD_AGE_S
BOARD_CHARS = coord_board.BOARD_CHARS
BOARD_EVENTS_PER_WORK = coord_board.BOARD_EVENTS_PER_WORK
DISMISSED_TAIL = coord_board.DISMISSED_TAIL
EVENT_CHARS = coord_board.EVENT_CHARS
TURN_FOR_OTHERS = coord_board.TURN_FOR_OTHERS
TURN_LINES = coord_board.TURN_LINES
TURN_LINES_MORE = coord_board.TURN_LINES_MORE
TURN_MORE = coord_board.TURN_MORE
TURN_OTHERS = coord_board.TURN_OTHERS
board = coord_board.board
proposals_lines = coord_board.proposals_lines
turn_for_others = coord_board.turn_for_others
OPEN_QUESTIONS_KEPT = coord_questions.OPEN_QUESTIONS_KEPT
OPEN_QUESTIONS_TTL_S = coord_questions.OPEN_QUESTIONS_TTL_S
forget_open_questions = coord_questions.forget_open_questions
open_questions = coord_questions.open_questions
ANSWER_DECLINED = coord_proposals.ANSWER_DECLINED
ANSWER_HEAD = coord_proposals.ANSWER_HEAD
ANSWER_LINE = coord_proposals.ANSWER_LINE
ANSWER_PICKED = coord_proposals.ANSWER_PICKED
ANSWER_SAID = coord_proposals.ANSWER_SAID
ANSWER_TAIL = coord_proposals.ANSWER_TAIL
ANSWER_WORDS = coord_proposals.ANSWER_WORDS
CHOICES_MAX = coord_proposals.CHOICES_MAX
CHOICES_MIN = coord_proposals.CHOICES_MIN
CHOICE_CHARS = coord_proposals.CHOICE_CHARS
CLOSED_COMPARED = coord_question_policy.CLOSED_COMPARED
WAIT_UNDER_ASK = coord_proposals.WAIT_UNDER_ASK
_same_words = coord_question_policy._same_words
answer_given = coord_proposals.answer_given
answer_tapped = coord_proposals.answer_tapped
free_answer = coord_proposals.free_answer
is_question = coord_proposals.is_question
propose = coord_proposals.propose
APP_ANSWERS = coord_question_views.APP_ANSWERS
APP_DISMISS = coord_question_views.APP_DISMISS
APP_ITEMS = coord_question_views.APP_ITEMS
APP_PICK = coord_question_views.APP_PICK
APP_WHY_BEFORE_S = coord_question_views.APP_WHY_BEFORE_S
APP_WHY_ITEMS = coord_question_views.APP_WHY_ITEMS
ASKED_BOT_CHAT_CHARS = coord_question_views.ASKED_BOT_CHAT_CHARS
ASKED_CHARS = coord_question_views.ASKED_CHARS
ASKED_CUT = coord_question_views.ASKED_CUT
ASKED_HERE_HEAD = coord_question_views.ASKED_HERE_HEAD
ASKED_HERE_RULE = coord_question_views.ASKED_HERE_RULE
ASKED_MIN_TEXT = coord_question_views.ASKED_MIN_TEXT
ASKED_MIN_TITLE = coord_question_views.ASKED_MIN_TITLE
ASKED_MORE = coord_question_views.ASKED_MORE
ASKED_SPOKEN_HEAD = coord_question_views.ASKED_SPOKEN_HEAD
ASKED_SPOKEN_RULE = coord_question_views.ASKED_SPOKEN_RULE
CHAT_TITLE_CHARS = coord_question_views.CHAT_TITLE_CHARS
app_items = coord_question_views.app_items
asked_here_note = coord_question_views.asked_here_note
asked_spoken_note = coord_question_views.asked_spoken_note
question_card = coord_question_views.question_card
ADDED_NOT_REDIRECTED = coord_text.ADDED_NOT_REDIRECTED
ASK_FIRST_START = coord_text.ASK_FIRST_START
ASK_FIRST_STOP = coord_text.ASK_FIRST_STOP
LEFT_ALONE = coord_text.LEFT_ALONE
PROPOSALS_SHOWN = coord_text.PROPOSALS_SHOWN
PROPOSAL_CHARS = coord_text.PROPOSAL_CHARS
PROPOSAL_CLOSED_AGE_S = coord_text.PROPOSAL_CLOSED_AGE_S
RULES = coord_text.RULES
SCHEMA = coord_text.SCHEMA
TOO_MANY = coord_text.TOO_MANY
WAKE_TAIL = coord_text.WAKE_TAIL
WORKER_BRIEF = coord_text.WORKER_BRIEF
_short = coord_text._short
