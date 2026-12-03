"""规划引擎临时增容单元测试：最小增量、有效上限、终局守卫、故障标记沿用。

场景参数均经 minimax/BFS 实测（见各测试注释的逐步负载）。
"""

import pytest

from app.planner import (
    CordSpec,
    ScenarioSpec,
    ValidationError,
    effective_spec,
    goal_within_original_limits,
    make_plan,
    minimum_extra_needed,
    pdu_loads,
    validate_spec,
)


# ---------------------------------------------------------------------------
# 卡住场景（两机）：la=700, lb=1400，初始 A=250、B=1250 均合法。
#   * 拔 s2 故障转移使 B 达 1500 > 1400；
#   * s1 想借中转 A3 时 A 将达 750 > 700，中转也被堵死 => 原上限无解。
#   * 对 A 增容 50W（有效 750）可走 6 步中转方案；
#   * 对 B 增容 100W（有效 1500）可走 4 步直解。
# ---------------------------------------------------------------------------

def build_stuck_spec(la=700.0, lb=1400.0):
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
        transit="A3",
    )


def start_of(spec):
    return {c.cord_id: c.start for c in spec.cords}


def test_stuck_under_original_limits():
    spec = build_stuck_spec()
    validate_spec(spec)
    steps, blockers = make_plan(spec, start_of(spec))
    assert steps == []
    assert blockers is not None
    assert any("无法拔下" in b and "s2-moving" in b for b in blockers)
    assert any("A3" in b for b in blockers)


def test_effective_spec_only_lifts_named_pdu():
    spec = build_stuck_spec()
    work = effective_spec(spec, {"PDU-A": 50.0})
    assert work.pdus == {"PDU-A": 750.0, "PDU-B": 1400.0}
    # 原规格不被修改
    assert spec.pdus == {"PDU-A": 700.0, "PDU-B": 1400.0}
    # 其他字段保持共享
    assert work.socket_pdu is spec.socket_pdu
    assert work.cords is spec.cords
    with pytest.raises(ValidationError, match="不存在"):
        effective_spec(spec, {"PDU-X": 10.0})


def test_minimum_extra_pdu_a_is_50_and_uses_transit():
    spec = build_stuck_spec()
    result = minimum_extra_needed(spec, start_of(spec), frozenset(), "PDU-A")
    assert result is not None
    assert result["extra_w"] == pytest.approx(50.0)
    assert result["peak_load_w"] == pytest.approx(750.0)
    assert len(result["steps"]) == 6
    assert any(s["action"].get("socket") == "A3" for s in result["steps"])
    # 只有中转过程的两步超出原上限，其余步骤仍在原上限内
    over_original = [s for s in result["steps"] if not s["within_original_limits"]]
    assert {s["index"] for s in over_original} == {2, 4}
    # 所有步骤都在“原上限+增量”的有效上限内
    assert all(s["within_limits"] for s in result["steps"])
    # 终局回到原上限内
    assert result["steps"][-1]["within_original_limits"] is True


def test_minimum_extra_pdu_b_is_100_direct_solution():
    spec = build_stuck_spec()
    result = minimum_extra_needed(spec, start_of(spec), frozenset(), "PDU-B")
    assert result is not None
    assert result["extra_w"] == pytest.approx(100.0)
    assert result["peak_load_w"] == pytest.approx(1500.0)
    assert len(result["steps"]) == 4
    # 仅拔下 s2 后的故障转移一步越限
    over_original = [s for s in result["steps"] if not s["within_original_limits"]]
    assert len(over_original) == 1
    assert result["steps"][2]["pdu_loads_w"]["PDU-B"] == 1500.0


def test_allowance_flag_but_value_unchanged():
    """额度只影响 within_allowance 判定，不改变所需最小增量本身。"""
    spec = build_stuck_spec()
    start = start_of(spec)
    tight = minimum_extra_needed(spec, start, frozenset(), "PDU-A", allowance=40.0)
    enough = minimum_extra_needed(spec, start, frozenset(), "PDU-A", allowance=50.0)
    assert tight["extra_w"] == pytest.approx(50.0)
    assert tight["within_allowance"] is False
    assert enough["within_allowance"] is True


def test_allowance_boundary_uses_single_eps_tolerance():
    """额度边界与容量判定共用 1e-9 容差：差 1e-12 视为相等，差 1W 不行。"""
    spec = build_stuck_spec()
    start = start_of(spec)
    near = minimum_extra_needed(spec, start, frozenset(), "PDU-A", allowance=50.0 - 1e-12)
    assert near["within_allowance"] is True  # 亚 EPS 差异按浮点容差视为相等
    short = minimum_extra_needed(spec, start, frozenset(), "PDU-A", allowance=49.0)
    assert short["within_allowance"] is False
    zero = minimum_extra_needed(spec, start, frozenset(), "PDU-A", allowance=0.0)
    assert zero["within_allowance"] is False
    # 启用值始终是所需增量本身，不受额度浮点表示影响
    assert near["extra_w"] == pytest.approx(50.0)


def test_make_plan_with_extra_limits_matches_minimum_search():
    spec = build_stuck_spec()
    start = start_of(spec)
    steps, blockers = make_plan(spec, start, frozenset(), extra_limits={"PDU-A": 50.0})
    assert blockers is None
    assert len(steps) == 6
    assert all(s["within_limits"] for s in steps)
    # 原上限字段与有效上限字段同时给出
    assert steps[0]["pdu_original_limits_w"] == {"PDU-A": 700.0, "PDU-B": 1400.0}
    assert steps[0]["pdu_limits_w"] == {"PDU-A": 750.0, "PDU-B": 1400.0}
    # 差一瓦都不行：49W 仍无解
    no_steps, no_blockers = make_plan(spec, start, frozenset(), extra_limits={"PDU-A": 49.0})
    assert no_steps == [] and no_blockers is not None


def test_grant_cannot_bypass_blocked_socket():
    """故障标记规则沿用：目标插口被标记时，增容也无解。"""
    spec = build_stuck_spec()
    start = start_of(spec)
    # 中转口 A3 被标记 => 即使给 A 增容也走不通
    steps, blockers = make_plan(spec, start, frozenset({"A3"}), extra_limits={"PDU-A": 200.0})
    assert steps == []
    assert any("A3" in b for b in blockers)
    # minimum_extra_needed 同样返回 None
    assert minimum_extra_needed(spec, start, frozenset({"A3"}), "PDU-A") is None


def test_goal_overload_unsolvable_even_with_unlimited_grant():
    """终局超载：目标接线不符合原上限，临时增容不允许用于终局。"""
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
    start = start_of(spec)
    assert goal_within_original_limits(spec, frozenset())  # 非空即不可行
    assert minimum_extra_needed(spec, start, frozenset(), "PDU-B") is None
    steps, blockers = make_plan(spec, start, frozenset(), extra_limits={"PDU-B": 10000.0})
    assert steps == []
    assert any("目标接线" in b and "原上限" in b for b in blockers)


def test_other_pdu_limit_still_enforced_under_grant():
    """增容 A 时，B 的原上限仍然刚性生效（不会被放开）。"""
    spec = build_stuck_spec()
    start = start_of(spec)
    result = minimum_extra_needed(spec, start, frozenset(), "PDU-A")
    assert result is not None
    # 整条最小增量路径上，未被增容的 PDU-B 负载从不超过其原上限
    for step in result["steps"]:
        assert step["pdu_loads_w"]["PDU-B"] <= spec.pdus["PDU-B"] + 1e-9

    # 动作级佐证：在增容 A 的有效规格下，会使 B 超原上限的拔线仍被判非法
    work = effective_spec(spec, {"PDU-A": 50.0})
    # 把 B 上限临时调小到 1250 构造 B 贴线场景：拔 s2 会让 B 达 1500
    tight = ScenarioSpec(
        pdus={"PDU-A": 700.0, "PDU-B": 1250.0},
        socket_pdu=spec.socket_pdu,
        server_power=spec.server_power,
        cords=spec.cords,
        transit=spec.transit,
    )
    validate_spec(tight)
    tight_work = effective_spec(tight, {"PDU-A": 200.0})
    from app.planner import check_unplug
    err = check_unplug(tight_work, start_of(tight), "s2-moving")
    assert err is not None and "PDU-B" in err


def test_minimum_extra_from_mid_state_after_unplug():
    """按实际接线（中途状态）计算增量，而非只看初始接线。"""
    spec = build_stuck_spec()
    start = start_of(spec)
    # 手动推进到 s1 已拔下的状态
    mid = dict(start)
    mid["s1-moving"] = None
    result = minimum_extra_needed(spec, mid, frozenset(), "PDU-A")
    assert result is not None
    # 从中途状态出发，仍需把 s1 插中转 A3（A 达 750），增量依旧 50W
    assert result["extra_w"] == pytest.approx(50.0)
    assert len(result["steps"]) == 5


def test_already_goal_returns_zero_extra():
    spec = build_stuck_spec()
    goal = {c.cord_id: (c.target if c.moving else c.start) for c in spec.cords}
    result = minimum_extra_needed(spec, goal, frozenset(), "PDU-A")
    assert result["extra_w"] == 0.0
    assert result["steps"] == []
    assert result["within_allowance"] is True


def test_minimum_extra_unknown_pdu_raises():
    spec = build_stuck_spec()
    with pytest.raises(ValidationError):
        minimum_extra_needed(spec, start_of(spec), frozenset(), "PDU-Z")


# ---------------------------------------------------------------------------
# 三机提前交回场景：la=700, lb=1450
#   初始 A=450、B=1450；目标 A=650、B=1250，终局符合原上限。
#   对 A 增容最小 250W（峰值 950W），8 步；第 4 步后按原上限即可排完余 4 步。
# ---------------------------------------------------------------------------

def build_three_server_spec():
    return ScenarioSpec(
        pdus={"PDU-A": 700.0, "PDU-B": 1450.0},
        socket_pdu={
            "A1": "PDU-A", "A2": "PDU-A", "A3": "PDU-A", "A4": "PDU-A", "A5": "PDU-A",
            "B1": "PDU-B", "B2": "PDU-B", "B3": "PDU-B", "B4": "PDU-B", "B5": "PDU-B",
        },
        server_power={"srv1": 1000.0, "srv2": 500.0, "srv3": 400.0},
        cords=[
            CordSpec("s1-moving", "srv1", "B1", "B2", True),
            CordSpec("s1-fixed", "srv1", "B3", "B3", False),
            CordSpec("s2-moving", "srv2", "A1", "A2", True),
            CordSpec("s2-fixed", "srv2", "B4", "B4", False),
            CordSpec("s3-moving", "srv3", "B5", "A4", True),
            CordSpec("s3-fixed", "srv3", "A5", "A5", False),
        ],
        transit="A3",
    )


def test_three_server_peak_then_original_limits_suffice():
    spec = build_three_server_spec()
    validate_spec(spec)
    start = start_of(spec)
    # 原上限卡住
    assert make_plan(spec, start)[1] is not None

    result = minimum_extra_needed(spec, start, frozenset(), "PDU-A")
    assert result["extra_w"] == pytest.approx(250.0)
    assert result["peak_load_w"] == pytest.approx(950.0)
    assert len(result["steps"]) == 8

    # 第 4 步（最后一次越限）之后，剩余动作按原上限即可完成 -> 可提前交回
    state_after_peak = dict(result["steps"][3]["locations_after"])
    rest_steps, rest_blockers = make_plan(spec, state_after_peak)
    assert rest_blockers is None
    assert len(rest_steps) == 4
    # 且第 4 步之后的每一步都在原上限内
    assert all(s["within_original_limits"] for s in result["steps"][4:])
    # 峰值状态本身仍越原上限（不能在峰值时交回）
    loads_peak = pdu_loads(spec, state_after_peak)
    assert loads_peak["PDU-A"] > spec.pdus["PDU-A"]
