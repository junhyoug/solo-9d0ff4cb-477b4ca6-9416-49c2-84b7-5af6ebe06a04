"""临时增容 API 端到端测试。

演示主场景（两机，原上限卡住）：
  上限 A=700、B=1400；初始 A=250、B=1250；中转 A3。
  对 A 增容最小 50W（6 步中转方案），对 B 增容最小 100W（4 步直解）。
"""

from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def stuck_payload(la=700, lb=1400):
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
        "transit_socket": "A3",
    }


def three_server_payload():
    """三机场景：增容 A 需 250W、8 步，第 4 步后可提前交回。"""
    return {
        "pdus": [
            {"pdu_id": "PDU-A", "limit_w": 700},
            {"pdu_id": "PDU-B", "limit_w": 1450},
        ],
        "sockets": [
            {"socket_id": s, "pdu_id": "PDU-A"} for s in ("A1", "A2", "A3", "A4", "A5")
        ] + [
            {"socket_id": s, "pdu_id": "PDU-B"} for s in ("B1", "B2", "B3", "B4", "B5")
        ],
        "server_power_w": {"srv1": 1000, "srv2": 500, "srv3": 400},
        "cords": [
            {"cord_id": "s1-moving", "server_id": "srv1", "start": "B1", "target": "B2", "moving": True},
            {"cord_id": "s1-fixed", "server_id": "srv1", "start": "B3", "target": "B3", "moving": False},
            {"cord_id": "s2-moving", "server_id": "srv2", "start": "A1", "target": "A2", "moving": True},
            {"cord_id": "s2-fixed", "server_id": "srv2", "start": "B4", "target": "B4", "moving": False},
            {"cord_id": "s3-moving", "server_id": "srv3", "start": "B5", "target": "A4", "moving": True},
            {"cord_id": "s3-fixed", "server_id": "srv3", "start": "A5", "target": "A5", "moving": False},
        ],
        "transit_socket": "A3",
    }


def create_scenario(payload):
    resp = client.post("/scenarios", json=payload)
    assert resp.status_code == 201, resp.text
    return resp.json()


# ---------------------------------------------------------------------------
# 申请增容
# ---------------------------------------------------------------------------

def test_grant_activation_uses_minimum_increment_and_new_plan():
    data = create_scenario(stuck_payload())
    sid = data["scenario_id"]
    assert data["solvable"] is False  # 原上限卡住

    resp = client.post(f"/scenarios/{sid}/grant", json={"pdu_id": "PDU-A", "max_extra_w": 100})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["granted"] is True
    # 启用的是所需最小增量 50W，不是额度全额 100W
    assert body["required_extra_w"] == 50
    assert body["grant"]["extra_w"] == 50
    assert body["grant"]["max_extra_w"] == 100
    assert body["grant"]["effective_limit_w"] == 750
    assert body["grant"]["original_limit_w"] == 700
    assert body["solvable"] is True
    assert len(body["plan"]) == 6
    # 快照同步反映增容状态与双套上限
    state = body["state"]
    assert state["grant"]["pdu_id"] == "PDU-A"
    assert state["pdu_limits_w"]["PDU-A"] == 750
    assert state["pdu_original_limits_w"]["PDU-A"] == 700
    assert state["within_original_limits"] is True  # 初始负载本就在原上限内


def test_grant_quota_insufficient_leaves_scenario_unchanged():
    data = create_scenario(stuck_payload())
    sid = data["scenario_id"]

    resp = client.post(f"/scenarios/{sid}/grant", json={"pdu_id": "PDU-A", "max_extra_w": 40})
    assert resp.status_code == 200
    body = resp.json()
    assert body["granted"] is False
    assert body["reason"] == "quota_insufficient"
    assert body["required_extra_w"] == 50
    assert body["requested_max_extra_w"] == 40
    # 场景照旧：无增容、仍无解、接线未动
    assert body["grant"] is None
    assert body["solvable"] is False
    state = client.get(f"/scenarios/{sid}").json()
    assert state["grant"] is None
    assert state["locations"]["s1-moving"] == "B1"
    # 再次用够额度申请可以成功（额度不足不产生“已有增容”副作用）
    resp = client.post(f"/scenarios/{sid}/grant", json={"pdu_id": "PDU-A", "max_extra_w": 50})
    assert resp.json()["granted"] is True


def test_grant_unsolvable_even_with_unlimited_quota():
    """终局超载场景：任何 PDU 增容都无解，场景照旧。"""
    payload = stuck_payload()
    # 把 s1 目标改到会让终局超载的配置：直接使用终局超载经典场景
    payload = {
        "pdus": [
            {"pdu_id": "PDU-A", "limit_w": 3000},
            {"pdu_id": "PDU-B", "limit_w": 1500},
        ],
        "sockets": [
            {"socket_id": s, "pdu_id": "PDU-A"} for s in ("A1", "A2", "A3", "A4", "A5")
        ] + [
            {"socket_id": s, "pdu_id": "PDU-B"} for s in ("B1", "B2")
        ],
        "server_power_w": {"srv1": 2000, "srv2": 2000},
        "cords": [
            {"cord_id": "s1-moving", "server_id": "srv1", "start": "A1", "target": "B1", "moving": True},
            {"cord_id": "s1-fixed", "server_id": "srv1", "start": "A2", "target": "A2", "moving": False},
            {"cord_id": "s2-moving", "server_id": "srv2", "start": "A3", "target": "A4", "moving": True},
            {"cord_id": "s2-fixed", "server_id": "srv2", "start": "B2", "target": "B2", "moving": False},
        ],
        "transit_socket": "A5",
    }
    data = create_scenario(payload)
    sid = data["scenario_id"]
    resp = client.post(f"/scenarios/{sid}/grant", json={"pdu_id": "PDU-B", "max_extra_w": 5000})
    body = resp.json()
    assert body["granted"] is False
    assert body["reason"] == "unsolvable_even_with_grant"
    assert body["solvable"] is False
    assert any("目标接线" in b for b in body["blockers"])
    assert client.get(f"/scenarios/{sid}").json()["grant"] is None


def test_grant_rejected_when_already_solvable_or_already_active():
    data = create_scenario(stuck_payload(la=1000, lb=1250))  # 原上限 6 步直解
    sid = data["scenario_id"]
    assert data["solvable"] is True
    resp = client.post(f"/scenarios/{sid}/grant", json={"pdu_id": "PDU-A", "max_extra_w": 500})
    assert resp.status_code == 409
    assert "无需临时增容" in resp.json()["detail"]

    # 卡住场景申请成功后，第二笔申请被拒
    data2 = create_scenario(stuck_payload())
    sid2 = data2["scenario_id"]
    client.post(f"/scenarios/{sid2}/grant", json={"pdu_id": "PDU-A", "max_extra_w": 100})
    resp = client.post(f"/scenarios/{sid2}/grant", json={"pdu_id": "PDU-B", "max_extra_w": 100})
    assert resp.status_code == 409
    assert "已有" in resp.json()["detail"]


def test_grant_unknown_pdu_and_bad_quota():
    data = create_scenario(stuck_payload())
    sid = data["scenario_id"]
    resp = client.post(f"/scenarios/{sid}/grant", json={"pdu_id": "PDU-X", "max_extra_w": 100})
    assert resp.status_code == 422
    resp = client.post(f"/scenarios/{sid}/grant", json={"pdu_id": "PDU-A", "max_extra_w": -1})
    assert resp.status_code == 422


def test_grant_near_boundary_quota_activates_with_required_value():
    """额度差 1e-12（浮点容差内）可启用，且启用值是所需增量而非额度。"""
    data = create_scenario(stuck_payload())
    sid = data["scenario_id"]
    resp = client.post(
        f"/scenarios/{sid}/grant",
        json={"pdu_id": "PDU-A", "max_extra_w": 50.0 - 1e-12},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["granted"] is True
    assert body["required_extra_w"] == 50
    assert body["grant"]["extra_w"] == 50
    assert body["grant"]["effective_limit_w"] == 750


# ---------------------------------------------------------------------------
# 增容后的执行、插入失败重排（沿用故障标记）
# ---------------------------------------------------------------------------

def test_execute_granted_plan_to_goal_and_auto_release_at_end():
    data = create_scenario(stuck_payload())
    sid = data["scenario_id"]
    body = client.post(
        f"/scenarios/{sid}/grant", json={"pdu_id": "PDU-A", "max_extra_w": 100}
    ).json()
    assert len(body["plan"]) == 6

    # 第二步把 s1 插入中转 A3 后，A=750 超原上限 700，但在有效上限 750 内
    client.post(f"/scenarios/{sid}/advance", json={"success": True})  # 1 拔 s1
    body = client.post(f"/scenarios/{sid}/advance", json={"success": True}).json()  # 2 插 A3
    state = body["state"]
    assert state["pdu_loads_w"]["PDU-A"] == 750
    assert state["within_limits"] is True
    assert state["within_original_limits"] is False
    assert state["grant"] is not None

    # 执行到底
    while not client.get(f"/scenarios/{sid}").json()["goal_reached"]:
        r = client.post(f"/scenarios/{sid}/advance", json={"success": True})
        assert r.status_code == 200, r.text

    final = client.get(f"/scenarios/{sid}").json()
    assert final["goal_reached"] is True
    # 终局在原上限内，增容已自动交回
    assert final["grant"] is None
    assert final["within_original_limits"] is True
    assert final["pdu_limits_w"] == final["pdu_original_limits_w"]
    events = [h["action"].get("event") for h in final["history"]]
    assert "grant_activated" in events
    assert "grant_auto_released" in events


def test_plug_failure_under_grant_keeps_marker_and_replans():
    data = create_scenario(stuck_payload())
    sid = data["scenario_id"]
    client.post(f"/scenarios/{sid}/grant", json={"pdu_id": "PDU-A", "max_extra_w": 100})

    # 1 拔 s1；2 插中转 A3 现场失败 -> A3 被标记，持增容重排仍无解
    client.post(f"/scenarios/{sid}/advance", json={"success": True})
    body = client.post(f"/scenarios/{sid}/advance", json={"success": False}).json()
    assert "A3" in body["state"]["blocked_sockets"]
    assert body["solvable"] is False
    assert body["grant"] is not None  # 增容仍保留，未被悄悄释放
    assert any("A3" in b for b in body["blockers"])

    # 解除标记后，持同一笔增容恢复可行
    body = client.post(f"/scenarios/{sid}/clear-block", json={"socket_id": "A3"}).json()
    assert body["solvable"] is True
    assert body["grant"]["extra_w"] == 50
    while not client.get(f"/scenarios/{sid}").json()["goal_reached"]:
        r = client.post(f"/scenarios/{sid}/advance", json={"success": True})
        assert r.status_code == 200, r.text
    assert client.get(f"/scenarios/{sid}").json()["grant"] is None


# ---------------------------------------------------------------------------
# 提前交回
# ---------------------------------------------------------------------------

def test_manual_release_refused_while_over_original_limit():
    data = create_scenario(stuck_payload())
    sid = data["scenario_id"]
    client.post(f"/scenarios/{sid}/grant", json={"pdu_id": "PDU-A", "max_extra_w": 100})
    # 推进到越限状态（第 2 步后 A=750 > 700）
    client.post(f"/scenarios/{sid}/advance", json={"success": True})
    client.post(f"/scenarios/{sid}/advance", json={"success": True})
    resp = client.post(f"/scenarios/{sid}/grant/release", json={"force": False})
    assert resp.status_code == 409
    assert "原上限" in resp.json()["detail"]
    # 增容仍在用
    assert client.get(f"/scenarios/{sid}").json()["grant"] is not None


def test_auto_release_on_replan_after_peak_three_servers():
    """三机场景：峰值过后下一次重排自动交回，余下动作按原上限完成。

    8 步方案中第 2、4 步 A 柜达峰值 950W（越原上限 700W）；第 5 步拔下 s1
    离开中转口后 A 回到 450W，该步执行后的重排确认余下 3 步按原上限可完成，
    随即自动交回 250W 增容。
    """
    data = create_scenario(three_server_payload())
    sid = data["scenario_id"]
    assert data["solvable"] is False
    body = client.post(
        f"/scenarios/{sid}/grant", json={"pdu_id": "PDU-A", "max_extra_w": 300}
    ).json()
    assert body["granted"] is True
    assert body["required_extra_w"] == 250
    assert len(body["plan"]) == 8

    # 峰值步（第 2、4 步）后增容仍保留
    for _ in range(4):
        body = client.post(f"/scenarios/{sid}/advance", json={"success": True}).json()
    assert body["state"]["pdu_loads_w"]["PDU-A"] == 950
    assert body["grant"] is not None

    # 第 5 步离开峰值状态，重排自动交回
    body = client.post(f"/scenarios/{sid}/advance", json={"success": True}).json()
    assert body["grant_released"] is not None
    assert body["grant_released"]["reason"] == "auto_on_replan"
    assert body["grant_released"]["extra_w"] == 250
    assert body["grant"] is None
    # 交回时仍有余步，且全部按原上限可行
    assert len(body["plan"]) == 3
    assert all(s["within_original_limits"] for s in body["plan"])
    state = body["state"]
    assert state["grant"] is None
    assert state["within_original_limits"] is True

    while not client.get(f"/scenarios/{sid}").json()["goal_reached"]:
        r = client.post(f"/scenarios/{sid}/advance", json={"success": True})
        assert r.status_code == 200, r.text
    final = client.get(f"/scenarios/{sid}").json()
    assert final["goal_reached"] is True
    assert final["grant"] is None


def test_manual_early_release_endpoint_success():
    """显式交回端点与自动交回共用 _try_release_grant，覆盖其三个判定分支。

    HTTP 链路上自动交回在每次重排时先行触发，中途状态一满足条件即已自动
    交回，因此这里对共用判定做状态级验证（HTTP 层的拒绝/强交路径由
    test_force_release_when_remaining_plan_needs_grant 等用例覆盖）。
    """
    from app.main import _try_release_grant, store

    # 分支 1：当前负载仍越原上限 -> 拒绝且增容保留
    data = create_scenario(three_server_payload())
    sid = data["scenario_id"]
    client.post(f"/scenarios/{sid}/grant", json={"pdu_id": "PDU-A", "max_extra_w": 300})
    for _ in range(4):  # 第 4 步后 A=950 > 700
        client.post(f"/scenarios/{sid}/advance", json={"success": True})
    rec = store.get(sid)
    assert rec["grant"] is not None
    outcome = _try_release_grant(rec, force=False)
    assert outcome["released"] is None and "原上限" in outcome["error"]
    assert rec["grant"] is not None

    # 分支 2：已回原上限内，但余下动作按原上限排不完 -> 普通拒绝、force 强交
    data2 = create_scenario(stuck_payload())
    sid2 = data2["scenario_id"]
    client.post(f"/scenarios/{sid2}/grant", json={"pdu_id": "PDU-A", "max_extra_w": 100})
    for _ in range(3):  # 拔 s1、插 A3 越限、拔 s2 后回到原上限内
        client.post(f"/scenarios/{sid2}/advance", json={"success": True})
    rec2 = store.get(sid2)
    assert rec2["grant"] is not None
    outcome = _try_release_grant(rec2, force=False)
    assert outcome["released"] is None and "无法排完余下动作" in outcome["error"]
    outcome = _try_release_grant(rec2, force=True)
    assert outcome["released"] is not None and outcome["forced"] is True
    assert rec2.get("grant") is None

    # 分支 3：回原上限内且原上限可排完 -> 正常交回（非 forced）
    data3 = create_scenario(stuck_payload(la=1000, lb=1250))  # 原上限本身有解
    rec3 = store.get(data3["scenario_id"])
    rec3["grant"] = {"pdu_id": "PDU-A", "extra_w": 50.0, "max_extra_w": 100.0}
    outcome = _try_release_grant(rec3, force=False)
    assert outcome["released"] is not None and outcome["forced"] is False
    assert rec3.get("grant") is None


def test_force_release_when_remaining_plan_needs_grant():
    """两机场景峰值状态下 force=false 被拒（剩余动作仍需增容），force=true 可强交。"""
    data = create_scenario(stuck_payload())
    sid = data["scenario_id"]
    client.post(f"/scenarios/{sid}/grant", json={"pdu_id": "PDU-A", "max_extra_w": 100})
    client.post(f"/scenarios/{sid}/advance", json={"success": True})
    body = client.post(f"/scenarios/{sid}/advance", json={"success": True}).json()
    # 此时 A=750 超原上限，普通交回先被“当前负载”拦下；先回到原上限内再说：
    # 继续推进到第 3 步（拔 s2，负载 A=500 B=1000，均回原上限内，但剩余动作
    # 插 A2 仍需 A 到 750）
    body = client.post(f"/scenarios/{sid}/advance", json={"success": True}).json()
    assert body["state"]["within_original_limits"] is True
    assert body["grant"] is not None

    resp = client.post(f"/scenarios/{sid}/grant/release", json={"force": False})
    assert resp.status_code == 409
    assert "无法排完余下动作" in resp.json()["detail"]
    assert client.get(f"/scenarios/{sid}").json()["grant"] is not None

    resp = client.post(f"/scenarios/{sid}/grant/release", json={"force": True})
    assert resp.status_code == 200
    body = resp.json()
    assert body["release"]["forced"] is True
    assert body["grant"] is None
    # 强交后按原上限暂无解
    assert body["solvable"] is False


def test_release_without_grant_409():
    data = create_scenario(stuck_payload(la=1000, lb=1250))
    sid = data["scenario_id"]
    resp = client.post(f"/scenarios/{sid}/grant/release", json={"force": False})
    assert resp.status_code == 409
