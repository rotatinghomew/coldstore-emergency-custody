"""车辆温度片段的覆盖与超限判断。

片段为 [start, end) 区间,min_c/max_c 是整段实测最小最大值;
缺段不可假定恒温;修订按 (instrument, seq) 明确替代并保留原件;
片段仅能证明 actually_loaded 中声明过的托盘。
"""
from __future__ import annotations

from dataclasses import dataclass

from .records import TempSegment, iso


@dataclass
class SegmentState:
    segment: TempSegment
    superseded: bool = False


class SegmentBook:
    """按车次保存温度片段及其修订历史。"""

    def __init__(self):
        self._by_trip = {}

    def add(self, segment):
        """登记片段;同 (instrument, seq) 的旧片段被替代但保留。"""
        entries = self._by_trip.setdefault(segment.trip, [])
        replaced = None
        for state in entries:
            old = state.segment
            if (
                not state.superseded
                and old.instrument == segment.instrument
                and old.seq == segment.seq
            ):
                state.superseded = True
                replaced = old
        entries.append(SegmentState(segment))
        return replaced

    def valid(self, trip, at=None):
        """当前有效片段;给定 at 时只取当时已上报的片段。"""
        out = []
        for state in self._by_trip.get(trip, []):
            if state.superseded:
                continue
            if at is not None and state.segment.reported_at > at:
                continue
            out.append(state.segment)
        return sorted(out, key=lambda s: (s.start, s.instrument, s.seq))

    def history(self, trip):
        """全部片段(含被替代的原件),按登记顺序。"""
        return [state.segment for state in self._by_trip.get(trip, [])]

    def superseded(self, trip):
        return [state.segment for state in self._by_trip.get(trip, []) if state.superseded]


@dataclass
class Verdict:
    """一趟运输对某个托盘的温度判定。"""

    start: object
    end: object
    gaps: list  # [(start, end)] 缺段
    exceedances: list  # [dict] 超限片段

    @property
    def ok(self):
        return not self.gaps and not self.exceedances

    @property
    def status(self):
        if self.ok:
            return "ok"
        if self.gaps and self.exceedances:
            return "missing+over_limit"
        return "missing" if self.gaps else "over_limit"

    def to_dict(self):
        return {
            "window": [iso(self.start), iso(self.end)],
            "status": self.status,
            "gaps": [[iso(s), iso(e)] for s, e in self.gaps],
            "exceedances": list(self.exceedances),
        }


def coverage_gaps(segments, start, end):
    """有效片段对 [start, end) 的覆盖缺段。"""
    gaps = []
    cursor = start
    for seg in sorted(segments, key=lambda s: s.start):
        seg_start = max(seg.start, start)
        seg_end = min(seg.end, end)
        if seg_end <= seg_start:
            continue
        if seg_start > cursor:
            gaps.append((cursor, seg_start))
        cursor = max(cursor, seg_end)
    if cursor < end:
        gaps.append((cursor, end))
    return gaps


def assess(lot_min_c, lot_max_c, segments, start, end):
    """按实际提货至接收之间的覆盖与适用条件判断。

    - 覆盖缺段 → missing,不得按正常售货入库;
    - 任一片段实测超出货物留温限额 → over_limit,同样不得正常入库;
    两者可同时成立。
    """
    gaps = coverage_gaps(segments, start, end)
    exceedances = []
    for seg in segments:
        seg_start = max(seg.start, start)
        seg_end = min(seg.end, end)
        if seg_end <= seg_start:
            continue
        if seg.min_c < lot_min_c or seg.max_c > lot_max_c:
            exceedances.append(
                {
                    "instrument": seg.instrument,
                    "seq": seg.seq,
                    "start": iso(seg.start),
                    "end": iso(seg.end),
                    "min_c": seg.min_c,
                    "max_c": seg.max_c,
                    "limit_min_c": lot_min_c,
                    "limit_max_c": lot_max_c,
                }
            )
    return Verdict(start=start, end=end, gaps=gaps, exceedances=exceedances)
