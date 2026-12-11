"""切换演练场景的初始数据（首次启动幂等写入）。

严格对应任务叙述的起点：

- 车 A：旧页面已提交 ``450斤``，部署新版时正在处理，持有 A 的原编号；
- 车 B：已在新页面提交 ``225公斤``，与 A 属同一地块，换算后净重恰好同为 225；
- 第三单 C：旧秤单只有无单位的 ``450``，挂「单位待核」并发放可续核凭据；
- 仓储台账中另有部署前已签收的现有入库车（车 D/E），迁移与回滚都不得让其消失；
- 收获安排中预置 A/B 两车的对账对象；亩产模块预置一条旧单位历史亩产记录。

所有标识都是稳定的业务编号，接口列表可按车辆/地块/原编号查到。
"""
from __future__ import annotations

from typing import Any

from app.cutover.repository import CutoverRepository, closing, now_iso

PLOT_ID = "FIEL-AREA-01"
PLOT_NAME = "西河畈 8 号田"
PLOT_AREA_MU = "6.00"

TICKET_A = "OLD-SCALE-A-0450"
TICKET_B = "NEW-W-B-225KG"
TICKET_C = "OLD-SLIP-C-450-NU"

LEDGER_A = "STOR-OLD-A-0450"
LEDGER_B = "STOR-B-225KG"
HARVEST_A = "HARV-A-0450"
HARVEST_B = "HARV-B-225KG"
YIELD_LEGACY = "CROP-LEGACY-3600JIN"
VERIFY_TOKEN_C = "VERIFY-C-450-003"

SCENARIO_VERSION = "1"


def _append_rows(
    db, module: str, seed_rows: list[dict[str, Any]], unique_field: str
) -> list[dict[str, Any]]:
    """把种子行追加进 modules JSON；按 unique_field 幂等，返回模块全量行。"""
    rows = CutoverRepository.read_module(db, module)
    existing_keys = {str(r.get(unique_field)) for r in rows}
    max_id = max((int(r.get("id", 0)) for r in rows), default=0)
    for seed in seed_rows:
        key = str(seed.get(unique_field))
        if key in existing_keys:
            continue
        max_id += 1
        seed = dict(seed)
        seed["id"] = seed.get("id") or max_id
        rows.append(seed)
        existing_keys.add(key)
    CutoverRepository.write_module(db, module, rows)
    return rows


def _field_rows() -> list[dict[str, Any]]:
    return [
        {
            "status": "已确认", "pending": False, "abnormal": False,
            "田块编号": PLOT_ID, "面积亩": PLOT_AREA_MU, "土壤类型": "壤土",
            "承包农户": "西河畈托管农户联合体", "登记编号": PLOT_ID,
            "负责人": "田管农技员", "生效版本": "v2-单位明确",
            "备注说明": f"{PLOT_NAME}；车A、车B同地块收获对账，两车标准净重均为225公斤",
        }
    ]


def _storage_rows() -> list[dict[str, Any]]:
    common = dict(入库日期="2026-12-11", 仓号柜号="中心粮库 1 号仓", 品质等级="待检测",
                  负责人="仓储岗", 生效版本="v2-单位明确")
    return [
        {
            **common,
            "入库日期": "2026-12-09", "仓号柜号": "中心粮库 1 号仓",
            "入库重量": "1280 公斤", "品质等级": "一等",
            "登记编号": "STOR-HIST-D-1280", "负责人": "旧仓储岗", "生效版本": "v1",
            "status": "已确认", "pending": False, "abnormal": False,
            "备注说明": "部署前已签收的现有入库车（车D），迁移/回滚不得删除",
            "vehicle": "车D", "车次": "车D", "plot_id": PLOT_ID,
            "weight_value": 1280, "weight_unit": "公斤", "net_kg": 1280,
            "cutover_source": "historical-ledger",
        },
        {
            **common,
            "入库日期": "2026-12-10", "仓号柜号": "中心粮库 2 号仓",
            "入库重量": "960 公斤", "品质等级": "二等",
            "登记编号": "STOR-HIST-E-960", "负责人": "旧仓储岗", "生效版本": "v1",
            "status": "已确认", "pending": False, "abnormal": False,
            "备注说明": "部署前已签收的现有入库车（车E），迁移/回滚不得删除",
            "vehicle": "车E", "车次": "车E", "plot_id": PLOT_ID,
            "weight_value": 960, "weight_unit": "公斤", "net_kg": 960,
            "cutover_source": "historical-ledger",
        },
        {
            **common,
            "入库重量": "225 公斤",
            "登记编号": LEDGER_B,
            "负责人": "新版仓储确认岗",
            "备注说明": "车B在新版页面提交225公斤，待新版仓储确认；"
                        "与车A换算后同为225公斤，但原编号/车次不同，禁止串单",
            "status": "待确认", "pending": True, "abnormal": False,
            "vehicle": "车B", "车次": "车B", "plot_id": PLOT_ID,
            "ticket_no": TICKET_B, "原编号": TICKET_B,
            "weight_value": 225, "weight_unit": "公斤", "net_kg": 225,
            "raw_value": "225", "raw_unit": "公斤", "raw_text": "225公斤",
            "cutover_source": "new-page",
        },
    ]


def _harvest_rows() -> list[dict[str, Any]]:
    return [
        {
            "收获日期": "2026-12-11", "预计产量": "450斤", "收割方式": "联合机收",
            "运输车辆": "车A", "登记编号": HARVEST_A, "负责人": "收获安排岗",
            "生效版本": "v1-旧页面", "备注说明": "旧页面为车A提交450斤，新版接管时正在处理；"
                                          f"原编号 {TICKET_A}",
            "status": "待确认", "pending": True, "abnormal": False,
            "ticket_no": TICKET_A, "plot_id": PLOT_ID, "vehicle": "车A",
            "declared_raw_text": "450斤",
        },
        {
            "收获日期": "2026-12-11", "预计产量": "225公斤", "收割方式": "联合机收",
            "运输车辆": "车B", "登记编号": HARVEST_B, "负责人": "收获安排岗",
            "生效版本": "v2-单位明确", "备注说明": "车B已在新页面提交225公斤（原生公斤单位）",
            "status": "待确认", "pending": True, "abnormal": False,
            "ticket_no": TICKET_B, "plot_id": PLOT_ID, "vehicle": "车B",
            "declared_raw_text": "225公斤",
        },
    ]


def _cropyield_rows() -> list[dict[str, Any]]:
    return [
        {
            "田块编号": PLOT_ID, "实收产量": "3600斤", "亩产公斤": "300",
            "记录日期": "2026-06-20", "登记编号": YIELD_LEGACY,
            "负责人": "老农技员", "生效版本": "v1-旧单位",
            "备注说明": "存量亩产记录：夏收实收3600斤，地块6亩，折合亩产300公斤；"
                        "迁移时保留3600斤原值并补明确单位换算",
            "status": "已确认", "pending": False, "abnormal": False,
            "cutover_source": "legacy-yield",
        }
    ]


def _weighing_rows() -> list[dict[str, Any]]:
    return [
        {
            "称重日期": "2026-12-11", "运输车辆": "车B", "地块编号": PLOT_ID,
            "原始编号": TICKET_B, "称重数值": "225", "称重单位": "公斤",
            "净重公斤": 225, "原始数值": "225", "原始单位": "公斤",
            "原始文本": "225公斤", "换算系数": "1",
            "来源通道": "new-page", "来源说明": "新版称重页面（单位明确，原生公斤）",
            "核对联编号": None, "迁移批次": None, "关联仓储编号": LEDGER_B,
            "登记编号": "WEIGH-B-225KG", "负责人": "新版称重岗",
            "生效版本": "v2-单位明确",
            "备注说明": "车B新版提交的225公斤标准记录；不得与车A的225公斤混为同一车次",
            "status": "待确认", "pending": True, "abnormal": False,
            "ticket_no": TICKET_B,
        }
    ]


def _ticket_a(ts: str) -> dict[str, Any]:
    return {
        "ticket_no": TICKET_A,
        "trip_key": f"{PLOT_ID}|车A|{TICKET_A}",
        "vehicle": "车A", "plot_id": PLOT_ID, "weigh_date": "2026-12-11",
        "raw_value": "450", "raw_unit": "斤", "raw_text": "450斤",
        "source_channel": "old-page",
        "source_name": "旧版称重页面：部署新版数据库时车A的提交正在处理",
        "status": "旧端处理中", "unit_state": "explicit",
        "conversion": None,
        "verify_token": None, "verify_state": None, "verify_evidence": None,
        "storage_id": None, "storage_no": None,
        "harvest_id": None, "harvest_no": HARVEST_A,
        "sheet_no": None, "line_no": None, "legacy_recheck": None,
        "created_at": ts, "updated_at": ts,
        "events": [
            {"at": ts, "action": "旧页面提交称重", "actor": "旧端称重员",
             "detail": {"raw_text": "450斤", "ticket_no": TICKET_A,
                        "note": "A的原编号是旧端申请入库与复查的唯一身份锚点"}}
        ],
    }


def _ticket_b(ts: str, storage_id: int | None, harvest_id: int | None) -> dict[str, Any]:
    return {
        "ticket_no": TICKET_B,
        "trip_key": f"{PLOT_ID}|车B|{TICKET_B}",
        "vehicle": "车B", "plot_id": PLOT_ID, "weigh_date": "2026-12-11",
        "raw_value": "225", "raw_unit": "公斤", "raw_text": "225公斤",
        "source_channel": "new-page",
        "source_name": "新版称重页面：单位明确的 225 公斤提交",
        "status": "新版已提交", "unit_state": "explicit",
        "conversion": None,
        "verify_token": None, "verify_state": None, "verify_evidence": None,
        "storage_id": storage_id, "storage_no": LEDGER_B,
        "harvest_id": harvest_id, "harvest_no": HARVEST_B,
        "sheet_no": None, "line_no": None, "legacy_recheck": None,
        "created_at": ts, "updated_at": ts,
        "events": [
            {"at": ts, "action": "新页面提交称重", "actor": "新版称重员",
             "detail": {"raw_text": "225公斤", "ticket_no": TICKET_B}}
        ],
    }


def _ticket_c(ts: str) -> dict[str, Any]:
    return {
        "ticket_no": TICKET_C,
        "trip_key": f"{PLOT_ID}|车C|{TICKET_C}",
        "vehicle": "车C", "plot_id": PLOT_ID, "weigh_date": "2026-12-11",
        "raw_value": "450", "raw_unit": None, "raw_text": "450",
        "source_channel": "paper-slip",
        "source_name": "旧磅房手写秤单：仅有数字 450，未写计量单位",
        "status": "单位待核", "unit_state": "missing",
        "conversion": None,
        "verify_token": VERIFY_TOKEN_C, "verify_state": "待续核",
        "verify_evidence": {
            "token": VERIFY_TOKEN_C,
            "ticket_no": TICKET_C,
            "raw_text": "450",
            "reason": "无单位旧秤单；450 与车A原值数值相近，但原编号、车次、来源不同，"
                      "严禁凭相近值补成车A同一单，也不得自行假定为斤或公斤",
            "possible_conversions": {"斤": "225 公斤", "公斤": "450 公斤"},
            "resume": f"POST /api/cutover/tickets/{TICKET_C}/verify",
        },
        "storage_id": None, "storage_no": None,
        "harvest_id": None, "harvest_no": None,
        "sheet_no": None, "line_no": None, "legacy_recheck": None,
        "created_at": ts, "updated_at": ts,
        "events": [
            {"at": ts, "action": "无单位旧秤单归档", "actor": "迁移核对岗",
             "detail": {"token": VERIFY_TOKEN_C,
                        "note": "查实前不进入正式亩产，保留可续核凭据"}}
        ],
    }


def ensure_scenario(repo: CutoverRepository) -> dict[str, int]:
    """幂等写入场景初始数据，返回各类记录数量。"""
    ts = now_iso()
    already_seeded = repo.get_meta("scenario_seed_version") is not None
    with repo.tx() as db:
        _append_rows(db, "field", _field_rows(), "田块编号")
        storage_rows = _append_rows(db, "storage", _storage_rows(), "登记编号")
        harvest_rows = _append_rows(db, "harvest", _harvest_rows(), "登记编号")
        _append_rows(db, "cropyield", _cropyield_rows(), "登记编号")
        _append_rows(db, "weighing", _weighing_rows(), "登记编号")

        def id_of(module: str, key_field: str, key: str) -> int | None:
            for row in CutoverRepository.read_module(db, module):
                if str(row.get(key_field)) == key:
                    return int(row["id"])
            return None

        storage_b_id = id_of("storage", "登记编号", LEDGER_B)
        harvest_a_id = id_of("harvest", "登记编号", HARVEST_A)
        harvest_b_id = id_of("harvest", "登记编号", HARVEST_B)

        ticket_a = _ticket_a(ts)
        ticket_a["harvest_id"] = harvest_a_id
        tickets = [ticket_a, _ticket_b(ts, storage_b_id, harvest_b_id), _ticket_c(ts)]
        for ticket in tickets:
            repo.insert_ticket_if_absent(db, ticket)

        if not already_seeded:
            # 场景起点的关键动作写入全局审计，使按原编号的照查链路完整。
            repo.audit(db, action="旧页面提交称重（部署前在途）", actor="旧端称重员",
                       ticket_no=TICKET_A, detail={"raw_text": "450斤", "status": "旧端处理中"})
            repo.audit(db, action="新页面提交称重", actor="新版称重员",
                       ticket_no=TICKET_B, detail={"raw_text": "225公斤", "status": "新版已提交"})
            repo.audit(db, action="无单位旧秤单归档待核", actor="迁移核对岗",
                       ticket_no=TICKET_C,
                       detail={"raw_text": "450", "verify_token": VERIFY_TOKEN_C,
                               "note": "查实前不进入正式亩产，保留可续核凭据"})
            repo.audit(
                db, action="场景数据初始化", actor="deploy-bootstrap",
                detail={"plot": PLOT_ID, "tickets": [TICKET_A, TICKET_B, TICKET_C]},
            )

        db.execute(
            "INSERT INTO co_meta(key,value) VALUES('scenario_seed_version',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (SCENARIO_VERSION,),
        )

    with closing(repo.connect()) as db:
        counts = {
            "tickets": len(repo.list_tickets()),
            "storage": len(CutoverRepository.read_module(db, "storage")),
            "harvest": len(CutoverRepository.read_module(db, "harvest")),
            "cropyield": len(CutoverRepository.read_module(db, "cropyield")),
            "weighing": len(CutoverRepository.read_module(db, "weighing")),
        }
    return counts
