"""规划引擎单元测试：负载模型、容量约束、中转、无解诊断。

场景参数均经过 BFS 实测验证（见测试内注释的逐步负载）。
"""

import pytest

from app.planner import (
    CordSpec,
    ScenarioSpec,
    ValidationError,
    check_plug,
    check_unplug,
    make_plan,
    pdu_loads,
    validate_spec,
)


# ---------------------------------------------------------------------------
# 场景一：中转必需（两台服务器，跨 PDU 借口中转转移功率）
#   srv1(1000W): s1-moving B1 -> B2，s1-fixed B3
#   srv2(500W) : s2-moving A1 -> A2，s2-fixed B4
#   初始 A=250，B=1250；上限 A=1000，B=1250；中转 A3。
#   无中转时 s2 无法拔下（B 故障转移到 1500 超限）；有中转时 6 步完成。
# ---------------------------------------------------------------------------

def build_transit_spec(transit="A3", la=1000.0, lb=1250.0):
    return ScenarioSpec(
        pdus={"PDU-A": la, "PDU-B": lb},
        socket_pdu={
            "A1": "PDU-A", "A2": "PDU-A", "A3": "PDU-A",
            "B1": "PDU-B", "B2": "PDU-B", "B3": "PDU-B", "B4": "PDU-B",
        },
        server_power={"srv1": 1000.0, "srv2": 500.0},
        cords=[
            CordSpec("s1-moving", "srv1", "B1", "B2", True),
            CordSpec("s1-fixed", "srv1", "B3", "B3", False),
            CordSpec("s2-moving", "srv2", "A1", "A2", True),
            CordSpec("s2-fixed", "srv2", "B4", "B4", False),
        ],
        transit=transit,
    )


# ---------------------------------------------------------------------------
# 场景二：宽裕互换（两台 2000W，插口互换，无中转也能 4 步直解）
#   s1-moving A1 -> B2，s1-fixed B1；s2-moving B2 -> A1，s2-fixed A2
#   上限 A=B=4000，初始各 2000。
# ---------------------------------------------------------------------------

def build_relaxed_swap_spec():
    return ScenarioSpec(
        pdus={"PDU-A": 4000.0, "PDU-B": 4000.0},
        socket_pdu={
            "A1": "PDU-A", "A2": "PDU-A",
            "B1": "PDU-B", "B2": "PDU-B", "B3": "PDU-B",
        },
        server_power={"srv1": 2000.0, "srv2": 2000.0},
        cords=[
            CordSpec("s1-moving", "srv1", "A1", "B2", True),
            CordSpec("s1-fixed", "srv1", "B1", "B1", False),
            CordSpec("s2-moving", "srv2", "B2", "A1", True),
            CordSpec("s2-fixed", "srv2", "A2", "A2", False),
        ],
        transit="B3",
    )


def test_power_split_and_failover():
    spec = build_transit_spec()
    locations = {c.cord_id: c.start for c in spec.cords}
    loads = pdu_loads(spec, locations)
    # 双路均分：s1 每根 500，s2 每根 250
    assert loads["PDU-A"] == 250.0     # 仅 s2-moving
    assert loads["PDU-B"] == 1250.0    # 500(s1-m) + 500(s1-f) + 250(s2-f)

    # 拔下 s2-moving 后，s2-fixed 独自承担全额 500W
    locations["s2-moving"] = None
    loads = pdu_loads(spec, locations)
    assert loads["PDU-B"] == 1500.0    # 500+500+500
    assert loads["PDU-A"] == 0.0


def test_transit_required_without_it_unsolvable():
    spec = build_transit_spec(transit=None)
    validate_spec(spec)
    start = {c.cord_id: c.start for c in spec.cords}
    steps, blockers = make_plan(spec, start)
    assert steps == []
    assert blockers is not None
    assert any("无法拔下" in b and "s2-moving" in b for b in blockers)
    assert any("中转口" in b for b in blockers)


def test_transit_solves_in_six_steps_with_loads():
    spec = build_transit_spec()
    validate_spec(spec)
    start = {c.cord_id: c.start for c in spec.cords}
    steps, blockers = make_plan(spec, start)
    assert blockers is None
    assert len(steps) == 6
    assert all(step["within_limits"] for step in steps)
    # 中转口 A3 必须被使用
    assert any(step["action"].get("socket") == "A3" for step in steps)

    # 逐步负载与机理核对
    expected_loads = [
        {"PDU-A": 250.0, "PDU-B": 1250.0},   # 1 拔 s1（B 故障转移，负载不变）
        {"PDU-A": 750.0, "PDU-B": 750.0},    # 2 s1 插 A3，500W 从 B 挪到 A
        {"PDU-A": 500.0, "PDU-B": 1000.0},   # 3 拔 s2，B4 全额，B 已有余量
        {"PDU-A": 750.0, "PDU-B": 750.0},    # 4 s2 插 A2
        {"PDU-A": 250.0, "PDU-B": 1250.0},   # 5 拔 s1（离开中转）
        {"PDU-A": 250.0, "PDU-B": 1250.0},   # 6 s1 插目标 B2
    ]
    for step, expected in zip(steps, expected_loads):
        assert step["pdu_loads_w"] == expected

    final = steps[-1]["locations_after"]
    assert final["s1-moving"] == "B2"
    assert final["s2-moving"] == "A2"
    assert final["s1-fixed"] == "B3"
    assert final["s2-fixed"] == "B4"


def test_every_step_respects_limits_and_occupancy():
    spec = build_transit_spec()
    start = {c.cord_id: c.start for c in spec.cords}
    steps, _ = make_plan(spec, start)
    state = dict(start)
    for step in steps:
        action = step["action"]
        if action["type"] == "plug":
            # 插口唯一性：插入前目标插口必须无人占用
            assert all(sock != action["socket"] for sock in state.values())
            state[action["cord"]] = action["socket"]
        else:
            state[action["cord"]] = None
        loads = pdu_loads(spec, state)
        for pdu, load in loads.items():
            assert load <= spec.pdus[pdu] + 1e-9
        # 每台服务器始终至少一条线在线
        for server_id, cord_ids in spec.server_cords.items():
            assert any(state[cid] is not None for cid in cord_ids)


def test_relaxed_swap_solves_directly_without_transit():
    spec = build_relaxed_swap_spec()
    validate_spec(spec)
    start = {c.cord_id: c.start for c in spec.cords}
    # 即使配置了中转，BFS 找到更短的 4 步直解
    steps, blockers = make_plan(spec, start)
    assert blockers is None
    assert len(steps) == 4
    assert not any(step["action"].get("socket") == "B3" for step in steps)
    final = steps[-1]["locations_after"]
    assert final["s1-moving"] == "B2"
    assert final["s2-moving"] == "A1"
    assert all(step["within_limits"] for step in steps)


def test_unplug_overload_is_unsolvable():
    """故障转移导致 s2 拔不动，且 A 柜无余量使中转口也无法使用，整体无解。

    初始仍合法（A=250<=700，B=1250<=1400），但：
      * 拔 s2 后 B4 承担全额，B=500+500+500=1500 > 1400；
      * s1 想借中转 A3 时 A 将达 750 > 700，中转也被堵死。
    """
    spec = build_transit_spec(la=700.0, lb=1400.0)
    validate_spec(spec)
    start = {c.cord_id: c.start for c in spec.cords}
    assert pdu_loads(spec, start)["PDU-B"] == 1250.0
    err = check_unplug(spec, start, "s2-moving")
    assert err is not None and "PDU-B" in err
    steps, blockers = make_plan(spec, start)
    assert steps == []
    assert any("无法拔下" in b for b in blockers)
    assert any("A3" in b for b in blockers)


def test_plug_overload_capacity_unsolvable():
    """目标 PDU 终局容量不足：初始合法，但目标态无论如何都达不到。

    srv1(2000): s1-moving A1 -> B1，s1-fixed A2
    srv2(2000): s2-moving A3 -> A4，s2-fixed B2
    初始 A=3000、B=1000；上限 A=3000、B=1500；终局 B 需要 2000 > 1500。
    """
    spec = ScenarioSpec(
        pdus={"PDU-A": 3000.0, "PDU-B": 1500.0},
        socket_pdu={
            "A1": "PDU-A", "A2": "PDU-A", "A3": "PDU-A", "A4": "PDU-A", "A5": "PDU-A",
            "B1": "PDU-B", "B2": "PDU-B",
        },
        server_power={"srv1": 2000.0, "srv2": 2000.0},
        cords=[
            CordSpec("s1-moving", "srv1", "A1", "B1", True),
            CordSpec("s1-fixed", "srv1", "A2", "A2", False),
            CordSpec("s2-moving", "srv2", "A3", "A4", True),
            CordSpec("s2-fixed", "srv2", "B2", "B2", False),
        ],
        transit="A5",
    )
    validate_spec(spec)
    start = {c.cord_id: c.start for c in spec.cords}
    # s1 可以拔（故障转移到 A2，A 仍 3000），但插 B1 会让 B 达 2000 > 1500
    assert check_unplug(spec, start, "s1-moving") is None
    unplugged = dict(start)
    unplugged["s1-moving"] = None
    err = check_plug(spec, unplugged, "s1-moving", "B1")
    assert err is not None and "PDU-B" in err
    steps, blockers = make_plan(spec, start)
    assert steps == []
    assert any("上限" in b for b in blockers)


def test_last_cord_cannot_be_unplugged():
    spec = build_transit_spec()
    locations = {c.cord_id: c.start for c in spec.cords}
    locations["s1-fixed"] = None  # 人为制造只剩一路
    err = check_unplug(spec, locations, "s1-moving")
    assert err is not None and "断电" in err


def test_plug_rules_occupancy_and_allowed_sockets():
    spec = build_transit_spec()
    start = {c.cord_id: c.start for c in spec.cords}
    # B2 已被 s2... 实际 B2 空闲（s2-fixed 在 B4）；改测占用口 B3
    assert check_plug(spec, start, "s1-moving", "B3") is not None  # s1-fixed 占用
    # 未拔线不能插
    assert check_plug(spec, start, "s1-moving", "A3") is not None
    unplugged = dict(start)
    unplugged["s1-moving"] = None
    # 只允许目标 B2 或中转 A3，B4 非法
    assert check_plug(spec, unplugged, "s1-moving", "B4") is not None
    # 固定线不允许移动
    assert check_plug(spec, unplugged, "s1-fixed", "A3") is not None
    # 合法插入
    assert check_plug(spec, unplugged, "s1-moving", "A3") is None


def test_blocked_transit_reverts_to_unsolvable():
    spec = build_transit_spec()
    start = {c.cord_id: c.start for c in spec.cords}
    steps, blockers = make_plan(spec, start, frozenset({"A3"}))
    assert steps == []
    assert any("A3" in b for b in blockers)


def test_validation_errors():
    # 插口被两根线占用
    spec = ScenarioSpec(
        pdus={"A": 1000.0},
        socket_pdu={"a1": "A", "a2": "A"},
        server_power={"s1": 100.0},
        cords=[
            CordSpec("c1", "s1", "a1", "a2", True),
            CordSpec("c2", "s1", "a1", "a1", False),
        ],
    )
    with pytest.raises(ValidationError, match="一个插口只能接一根线"):
        validate_spec(spec)

    # 一台服务器两条 moving 线
    spec = ScenarioSpec(
        pdus={"A": 1000.0},
        socket_pdu={"a1": "A", "a2": "A"},
        server_power={"s1": 100.0},
        cords=[
            CordSpec("c1", "s1", "a1", "a2", True),
            CordSpec("c2", "s1", "a2", "a1", True),
        ],
    )
    with pytest.raises(ValidationError, match="恰好有一条待移动"):
        validate_spec(spec)

    # 中转口非空闲
    spec = build_transit_spec(transit="B1")
    with pytest.raises(ValidationError, match="空闲插口"):
        validate_spec(spec)

    # 初始即超载
    spec = ScenarioSpec(
        pdus={"A": 100.0},
        socket_pdu={"a1": "A", "a2": "A"},
        server_power={"s1": 1000.0},
        cords=[
            CordSpec("c1", "s1", "a1", "a1", True),
            CordSpec("c2", "s1", "a2", "a2", False),
        ],
    )
    with pytest.raises(ValidationError, match="初始接线已超出"):
        validate_spec(spec)

    # 超过 4 台服务器
    spec = ScenarioSpec(
        pdus={"A": 10000.0},
        socket_pdu={f"a{i}": "A" for i in range(10)},
        server_power={f"s{i}": 100.0 for i in range(5)},
        cords=[
            cord
            for i in range(5)
            for cord in (
                CordSpec(f"s{i}-m", f"s{i}", f"a{2*i}", f"a{2*i}", True),
                CordSpec(f"s{i}-f", f"s{i}", f"a{2*i+1}", f"a{2*i+1}", False),
            )
        ],
    )
    with pytest.raises(ValidationError, match="4 台"):
        validate_spec(spec)


def test_already_at_goal_yields_empty_plan():
    spec = ScenarioSpec(
        pdus={"A": 1000.0},
        socket_pdu={"a1": "A", "a2": "A"},
        server_power={"s1": 100.0},
        cords=[
            CordSpec("c1", "s1", "a1", "a1", True),
            CordSpec("c2", "s1", "a2", "a2", False),
        ],
    )
    validate_spec(spec)
    steps, blockers = make_plan(spec, {c.cord_id: c.start for c in spec.cords})
    assert blockers is None and steps == []
