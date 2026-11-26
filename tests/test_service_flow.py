"""用合成记录走通应急托管全流程:重排、接收、补传、隔离、领回、查询。"""

import json
import unittest
from pathlib import Path

from custody.service import (
    AT_ORIGIN,
    C_KEEP_ONLY,
    C_UNFULFILLED,
    HELD_NORMAL,
    IN_TRANSIT,
    QUARANTINE,
    RELEASED,
    CustodyService,
    RuleViolation,
)

DATA = Path(__file__).resolve().parents[1] / "data" / "source_records.json"
T = "2026-11-27T%s:00+08:00"


class SourceFlowTest(unittest.TestCase):
    def setUp(self):
        self.svc = CustodyService()
        self.svc.ingest(json.loads(DATA.read_text(encoding="utf-8")), actor="exchange", at=T % "05:30")

    def test_ingest_builds_custody_and_commitments(self):
        svc = self.svc
        self.assertEqual(svc.custody["R8"].status, IN_TRANSIT)
        self.assertEqual(svc.custody["R9"].status, IN_TRANSIT)
        # 提货时车队只拿到承诺中的一部分,没提的仍由原库负责。
        self.assertEqual(svc.custody["R10"].status, AT_ORIGIN)
        self.assertEqual(svc.custody["R10"].custodian, "east")
        by_pallet = {c.pallet_id: c for c in svc.commitments.values()}
        self.assertTrue(by_pallet["R8"].confirmed)
        self.assertTrue(by_pallet["R9"].confirmed)
        self.assertEqual(by_pallet["R10"].status, C_UNFULFILLED)
        self.assertTrue(
            any(n["pallet_id"] == "R10" and n["to"] == "east" for n in svc.notice_list())
        )

    def test_replan_keeps_confirmed_and_converts_revoked(self):
        svc = self.svc
        result = svc.replan(actor="dispatch-shift1", at=T % "07:30")
        by_pallet = {c.pallet_id: c for c in svc.commitments.values()}
        # R8 授权未动,双方已确认的承诺留住。
        self.assertEqual(by_pallet["R8"].status, "active")
        # R9 途中被撤回换站授权,但保留应急保管:承诺转为只接收保管。
        self.assertEqual(by_pallet["R9"].status, C_KEEP_ONLY)
        # R10 没有任何货主授权,自动申请被驳回,仍留在原库。
        self.assertEqual(svc.custody["R10"].status, AT_ORIGIN)
        rejected = result["allocation"]["rejected"]
        self.assertEqual({r["pallet_id"] for r in rejected}, {"R10"})
        for rejection in rejected:
            self.assertIn("货主授权未覆盖该站", rejection["reasons"])

    def test_receive_quarantine_on_missing_segment(self):
        svc = self.svc
        svc.replan(actor="dispatch-shift1", at=T % "07:30")
        decisions = svc.receive("H2", "north", actor="north-shift2", at=T % "07:45")
        by_pallet = {d["pallet_id"]: d for d in decisions}
        # 07:19-07:24 缺段(片段 08:00 才补传),两托盘整批隔离保管。
        self.assertEqual(by_pallet["R8"]["decision"], "quarantine")
        self.assertEqual(by_pallet["R8"]["verdict"], "missing")
        self.assertEqual(by_pallet["R9"]["decision"], "quarantine")
        # R9 的换站授权已在途中撤回:按原授权的应急保管条件卸货,只接收保管。
        self.assertEqual(by_pallet["R9"]["basis"], "emergency_keep")
        self.assertTrue(by_pallet["R9"]["keep_only"])
        self.assertEqual(by_pallet["R8"]["basis"], "move")
        self.assertEqual(svc.custody["R8"].status, QUARANTINE)
        self.assertEqual(svc.custody["R9"].custodian, "north")

    def test_late_segment_clears_r8_but_not_r9(self):
        svc = self.svc
        svc.replan(actor="dispatch-shift1", at=T % "07:30")
        svc.receive("H2", "north", actor="north-shift2", at=T % "07:45")
        changes = svc.reassess_trip("H2", actor="north-shift2", at=T % "08:00")
        self.assertEqual(changes, [{"pallet_id": "R8", "change": "clearable"}])
        self.assertTrue(svc.custody["R8"].clearable)
        # R9 实测 4.6 超出留温限额 4,仍须隔离。
        self.assertEqual(svc.custody["R9"].status, QUARANTINE)
        self.assertFalse(svc.custody["R9"].clearable)

    def test_lift_quarantine_only_by_custodian_with_evidence_and_authority(self):
        svc = self.svc
        svc.replan(actor="dispatch-shift1", at=T % "07:30")
        svc.receive("H2", "north", actor="north-shift2", at=T % "07:45")
        svc.reassess_trip("H2", actor="north-shift2", at=T % "08:00")
        # 证据未齐全/仍超限不得解除。
        with self.assertRaises(RuleViolation):
            svc.lift_quarantine("R9", "north", "M5", actor="north-shift2", at=T % "08:05")
        # 只能由当前实物保管人解除。
        with self.assertRaises(RuleViolation):
            svc.lift_quarantine("R8", "west", "M4", actor="west-shift2", at=T % "08:05")
        # 须引用货主对该托盘的授权编号。
        with self.assertRaises(RuleViolation):
            svc.lift_quarantine("R8", "north", "M5", actor="north-shift2", at=T % "08:05")
        svc.lift_quarantine("R8", "north", "M4", actor="north-shift2", at=T % "08:06")
        self.assertEqual(svc.custody["R8"].status, HELD_NORMAL)

    def test_release_matches_current_authorization(self):
        svc = self.svc
        svc.replan(actor="dispatch-shift1", at=T % "07:30")
        svc.receive("H2", "north", actor="north-shift2", at=T % "07:45")
        svc.reassess_trip("H2", actor="north-shift2", at=T % "08:00")
        svc.lift_quarantine("R8", "north", "M4", actor="north-shift2", at=T % "08:06")
        # 领取人与货权方当前授权不符:拒绝出库,实物仍在保管清单中。
        refused = svc.release_to_retriever(["R8"], "own-truck-9", "north", actor="north-shift3", at=T % "08:20")
        self.assertFalse(refused[0]["ok"])
        self.assertEqual(svc.custody["R8"].status, HELD_NORMAL)
        self.assertIn("R8", [e["pallet_id"] for e in svc.custody_list(site="north")])
        # 以实际领走的托盘解除保管。
        taken = svc.release_to_retriever(["R8"], "own-truck-7", "north", actor="north-shift3", at=T % "08:21")
        self.assertTrue(taken[0]["ok"])
        self.assertEqual(svc.custody["R8"].status, RELEASED)
        self.assertEqual(svc.custody["R8"].released_to, "own-truck-7")
        # 货主从应急库另行领取隔离中的货:领取人相符即可,保管人执行。
        taken = svc.release_to_retriever(["R9"], "own-truck-9", "north", actor="north-shift3", at=T % "08:22")
        self.assertTrue(taken[0]["ok"])
        self.assertEqual(svc.custody["R9"].status, RELEASED)

    def test_keep_only_slot_cannot_dispatch(self):
        svc = self.svc
        svc.replan(actor="dispatch-shift1", at=T % "07:30")
        svc.receive("H2", "north", actor="north-shift2", at=T % "07:45")
        # 相同库位在这个阶段只接收保管,不取得代发或转库权。
        result = svc.request_move("R9", "O2", actor="north-shift2", at=T % "08:10")
        self.assertFalse(result["ok"])
        self.assertIn("只接收保管", result["reason"])
        self.assertEqual(svc.custody["R9"].status, QUARANTINE)
        self.assertIn("R9", [e["pallet_id"] for e in svc.custody_list(site="north")])

    def test_slot_explanation_and_pallet_status(self):
        svc = self.svc
        svc.replan(actor="dispatch-shift1", at=T % "07:30")
        svc.receive("H2", "north", actor="north-shift2", at=T % "07:45")
        (o1,) = svc.slot_explanation(offer_id="O1")
        self.assertEqual(o1["free"], 0)
        self.assertEqual(
            {p["pallet_id"] for p in o1["physical"]}, {"R8", "R9"}
        )
        r9 = svc.pallet_status("R9")
        self.assertEqual(r9["custodian"], "north")
        self.assertEqual(r9["status"], QUARANTINE)
        self.assertTrue(r9["keep_only"])
        self.assertFalse(r9["can_dispatch"])
        # 复电后谁可以领回:货权方当前提供的授权。
        self.assertEqual(r9["release_to"], ["own-truck-9"])
        self.assertEqual(r9["allow_move"], [])
        self.assertEqual(r9["emergency_keep"], ["north"])
        r10 = svc.pallet_status("R10")
        self.assertEqual(r10["custodian"], "east")
        self.assertEqual(r10["release_to"], [])
        self.assertEqual(r10["valid_commitments"], [])

    def test_handover_replay_continues_on_same_books(self):
        svc = self.svc
        svc.replan(actor="dispatch-shift1", at=T % "07:30")
        svc.receive("H2", "north", actor="north-shift2", at=T % "07:45")
        # 交班:接班班组从事件账重放,继续办理。
        resumed = CustodyService.load_events(svc.dump_events())
        self.assertEqual(
            resumed.pallet_status("R9"), svc.pallet_status("R9")
        )
        self.assertEqual(
            resumed.slot_explanation(offer_id="O1"), svc.slot_explanation(offer_id="O1")
        )
        changes = resumed.reassess_trip("H2", actor="north-shift3", at=T % "08:00")
        self.assertEqual(changes, [{"pallet_id": "R8", "change": "clearable"}])
        resumed.lift_quarantine("R8", "north", "M4", actor="north-shift3", at=T % "08:06")
        self.assertEqual(resumed.custody["R8"].status, HELD_NORMAL)


if __name__ == "__main__":
    unittest.main()
