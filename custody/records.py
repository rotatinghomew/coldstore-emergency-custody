"""《代存交换记录》的字段解析与校验。

只依赖标准库。所有时刻必须带时区偏移;温度单位摄氏度。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

SCOPES = ("allow_move", "emergency_keep", "release_to")


def parse_instant(value, field="instant"):
    """解析带时区的 ISO 时刻;拒绝朴素(无时区)时刻。"""
    if isinstance(value, datetime):
        instant = value
    elif isinstance(value, str):
        try:
            instant = datetime.fromisoformat(value)
        except ValueError as exc:
            raise ValueError(f"{field}: 无法解析时刻 {value!r}") from exc
    else:
        raise ValueError(f"{field}: 需要 ISO 时刻字符串,得到 {value!r}")
    if instant.utcoffset() is None:
        raise ValueError(f"{field}: 时刻必须带时区偏移 {value!r}")
    return instant


def iso(instant):
    return parse_instant(instant).isoformat()


def _text_list(raw, field):
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)) or not all(isinstance(x, str) for x in raw):
        raise ValueError(f"{field}: 需要字符串列表")
    return tuple(raw)


@dataclass(frozen=True)
class Offer:
    """接收库公布的开放班次与温区库位。"""

    id: str
    site: str
    zone: str
    start: datetime
    end: datetime
    places: int
    occupied: int
    min_c: float
    max_c: float
    incompatible: tuple  # tuple[tuple[str, str]] 同区禁混配对

    @classmethod
    def from_dict(cls, raw):
        pairs = tuple(tuple(pair) for pair in raw.get("incompatible", ()))
        for pair in pairs:
            if len(pair) != 2 or not all(isinstance(x, str) for x in pair):
                raise ValueError(f"offer {raw.get('id')}: incompatible 需要禁混配对")
        return cls(
            id=raw["id"],
            site=raw["site"],
            zone=raw["zone"],
            start=parse_instant(raw["start"], "offer.start"),
            end=parse_instant(raw["end"], "offer.end"),
            places=int(raw["places"]),
            occupied=int(raw.get("occupied", 0)),
            min_c=float(raw["min_c"]),
            max_c=float(raw["max_c"]),
            incompatible=pairs,
        )

    def to_dict(self):
        return {
            "id": self.id,
            "site": self.site,
            "zone": self.zone,
            "start": iso(self.start),
            "end": iso(self.end),
            "places": self.places,
            "occupied": self.occupied,
            "min_c": self.min_c,
            "max_c": self.max_c,
            "incompatible": [list(pair) for pair in self.incompatible],
        }

    def fits(self, lot):
        """温区范围能否装下货物申报的留温限额。"""
        return self.min_c <= lot.min_c and self.max_c >= lot.max_c

    def blocks(self, group_a, group_b):
        """两个兼容类别是否属于同区禁混组合。"""
        return any({left, right} == {group_a, group_b} for left, right in self.incompatible)


@dataclass(frozen=True)
class Lot:
    """发起库报到的托盘:合法货主、留温限额、兼容类别、最迟进库时刻与所在。"""

    pallet_id: str
    owner: str
    origin: str
    group: str
    registration: datetime
    deadline: datetime
    min_c: float
    max_c: float

    @classmethod
    def from_dict(cls, raw):
        return cls(
            pallet_id=raw["pallet_id"],
            owner=raw["owner"],
            origin=raw["origin"],
            group=raw["group"],
            registration=parse_instant(raw["registration"], "lot.registration"),
            deadline=parse_instant(raw["deadline"], "lot.deadline"),
            min_c=float(raw["min_c"]),
            max_c=float(raw["max_c"]),
        )

    def to_dict(self):
        return {
            "pallet_id": self.pallet_id,
            "owner": self.owner,
            "origin": self.origin,
            "group": self.group,
            "registration": iso(self.registration),
            "deadline": iso(self.deadline),
            "min_c": self.min_c,
            "max_c": self.max_c,
        }


@dataclass(frozen=True)
class PermissionGrant:
    """货主给应急调度的有限授权:allow_move / emergency_keep / release_to。"""

    id: str
    pallet_id: str
    scopes: dict  # scope -> tuple[str, ...]

    @classmethod
    def from_dict(cls, raw):
        scopes = {scope: _text_list(raw.get(scope), f"permission.{scope}") for scope in SCOPES}
        return cls(id=raw["id"], pallet_id=raw["pallet_id"], scopes=scopes)

    def to_dict(self):
        data = {"id": self.id, "pallet_id": self.pallet_id}
        data.update({scope: list(values) for scope, values in self.scopes.items()})
        return data


@dataclass(frozen=True)
class PermissionRevocation:
    """撤回编号只使撤回的授权范围失效。"""

    permission_id: str
    scope: str
    at: datetime

    @classmethod
    def from_dict(cls, raw):
        scope = raw["scope"]
        if scope not in SCOPES:
            raise ValueError(f"revocation: 未知授权范围 {scope!r}")
        return cls(
            permission_id=raw["revoke"],
            scope=scope,
            at=parse_instant(raw["at"], "revocation.at"),
        )

    def to_dict(self):
        return {"revoke": self.permission_id, "scope": self.scope, "at": iso(self.at)}


@dataclass(frozen=True)
class Route:
    """承运人路线:车辆到库时间由路线方提供。"""

    origin: str
    dest: str
    truck: str
    arrival: datetime
    places: int

    @classmethod
    def from_dict(cls, raw):
        return cls(
            origin=raw["from"],
            dest=raw["to"],
            truck=raw["truck"],
            arrival=parse_instant(raw["arrival"], "route.arrival"),
            places=int(raw["places"]),
        )

    def to_dict(self):
        return {
            "from": self.origin,
            "to": self.dest,
            "truck": self.truck,
            "arrival": iso(self.arrival),
            "places": self.places,
        }


@dataclass(frozen=True)
class Loading:
    """提货记录:同一批提货接受个别托盘未交。"""

    trip: str
    planned: tuple
    actually_loaded: tuple
    start: datetime
    arrival: datetime

    @classmethod
    def from_dict(cls, raw):
        planned = _text_list(raw["planned"], "loading.planned")
        actually = _text_list(raw["actually_loaded"], "loading.actually_loaded")
        if not set(actually) <= set(planned):
            raise ValueError(f"loading {raw.get('trip')}: actually_loaded 超出 planned")
        return cls(
            trip=raw["trip"],
            planned=planned,
            actually_loaded=actually,
            start=parse_instant(raw["start"], "loading.start"),
            arrival=parse_instant(raw["arrival"], "loading.arrival"),
        )

    def to_dict(self):
        return {
            "trip": self.trip,
            "planned": list(self.planned),
            "actually_loaded": list(self.actually_loaded),
            "start": iso(self.start),
            "arrival": iso(self.arrival),
        }


@dataclass(frozen=True)
class TempSegment:
    """车辆温度片段 [start, end);修订用 (instrument, seq) 识别。"""

    trip: str
    instrument: str
    seq: int
    start: datetime
    end: datetime
    min_c: float
    max_c: float
    reported_at: datetime

    @classmethod
    def from_dict(cls, raw, default_reported=None):
        start = parse_instant(raw["start"], "temperature.start")
        end = parse_instant(raw["end"], "temperature.end")
        if "reported_at" in raw and raw["reported_at"] is not None:
            reported = parse_instant(raw["reported_at"], "temperature.reported_at")
        elif default_reported is not None:
            reported = parse_instant(default_reported, "temperature.reported_at")
        else:
            reported = end
        return cls(
            trip=raw["trip"],
            instrument=raw["instrument"],
            seq=int(raw["seq"]),
            start=start,
            end=end,
            min_c=float(raw["min_c"]),
            max_c=float(raw["max_c"]),
            reported_at=reported,
        )

    def to_dict(self):
        return {
            "trip": self.trip,
            "instrument": self.instrument,
            "seq": self.seq,
            "start": iso(self.start),
            "end": iso(self.end),
            "min_c": self.min_c,
            "max_c": self.max_c,
            "reported_at": iso(self.reported_at),
        }


@dataclass(frozen=True)
class CommitmentRecord:
    """运送承诺;confirmed 表示对应方已承诺。"""

    pallet_id: str
    trip: str
    site: str
    site_confirmed: bool
    carrier_confirmed: bool

    @classmethod
    def from_dict(cls, raw):
        return cls(
            pallet_id=raw["pallet_id"],
            trip=raw["trip"],
            site=raw["site"],
            site_confirmed=bool(raw.get("site_confirmed", False)),
            carrier_confirmed=bool(raw.get("carrier_confirmed", False)),
        )

    def to_dict(self):
        return {
            "pallet_id": self.pallet_id,
            "trip": self.trip,
            "site": self.site,
            "site_confirmed": self.site_confirmed,
            "carrier_confirmed": self.carrier_confirmed,
        }


@dataclass
class Records:
    offers: list
    lots: list
    permission_entries: list  # PermissionGrant | PermissionRevocation,保持文件顺序
    loadings: list
    segments: list
    routes: list
    commitments: list


def parse_records(data):
    """把《代存交换记录》JSON 解析成结构化记录。"""
    permissions = []
    for raw in data.get("permissions", []):
        if "revoke" in raw:
            permissions.append(PermissionRevocation.from_dict(raw))
        else:
            permissions.append(PermissionGrant.from_dict(raw))
    return Records(
        offers=[Offer.from_dict(x) for x in data.get("offers", [])],
        lots=[Lot.from_dict(x) for x in data.get("lots", [])],
        permission_entries=permissions,
        loadings=[Loading.from_dict(x) for x in data.get("loading", [])],
        segments=[TempSegment.from_dict(x) for x in data.get("temperature", [])],
        routes=[Route.from_dict(x) for x in data.get("routes", [])],
        commitments=[CommitmentRecord.from_dict(x) for x in data.get("commitments", [])],
    )
