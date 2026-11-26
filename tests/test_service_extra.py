"""补传资料重新限制、报失败重排、修订保留原件等规则。"""

import unittest

from custody.service import (
    AT_ORIGIN,
    C_BROKEN,
    HELD_NORMAL,
    QUARANTINE,
    RELEASED,
    RESTRICTED,
    CustodyService,
    RuleViolation,
)

T = "2026-11-27T%s:00+08:00"


def build_service():
    svc = CustodyService()
    svc.publish_offer(
        {"id": "OF", "site": "S", "zone": "Z", "start": T % "06:00", "end": T % "12:00",
         "places": 2, "occupied": 0, "min_c": 1, "max_c": 5, "incompatible": []},
        actor="S-shift0", at=T % "05:00",
    )
    for pid, owner in (("P1", "o1"), ("P2", "o2")):
        svc.report_lot(
            {"pallet_id": pid, "owner": owner, "origin": "E", "group": "g",
             "registration": T % "05:00", "deadline": T % "10:00", "min_c": 1, "max_c": 5},
            actor="E-shift0", at=T % "05:00",
        )
        svc.grant_permission(
            {"id": f"G{pid}", "pallet_id": pid, "allow_move": ["S"],
             "emergency_keep": ["S"], "release_to": [f"truck-{pid}"]},
            actor="owner-desk", at=T % "05:01",
        )
    svc.announce_route(
        {"from": "E", "to": "S", "truck": "T1", "arrival": T % "07:00", "places": 2},
        actor="carrier-desk", at=T % "05:02",
    )
    return svc


def load_trip(svc):
    svc.record_loading(
        {"trip": "TR", "planned": ["P1", "P2"], "actually_loaded": ["P1", "P2"],
         "start": T % "06:30", "arrival": T % "07:00"},
        actor="E-shift1", at=T % "06:35",
    )


def temp(seq_max, reported_at):
    return {
        "trip": "TR", "instrument": "I1", "seq": 1,
        "start": T % "06:30", "end": T % "07:05", "min_c": 2, "max_c": seq_max,
    }, reported_at


class RestrictionTest(unittest.TestCase):
    def setUp(self):
        self.svc = build_service()
        self.svc.request_move("P1", "OF", actor="E-shift0", at=T % "05:10")
        self.svc.request_move("P2", "OF", actor="E-shift0", at=T % "05:10")
        placed = self.svc.allocate(actor="dispatch", at=T % "05:15")["placed"]
        self.assertEqual(len(placed), 2)
        for commitment in self.svc.commitment_list(valid_only=True):
            self.svc.confirm(commitment["id"], "site", actor="S-shift0", at=T % "05:20")
            self.svc.confirm(commitment["id"], "carrier", actor="carrier-desk", at=T % "05:21")
        load_trip(self.svc)
        raw, at = temp(3, T % "06:40")
        self.svc.report_temperature(raw, actor="carrier-desk", at=at)

    def test_normal_intake_then_late_evidence_restricts(self):
        svc = self.svc
        decisions = svc.receive("TR", "S", actor="S-shift1", at=T % "07:05")
        self.assertTrue(all(d["decision"] == "normal" for d in decisions))
        self.assertEqual(svc.custody["P1"].status, HELD_NORMAL)
        # P2 已被货主授权人领走。
        svc.release_to_retriever(["P2"], "truck-P2", "S", actor="S-shift1", at=T % "07:30")
        self.assertEqual(svc.custody["P2"].status, RELEASED)
        # 补传的修订片段证明同趟运输超限。
        raw, at = temp(6, T % "08:00")
        changes = svc.report_temperature(raw, actor="carrier-desk", at=at)
        by_pallet = {c["pallet_id"]: c["change"] for c in changes}
        # 已按正常入库的 P1 被重新限制,并通知当前保管方。
        self.assertEqual(by_pallet["P1"], "restricted")
        self.assertEqual(svc.custody["P1"].status, RESTRICTED)
        self.assertTrue(
            any(n["kind"] == "restrict" and n["to"] == "S" and n["pallet_id"] == "P1"
                for n in svc.notice_list())
        )
        # 已实际交出的 P2 只保留事实并通知,不改写已发生的领回。
        self.assertEqual(by_pallet["P2"], "notice_only")
        self.assertEqual(svc.custody["P2"].status, RELEASED)
        self.assertEqual(svc.custody["P2"].released_to, "truck-P2")
        # 证据未齐全前不得解除限制。
        with self.assertRaises(RuleViolation):
            svc.lift_quarantine("P1", "S", "GP1", actor="S-shift1", at=T % "08:10")
        # 再补传证明回到限额内:当前实物保管人按货主权限解除。
        raw, at = temp(4, T % "08:30")
        svc.report_temperature(raw, actor="carrier-desk", at=at)
        self.assertTrue(svc.custody["P1"].clearable)
        svc.lift_quarantine("P1", "S", "GP1", actor="S-shift2", at=T % "08:35")
        self.assertEqual(svc.custody["P1"].status, HELD_NORMAL)

    def test_revision_keeps_original_segments(self):
        svc = self.svc
        svc.receive("TR", "S", actor="S-shift1", at=T % "07:05")
        raw, at = temp(6, T % "08:00")
        svc.report_temperature(raw, actor="carrier-desk", at=at)
        history = svc.segments.history("TR")
        self.assertEqual(len(history), 2)
        self.assertEqual(len(svc.segments.superseded("TR")), 1)
        self.assertEqual(svc.segments.valid("TR")[0].max_c, 6.0)

    def test_refusals_do_not_remove_custody(self):
        svc = self.svc
        svc.receive("TR", "S", actor="S-shift1", at=T % "07:05")
        svc.refuse_normal_intake("P1", "S", "单证待补", actor="S-shift1", at=T % "07:10")
        svc.refuse_outbound("P2", "S", "车证不符", actor="S-shift1", at=T % "07:12")
        listed = {e["pallet_id"] for e in svc.custody_list(site="S")}
        self.assertEqual(listed, {"P1", "P2"})
        kinds = [n["kind"] for n in svc.notice_list(site="S")]
        self.assertIn("intake_refused", kinds)
        self.assertIn("outbound_refused", kinds)


class FailureAndHandoverTest(unittest.TestCase):
    def test_failure_breaks_confirmed_commitment_after_handover(self):
        svc = build_service()
        svc.request_move("P1", "OF", actor="E-shift0", at=T % "05:10")
        svc.allocate(actor="dispatch", at=T % "05:15")
        (commitment,) = svc.commitment_list(valid_only=True)
        svc.confirm(commitment["id"], "site", actor="S-shift0", at=T % "05:20")
        svc.confirm(commitment["id"], "carrier", actor="carrier-desk", at=T % "05:21")
        # 夜班报失败;早班接班重放事件账后重排。
        svc.report_failure("site", "S", "压缩机故障,无法履约", actor="S-shift1", at=T % "06:00")
        resumed = CustodyService.load_events(svc.dump_events())
        self.assertEqual(resumed.pallet_status("P1"), svc.pallet_status("P1"))
        result = resumed.replan(actor="dispatch-shift2", at=T % "06:05")
        broken = [c for c in result["changes"] if c["status"] == C_BROKEN]
        self.assertEqual([c["id"] for c in broken], [commitment["id"]])
        self.assertEqual(resumed.custody["P1"].status, AT_ORIGIN)
        self.assertTrue(
            any(n["kind"] == "commitment_broken" and n["to"] == "E" for n in resumed.notice_list())
        )

    def test_revocation_without_emergency_keep_breaks_commitment(self):
        svc = CustodyService()
        svc.publish_offer(
            {"id": "OF", "site": "S", "zone": "Z", "start": T % "06:00", "end": T % "12:00",
             "places": 1, "occupied": 0, "min_c": 1, "max_c": 5, "incompatible": []},
            actor="S-shift0", at=T % "05:00",
        )
        svc.report_lot(
            {"pallet_id": "P9", "owner": "o9", "origin": "E", "group": "g",
             "registration": T % "05:00", "deadline": T % "10:00", "min_c": 1, "max_c": 5},
            actor="E-shift0", at=T % "05:00",
        )
        svc.grant_permission(
            {"id": "G9", "pallet_id": "P9", "allow_move": ["S"],
             "emergency_keep": [], "release_to": ["truck-P9"]},
            actor="owner-desk", at=T % "05:01",
        )
        svc.announce_route(
            {"from": "E", "to": "S", "truck": "T9", "arrival": T % "07:00", "places": 1},
            actor="carrier-desk", at=T % "05:02",
        )
        svc.request_move("P9", "OF", actor="E-shift0", at=T % "05:10")
        svc.allocate(actor="dispatch", at=T % "05:15")
        (commitment,) = svc.commitment_list(valid_only=True)
        svc.confirm(commitment["id"], "site", actor="S-shift0", at=T % "05:20")
        svc.confirm(commitment["id"], "carrier", actor="carrier-desk", at=T % "05:21")
        svc.revoke_permission("G9", "allow_move", actor="owner-desk", at=T % "06:00")
        result = svc.replan(actor="dispatch", at=T % "06:05")
        broken = [c for c in result["changes"] if c["status"] == C_BROKEN]
        self.assertEqual([c["id"] for c in broken], [commitment["id"]])

    def test_temperature_misfit_breaks_confirmed_commitment(self):
        svc = CustodyService()
        svc.ingest(
            {
                "offers": [
                    {"id": "OF", "site": "S", "zone": "Z", "start": T % "06:00",
                     "end": T % "12:00", "places": 1, "occupied": 0,
                     "min_c": 1, "max_c": 4, "incompatible": []}
                ],
                "lots": [
                    {"pallet_id": "P7", "owner": "o7", "origin": "E", "group": "g",
                     "registration": T % "05:00", "deadline": T % "10:00",
                     "min_c": 1, "max_c": 5}
                ],
                "permissions": [
                    {"id": "G7", "pallet_id": "P7", "allow_move": ["S"],
                     "emergency_keep": ["S"], "release_to": ["truck-P7"]}
                ],
                "commitments": [
                    {"pallet_id": "P7", "trip": "T7", "site": "S",
                     "site_confirmed": True, "carrier_confirmed": True}
                ],
            },
            actor="exchange", at=T % "05:30",
        )
        result = svc.replan(actor="dispatch", at=T % "05:40")
        broken = [c for c in result["changes"] if c["status"] == C_BROKEN]
        self.assertEqual(len(broken), 1)
        commitment = svc.commitment_list()[0]
        self.assertEqual(commitment["status"], C_BROKEN)
        self.assertIn("温度", commitment["reason"])


if __name__ == "__main__":
    unittest.main()
