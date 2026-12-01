"""Persistent bot state: what we hold, what we're trying to buy, and what we've already sold.

Stored as JSON so it's easy to inspect (state/state.json). Saved atomically after every change.
"""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .config import ROOT

STATE_FILE = ROOT / "state" / "state.json"


@dataclass
class Holding:
    symbol: str
    shares: int
    entry_price: float          # actual average fill price
    entry_date: str             # ISO date
    floor_k: int = 0            # current floor = entry * (1 + k * step)
    stop: float = 0.0           # stop price = one floor below the current floor
    stop_order_id: str | None = None
    stop_placed: str | None = None    # ISO date the current stop order was created (GTC expires ~90 days)
    exit_order_id: str | None = None  # market sell submitted by a reset
    exit_reason: str | None = None


@dataclass
class PendingBuy:
    symbol: str
    order_id: str
    shares: int
    limit: float
    placed: str                 # ISO date of the screening session
    canceling: bool = False     # partial fill seen, rest is being canceled


@dataclass
class State:
    started: str | None = None          # first session the bot traded
    next_reset: str | None = None       # first trading day on/after which everything is sold
    last_evening: str | None = None     # last session the evening routine finished for
    holdings: dict[str, Holding] = field(default_factory=dict)
    pending: dict[str, PendingBuy] = field(default_factory=dict)
    sold: list[str] = field(default_factory=list)
    history: list[dict] = field(default_factory=list)   # closed trades

    def to_json(self) -> str:
        d = asdict(self)
        d["sold"] = sorted(set(self.sold))
        return json.dumps(d, indent=2)

    @classmethod
    def from_json(cls, text: str) -> "State":
        d = json.loads(text)
        d["holdings"] = {k: Holding(**v) for k, v in d.get("holdings", {}).items()}
        d["pending"] = {k: PendingBuy(**v) for k, v in d.get("pending", {}).items()}
        return cls(**d)


def load_state(path: Path = STATE_FILE) -> State:
    return State.from_json(path.read_text()) if path.exists() else State()


def save_state(state: State, path: Path = STATE_FILE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(state.to_json())
    os.replace(tmp, path)
