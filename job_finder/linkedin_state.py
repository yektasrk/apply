"""Small shared checkpoint for serialized LinkedIn runs on ephemeral runners."""

import json
import math
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime

import gspread
from tenacity import retry

from . import config
from .retries import RETRY_TRANSIENT

TAB = "_linkedin_state"
SCHEMA = "linkedin_state_v1"


@dataclass
class State:
    completed: dict[str, float] = field(default_factory=dict)
    cooldown_until: float = 0
    day: str = ""
    used: int = 0
    limit: int = 40
    throttled: bool = False
    cursors: dict[str, str] = field(default_factory=dict)
    next_country: str = ""
    next_details_country: str = ""
    next_supplement_country: str = ""
    # Per country/query. Keep progress separate from the frequent OR search.
    sweeps: dict[str, dict] = field(default_factory=dict)
    retry_details: dict[str, float] = field(default_factory=dict)
    last_scheduled: float = 0

    def window(self, key: str, now: float) -> int:
        if key not in self.completed:
            return config.HOURS_OLD
        elapsed = now - self.completed[key] + 15 * 60
        # JobSpy takes whole hours. Always round up to cover delayed runs.
        return min(config.HOURS_OLD, max(1, math.ceil(elapsed / 3600)))

    def rollover(self) -> None:
        today = datetime.now(UTC).date().isoformat()
        if today != self.day:
            if self.throttled:
                self.limit = max(10, self.limit // 2)
            elif self.used:
                self.limit = min(40, self.limit + 10)
            self.day, self.used, self.throttled = today, 0, False

    def pause(self, seconds: float | None = None) -> None:
        self.rollover()
        self.throttled = True
        self.cooldown_until = max(self.cooldown_until, time.time() + max(3600, seconds or 0))

    @property
    def paused(self) -> bool:
        return time.time() < self.cooldown_until


@retry(**RETRY_TRANSIENT)
def load(book) -> tuple[gspread.Worksheet, State]:
    try:
        ws = book.worksheet(TAB)
    except gspread.WorksheetNotFound:
        ws = book.add_worksheet(title=TAB, rows=2, cols=1)
        ws.hide()
        ws.update(values=[[SCHEMA], ["{}"]], range_name="A1:A2", raw=True)
    values = ws.get("A1:A2")
    if len(values) != 2 or values[0] != [SCHEMA] or not values[1]:
        raise RuntimeError(f"Unexpected {TAB} layout. Refusing to reset the LinkedIn budget.")
    state = State(**json.loads(values[1][0]))
    state.rollover()
    return ws, state


@retry(**RETRY_TRANSIENT)
def save(ws, state: State) -> None:
    ws.update_cell(2, 1, json.dumps(asdict(state), allow_nan=False))
