"""空位申请的分派与重排。

同一份空位会被多家库申请:先到申请不保证优先;已查明可在窗口内
救援的货中,剩余时间短的优先,时间相同按登记顺序。接收库和承运人
未确认的计划可以重排;双方已确认的承诺由 service 层负责保护。
"""
from __future__ import annotations

from dataclasses import dataclass


def route_key(route):
    return (route.origin, route.dest, route.truck, route.arrival)


@dataclass
class PlanningView:
    """一次分派决策所需的快照。"""

    lots: dict  # pallet_id -> Lot
    offers: dict  # offer_id -> Offer
    routes: list  # list[Route]
    allow_move: dict  # pallet_id -> set[str] 决策时刻有效的换站授权
    zone_groups: dict  # (site, zone) -> set[str] 同区已有兼容类别
    offer_free: dict  # offer_id -> 剩余库位
    route_left: dict  # route_key -> 车次余位


def candidate_routes(lot, offer, view):
    options = [
        route
        for route in view.routes
        if route.origin == lot.origin
        and route.dest == offer.site
        and view.route_left.get(route_key(route), 0) > 0
    ]
    return sorted(options, key=lambda r: (r.arrival, r.truck))


def pick_route(lot, offer, view):
    """在窗口内且赶得上最迟进库时刻的最早路线。"""
    usable = [
        route
        for route in candidate_routes(lot, offer, view)
        if route.arrival <= lot.deadline and offer.start <= route.arrival <= offer.end
    ]
    return usable[0] if usable else None


def feasibility(lot, offer, view):
    """查明货物是否可在窗口内救援;返回不可行原因(空表为可行)。"""
    reasons = []
    if offer.site not in view.allow_move.get(lot.pallet_id, set()):
        reasons.append("货主授权未覆盖该站")
    if not candidate_routes(lot, offer, view):
        reasons.append("无可用路线或车次余位不足")
    elif pick_route(lot, offer, view) is None:
        route = candidate_routes(lot, offer, view)[0]
        if route.arrival > lot.deadline:
            reasons.append("路线到库超过最迟进库时刻")
        else:
            reasons.append("到库时刻不在开放班次内")
    if not offer.fits(lot):
        reasons.append("温区范围装不下货物留温限额")
    groups = view.zone_groups.get((offer.site, offer.zone), set())
    if any(offer.blocks(lot.group, other) for other in groups):
        reasons.append("同区存在禁混组合")
    if view.offer_free.get(offer.id, 0) <= 0:
        reasons.append("库位不足")
    return reasons


def allocate(applications, view):
    """对一批申请作分派。

    申请先后不影响结果:按(最迟进库时刻, 登记顺序, 托盘号)排序,
    逐个安放到其申请的库位;同一托盘只安放一次。返回 (placements, rejections)。
    """
    lots = view.lots

    def priority(application):
        lot = lots[application["pallet_id"]]
        return (lot.deadline, lot.registration, lot.pallet_id, application["offer_id"])

    placements = []
    rejections = []
    placed = set()
    for application in sorted(applications, key=priority):
        pallet_id = application["pallet_id"]
        offer_id = application["offer_id"]
        if pallet_id in placed:
            continue
        lot = lots[pallet_id]
        offer = view.offers[offer_id]
        reasons = feasibility(lot, offer, view)
        if reasons:
            rejections.append({**application, "reasons": reasons})
            continue
        route = pick_route(lot, offer, view)
        placements.append(
            {
                "pallet_id": pallet_id,
                "offer_id": offer_id,
                "site": offer.site,
                "zone": offer.zone,
                "route": route,
            }
        )
        placed.add(pallet_id)
        view.offer_free[offer_id] -= 1
        view.route_left[route_key(route)] -= 1
        view.zone_groups.setdefault((offer.site, offer.zone), set()).add(lot.group)
    return placements, rejections
