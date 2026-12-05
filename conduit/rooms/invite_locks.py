"""Serialize starts and answers across room workers."""

from __future__ import annotations

import threading

_answer_lock = threading.Lock()
_start_lock = threading.Lock()
