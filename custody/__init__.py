"""应急托管服务:供几家值班室和承运车队共用。

- 发起库报到托盘的货主、留温限额、兼容类别、最迟进库时刻与所在;
- 接收库公布开放班次、温区库位与同区禁混组合;
- 空位分派按剩余时间与登记顺序,已确认承诺受保护;
- 温度缺段与超限只办隔离保管,证据齐全后由当前保管人按货主权限解除;
- 货主可沿托盘查当前保管方、有效承诺与复电后领回人。
"""
from .events import Event, EventLog
from .records import (
    SCOPES,
    Loading,
    Lot,
    Offer,
    PermissionGrant,
    PermissionRevocation,
    Route,
    TempSegment,
    parse_instant,
    parse_records,
)
from .service import (
    AT_ORIGIN,
    HELD_NORMAL,
    IN_TRANSIT,
    QUARANTINE,
    RELEASED,
    RESTRICTED,
    CustodyService,
    RuleViolation,
)
from .temperature import SegmentBook, Verdict, assess, coverage_gaps

__all__ = [
    "AT_ORIGIN",
    "CustodyService",
    "Event",
    "EventLog",
    "HELD_NORMAL",
    "IN_TRANSIT",
    "Loading",
    "Lot",
    "Offer",
    "PermissionGrant",
    "PermissionRevocation",
    "QUARANTINE",
    "RELEASED",
    "RESTRICTED",
    "Route",
    "RuleViolation",
    "SCOPES",
    "SegmentBook",
    "TempSegment",
    "Verdict",
    "assess",
    "coverage_gaps",
    "parse_instant",
    "parse_records",
]
