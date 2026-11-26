import unittest

from custody.planning import PlanningView, allocate, feasibility, route_key
from custody.records import Lot, Offer, Route

T = "2026-11-27T%s:00+08:00"


def lot(pallet_id, group="sealed", registration="05:00", deadline="08:00",
        min_c=1, max_c=5, origin="east", owner="o"):
    return Lot.from_dict({
        "pallet_id": pallet_id, "owner": owner, "origin": origin, "group": group,
        "registration": T % registration, "deadline": T % deadline,
        "min_c": min_c, "max_c": max_c,
    })


def offer(oid="O1", site="north", zone="A", places=1, min_c=1, max_c=5,
          incompatible=(), start="06:00", end="12:00"):
    return Offer.from_dict({
        "id": oid, "site": site, "zone": zone,
        "start": T % start, "end": T % end,
        "places": places, "occupied": 0, "min_c": min_c, "max_c": max_c,
        "incompatible": [list(p) for p in incompatible],
    })


def route(origin="east", dest="north", truck="T1", arrival="07:00", places=3):
    return Route.from_dict({
        "from": origin, "to": dest, "truck": truck,
        "arrival": T % arrival, "places": places,
    })


def view(lots, offers, routes, allow_move=None, zone_groups=None, offer_free=None, route_left=None):
    lots = {l.pallet_id: l for l in lots}
    offers = {o.id: o for o in offers}
    return PlanningView(
        lots=lots,
        offers=offers,
        routes=list(routes),
        allow_move=allow_move or {pid: {"north", "west"} for pid in lots},
        zone_groups=zone_groups or {},
        offer_free=offer_free if offer_free is not None else {o.id: o.places for o in offers.values()},
        route_left=route_left if route_left is not None else {route_key(r): r.places for r in routes},
    )


def apply_for(*pairs):
    return [{"pallet_id": pid, "offer_id": oid} for pid, oid in pairs]


class PriorityTest(unittest.TestCase):
    def test_shorter_remaining_time_wins_over_first_come(self):
        # 先到申请不保证优先:先登记、先申请的 P1 剩余时间更长,让位于 P2。
        p1 = lot("P1", registration="05:00", deadline="09:00")
        p2 = lot("P2", registration="05:30", deadline="08:00")
        v = view([p1, p2], [offer(places=1)], [route()])
        placements, rejections = allocate(apply_for(("P1", "O1"), ("P2", "O1")), v)
        self.assertEqual([p["pallet_id"] for p in placements], ["P2"])
        self.assertEqual([r["pallet_id"] for r in rejections], ["P1"])
        self.assertIn("库位不足", rejections[0]["reasons"])

    def test_same_deadline_falls_back_to_registration_order(self):
        p1 = lot("P1", registration="05:20", deadline="08:00")
        p2 = lot("P2", registration="05:05", deadline="08:00")
        v = view([p1, p2], [offer(places=1)], [route()])
        placements, _ = allocate(apply_for(("P1", "O1"), ("P2", "O1")), v)
        self.assertEqual([p["pallet_id"] for p in placements], ["P2"])

    def test_lot_placed_only_once_across_offers(self):
        p1 = lot("P1")
        offers = [offer("O1", zone="A"), offer("O2", zone="B")]
        v = view([p1], offers, [route()])
        placements, _ = allocate(apply_for(("P1", "O1"), ("P1", "O2")), v)
        self.assertEqual(len(placements), 1)


class FeasibilityTest(unittest.TestCase):
    def check(self, lots, offers, routes, **kwargs):
        v = view(lots, offers, routes, **kwargs)
        the_lot = v.lots[lots[0].pallet_id]
        the_offer = v.offers[offers[0].id]
        return feasibility(the_lot, the_offer, v)

    def test_temperature_fit_required(self):
        reasons = self.check(
            [lot("P1", min_c=1, max_c=5)],
            [offer(min_c=1, max_c=4)],
            [route()],
        )
        self.assertIn("温区范围装不下货物留温限额", reasons)

    def test_authorization_required(self):
        reasons = self.check(
            [lot("P1")], [offer()], [route()],
            allow_move={"P1": {"west"}},
        )
        self.assertIn("货主授权未覆盖该站", reasons)

    def test_deadline_must_cover_arrival(self):
        reasons = self.check(
            [lot("P1", deadline="06:30")],
            [offer()],
            [route(arrival="07:00")],
        )
        self.assertIn("路线到库超过最迟进库时刻", reasons)

    def test_arrival_inside_open_shift(self):
        reasons = self.check(
            [lot("P1")],
            [offer(start="08:00", end="12:00")],
            [route(arrival="07:00")],
        )
        self.assertIn("到库时刻不在开放班次内", reasons)

    def test_incompatible_groups_not_colocated(self):
        reasons = self.check(
            [lot("P1", group="open")],
            [offer(incompatible=[("open", "sealed")])],
            [route()],
            zone_groups={("north", "A"): {"sealed"}},
        )
        self.assertIn("同区存在禁混组合", reasons)

    def test_route_capacity_limits_rescue(self):
        p1 = lot("P1", deadline="08:00")
        p2 = lot("P2", deadline="08:30")
        v = view([p1, p2], [offer(places=2)], [route(places=1)])
        placements, rejections = allocate(apply_for(("P1", "O1"), ("P2", "O1")), v)
        self.assertEqual([p["pallet_id"] for p in placements], ["P1"])
        self.assertIn("无可用路线或车次余位不足", rejections[0]["reasons"])

    def test_origin_site_competes_for_same_place(self):
        # 同一份空位被多家库申请:按剩余时间决定,与申请先后无关。
        p1 = lot("P1", origin="east", deadline="09:00", registration="05:00")
        p2 = lot("P2", origin="south", deadline="08:00", registration="05:40")
        routes = [route(origin="east"), route(origin="south", truck="T2")]
        v = view([p1, p2], [offer(places=1)], routes)
        placements, _ = allocate(apply_for(("P1", "O1"), ("P2", "O1")), v)
        self.assertEqual([p["pallet_id"] for p in placements], ["P2"])


if __name__ == "__main__":
    unittest.main()
