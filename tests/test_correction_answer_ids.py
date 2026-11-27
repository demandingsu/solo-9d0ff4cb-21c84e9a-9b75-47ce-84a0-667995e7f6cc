"""更正单必须记录“当次生效时”的答案编号。

规则：
- 直接生效 / 暂存后生效：拆拼新生成的答案返回实际编号；原样保留（含换卷）
  沿用原编号；空卷仍无编号。
- 只核对（verify）或暂存（stage）时答案尚未生成，needs_grading 项不填编号。
- 生效响应、更正单详情、列表三处编号一致；已生效暂存单幂等重试返回同一结果。
- 答案事后换卷、作废或用同样的块重新拼出新答案，旧单仍指向当次生效的答案。
"""

import json
import sqlite3

from helpers import claim_first, correct, paper, setup_layout


def _ids_by_paper(payload):
    return {a["paper_no"]: a["answer_id"] for a in payload["assignments"]}


def test_apply_response_detail_and_list_carry_effective_answer_ids(client):
    setup_layout(client, {"P1": ["B1", "B2", "B3"], "P2": ["B4", "B5"]})
    orig_p2 = paper(client, "P2")["answer_id"]

    body = correct(
        client,
        [
            {"paper_no": "P1", "blocks": ["B1", "B2"]},
            {"paper_no": "P3", "blocks": ["B3"]},
            {"paper_no": "P2", "blocks": ["B4", "B5"]},
            {"paper_no": "P4", "blocks": []},
        ],
    ).json()
    ids = _ids_by_paper(body)

    # 新拼答案有实际编号，原样保留沿用原编号，空卷无编号
    assert ids["P1"] and ids["P1"].startswith("A-")
    assert ids["P3"] and ids["P3"] != ids["P1"]
    assert ids["P2"] == orig_p2
    assert ids["P4"] is None

    # 新编号就是教师随后能领取到的答案身份
    claim = client.post("/claims", json={"answer_id": ids["P1"]})
    assert claim.status_code == 200
    assert claim.json()["answer_id"] == ids["P1"]

    cid = body["correction_id"]

    # 详情
    detail = client.get(f"/corrections/{cid}").json()
    assert _ids_by_paper(detail["plan"]) == ids
    # 独立的生效快照字段
    eff = {e["paper_no"]: e["answer_id"] for e in detail["effective_answers"]}
    assert eff == ids

    # 列表
    listed = next(
        x for x in client.get("/corrections").json()["corrections"]
        if x["correction_id"] == cid
    )
    assert _ids_by_paper(listed["plan"]) == ids


def test_verify_and_stage_do_not_assign_ids_for_unbuilt_answers(client):
    setup_layout(client, {"P1": ["B1", "B2"]})

    verify = client.post(
        "/corrections/verify",
        json={
            "assignments": [
                {"paper_no": "P1", "blocks": ["B1"]},
                {"paper_no": "P2", "blocks": ["B2"]},
            ]
        },
    ).json()
    assert verify["valid"] is True
    assert all(a["answer_id"] is None for a in verify["assignments"])

    staged = correct(
        client,
        [
            {"paper_no": "P1", "blocks": ["B1"]},
            {"paper_no": "P2", "blocks": ["B2"]},
        ],
        mode="stage",
    ).json()
    assert staged["status"] == "checked"
    assert all(a["answer_id"] is None for a in staged["assignments"])
    cid = staged["correction_id"]

    # 生效后才有编号
    applied = client.post(f"/corrections/{cid}/apply").json()
    ids = _ids_by_paper(applied)
    assert ids["P1"] and ids["P2"] and ids["P1"] != ids["P2"]

    # 已生效暂存单重试返回同一结果
    again = client.post(f"/corrections/{cid}/apply").json()
    assert _ids_by_paper(again) == ids


def test_old_orders_keep_effective_ids_after_void_move_and_rebuild(client):
    setup_layout(client, {"P1": ["B1", "B2"], "P2": ["B3"]})

    # 更正单 1：拆分
    first = correct(
        client,
        [
            {"paper_no": "P1", "blocks": ["B1"]},
            {"paper_no": "P2", "blocks": ["B2", "B3"]},
        ],
    ).json()
    cid1 = first["correction_id"]
    ids1 = _ids_by_paper(first)
    first_new_id = ids1["P1"]

    # 更正单 2：原样答案换卷（P2 的 [B2,B3] 移到 P9），P1 重拼
    second = correct(
        client,
        [
            {"paper_no": "P1", "blocks": ["B1", "B2"]},
            {"paper_no": "P9", "blocks": ["B3"]},
        ],
    ).json()
    cid2 = second["correction_id"]
    ids2 = _ids_by_paper(second)
    assert ids2["P1"] != first_new_id  # 同块重拼 = 新身份

    # 更正单 3：再调序，把更正单 2 的新答案也作废
    correct(client, [{"paper_no": "PX", "blocks": ["B2", "B1"]},
                     {"paper_no": "P9", "blocks": ["B3"]}])

    # 旧单 1、2 的详情与列表仍指向当次编号
    d1 = _ids_by_paper(client.get(f"/corrections/{cid1}").json()["plan"])
    d2 = _ids_by_paper(client.get(f"/corrections/{cid2}").json()["plan"])
    assert d1 == ids1
    assert d2 == ids2

    listed = {
        x["correction_id"]: x
        for x in client.get("/corrections").json()["corrections"]
    }
    assert _ids_by_paper(listed[cid1]["plan"]) == ids1
    assert _ids_by_paper(listed[cid2]["plan"]) == ids2


def test_snapshot_survives_answer_being_voided(client, db_path):
    setup_layout(client, {"P1": ["B1", "B2"]})
    body = correct(
        client,
        [
            {"paper_no": "P1", "blocks": ["B1"]},
            {"paper_no": "P2", "blocks": ["B2"]},
        ],
    ).json()
    cid = body["correction_id"]
    snapshot_id = _ids_by_paper(body)["P1"]

    # 后续更正把该答案作废
    correct(client, [{"paper_no": "P9", "blocks": ["B1", "B2"]}])

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    status = conn.execute(
        "SELECT status FROM answer WHERE id=?", (snapshot_id,)
    ).fetchone()["status"]
    snap = conn.execute(
        "SELECT answer_id FROM correction_answer WHERE correction_id=? AND paper_no='P1'",
        (cid,),
    ).fetchone()["answer_id"]
    conn.close()

    assert status == "void"          # 答案本体已作废
    assert snap == snapshot_id       # 旧单快照仍指向当次答案


def test_legacy_applied_orders_recover_ids_on_restart(client, db_path):
    """旧 SQLite 数据卷：plan_json 里 answer_id 为空、快照表不存在，
    重新打开库后按 born_correction_id 找回当次编号。"""
    setup_layout(client, {"P1": ["B1", "B2"], "P2": ["B3", "B4"]})
    orig_p2 = paper(client, "P2")["answer_id"]

    body = correct(
        client,
        [
            {"paper_no": "P1", "blocks": ["B1"]},
            {"paper_no": "P3", "blocks": ["B2"]},
            {"paper_no": "P2", "blocks": ["B3", "B4"]},
        ],
    ).json()
    cid = body["correction_id"]
    expected = _ids_by_paper(body)

    # 伪装旧版本：删快照表 + 抹掉 plan_json 中 needs_grading 项的编号
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("DROP TABLE correction_answer")
    plan = json.loads(
        conn.execute("SELECT plan_json FROM correction WHERE id=?", (cid,))
        .fetchone()["plan_json"]
    )
    for item in plan["assignments"]:
        if item["disposition"] == "needs_grading":
            item["answer_id"] = None
    conn.execute(
        "UPDATE correction SET plan_json=? WHERE id=?",
        (json.dumps(plan, ensure_ascii=False), cid),
    )
    conn.commit()
    conn.close()

    # 重新打开同一数据文件（模拟容器重启挂载同一卷），启动迁移补快照
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app(db_path)) as c2:
        detail = c2.get(f"/corrections/{cid}").json()
        assert _ids_by_paper(detail["plan"]) == expected
        # 原样保留项也找回
        assert _ids_by_paper(detail["plan"])["P2"] == orig_p2

        # 再次重启，迁移幂等、结果稳定
        with TestClient(create_app(db_path)) as c3:
            again = _ids_by_paper(
                c3.get(f"/corrections/{cid}").json()["plan"]
            )
            assert again == expected
            assert c3.get("/papers/P1").json()["blocks"] == ["B1"]
