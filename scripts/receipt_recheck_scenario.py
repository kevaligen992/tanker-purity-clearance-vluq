#!/usr/bin/env python3
"""槽车档期入库回执 + 洁净分级 + 部分复检 + 重启围栏 + 限值切换回滚 验收脚本。

运行（仓库根目录）：

    PYTHONPATH=src python3 scripts/receipt_recheck_scenario.py

脚本用临时 SQLite 复现任务描述的完整故事：

1. 同一档期 SLT-RCP-DEMO 先到一份完整原检回执（申报 G5，实测落在 G5 内）。
2. 随后只更正单离子一项的部分复检到达，换算值 0.0100000000000000005 ppb
   精确等于 10.0000000000000005 ppt —— 刚越过 G5 的 10.0 ppt 上限，
   但 float 舍入后会塌回 10.0。系统按 Decimal 精确比对把档位定为 G4，
   并在回执中给出每条判据与证据来源。
3. 调度用 G4 检索能查到该车（补低档缺口），strict G5 查不到。
4. 服务重启后，晚到的原检（旧 revision）与复检重试（同 revision）都不能
   把复检更正后的档位放回检索。
5. 限值切换（G4 单离子收紧到 9 ppt）后存量档期回执与检索立即改判 G3；
   回滚到复检世代后恢复 G4；再次重启仍生效。

任何断言失败都会以非零码退出。
"""

from __future__ import annotations

import json
import sys
import tempfile
from decimal import Decimal
from pathlib import Path

from clean_barrel_index.pipeline import CleanBarrelPipeline
from clean_barrel_index.tanker_epoch_vault.contracts import (
    EpochRollbackRequest,
    EpochSwitchRequest,
)

SLOT_ID = "SLT-RCP-DEMO"
TANKER_ID = "PFA-ISO-777"
WINDOW_START = "2026-12-07T08:00:00Z"
WINDOW_END = "2026-12-07T12:00:00Z"

#: 刚越过 G5 单离子上限 10.0 ppt 的检测值（ppb 输入）。
TRAP_PPB = "0.0100000000000000005"
TRAP_PPT_EXACT = "10.0000000000000005"


def original_report() -> dict:
    return {
        "slot_id": SLOT_ID,
        "tanker_id": TANKER_ID,
        "container_type": "ISO_TANK_20KL",
        "chemical_service": "HF-49-EL",
        "purity_grade": "G5",
        "diss_valve": "DISS_632",
        "berth_hub": "FAB12-BAY-A1",
        "window_start": WINDOW_START,
        "window_end": WINDOW_END,
        # 原检三项都在 G5 限值内（单离子 9.6 <= 10；总离子 34.2 <= 35；颗粒 14 <= 15）
        "ion_value": "9.6",
        "ion_unit": "ppt",
        "total_ions_value": "34.2",
        "total_ions_unit": "ppt",
        "n2_blanket_kpa": 42.0,
        "dew_point_c": -70.0,
        "particle_005um": 14,
        "capacity_liters": 20000,
        "cycle_count": 3,
        "telemetry_tags": ["n2_blanket_ok", "inline_icp_ms", "iso_frame"],
        "delta_seq": 1,
        "report_kind": "FULL",
    }


def partial_recheck() -> dict:
    """部分复检：只更正单离子一项，其余字段不带，由原检基线补齐。"""
    return {
        "slot_id": SLOT_ID,
        "tanker_id": TANKER_ID,
        "delta_seq": 2,
        "report_kind": "PARTIAL_RECHECK",
        "ion_value": TRAP_PPB,
        "ion_unit": "ppb",
    }


def search_ids(pipe: CleanBarrelPipeline, grade: str, *, strict: bool = False) -> list[str]:
    res = pipe.search_and_score(
        grade=grade,
        chemical="HF-49-EL",
        diss_valve="DISS_632",
        berth_hub="FAB12-BAY-A1",
        window_start=WINDOW_START,
        window_end=WINDOW_END,
        strict_tier=strict,
    )
    return [c["slot_id"] for c in res["candidates"]]


def brief_receipt(receipt: dict) -> dict:
    return {
        "receipt_id": receipt["receipt_id"],
        "revision": receipt["revision"],
        "report_kind": receipt["report_kind"],
        "status_code": receipt["status_code"],
        "declared_tier": receipt["declared_tier"],
        "assessed_tier": receipt["assessed_tier"],
        "grade_decision": receipt["grade_decision"],
        "release_status": receipt["release_status"],
        "release_tier": receipt["release_tier"],
        "merged_from_prior_report": receipt["merged_from_prior_report"],
        "blocking": {
            "tier": receipt["assessment"]["blocking_tier"],
            "criterion": receipt["assessment"]["blocking_criterion"],
            "actual": receipt["assessment"]["blocking_actual_text"],
            "limit": receipt["assessment"]["blocking_limit_text"],
        },
        "basis": receipt["assessment"]["basis"],
        "criteria_provenance": receipt["criteria_provenance"],
    }


def main() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="receipt-scenario-"))
    db_path = workdir / "receipt_scenario.sqlite"
    export_dir = workdir / "exports"
    print(f"[setup] 临时工作目录: {workdir}")

    failures: list[str] = []

    def check(condition: bool, message: str) -> None:
        print(f"[{'PASS' if condition else 'FAIL'}] {message}")
        if not condition:
            failures.append(message)

    # ------------------------------------------------------------------
    # 1) 原检回执
    # ------------------------------------------------------------------
    pipe = CleanBarrelPipeline(db_path=db_path, export_dir=export_dir, bootstrap_seed=False)
    r1 = pipe.ingest_deltas([original_report()], publish_epoch_id="ep-original")
    receipt_r1 = r1["receipts"][0]
    print("\n=== 原检回执 (revision=1, FULL) ===")
    print(json.dumps(brief_receipt(receipt_r1), ensure_ascii=False, indent=2))
    check(receipt_r1["assessed_tier"] == "SEMI_G5_10PPT", "原检实测支持申报 G5，回执定级 G5")

    # ------------------------------------------------------------------
    # 2) 同一档期的部分复检回执（只更正单离子，踩舍入边界）
    # ------------------------------------------------------------------
    r2 = pipe.ingest_deltas([partial_recheck()], publish_epoch_id="ep-recheck")
    receipt_r2 = r2["receipts"][0]
    print("\n=== 部分复检回执 (revision=2, PARTIAL_RECHECK) ===")
    print(json.dumps(brief_receipt(receipt_r2), ensure_ascii=False, indent=2))

    check(r2["receipt_gate"].get("APPLIED") == 1, "部分复检作为更高 revision 被应用")
    check(receipt_r2["merged_from_prior_report"] is True, "回执标明该结果由部分复检与原检其余项合并")
    check(receipt_r2["assessed_tier"] == "SEMI_G4_100PPT", "精确比对后刚超限值不被判为 G5，改判 G4")
    blocking_actual = receipt_r2["assessment"]["blocking_actual_text"]
    check(
        Decimal(blocking_actual) == Decimal(TRAP_PPT_EXACT)
        and Decimal(blocking_actual) > Decimal("10.0"),
        f"阻断证据保留精确换算值 {blocking_actual}（数值={TRAP_PPT_EXACT}，"
        f"严格大于 10.0，未被 float 舍入到 10.0）",
    )
    prov = receipt_r2["criteria_provenance"]
    check(prov["single_ion"]["revision"] == 2, "单离子项证据来自 rev2 部分复检")
    check(prov["total_ions"]["revision"] == 1 and prov["particle"]["revision"] == 1,
          "总离子/颗粒项沿用 rev1 原检并在回执中标注来源")

    view = pipe.query_slot_receipt(SLOT_ID)
    check(view is not None and len(view["receipts"]) == 2, "调度可按档期查到原检+复检两份回执")

    g4_ids = search_ids(pipe, "G4")
    g5_strict_ids = search_ids(pipe, "G5", strict=True)
    print(f"\n[search] G4 检索命中: {g4_ids}")
    print(f"[search] strict G5 检索命中: {g5_strict_ids}")
    check(SLOT_ID in g4_ids, "申报过高的车以实测 G4 档位补上 G4 低档缺口")
    check(SLOT_ID not in g5_strict_ids, "strict G5 检索不再放行该档期")

    print("\n[verdict] 系统仍可放车的依据：合并证据三项全部满足现行 G4 限值"
          "（单离子 10.0000000000000005 <= 100；总离子 34.2 <= 300；颗粒 14 <= 50），"
          "且 G5 被 Decimal 精确边界比较明确否决；回执逐项记录数值、限值与证据来源。")
    pipe.close()

    # ------------------------------------------------------------------
    # 3) 服务重启：晚到原记录 + 重试都不能放回复检改过的档位
    # ------------------------------------------------------------------
    pipe = CleanBarrelPipeline(db_path=db_path, export_dir=export_dir, bootstrap_seed=False)
    reopened = pipe.query_slot_receipt(SLOT_ID)
    check(reopened is not None and reopened["assessed_tier"] == "SEMI_G4_100PPT",
          "重启后从 SQLite 回执存储恢复复检后的 G4 档位")
    check(SLOT_ID in search_ids(pipe, "G4"), "重启后无需新摄取，G4 检索即可命中")

    late = pipe.ingest_deltas([original_report()])  # 晚到的 rev1 原记录
    retry = pipe.ingest_deltas([partial_recheck()])  # rev2 复检重试
    print("\n=== 重启后乱序/重试闸门 ===")
    print("晚到原记录 gate:", json.dumps(late["receipt_gate"], ensure_ascii=False),
          "| 回执状态:", late["receipts"][0]["status_code"])
    print("复检重试 gate:", json.dumps(retry["receipt_gate"], ensure_ascii=False),
          "| 回执状态:", retry["receipts"][0]["status_code"])
    check(late["receipt_gate"].get("STALE_LATE_RECORD") == 1, "晚到的旧 revision 原记录被栅栏拦截")
    check(retry["receipt_gate"].get("IDEMPOTENT_REPLAY") == 1, "同 revision 同载荷重试幂等返回原回执")

    after = pipe.query_slot_receipt(SLOT_ID)
    check(after is not None and after["latest_revision"] == 2 and after["assessed_tier"] == "SEMI_G4_100PPT",
          "晚到原记录/重试后权威档位仍是复检更正的 G4")
    check(SLOT_ID in search_ids(pipe, "G4"), "闸门后 G4 检索仍命中")
    check(SLOT_ID not in search_ids(pipe, "G5", strict=True), "闸门后 strict G5 仍不放行")

    # ------------------------------------------------------------------
    # 4) 限值切换：存量档期回执与检索反映新生效限值
    # ------------------------------------------------------------------
    head = pipe.vault.current_epoch()
    switch = pipe.vault.advance_epoch(
        EpochSwitchRequest(
            target_epoch_id="ep-tight-g4",
            expected_version=head.epoch_version,
            actor="policy-admin",
            reason="LIMIT_SWITCH_G4_SINGLE_TO_9",
            policy_overrides={
                "purity_tier_limits_ppt": {"SEMI_G4_100PPT": {"max_single_ion_ppt": 9.0}}
            },
        )
    )
    check(switch.accepted, f"限值切换世代提交成功: {switch.status_code}")
    tight_view = pipe.query_slot_receipt(SLOT_ID)
    check(tight_view is not None and tight_view["assessed_tier"] == "SEMI_G3_1PPB",
          "G4 单离子限值收紧到 9 后，存量档期回执实时改判 G3")
    check(SLOT_ID not in search_ids(pipe, "G4", strict=True), "收紧后 strict G4 检索不再命中")
    check(SLOT_ID in search_ids(pipe, "G3"), "收紧后 G3 检索（限值 1000）命中该车")

    # ------------------------------------------------------------------
    # 5) 回滚到复检世代：限值/回执/检索全部恢复
    # ------------------------------------------------------------------
    cur = pipe.vault.current_epoch()
    rollback = pipe.vault.rollback_epoch(
        EpochRollbackRequest(
            target_epoch_id="ep-recheck",
            expected_version=cur.epoch_version,
            actor="policy-admin",
            reason="LIMIT_ROLLBACK_TO_EP_RECHECK",
        )
    )
    check(rollback.accepted, f"限值回滚世代提交成功: {rollback.status_code}")
    back_view = pipe.query_slot_receipt(SLOT_ID)
    restored_limit = pipe.vault.current_policy()["purity_tier_limits_ppt"]["SEMI_G4_100PPT"][
        "max_single_ion_ppt"
    ]
    check(restored_limit == 100.0, "回滚后 G4 单离子限值恢复为 100.0 ppt")
    check(back_view is not None and back_view["assessed_tier"] == "SEMI_G4_100PPT",
          "回滚后存量档期回执恢复 G4")
    check(SLOT_ID in search_ids(pipe, "G4", strict=True), "回滚后 strict G4 检索恢复命中")
    pipe.close()

    # ------------------------------------------------------------------
    # 6) 再次重启：回滚后的限值与档位仍然生效
    # ------------------------------------------------------------------
    pipe = CleanBarrelPipeline(db_path=db_path, export_dir=export_dir, bootstrap_seed=False)
    final_view = pipe.query_slot_receipt(SLOT_ID)
    final_limit = pipe.effective_policy()["purity_tier_limits_ppt"]["SEMI_G4_100PPT"][
        "max_single_ion_ppt"
    ]
    check(final_limit == 100.0, "再次重启后生效限值为回滚后的基线限值")
    check(final_view is not None and final_view["assessed_tier"] == "SEMI_G4_100PPT",
          "再次重启后回执档位仍为 G4")
    check(SLOT_ID in search_ids(pipe, "G4", strict=True), "再次重启后检索与回执一致")
    pipe.close()

    print("\n=== 验收结论 ===")
    if failures:
        print(f"FAILED: {len(failures)} 项断言未通过: {failures}")
        return 1
    print("ALL CHECKS PASSED：原检与部分复检回执齐备；精确边界不被舍入翻转；"
          "重启/晚到/重试不能回退复检档位；限值切换与回滚同时驱动回执与检索。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
