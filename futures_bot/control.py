"""Durable control channel between the dashboard and the engine.

The dashboard never talks to the engine process directly.  It writes a small
JSON file; the engine reads it every loop.  That keeps the dashboard safe to
restart and makes the kill switch survive a dashboard crash.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from .models import ControlState, now_ms
from .util import atomic_write_json, read_json

log = logging.getLogger("futures.control")


class ControlStore:
    def __init__(self, path: str | Path, mode: str = "live"):
        self.path = Path(path)
        self.mode = mode
        if not self.path.exists():
            self.save(ControlState(running=True, paused=False, mode=mode, updated_ts=now_ms()))

    def load(self) -> ControlState:
        data = read_json(self.path, None)
        if not data:
            return ControlState(running=True, paused=False, mode=self.mode, updated_ts=now_ms())
        state = ControlState.from_dict(data)
        state.mode = self.mode
        return state

    def save(self, state: ControlState) -> None:
        state.updated_ts = now_ms()
        atomic_write_json(self.path, state.to_dict())

    def update(self, **changes: Any) -> ControlState:
        state = self.load()
        for key, value in changes.items():
            if hasattr(state, key):
                setattr(state, key, value)
        self.save(state)
        return state

    def pause(self, reason: str = "dashboard") -> ControlState:
        return self.update(paused=True, reason=reason)

    def resume(self, reason: str = "dashboard") -> ControlState:
        return self.update(paused=False, running=True, reason=reason)

    def stop(self, reason: str = "dashboard") -> ControlState:
        return self.update(running=False, paused=True, reason=reason)

    def kill(self, reason: str = "emergency shutdown") -> ControlState:
        return self.update(running=False, paused=True, kill_switch=True, flatten_requested=True, reason=reason)

    def clear_kill(self) -> ControlState:
        return self.update(kill_switch=False, flatten_requested=False)


__all__ = ["ControlStore"]
