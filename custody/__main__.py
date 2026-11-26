"""本地联调演示:python3 -m custody data/source_records.json

用合成交换记录走一遍:重排 → 到库接收 → 补传温度 → 解除隔离与领回,
并打印托盘状态、库位占用原因与值班通知。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from .service import CustodyService

T = "2026-11-27T%s:00+08:00"


def show(title, payload):
    print(f"\n== {title} ==")
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def main(argv=None):
    argv = argv if argv is not None else sys.argv[1:]
    path = Path(argv[0]) if argv else Path("data/source_records.json")
    data = json.loads(path.read_text(encoding="utf-8"))

    svc = CustodyService()
    svc.ingest(data, actor="exchange", at=T % "05:30")
    print(f"已接入交换记录: {path}")

    # 07:25 货主撤回 R9 的换站授权(记录已在交换资料中);07:30 调度重排。
    show("07:30 重排结果", svc.replan(actor="dispatch-shift1", at=T % "07:30"))

    # 07:45 H2 到达北站接收;R9 的 allow_move 已在途中撤回,只能应急保管。
    show("07:45 H2 到达 north 接收", svc.receive("H2", "north", actor="north-shift2", at=T % "07:45"))

    # 08:00 补传的温度片段到位,复核同趟托盘。
    show("08:00 补传温度后复核", svc.reassess_trip("H2", actor="north-shift2", at=T % "08:00"))

    # 证据齐全的 R8 由当前保管人按货主权限解除隔离;R9 仍超限,解除被拒。
    try:
        svc.lift_quarantine("R9", "north", "M5", actor="north-shift2", at=T % "08:05")
    except Exception as exc:  # noqa: BLE001 - 演示拒绝原因
        print(f"\nR9 解除隔离被拒: {exc}")
    svc.lift_quarantine("R8", "north", "M4", actor="north-shift2", at=T % "08:06")
    print("R8 已由 north 按货主授权 M4 解除隔离")

    # 领取人须与货权方当前授权相符;以实际领走的托盘解除保管。
    show(
        "08:20 领取(含一次不符授权的被拒)",
        {
            "R8->own-truck-7": svc.release_to_retriever(["R8"], "own-truck-7", "north", actor="north-shift3", at=T % "08:20"),
            "R9->own-truck-7": svc.release_to_retriever(["R9"], "own-truck-7", "north", actor="north-shift3", at=T % "08:21"),
            "R9->own-truck-9": svc.release_to_retriever(["R9"], "own-truck-9", "north", actor="north-shift3", at=T % "08:22"),
        },
    )

    for pallet_id in ("R8", "R9", "R10"):
        show(f"托盘 {pallet_id} 状态", svc.pallet_status(pallet_id))
    show("north 空位占用原因", svc.slot_explanation(site="north"))
    show("各库保管清单", {site: svc.custody_list(site=site) for site in ("north", "east", "west")})
    show("值班通知", svc.notice_list())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
