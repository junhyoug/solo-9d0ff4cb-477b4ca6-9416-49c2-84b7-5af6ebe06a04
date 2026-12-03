"""API 端到端测试：建场景、逐步执行、插入失败重排、无解与手动操作。

使用与 test_planner 相同的“中转必需”场景（BFS 实测 6 步）。
"""

from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def transit_payload(transit="A3", la=1000, lb=1250):
    return {
        "pdus": [
            {"pdu_id": "PDU-A", "limit_w": la},
            {"pdu_id": "PDU-B", "limit_w": lb},
        ],
        "sockets": [
            {"socket_id": "A1", "pdu_id": "PDU-A"},
            {"socket_id": "A2", "pdu_id": "PDU-A"},
            {"socket_id": "A3", "pdu_id": "PDU-A"},
            {"socket_id": "B1", "pdu_id": "PDU-B"},
            {"socket_id": "B2", "pdu_id": "PDU-B"},
            {"socket_id": "B3", "pdu_id": "PDU-B"},
            {"socket_id": "B4", "pdu_id": "PDU-B"},
        ],
        "server_power_w": {"srv1": 1000, "srv2": 500},
        "cords": [
            {"cord_id": "s1-moving", "server_id": "srv1", "start": "B1", "target": "B2", "moving": True},
            {"cord_id": "s1-fixed", "server_id": "srv1", "start": "B3", "target": "B3", "moving": False},
            {"cord_id": "s2-moving", "server_id": "srv2", "start": "A1", "target": "A2", "moving": True},
            {"cord_id": "s2-fixed", "server_id": "srv2", "start": "B4", "target": "B4", "moving": False},
        ],
        "transit_socket": transit,
    }


def create_scenario(payload):
    resp = client.post("/scenarios", json=payload)
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_health_and_docs():
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/docs").status_code == 200
    assert client.get("/openapi.json").status_code == 200


def test_full_successful_run_six_steps():
    data = create_scenario(transit_payload())
    sid = data["scenario_id"]
    assert data["solvable"] is True
    assert len(data["plan"]) == 6

    executed = 0
    while True:
        state = client.get(f"/scenarios/{sid}").json()
        if state["goal_reached"]:
            break
        resp = client.post(f"/scenarios/{sid}/advance", json={"success": True})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["executed"]["result"] == "success"
        assert body["state"]["within_limits"] is True
        executed += 1
        assert executed <= 6

    state = client.get(f"/scenarios/{sid}").json()
    assert state["locations"]["s1-moving"] == "B2"
    assert state["locations"]["s2-moving"] == "A2"
    assert state["locations"]["s1-fixed"] == "B3"
    assert state["locations"]["s2-fixed"] == "B4"

    # 全部执行完再推进应报 409
    resp = client.post(f"/scenarios/{sid}/advance", json={"success": True})
    assert resp.status_code == 409


def test_plug_failure_keeps_cord_unplugged_and_replans():
    data = create_scenario(transit_payload())
    sid = data["scenario_id"]

    # 第一步：拔下 s1-moving（成功）
    first = data["plan"][0]["action"]
    assert first == {"type": "unplug", "cord": "s1-moving"}
    resp = client.post(f"/scenarios/{sid}/advance", json={"success": True})
    assert resp.status_code == 200
    assert client.get(f"/scenarios/{sid}").json()["locations"]["s1-moving"] is None

    # 第二步应插入中转口 A3；现场回报插入失败
    second = resp.json()["plan"][0]["action"]
    assert second["type"] == "plug" and second["socket"] == "A3"
    resp = client.post(
        f"/scenarios/{sid}/advance",
        json={"success": False, "note": "簧片松动插不进去"},
    )
    assert resp.status_code == 200
    body = resp.json()
    # 线仍未接上
    assert body["state"]["locations"]["s1-moving"] is None
    # A3 被标记，方案退回无解
    assert "A3" in body["state"]["blocked_sockets"]
    assert body["solvable"] is False
    assert any("A3" in b for b in body["blockers"])

    # 解除标记后恢复可行并执行到底
    resp = client.post(f"/scenarios/{sid}/clear-block", json={"socket_id": "A3"})
    assert resp.status_code == 200
    assert resp.json()["solvable"] is True

    steps = 0
    while not client.get(f"/scenarios/{sid}").json()["goal_reached"]:
        resp = client.post(f"/scenarios/{sid}/advance", json={"success": True})
        assert resp.status_code == 200, resp.text
        steps += 1
        assert steps < 10
    assert client.get(f"/scenarios/{sid}").json()["goal_reached"] is True


def test_unsolvable_without_transit():
    data = create_scenario(transit_payload(transit=None))
    assert data["solvable"] is False
    assert any("中转口" in b for b in data["blockers"])
    assert any("无法拔下" in b for b in data["blockers"])
    sid = data["scenario_id"]
    # 无解状态推进被拒绝
    resp = client.post(f"/scenarios/{sid}/advance", json={"success": True})
    assert resp.status_code == 409


def test_unsolvable_capacity():
    # 初始合法（A=250<=700，B=1250<=1400），但拔 s2 使 B 故障转移到 1500>1400，
    # 且 A 柜余量不足以让 s1 借中转 A3（会到 750>700），即使配置中转仍无解
    data = create_scenario(transit_payload(la=700, lb=1400))
    assert data["solvable"] is False
    assert any("上限" in b for b in data["blockers"])


def test_manual_action_then_replan():
    data = create_scenario(transit_payload())
    sid = data["scenario_id"]
    # 手动先拔 s2-moving 在当前容量下非法（B 会到 1500），应被拒绝
    resp = client.post(
        f"/scenarios/{sid}/actions",
        json={"type": "unplug", "cord": "s2-moving"},
    )
    assert resp.status_code == 409
    assert client.get(f"/scenarios/{sid}").json()["locations"]["s2-moving"] == "A1"

    # 合法的手动拔 s1-moving，随后系统重排
    resp = client.post(
        f"/scenarios/{sid}/actions",
        json={"type": "unplug", "cord": "s1-moving"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["state"]["locations"]["s1-moving"] is None
    assert body["solvable"] is True


def test_validation_endpoint_errors():
    payload = transit_payload()
    payload["cords"][0]["start"] = "B3"  # 与 s1-fixed 起点冲突
    resp = client.post("/scenarios", json=payload)
    assert resp.status_code == 422
    assert "一个插口只能接一根线" in resp.json()["detail"]

    payload = transit_payload()
    for i in range(3, 6):  # 凑到 5 台
        payload["server_power_w"][f"srv{i}"] = 100
        payload["cords"].append(
            {"cord_id": f"s{i}-m", "server_id": f"srv{i}", "start": "A2", "target": "A2", "moving": True}
        )
        payload["cords"].append(
            {"cord_id": f"s{i}-f", "server_id": f"srv{i}", "start": "B2", "target": "B2", "moving": False}
        )
    resp = client.post("/scenarios", json=payload)
    assert resp.status_code == 422
    assert "4 台" in resp.json()["detail"]


def test_unknown_scenario_404():
    assert client.get("/scenarios/nope").status_code == 404
