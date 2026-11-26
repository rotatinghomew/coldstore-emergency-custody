"""值班室共用的事件账。

几家值班室与承运车队在同一本账上报失败、补记录、接班续办:
每个事件带时刻与经办人,状态由事件重放得出,交班不需要额外交接单。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime

from .records import iso, parse_instant


@dataclass(frozen=True)
class Event:
    seq: int
    at: datetime
    actor: str
    kind: str
    data: dict

    def to_dict(self):
        return {
            "seq": self.seq,
            "at": iso(self.at),
            "actor": self.actor,
            "kind": self.kind,
            "data": self.data,
        }

    @classmethod
    def from_dict(cls, raw):
        return cls(
            seq=int(raw["seq"]),
            at=parse_instant(raw["at"], "event.at"),
            actor=raw["actor"],
            kind=raw["kind"],
            data=raw["data"],
        )


class EventLog:
    def __init__(self):
        self._events = []

    def append(self, at, actor, kind, data):
        event = Event(
            seq=len(self._events) + 1,
            at=parse_instant(at, "event.at"),
            actor=actor,
            kind=kind,
            data=data,
        )
        self._events.append(event)
        return event

    def __iter__(self):
        return iter(self._events)

    def __len__(self):
        return len(self._events)

    def last_time(self):
        return self._events[-1].at if self._events else None

    def to_jsonl(self):
        return "\n".join(
            json.dumps(event.to_dict(), ensure_ascii=False, sort_keys=True)
            for event in self._events
        )

    @classmethod
    def from_jsonl(cls, text):
        log = cls()
        for line in text.splitlines():
            line = line.strip()
            if line:
                event = Event.from_dict(json.loads(line))
                log._events.append(event)
        return log
