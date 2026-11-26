"""应急托管服务:代存申请、承诺、运输温度、隔离与领回。

几家值班室和承运车队共用一本事件账。三班可以报失败、补记录、
接班后继续办理:所有状态由事件重放得出。

关键业务口径:
- 代存不等于转让处置权;换站须货主授权(allow_move),途中撤回时
  车辆可按原授权约定的应急保管条件(emergency_keep)卸货,该库位
  只接收保管,不取得代发或转库权。
- 双方已确认的运送承诺要留住,除非原一方明确无法履约,或新的事实
  使原路线违反货主授权或温度要求;未确认的计划可以重排。
- 缺段与超限都不得按正常售货入库,接收人员仍能为实物办理隔离保管;
  证据齐全后只能由当前实物保管人按货主权限解除隔离。
- 补传资料若证明同趟已正常入库的托盘也受影响,通知当前保管方重新
  限制,并保留此前实际交出或代发的事实。
- 拒绝出库与拒绝正常入库不能把货从保管清单中删掉。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from .events import EventLog
from .planning import PlanningView, allocate as plan_allocate, feasibility, route_key
from .records import (
    Loading,
    Lot,
    Offer,
    PermissionGrant,
    PermissionRevocation,
    Route,
    SCOPES,
    TempSegment,
    iso,
    parse_instant,
    parse_records,
)
from .temperature import SegmentBook, assess

# 保管状态
AT_ORIGIN = "at_origin"
IN_TRANSIT = "in_transit"
HELD_NORMAL = "held_normal"
QUARANTINE = "quarantine"
RESTRICTED = "restricted"
RELEASED = "released"

# 承诺状态
C_ACTIVE = "active"
C_KEEP_ONLY = "keep_only"
C_FULFILLED = "fulfilled"
C_BROKEN = "broken"
C_DROPPED = "dropped"
C_UNFULFILLED = "unfulfilled"

VALID_COMMITMENT = (C_ACTIVE, C_KEEP_ONLY)
PHYSICAL_HERE = (HELD_NORMAL, QUARANTINE, RESTRICTED)

VERDICT_LABEL = {
    "ok": "齐全",
    "missing": "缺段",
    "over_limit": "超限",
    "missing+over_limit": "缺段且超限",
}


class RuleViolation(Exception):
    """违反业务规则的操作。"""


@dataclass
class Commitment:
    id: str
    pallet_id: str
    site: str
    offer_id: str | None
    trip: str | None
    route: dict | None
    site_confirmed: bool
    carrier_confirmed: bool
    status: str
    reason: str | None
    created_at: str

    @property
    def confirmed(self):
        return self.site_confirmed and self.carrier_confirmed

    def to_dict(self):
        return {
            "id": self.id,
            "pallet_id": self.pallet_id,
            "site": self.site,
            "offer_id": self.offer_id,
            "trip": self.trip,
            "route": self.route,
            "site_confirmed": self.site_confirmed,
            "carrier_confirmed": self.carrier_confirmed,
            "confirmed": self.confirmed,
            "status": self.status,
            "reason": self.reason,
        }


@dataclass
class CustodyEntry:
    pallet_id: str
    owner: str
    custodian: str
    status: str
    basis: str  # origin | move | emergency_keep
    keep_only: bool
    site: str | None
    zone: str | None
    offer_id: str | None
    trip: str | None
    since: str
    received_at: str | None = None  # 实际接收时刻:运输温度窗口的右端点
    released_to: str | None = None
    clearable: bool = False


class CustodyService:
    """应急托管服务。所有变更操作需要经办人(actor)与时刻(at)。"""

    def __init__(self):
        self.log = EventLog()
        self._reset_state()

    # ------------------------------------------------------------------
    # 状态与事件
    # ------------------------------------------------------------------

    def _reset_state(self):
        self.lots = {}
        self.offers = {}
        self.permission_grants = {}
        self.revocations = []
        self.routes = []
        self.loadings = {}
        self.segments = SegmentBook()
        self.commitments = {}
        self.custody = {}
        self.applications = []
        self.failures = []
        self.notices = []
        self._commitment_seq = 0

    def _emit(self, at, actor, kind, data):
        event = self.log.append(at, actor, kind, data)
        self._apply(event)
        return event

    def _apply(self, event):
        handler = getattr(self, "_on_" + event.kind, None)
        if handler is None:
            raise RuleViolation(f"未知事件类型: {event.kind}")
        handler(event)

    @classmethod
    def load_events(cls, jsonl_text):
        """接班:从事件账重放出完整状态后继续办理。"""
        service = cls()
        service.log = EventLog.from_jsonl(jsonl_text)
        for event in service.log:
            service._apply(event)
        return service

    def dump_events(self):
        return self.log.to_jsonl()

    def _notice(self, at, to, kind, pallet_id, text):
        self.notices.append(
            {"at": iso(at), "to": to, "kind": kind, "pallet_id": pallet_id, "text": text}
        )

    def _last_time(self):
        return self.log.last_time() or datetime.max.replace(tzinfo=timezone.utc)

    # ------------------------------------------------------------------
    # 事件应用(重放路径,不做业务校验)
    # ------------------------------------------------------------------

    def _on_offer_published(self, event):
        offer = Offer.from_dict(event.data)
        self.offers[offer.id] = offer

    def _on_lot_reported(self, event):
        lot = Lot.from_dict(event.data)
        self.lots[lot.pallet_id] = lot
        self.custody[lot.pallet_id] = CustodyEntry(
            pallet_id=lot.pallet_id,
            owner=lot.owner,
            custodian=lot.origin,
            status=AT_ORIGIN,
            basis="origin",
            keep_only=False,
            site=lot.origin,
            zone=None,
            offer_id=None,
            trip=None,
            since=iso(lot.registration),
        )

    def _on_permission_granted(self, event):
        grant = PermissionGrant.from_dict(event.data)
        self.permission_grants[grant.id] = grant

    def _on_permission_revoked(self, event):
        revocation = PermissionRevocation.from_dict(event.data)
        self.revocations.append(revocation)

    def _on_route_announced(self, event):
        self.routes.append(Route.from_dict(event.data))

    def _on_application_made(self, event):
        self.applications.append(
            {
                "pallet_id": event.data["pallet_id"],
                "offer_id": event.data["offer_id"],
                "at": iso(event.at),
                "actor": event.actor,
                "status": "pending",
                "reasons": [],
                "commitment_id": None,
            }
        )

    def _on_application_settled(self, event):
        for application in self.applications:
            if (
                application["pallet_id"] == event.data["pallet_id"]
                and application["offer_id"] == event.data["offer_id"]
                and application["status"] == "pending"
            ):
                application["status"] = event.data["status"]
                application["reasons"] = list(event.data.get("reasons", []))
                application["commitment_id"] = event.data.get("commitment_id")
                return

    def _on_commitment_proposed(self, event):
        data = event.data
        self.commitments[data["id"]] = Commitment(
            id=data["id"],
            pallet_id=data["pallet_id"],
            site=data["site"],
            offer_id=data.get("offer_id"),
            trip=data.get("trip"),
            route=data.get("route"),
            site_confirmed=bool(data.get("site_confirmed", False)),
            carrier_confirmed=bool(data.get("carrier_confirmed", False)),
            status=C_ACTIVE,
            reason=None,
            created_at=data.get("created_at", iso(event.at)),
        )
        suffix = data["id"][1:]
        if data["id"].startswith("C") and suffix.isdigit():
            self._commitment_seq = max(self._commitment_seq, int(suffix))

    def _on_commitment_confirmed(self, event):
        commitment = self.commitments[event.data["id"]]
        if event.data["side"] == "site":
            commitment.site_confirmed = True
        else:
            commitment.carrier_confirmed = True

    def _on_commitment_status(self, event):
        commitment = self.commitments[event.data["id"]]
        commitment.status = event.data["status"]
        commitment.reason = event.data.get("reason")
        lot = self.lots.get(commitment.pallet_id)
        origin = lot.origin if lot else None
        if commitment.status == C_BROKEN:
            self._notice(
                event.at, origin, "commitment_broken", commitment.pallet_id,
                f"承诺 {commitment.id} 解除:{commitment.reason}",
            )
            self._notice(
                event.at, commitment.site, "commitment_broken", commitment.pallet_id,
                f"承诺 {commitment.id} 解除:{commitment.reason}",
            )
        elif commitment.status == C_KEEP_ONLY:
            self._notice(
                event.at, commitment.site, "keep_only", commitment.pallet_id,
                f"{commitment.pallet_id} 换站授权已撤回,库位只接收保管,不取得代发或转库权",
            )
        elif commitment.status == C_UNFULFILLED:
            self._notice(
                event.at, origin, "left_behind", commitment.pallet_id,
                f"{commitment.pallet_id} 提货时未装车,仍由原库负责",
            )
        elif commitment.status == C_DROPPED:
            self._notice(
                event.at, origin, "plan_dropped", commitment.pallet_id,
                f"未确认计划 {commitment.id} 已撤下:{commitment.reason}",
            )

    def _on_loading_recorded(self, event):
        loading = Loading.from_dict(event.data)
        self.loadings[loading.trip] = loading
        for pallet_id in loading.actually_loaded:
            entry = self.custody.get(pallet_id)
            if entry is not None and entry.status != RELEASED:
                entry.status = IN_TRANSIT
                entry.custodian = f"trip:{loading.trip}"
                entry.site = None
                entry.zone = None
                entry.offer_id = None
                entry.trip = loading.trip
                entry.since = iso(loading.start)
            commitment = self._active_commitment(pallet_id)
            if commitment is not None and commitment.trip is None:
                commitment.trip = loading.trip
        for pallet_id in set(loading.planned) - set(loading.actually_loaded):
            commitment = self._active_commitment(pallet_id)
            if commitment is not None:
                commitment.status = C_UNFULFILLED
                commitment.reason = "提货时未装车,仍由原库负责"
                lot = self.lots.get(pallet_id)
                if lot is not None:
                    self._notice(
                        event.at, lot.origin, "left_behind", pallet_id,
                        f"{pallet_id} 未装上 {loading.trip},仍由原库负责",
                    )

    def _on_temperature_reported(self, event):
        self.segments.add(TempSegment.from_dict(event.data))

    def _on_intake_recorded(self, event):
        data = event.data
        entry = self.custody[data["pallet_id"]]
        entry.status = HELD_NORMAL if data["decision"] == "normal" else QUARANTINE
        entry.custodian = data["site"]
        entry.basis = data["basis"]
        entry.keep_only = bool(data["keep_only"])
        entry.site = data["site"]
        entry.zone = data.get("zone")
        entry.offer_id = data.get("offer_id")
        entry.since = iso(event.at)
        entry.received_at = iso(event.at)
        entry.clearable = False
        if data["decision"] == "quarantine":
            label = VERDICT_LABEL.get(data["verdict"]["status"], data["verdict"]["status"])
            self._notice(
                event.at, data["site"], "quarantine", data["pallet_id"],
                f"{data['pallet_id']} 温度证据{label},按隔离保管登记,不得按正常售货入库",
            )
        if data.get("diverted_from"):
            lot = self.lots.get(data["pallet_id"])
            if lot is not None:
                self._notice(
                    event.at, lot.origin, "diverted", data["pallet_id"],
                    f"{data['pallet_id']} 未送达承诺站 {data['diverted_from']},实际卸在 {data['site']}",
                )

    def _on_intake_refused(self, event):
        self._notice(
            event.at, event.data["site"], "intake_refused", event.data["pallet_id"],
            f"拒绝正常入库:{event.data['reason']};实物仍在保管清单中",
        )

    def _on_quarantine_clearable(self, event):
        entry = self.custody[event.data["pallet_id"]]
        entry.clearable = True
        self._notice(
            event.at, entry.custodian, "clearable", entry.pallet_id,
            f"{entry.pallet_id} 温度证据已齐全,可由当前实物保管人按货主权限解除隔离",
        )

    def _on_quarantine_lifted(self, event):
        entry = self.custody[event.data["pallet_id"]]
        entry.status = HELD_NORMAL
        entry.clearable = False

    def _on_restriction_raised(self, event):
        entry = self.custody[event.data["pallet_id"]]
        entry.status = RESTRICTED
        entry.clearable = False
        self._notice(
            event.at, entry.custodian, "restrict", entry.pallet_id,
            f"补传资料显示 {entry.pallet_id} 温度证据不足或超限,请重新限制这部分货",
        )

    def _on_late_impact_notice(self, event):
        entry = self.custody[event.data["pallet_id"]]
        self._notice(
            event.at, entry.custodian, "late_impact", entry.pallet_id,
            f"补传资料影响已交出的 {entry.pallet_id};此前实际交出或代发的事实保留",
        )

    def _on_custody_released(self, event):
        entry = self.custody[event.data["pallet_id"]]
        entry.status = RELEASED
        entry.released_to = event.data["retriever"]
        entry.since = iso(event.at)

    def _on_outbound_refused(self, event):
        self._notice(
            event.at, event.data["site"], "outbound_refused", event.data["pallet_id"],
            f"拒绝出库:{event.data['reason']};实物仍在保管清单中",
        )

    def _on_failure_reported(self, event):
        self.failures.append(
            {
                "subject_kind": event.data["subject_kind"],
                "subject_id": event.data["subject_id"],
                "detail": event.data["detail"],
                "at": iso(event.at),
                "actor": event.actor,
            }
        )

    # ------------------------------------------------------------------
    # 接收库与发起库的登记
    # ------------------------------------------------------------------

    def publish_offer(self, raw, actor, at):
        offer = Offer.from_dict(raw)
        if offer.id in self.offers:
            raise RuleViolation(f"库位公布重复: {offer.id}")
        self._emit(at, actor, "offer_published", offer.to_dict())
        return offer.id

    def report_lot(self, raw, actor, at):
        lot = Lot.from_dict(raw)
        if lot.pallet_id in self.lots:
            raise RuleViolation(f"托盘重复报到: {lot.pallet_id}")
        self._emit(at, actor, "lot_reported", lot.to_dict())
        return lot.pallet_id

    def grant_permission(self, raw, actor, at):
        grant = PermissionGrant.from_dict(raw)
        if grant.id in self.permission_grants:
            raise RuleViolation(f"授权编号重复: {grant.id}")
        self._emit(at, actor, "permission_granted", grant.to_dict())
        return grant.id

    def revoke_permission(self, permission_id, scope, actor, at):
        if permission_id not in self.permission_grants:
            raise RuleViolation(f"未知授权编号: {permission_id}")
        if scope not in SCOPES:
            raise RuleViolation(f"未知授权范围: {scope}")
        self._emit(
            at, actor, "permission_revoked",
            {"revoke": permission_id, "scope": scope, "at": iso(at)},
        )

    def announce_route(self, raw, actor, at):
        route = Route.from_dict(raw)
        self._emit(at, actor, "route_announced", route.to_dict())
        return route.truck

    # ------------------------------------------------------------------
    # 授权查询
    # ------------------------------------------------------------------

    def effective_scopes(self, pallet_id, at):
        """决策时刻仍有效的授权;撤回编号只使撤回的授权范围失效。"""
        at = parse_instant(at)
        result = {scope: set() for scope in SCOPES}
        for grant in self.permission_grants.values():
            if grant.pallet_id != pallet_id:
                continue
            for scope in SCOPES:
                revoked = any(
                    r.permission_id == grant.id and r.scope == scope and r.at <= at
                    for r in self.revocations
                )
                if not revoked:
                    result[scope] |= set(grant.scopes.get(scope, ()))
        return result

    # ------------------------------------------------------------------
    # 申请与分派
    # ------------------------------------------------------------------

    def request_move(self, pallet_id, offer_id, actor, at):
        """值班室为一批货申请空位;只接收保管的库位不得代发或转库。"""
        self._lot(pallet_id)
        self._offer(offer_id)
        entry = self.custody[pallet_id]
        if entry.keep_only or entry.status in (IN_TRANSIT, RELEASED, QUARANTINE, RESTRICTED):
            reason = (
                "该库位只接收保管,不取得代发或转库权"
                if entry.keep_only
                else f"当前状态 {entry.status} 不能申请换站"
            )
            self._emit(
                at, actor, "outbound_refused",
                {"pallet_id": pallet_id, "site": entry.custodian, "reason": reason},
            )
            return {"ok": False, "reason": reason}
        if self._active_commitment(pallet_id) is not None:
            return {"ok": False, "reason": "已有有效承诺,先重排再申请"}
        self._emit(
            at, actor, "application_made",
            {"pallet_id": pallet_id, "offer_id": offer_id},
        )
        return {"ok": True}

    def _planning_view(self, at):
        at = parse_instant(at)
        allow_move = {
            pallet_id: set(self.effective_scopes(pallet_id, at)["allow_move"])
            for pallet_id in self.lots
        }
        zone_groups = {}
        offer_free = {oid: offer.places - offer.occupied for oid, offer in self.offers.items()}
        for entry in self.custody.values():
            if entry.status in PHYSICAL_HERE and entry.site and entry.zone:
                zone_groups.setdefault((entry.site, entry.zone), set()).add(
                    self.lots[entry.pallet_id].group
                )
                if entry.offer_id in offer_free:
                    offer_free[entry.offer_id] -= 1
        route_left = {route_key(route): route.places for route in self.routes}
        for commitment in self.commitments.values():
            if commitment.status not in VALID_COMMITMENT:
                continue
            offer = self.offers.get(commitment.offer_id)
            if offer is not None:
                offer_free[offer.id] = offer_free.get(offer.id, 0) - 1
                lot = self.lots.get(commitment.pallet_id)
                if lot is not None:
                    zone_groups.setdefault((offer.site, offer.zone), set()).add(lot.group)
            if commitment.route:
                key = (
                    commitment.route["from"], commitment.route["to"],
                    commitment.route["truck"], parse_instant(commitment.route["arrival"]),
                )
                if key in route_left:
                    route_left[key] -= 1
        return PlanningView(
            lots=self.lots,
            offers=self.offers,
            routes=list(self.routes),
            allow_move=allow_move,
            zone_groups=zone_groups,
            offer_free=offer_free,
            route_left=route_left,
        )

    def allocate(self, actor, at):
        """对 pending 申请作一批分派:剩余时间短者优先,相同按登记顺序。"""
        at = parse_instant(at)
        pending = [
            a for a in self.applications
            if a["status"] == "pending" and self._active_commitment(a["pallet_id"]) is None
        ]
        if not pending:
            return {"placed": [], "rejected": []}
        view = self._planning_view(at)
        placements, rejections = plan_allocate(pending, view)
        placed_out = []
        for placement in placements:
            commitment_id = self._next_commitment_id()
            route = placement["route"]
            self._emit(
                at, actor, "commitment_proposed",
                {
                    "id": commitment_id,
                    "pallet_id": placement["pallet_id"],
                    "site": placement["site"],
                    "offer_id": placement["offer_id"],
                    "trip": None,
                    "route": route.to_dict() if route else None,
                    "site_confirmed": False,
                    "carrier_confirmed": False,
                    "created_at": iso(at),
                },
            )
            self._emit(
                at, actor, "application_settled",
                {
                    "pallet_id": placement["pallet_id"],
                    "offer_id": placement["offer_id"],
                    "status": "placed",
                    "commitment_id": commitment_id,
                    "reasons": [],
                },
            )
            placed_out.append({**placement, "commitment_id": commitment_id})
        for rejection in rejections:
            self._emit(
                at, actor, "application_settled",
                {
                    "pallet_id": rejection["pallet_id"],
                    "offer_id": rejection["offer_id"],
                    "status": "rejected",
                    "commitment_id": None,
                    "reasons": rejection["reasons"],
                },
            )
        rejected_out = [
            {**rejection, "status": "rejected"} for rejection in rejections
        ]
        return {"placed": placed_out, "rejected": rejected_out}

    def confirm(self, commitment_id, side, actor, at):
        """接收库或承运人确认承诺;确认前复核授权与温度要求。"""
        commitment = self._commitment(commitment_id)
        if side not in ("site", "carrier"):
            raise RuleViolation("确认方只能是 site 或 carrier")
        if commitment.status not in VALID_COMMITMENT:
            raise RuleViolation(f"承诺 {commitment_id} 已失效,不能确认")
        lot = self.lots[commitment.pallet_id]
        reasons = []
        scopes = self.effective_scopes(commitment.pallet_id, at)
        if commitment.site not in scopes["allow_move"]:
            reasons.append("货主授权未覆盖该站")
        offer = self.offers.get(commitment.offer_id)
        if offer is not None and not offer.fits(lot):
            reasons.append("温区范围装不下货物留温限额")
        if reasons:
            raise RuleViolation("; ".join(reasons))
        self._emit(at, actor, "commitment_confirmed", {"id": commitment_id, "side": side})

    # ------------------------------------------------------------------
    # 重排
    # ------------------------------------------------------------------

    def replan(self, actor, at):
        """重排计划。

        未确认的计划可撤下重报;双方已确认的承诺留住,除非履约方报失败,
        或新的事实(授权撤回、温度不符、错过窗口)使原路线不可继续。
        换站授权撤回但保留应急保管的,承诺转为只接收保管。
        """
        at = parse_instant(at)
        changes = []
        for commitment in list(self.commitments.values()):
            if commitment.status not in VALID_COMMITMENT:
                continue
            lot = self.lots[commitment.pallet_id]
            failure = self._failure_hit(commitment)
            if failure:
                self._emit(
                    at, actor, "commitment_status",
                    {"id": commitment.id, "status": C_BROKEN,
                     "reason": f"履约方明确无法履约: {failure}"},
                )
                changes.append({"id": commitment.id, "status": C_BROKEN})
                continue
            scopes = self.effective_scopes(commitment.pallet_id, at)
            if commitment.site not in scopes["allow_move"]:
                if commitment.site in scopes["emergency_keep"]:
                    if commitment.status != C_KEEP_ONLY:
                        self._emit(
                            at, actor, "commitment_status",
                            {"id": commitment.id, "status": C_KEEP_ONLY,
                             "reason": "换站授权已撤回,仅保留应急保管"},
                        )
                        changes.append({"id": commitment.id, "status": C_KEEP_ONLY})
                else:
                    self._emit(
                        at, actor, "commitment_status",
                        {"id": commitment.id, "status": C_BROKEN,
                         "reason": "货主撤回换站授权,原路线违反货主授权"},
                    )
                    changes.append({"id": commitment.id, "status": C_BROKEN})
                    continue
            offer = self.offers.get(commitment.offer_id)
            if offer is not None and not offer.fits(lot):
                self._emit(
                    at, actor, "commitment_status",
                    {"id": commitment.id, "status": C_BROKEN,
                     "reason": "新的事实使原路线违反温度要求"},
                )
                changes.append({"id": commitment.id, "status": C_BROKEN})
                continue
            if commitment.route and parse_instant(commitment.route["arrival"]) > lot.deadline:
                self._emit(
                    at, actor, "commitment_status",
                    {"id": commitment.id, "status": C_BROKEN,
                     "reason": "新的事实使原路线赶不上最迟进库时刻"},
                )
                changes.append({"id": commitment.id, "status": C_BROKEN})
                continue
            if not commitment.confirmed:
                view = self._planning_view(at)
                reasons = (
                    feasibility(lot, offer, view)
                    if offer is not None
                    else ["库位公布已不存在"]
                )
                if reasons:
                    self._emit(
                        at, actor, "commitment_status",
                        {"id": commitment.id, "status": C_DROPPED,
                         "reason": "; ".join(reasons)},
                    )
                    changes.append({"id": commitment.id, "status": C_DROPPED})
        # 仍在原库且没有有效承诺的货重新申请
        for pallet_id, entry in list(self.custody.items()):
            if entry.status != AT_ORIGIN or self._active_commitment(pallet_id):
                continue
            if any(
                a["pallet_id"] == pallet_id and a["status"] == "pending"
                for a in self.applications
            ):
                continue
            for offer_id in self.offers:
                self._emit(
                    at, actor, "application_made",
                    {"pallet_id": pallet_id, "offer_id": offer_id},
                )
        allocation = self.allocate(actor, at)
        return {"changes": changes, "allocation": allocation}

    # ------------------------------------------------------------------
    # 运输与温度
    # ------------------------------------------------------------------

    def record_loading(self, raw, actor, at):
        loading = Loading.from_dict(raw)
        if loading.trip in self.loadings:
            raise RuleViolation(f"车次重复登记: {loading.trip}")
        self._emit(at, actor, "loading_recorded", loading.to_dict())
        return loading.trip

    def report_temperature(self, raw, actor, at):
        """补传温度片段;随后按新证据复核同趟托盘。"""
        segment = TempSegment.from_dict(raw, default_reported=at)
        self._emit(at, actor, "temperature_reported", segment.to_dict())
        return self.reassess_trip(segment.trip, actor, at)

    def reassess_trip(self, trip, actor, at):
        """按当前已上报的温度证据复核一趟车的实物。"""
        at = parse_instant(at)
        loading = self.loadings.get(trip)
        if loading is None:
            raise RuleViolation(f"未知车次: {trip}")
        changes = []
        for pallet_id in loading.actually_loaded:
            entry = self.custody.get(pallet_id)
            lot = self.lots.get(pallet_id)
            if entry is None or lot is None:
                continue
            verdict = self._entry_verdict(entry, lot, at)
            if verdict is None:
                continue
            if entry.status in (QUARANTINE, RESTRICTED) and verdict.ok and not entry.clearable:
                self._emit(at, actor, "quarantine_clearable", {"pallet_id": pallet_id})
                changes.append({"pallet_id": pallet_id, "change": "clearable"})
            elif entry.status == HELD_NORMAL and not verdict.ok:
                self._emit(
                    at, actor, "restriction_raised",
                    {"pallet_id": pallet_id, "verdict": verdict.to_dict(),
                     "reason": "补传资料显示温度证据不足或超限"},
                )
                changes.append({"pallet_id": pallet_id, "change": "restricted"})
            elif entry.status == RELEASED and not verdict.ok:
                self._emit(
                    at, actor, "late_impact_notice",
                    {"pallet_id": pallet_id, "verdict": verdict.to_dict()},
                )
                changes.append({"pallet_id": pallet_id, "change": "notice_only"})
        return changes

    def receive(self, trip, site, actor, at):
        """车辆到库接收:按授权确定保管依据,按温度证据决定正常入库或隔离。"""
        at = parse_instant(at)
        loading = self.loadings.get(trip)
        if loading is None:
            raise RuleViolation(f"未知车次: {trip}")
        decisions = []
        for pallet_id in loading.actually_loaded:
            entry = self.custody.get(pallet_id)
            if entry is None or entry.status != IN_TRANSIT or entry.trip != trip:
                continue
            lot = self.lots[pallet_id]
            commitment = self._active_commitment(pallet_id)
            scopes_now = self.effective_scopes(pallet_id, at)
            scopes_at_departure = self.effective_scopes(pallet_id, loading.start)
            if site in scopes_now["allow_move"]:
                basis, keep_only = "move", False
            elif site in scopes_now["emergency_keep"] or site in scopes_at_departure["emergency_keep"]:
                basis, keep_only = "emergency_keep", True
            else:
                self._emit(
                    at, actor, "intake_refused",
                    {"pallet_id": pallet_id, "site": site, "trip": trip,
                     "reason": "货主授权不允许在该站卸货"},
                )
                decisions.append({"pallet_id": pallet_id, "decision": "refused"})
                continue
            verdict = self._verdict_for(trip, lot, loading.start, at)
            decision = "normal" if verdict.ok else "quarantine"
            offer_id, zone = self._locate_offer(commitment, site, lot)
            self._emit(
                at, actor, "intake_recorded",
                {
                    "pallet_id": pallet_id,
                    "site": site,
                    "trip": trip,
                    "decision": decision,
                    "basis": basis,
                    "keep_only": keep_only,
                    "offer_id": offer_id,
                    "zone": zone,
                    "verdict": verdict.to_dict(),
                    "diverted_from": commitment.site
                    if commitment is not None and commitment.site != site
                    else None,
                },
            )
            if commitment is not None:
                self._emit(
                    at, actor, "commitment_status",
                    {"id": commitment.id, "status": C_FULFILLED,
                     "reason": f"已送达 {site}"},
                )
            decisions.append(
                {
                    "pallet_id": pallet_id,
                    "decision": decision,
                    "basis": basis,
                    "keep_only": keep_only,
                    "verdict": verdict.status,
                }
            )
        return decisions

    # ------------------------------------------------------------------
    # 隔离与领回
    # ------------------------------------------------------------------

    def lift_quarantine(self, pallet_id, site, authority, actor, at):
        """证据齐全后,只能由当前实物保管人按货主权限解除隔离。"""
        at = parse_instant(at)
        entry = self._entry(pallet_id)
        if entry.custodian != site:
            raise RuleViolation("只能由当前实物保管人解除隔离")
        if entry.status not in (QUARANTINE, RESTRICTED):
            raise RuleViolation(f"{pallet_id} 不在隔离中")
        lot = self.lots[pallet_id]
        loading = self.loadings.get(entry.trip)
        if loading is None:
            raise RuleViolation(f"{pallet_id} 没有运输温度记录")
        verdict = self._entry_verdict(entry, lot, at)
        if verdict is None or not verdict.ok:
            raise RuleViolation("温度证据未齐全或仍超限,不得解除隔离")
        grant = self.permission_grants.get(authority)
        if grant is None or grant.pallet_id != pallet_id:
            raise RuleViolation("解除隔离须引用货主对该托盘的授权编号")
        self._emit(
            at, actor, "quarantine_lifted",
            {"pallet_id": pallet_id, "site": site, "authority": authority},
        )

    def release_to_retriever(self, pallet_ids, retriever, site, actor, at):
        """货主从应急库领取:领取人须与货权方当前授权相符,以实际领走的托盘解除保管。"""
        at = parse_instant(at)
        results = []
        for pallet_id in pallet_ids:
            entry = self.custody.get(pallet_id)
            if entry is None:
                raise RuleViolation(f"未知托盘: {pallet_id}")
            if entry.custodian != site or entry.status == RELEASED:
                results.append(
                    {"pallet_id": pallet_id, "ok": False, "reason": "不在该库保管中"}
                )
                continue
            scopes = self.effective_scopes(pallet_id, at)
            if retriever not in scopes["release_to"]:
                self._emit(
                    at, actor, "outbound_refused",
                    {"pallet_id": pallet_id, "site": site, "retriever": retriever,
                     "reason": "领取人与货权方当前授权不符"},
                )
                results.append(
                    {"pallet_id": pallet_id, "ok": False,
                     "reason": "领取人与货权方当前授权不符"}
                )
                continue
            self._emit(
                at, actor, "custody_released",
                {"pallet_id": pallet_id, "site": site, "retriever": retriever,
                 "from_status": entry.status},
            )
            results.append({"pallet_id": pallet_id, "ok": True})
        return results

    def refuse_outbound(self, pallet_id, site, reason, actor, at):
        """拒绝出库:记录在案,实物仍在保管清单中。"""
        self._entry(pallet_id)
        self._emit(
            at, actor, "outbound_refused",
            {"pallet_id": pallet_id, "site": site, "reason": reason},
        )

    def refuse_normal_intake(self, pallet_id, site, reason, actor, at):
        """拒绝正常入库:记录在案,实物仍在保管清单中。"""
        self._entry(pallet_id)
        self._emit(
            at, actor, "intake_refused",
            {"pallet_id": pallet_id, "site": site, "trip": None, "reason": reason},
        )

    def report_failure(self, subject_kind, subject_id, detail, actor, at):
        """值班人报失败:站点、车次、车辆或库位无法履约。"""
        if subject_kind not in ("site", "trip", "carrier", "offer"):
            raise RuleViolation("失败主体只能是 site/trip/carrier/offer")
        self._emit(
            at, actor, "failure_reported",
            {"subject_kind": subject_kind, "subject_id": subject_id, "detail": detail},
        )

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------

    def pallet_status(self, pallet_id, at=None):
        """货主沿托盘查询:当前实际保管方、仍有效的承诺、复电后谁可以领回。"""
        at = parse_instant(at) if at else self._last_time()
        entry = self._entry(pallet_id)
        lot = self.lots[pallet_id]
        scopes = self.effective_scopes(pallet_id, at)
        commitments = [
            c.to_dict() for c in self.commitments.values() if c.pallet_id == pallet_id
        ]
        temperature = None
        if entry.trip and entry.trip in self.loadings:
            verdict = self._entry_verdict(entry, lot, at)
            if verdict is not None:
                temperature = verdict.to_dict()
        return {
            "pallet_id": pallet_id,
            "owner": entry.owner,
            "group": lot.group,
            "status": entry.status,
            "custodian": entry.custodian,
            "site": entry.site,
            "zone": entry.zone,
            "basis": entry.basis,
            "keep_only": entry.keep_only,
            "can_dispatch": entry.status == HELD_NORMAL and not entry.keep_only,
            "clearable": entry.clearable,
            "commitments": commitments,
            "valid_commitments": [
                c["id"] for c in commitments if c["status"] in VALID_COMMITMENT
            ],
            "allow_move": sorted(scopes["allow_move"]),
            "emergency_keep": sorted(scopes["emergency_keep"]),
            "release_to": sorted(scopes["release_to"]),
            "released_to": entry.released_to,
            "temperature": temperature,
        }

    def slot_explanation(self, offer_id=None, site=None):
        """接收库查空位为什么被占用。"""
        if offer_id is not None:
            offers = [self._offer(offer_id)]
        elif site is not None:
            offers = [o for o in self.offers.values() if o.site == site]
        else:
            offers = list(self.offers.values())
        out = []
        for offer in offers:
            physical = [
                {
                    "pallet_id": entry.pallet_id,
                    "status": entry.status,
                    "basis": entry.basis,
                    "keep_only": entry.keep_only,
                    "since": entry.since,
                }
                for entry in self.custody.values()
                if entry.status in PHYSICAL_HERE
                and entry.site == offer.site
                and entry.zone == offer.zone
            ]
            reserved = [
                {
                    "pallet_id": c.pallet_id,
                    "commitment_id": c.id,
                    "confirmed": c.confirmed,
                    "status": c.status,
                }
                for c in self.commitments.values()
                if c.status in VALID_COMMITMENT and c.offer_id == offer.id
            ]
            free = offer.places - offer.occupied - len(physical) - len(reserved)
            out.append(
                {
                    "offer_id": offer.id,
                    "site": offer.site,
                    "zone": offer.zone,
                    "window": [iso(offer.start), iso(offer.end)],
                    "places": offer.places,
                    "pre_existing_occupied": offer.occupied,
                    "physical": physical,
                    "reserved": reserved,
                    "free": free,
                }
            )
        return out

    def custody_list(self, site=None, include_released=False):
        """保管清单;拒绝出库或拒绝正常入库不会把货删掉。"""
        entries = []
        for entry in self.custody.values():
            if site is not None and entry.custodian != site:
                continue
            if not include_released and entry.status == RELEASED:
                continue
            entries.append(
                {
                    "pallet_id": entry.pallet_id,
                    "owner": entry.owner,
                    "custodian": entry.custodian,
                    "status": entry.status,
                    "basis": entry.basis,
                    "keep_only": entry.keep_only,
                }
            )
        return sorted(entries, key=lambda e: e["pallet_id"])

    def commitment_list(self, valid_only=False):
        out = [c.to_dict() for c in self.commitments.values()]
        if valid_only:
            out = [c for c in out if c["status"] in VALID_COMMITMENT]
        return out

    def notice_list(self, site=None):
        if site is None:
            return list(self.notices)
        return [n for n in self.notices if n["to"] == site]

    # ------------------------------------------------------------------
    # 记录接入
    # ------------------------------------------------------------------

    def ingest(self, data, actor="exchange", at=None):
        """接入《代存交换记录》。"""
        records = parse_records(data)

        def when(*fallbacks):
            for candidate in (at, *fallbacks):
                if candidate is not None:
                    return candidate
            raise RuleViolation("接入记录需要时刻")

        for offer in records.offers:
            self.publish_offer(offer.to_dict(), actor, when(offer.start))
        for lot in records.lots:
            self.report_lot(lot.to_dict(), actor, when(lot.registration))
        for entry in records.permission_entries:
            if isinstance(entry, PermissionRevocation):
                self._emit(
                    when(entry.at), actor, "permission_revoked", entry.to_dict()
                )
            else:
                self.grant_permission(entry.to_dict(), actor, when(lot_registration(records, entry.pallet_id)))
        for route in records.routes:
            self.announce_route(route.to_dict(), actor, when(route.arrival))
        for record in records.commitments:
            offer = self._match_offer(record.site, self.lots.get(record.pallet_id))
            commitment_id = self._next_commitment_id()
            self._emit(
                when(lot_registration(records, record.pallet_id)), actor,
                "commitment_proposed",
                {
                    "id": commitment_id,
                    "pallet_id": record.pallet_id,
                    "site": record.site,
                    "offer_id": offer.id if offer else None,
                    "trip": record.trip,
                    "route": None,
                    "site_confirmed": record.site_confirmed,
                    "carrier_confirmed": record.carrier_confirmed,
                    "created_at": iso(when(lot_registration(records, record.pallet_id))),
                },
            )
        for loading in records.loadings:
            self.record_loading(loading.to_dict(), actor, when(loading.start))
        for segment in records.segments:
            self._emit(
                when(segment.reported_at), actor, "temperature_reported",
                segment.to_dict(),
            )

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------

    def _lot(self, pallet_id):
        lot = self.lots.get(pallet_id)
        if lot is None:
            raise RuleViolation(f"未知托盘: {pallet_id}")
        return lot

    def _offer(self, offer_id):
        offer = self.offers.get(offer_id)
        if offer is None:
            raise RuleViolation(f"未知库位公布: {offer_id}")
        return offer

    def _entry(self, pallet_id):
        entry = self.custody.get(pallet_id)
        if entry is None:
            raise RuleViolation(f"未知托盘: {pallet_id}")
        return entry

    def _commitment(self, commitment_id):
        commitment = self.commitments.get(commitment_id)
        if commitment is None:
            raise RuleViolation(f"未知承诺: {commitment_id}")
        return commitment

    def _active_commitment(self, pallet_id):
        for commitment in self.commitments.values():
            if commitment.pallet_id == pallet_id and commitment.status in VALID_COMMITMENT:
                return commitment
        return None

    def _next_commitment_id(self):
        self._commitment_seq += 1
        return f"C{self._commitment_seq}"

    def _failure_hit(self, commitment):
        for failure in self.failures:
            kind, subject = failure["subject_kind"], failure["subject_id"]
            if kind == "site" and commitment.site == subject:
                return failure["detail"]
            if kind == "trip" and commitment.trip == subject:
                return failure["detail"]
            if kind == "offer" and commitment.offer_id == subject:
                return failure["detail"]
            if (
                kind == "carrier"
                and commitment.route
                and commitment.route["truck"] == subject
            ):
                return failure["detail"]
        return None

    def _verdict_for(self, trip, lot, start, at):
        segments = self.segments.valid(trip, at=at)
        return assess(lot.min_c, lot.max_c, segments, start, at)

    def _entry_verdict(self, entry, lot, at):
        """按实际提货至接收之间的覆盖判断;在途则以当前时刻为界。

        温度证据取评估时刻已上报的片段,窗口右端点固定在实际接收时刻。
        """
        loading = self.loadings.get(entry.trip)
        if loading is None:
            return None
        end = parse_instant(entry.received_at) if entry.received_at else parse_instant(at)
        segments = self.segments.valid(entry.trip, at=at)
        return assess(lot.min_c, lot.max_c, segments, loading.start, end)

    def _match_offer(self, site, lot):
        for offer in self.offers.values():
            if offer.site == site:
                return offer
        return None

    def _locate_offer(self, commitment, site, lot):
        if commitment is not None and commitment.offer_id in self.offers:
            offer = self.offers[commitment.offer_id]
            return offer.id, offer.zone
        offer = self._match_offer(site, lot)
        if offer is not None:
            return offer.id, offer.zone
        return None, None


def lot_registration(records, pallet_id):
    for lot in records.lots:
        if lot.pallet_id == pallet_id:
            return lot.registration
    return None
