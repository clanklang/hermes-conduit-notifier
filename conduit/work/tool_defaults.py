"""Defaults shared by workstream tool entry points."""

from . import work_store
from .tool_schemas import LINK_RULE

DIGEST_RESULT_CHARS = 240
QUICK_STEPS = work_store.QUICK_STEPS[0]
WORK_TAIL = (
    "Tell the user in a line or two what came back, with its link: the full report is in the workstream's "
    "chat, and work_read has it if they ask. Skip what they already know. " + LINK_RULE
)
