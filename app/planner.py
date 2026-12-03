"""PDU 改线规划引擎（纯函数，不依赖 FastAPI，便于单元测试）。

业务规则
--------
* 一柜最多 4 台双电源服务器，每台两条电源线，演练中只移动其中一条。
* 双路均分服务器功率：两条线都在位时每根承担 power/2；拔下一路后，
  剩余一路承担全额 power。
* 每个插口最多一根线；每个动作后重新计算全部 PDU 负载，任一 PDU
  超过功率上限即非法。
* 每台服务器至少保留一条线（不允许两路同时拔下）。
* 移动中的线只允许插入自己的目标插口，或用户指定的那一个空闲中转口。
* 插入失败按“线仍未接上”处理，调用方携带实际接线重新规划。

临时增容
--------
改线被功率上限卡住时，值班员可对一只 PDU 申请临时增容（额外瓦数额度）。
规划引擎支持：
* minimum_extra_needed：按实际接线算出完成改线所需的最小临时增量；
* make_plan(..., extra_limits=...)：把增量临时叠加到指定 PDU 的上限上规划，
  插口占用、故障标记、其他 PDU 上限等规则完全沿用；
* 目标接线（终局）必须符合原上限，增容只允许用于改线过程中的临时越限。
"""

from __future__ import annotations

import heapq
from collections import deque
from dataclasses import dataclass, field, replace
from typing import Optional

EPS = 1e-9


class ValidationError(ValueError):
    """录入数据不合法。"""


@dataclass(frozen=True)
class CordSpec:
    cord_id: str
    server_id: str
    start: str
    target: str
    moving: bool


@dataclass(frozen=True)
class ScenarioSpec:
    pdus: dict[str, float]                 # pdu_id -> 功率上限
    socket_pdu: dict[str, str]             # socket_id -> pdu_id
    server_power: dict[str, float]         # server_id -> 功率
    cords: list[CordSpec]
    transit: Optional[str] = None
    max_servers: int = 4

    # ---- 索引（post_init 构建） ----
    cord_index: dict[str, CordSpec] = field(default_factory=dict, compare=False)
    server_cords: dict[str, list[str]] = field(default_factory=dict, compare=False)

    def __post_init__(self) -> None:
        index = {c.cord_id: c for c in self.cords}
        grouped: dict[str, list[str]] = {}
        for c in self.cords:
            grouped.setdefault(c.server_id, []).append(c.cord_id)
        object.__setattr__(self, "cord_index", index)
        object.__setattr__(self, "server_cords", grouped)


# ---------------------------------------------------------------------------
# 录入校验
# ---------------------------------------------------------------------------

def validate_spec(spec: ScenarioSpec) -> None:
    if not spec.pdus:
        raise ValidationError("至少需要一个 PDU。")
    if any(v < 0 for v in spec.pdus.values()):
        raise ValidationError("PDU 功率上限不能为负。")
    if not spec.socket_pdu:
        raise ValidationError("至少需要一个插口。")
    for socket_id, pdu_id in spec.socket_pdu.items():
        if pdu_id not in spec.pdus:
            raise ValidationError(f"插口 {socket_id} 引用了不存在的 PDU {pdu_id}。")
    if not spec.server_power:
        raise ValidationError("至少需要一台服务器。")
    if len(spec.server_power) > spec.max_servers:
        raise ValidationError(f"最多演练 {spec.max_servers} 台服务器，当前 {len(spec.server_power)} 台。")
    if any(v <= 0 for v in spec.server_power.values()):
        raise ValidationError("服务器功率必须为正数。")
    if not spec.cords:
        raise ValidationError("至少需要一条电源线。")

    seen_starts: set[str] = set()
    moving_count: dict[str, int] = {}
    for cord in spec.cords:
        if cord.server_id not in spec.server_power:
            raise ValidationError(f"电源线 {cord.cord_id} 引用了不存在的服务器 {cord.server_id}。")
        for label, socket_id in (("当前插口", cord.start), ("目标插口", cord.target)):
            if socket_id not in spec.socket_pdu:
                raise ValidationError(f"电源线 {cord.cord_id} 的{label} {socket_id} 不存在。")
        if cord.start in seen_starts:
            raise ValidationError(f"插口 {cord.start} 上接了多根线，一个插口只能接一根线。")
        seen_starts.add(cord.start)
        moving_count[cord.server_id] = moving_count.get(cord.server_id, 0) + (1 if cord.moving else 0)

    for server_id, cord_ids in spec.server_cords.items():
        if len(cord_ids) != 2:
            raise ValidationError(f"服务器 {server_id} 必须有且仅有两条电源线，当前 {len(cord_ids)} 条。")
        if moving_count.get(server_id, 0) != 1:
            raise ValidationError(f"服务器 {server_id} 必须恰好有一条待移动的电源线，当前 {moving_count.get(server_id, 0)} 条。")

    if spec.transit is not None:
        if spec.transit not in spec.socket_pdu:
            raise ValidationError(f"中转口 {spec.transit} 不存在。")
        if spec.transit in seen_starts:
            raise ValidationError(f"中转口 {spec.transit} 必须是空闲插口，但当前已有接线。")

    # 初始状态本身必须满足容量约束，否则无解且起点就违规。
    initial = {c.cord_id: c.start for c in spec.cords}
    overloads = _overloaded_pdus(spec, initial, frozenset())
    if overloads:
        detail = "; ".join(f"{pdu} 负载 {load:g} > 上限 {spec.pdus[pdu]:g}" for pdu, load in overloads)
        raise ValidationError(f"初始接线已超出 PDU 上限：{detail}。")


# ---------------------------------------------------------------------------
# 负载计算
# ---------------------------------------------------------------------------

def cord_contribution(spec: ScenarioSpec, cord_id: str, locations: dict[str, str]) -> float:
    """单根线在当前接线状态下承担的功率。

    同服务器两条线都在位 => 各承担一半；只剩一条 => 承担全额。
    """
    cord = spec.cord_index[cord_id]
    power = spec.server_power[cord.server_id]
    peers = spec.server_cords[cord.server_id]
    plugged = [cid for cid in peers if locations.get(cid) is not None]
    if not plugged:
        return 0.0  # 非法状态，正常搜索不会到达
    return power / len(plugged)


def pdu_loads(spec: ScenarioSpec, locations: dict[str, str]) -> dict[str, float]:
    """计算每个 PDU 的当前负载（只返回有负载的 PDU，其余视为 0）。"""
    loads = {pdu_id: 0.0 for pdu_id in spec.pdus}
    for cord_id, socket_id in locations.items():
        if socket_id is None:
            continue
        loads[spec.socket_pdu[socket_id]] += cord_contribution(spec, cord_id, locations)
    return loads


def _overloaded_pdus(spec: ScenarioSpec, locations: dict[str, str], blocked: frozenset[str]):
    """返回超载的 (pdu_id, 实际负载) 列表；blocked 插口不允许插入。"""
    loads = pdu_loads(spec, locations)
    return [
        (pdu_id, load)
        for pdu_id, load in loads.items()
        if load > spec.pdus[pdu_id] + EPS
    ]


# ---------------------------------------------------------------------------
# 动作合法性
# ---------------------------------------------------------------------------

def check_unplug(spec: ScenarioSpec, locations: dict[str, str], cord_id: str) -> Optional[str]:
    cord = spec.cord_index.get(cord_id)
    if cord is None:
        return f"电源线 {cord_id} 不存在。"
    if locations.get(cord_id) is None:
        return f"电源线 {cord_id} 已经处于拔下状态。"
    peers = spec.server_cords[cord.server_id]
    if sum(1 for cid in peers if locations.get(cid) is not None) <= 1:
        return f"服务器 {cord.server_id} 只剩这一条在线电源线，不能拔下（会断电）。"
    trial = dict(locations)
    trial[cord_id] = None
    overloads = _overloaded_pdus(spec, trial, frozenset())
    if overloads:
        pdu_id, load = overloads[0]
        return (
            f"拔下 {cord_id} 后，同机另一路承担全额功率，PDU {pdu_id} "
            f"负载将达到 {load:g}W，超过上限 {spec.pdus[pdu_id]:g}W。"
        )
    return None


def check_plug(
    spec: ScenarioSpec,
    locations: dict[str, str],
    cord_id: str,
    socket_id: str,
    blocked: frozenset[str] = frozenset(),
) -> Optional[str]:
    cord = spec.cord_index.get(cord_id)
    if cord is None:
        return f"电源线 {cord_id} 不存在。"
    if locations.get(cord_id) is not None:
        return f"电源线 {cord_id} 仍插在 {locations[cord_id]}，需先拔下才能插入。"
    if socket_id not in spec.socket_pdu:
        return f"插口 {socket_id} 不存在。"
    if socket_id in blocked:
        return f"插口 {socket_id} 此前插入失败被标记为不可用，需先解除标记。"
    if not cord.moving:
        return f"电源线 {cord_id} 不在本次演练的移动范围内。"
    allowed = {cord.target}
    if spec.transit is not None:
        allowed.add(spec.transit)
    if socket_id not in allowed:
        return (
            f"移动中的 {cord_id} 只能插入目标插口 {cord.target}"
            + (f" 或中转口 {spec.transit}。" if spec.transit is not None else "，未配置中转口。")
        )
    occupant = next((cid for cid, sock in locations.items() if sock == socket_id), None)
    if occupant is not None:
        return f"插口 {socket_id} 已被电源线 {occupant} 占用。"
    trial = dict(locations)
    trial[cord_id] = socket_id
    overloads = _overloaded_pdus(spec, trial, blocked)
    if overloads:
        pdu_id, load = overloads[0]
        return (
            f"将 {cord_id} 插入 {socket_id} 后 PDU {pdu_id} 负载将达到 {load:g}W，"
            f"超过上限 {spec.pdus[pdu_id]:g}W。"
        )
    return None


def _legal_actions(spec: ScenarioSpec, locations: dict[str, str], blocked: frozenset[str]):
    """生成合法后继动作，顺序固定以保证结果确定：先拔后插、目标优先于中转。"""
    actions = []
    # 拔：只拔本次待移动的线，按线 ID 排序
    for cord_id in sorted(spec.cord_index):
        cord = spec.cord_index[cord_id]
        if not cord.moving:
            continue
        if locations.get(cord_id) is None:
            continue
        if check_unplug(spec, locations, cord_id) is None:
            actions.append({"type": "unplug", "cord": cord_id})
    # 插：目标插口优先，其次中转口
    for cord_id in sorted(cid for cid, sock in locations.items() if sock is None):
        cord = spec.cord_index[cord_id]
        candidates = [cord.target]
        if spec.transit is not None and spec.transit != cord.target:
            candidates.append(spec.transit)
        for socket_id in candidates:
            if check_plug(spec, locations, cord_id, socket_id, blocked) is None:
                actions.append({"type": "plug", "cord": cord_id, "socket": socket_id})
    return actions


def _apply(locations: dict[str, str], action: dict) -> dict[str, str]:
    nxt = dict(locations)
    if action["type"] == "unplug":
        nxt[action["cord"]] = None
    else:
        nxt[action["cord"]] = action["socket"]
    return nxt


def _is_goal(spec: ScenarioSpec, locations: dict[str, str]) -> bool:
    return all(
        locations[c.cord_id] is not None
        and (not c.moving or locations[c.cord_id] == c.target)
        for c in spec.cords
    )


def _state_key(locations: dict[str, str]) -> tuple:
    return tuple(sorted((cid, sock if sock is not None else "") for cid, sock in locations.items()))


# ---------------------------------------------------------------------------
# 临时增容
# ---------------------------------------------------------------------------

def effective_spec(spec: ScenarioSpec, extra_limits: Optional[dict[str, float]] = None) -> ScenarioSpec:
    """把临时增量叠加到 PDU 上限上，返回新的 ScenarioSpec（其余字段共享）。

    入参 spec 始终保留原上限；返回规格仅用于规划过程中的动作合法性判断，
    终局是否符合原上限由 make_plan 的终局守卫另行校验。
    """
    if not extra_limits:
        return spec
    for pdu_id in extra_limits:
        if pdu_id not in spec.pdus:
            raise ValidationError(f"PDU {pdu_id} 不存在，无法对其增容。")
    new_pdus = {pdu_id: limit + extra_limits.get(pdu_id, 0.0) for pdu_id, limit in spec.pdus.items()}
    return replace(spec, pdus=new_pdus)


def goal_within_original_limits(spec: ScenarioSpec, blocked: frozenset[str]) -> Optional[list[tuple[str, float]]]:
    """检查目标接线在原上限下是否合法（含插口故障标记）。

    合法返回 None；不合法返回超载的 (pdu_id, 负载) 列表。目标插口被标记时
    同样视为终局不可达，直接报错由调用方处理。
    """
    for cord in spec.cords:
        if cord.moving and cord.target in blocked:
            return [("__blocked__", 0.0)]
    goal = {c.cord_id: (c.target if c.moving else c.start) for c in spec.cords}
    return _overloaded_pdus(spec, goal, frozenset())


# ---------------------------------------------------------------------------
# BFS 规划与卡点诊断
# ---------------------------------------------------------------------------

def _diagnose(spec: ScenarioSpec, start: dict[str, str], explored: set[tuple], blocked: frozenset[str]) -> list[str]:
    """BFS 失败后给出人类可读的卡点说明。"""
    reasons: list[str] = []

    # 1. 初始即被标记不可用的目标插口
    for cord in spec.cords:
        if cord.moving and cord.target in blocked:
            reasons.append(
                f"目标插口 {cord.target}（属于 {cord.cord_id}）此前插入失败被标记不可用，"
                "需先调用解除接口或更换方案。"
            )

    # 2. 拔线侧卡点：从当前实际接线出发，待移动线是否根本无法拔下
    for cord in spec.cords:
        if not cord.moving or start.get(cord.cord_id) is None:
            continue
        err = check_unplug(spec, start, cord.cord_id)
        if err is not None:
            reasons.append(f"电源线 {cord.cord_id} 无法拔下：{err}")

    # 3. 目标插口的可达性探测：在全部已探索状态中，是否出现过可插入目标的状态
    reachable_states = [dict(k) for k in explored]
    for cord in spec.cords:
        if not cord.moving:
            continue
        ever_pluggable = any(
            state.get(cord.cord_id) == cord.target
            for state in reachable_states
        )
        if not ever_pluggable:
            sub: list[str] = []
            # 占用分析
            occupant = next(
                (other.cord_id for other in spec.cords
                 if other.cord_id != cord.cord_id and other.start == cord.target),
                None,
            )
            if occupant is not None:
                sub.append(f"目标插口 {cord.target} 初始被 {occupant} 占用")
            # 容量分析：构造“线已在目标”的假想状态测一次
            trial = {c.cord_id: (c.target if c.moving else c.start) for c in spec.cords}
            overloads = _overloaded_pdus(spec, trial, blocked)
            if overloads:
                pdu_id, load = overloads[0]
                sub.append(
                    f"即使全部就位，PDU {pdu_id} 负载 {load:g}W 仍超过上限 {spec.pdus[pdu_id]:g}W"
                )
            if spec.transit is None and occupant is not None:
                sub.append("未配置空闲中转口，占用插口的线无法临时腾挪")
            if sub:
                reasons.append(f"电源线 {cord.cord_id} 无法到达目标 {cord.target}：" + "；".join(sub) + "。")
            else:
                reasons.append(f"电源线 {cord.cord_id} 无法到达目标 {cord.target}（受容量/占用约束）。")

    # 4. 中转口分析
    if spec.transit is not None:
        transit_used = any(
            sock == spec.transit
            for key in explored
            for _cid, sock in key
        )
        if not transit_used:
            reasons.append(f"中转口 {spec.transit} 在任何合法状态下都无法被使用（可能受 PDU 容量限制）。")
    else:
        reasons.append("未指定空闲中转口：若目标插口被占用且无法直接腾挪，则不存在可行顺序。")

    # 5. 循环死锁提示
    if explored:
        reasons.append(
            f"已穷举 {len(explored)} 个合法接线状态后回到已访问状态，动作构成循环，无法继续推进。"
        )
    return reasons


def make_plan(
    spec: ScenarioSpec,
    current: dict[str, str],
    blocked: frozenset[str] = frozenset(),
    extra_limits: Optional[dict[str, float]] = None,
):
    """从当前实际接线出发做 BFS，返回 (步骤列表, 诊断信息)。

    成功时诊断信息为 None；失败时步骤列表为空，诊断信息为中文卡点列表。

    extra_limits: 临时增容 {pdu_id: 额外瓦数}，仅在规划过程中叠加到该 PDU
    上限上；插口占用、故障标记、其他 PDU 上限规则不变。目标接线仍必须符合
    原上限，否则即使增容也判无解。
    """
    start = dict(current)
    if _is_goal(spec, start):
        return [], None

    # 终局守卫：增容只服务于过程，目标接线必须在原上限内且不占用故障插口。
    goal_overloads = goal_within_original_limits(spec, blocked)
    if goal_overloads:
        return [], _goal_infeasible_reasons(spec, blocked)

    work_spec = effective_spec(spec, extra_limits)

    queue = deque([start])
    parents: dict[tuple, Optional[tuple]] = {_state_key(start): None}
    parent_action: dict[tuple, dict] = {}
    explored_count = 0

    while queue:
        state = queue.popleft()
        explored_count += 1
        for action in _legal_actions(work_spec, state, blocked):
            nxt = _apply(state, action)
            key = _state_key(nxt)
            if key in parents:
                continue
            parents[key] = _state_key(state)
            parent_action[key] = action
            if _is_goal(spec, nxt):
                # 回溯动作序列
                rev_actions: list[dict] = []
                k = key
                while parents[k] is not None:
                    rev_actions.append(parent_action[k])
                    k = parents[k]  # type: ignore[assignment]
                actions = list(reversed(rev_actions))
                steps = _render_steps(spec, work_spec, start, actions)
                return steps, None
            queue.append(nxt)

    explored = set(parents.keys())
    return [], _diagnose(work_spec, start, explored, blocked) + [f"共探索 {explored_count} 个状态。"]


def _goal_infeasible_reasons(spec: ScenarioSpec, blocked: frozenset[str]) -> list[str]:
    """目标接线本身不可达时的卡点说明。"""
    reasons: list[str] = []
    for cord in spec.cords:
        if cord.moving and cord.target in blocked:
            reasons.append(
                f"目标插口 {cord.target}（属于 {cord.cord_id}）此前插入失败被标记不可用，"
                "临时增容无法绕过故障标记，需先解除标记。"
            )
    goal = {c.cord_id: (c.target if c.moving else c.start) for c in spec.cords}
    overloads = _overloaded_pdus(spec, goal, frozenset())
    for pdu_id, load in overloads:
        reasons.append(
            f"目标接线完成后 PDU {pdu_id} 负载 {load:g}W 仍超过原上限 "
            f"{spec.pdus[pdu_id]:g}W；临时增容只允许用于改线过程，终局必须符合原上限。"
        )
    if not reasons:
        reasons.append("目标接线在当前约束下不可达。")
    return reasons


def minimum_extra_needed(
    spec: ScenarioSpec,
    current: dict[str, str],
    blocked: frozenset[str],
    pdu_id: str,
    allowance: Optional[float] = None,
) -> Optional[dict]:
    """计算对单只 PDU 临时增容时，完成改线所需的最小额外瓦数。

    采用 minimax（Dijkstra 变体）搜索：把该 PDU 的过程上限视为放开，路径代价
    定义为沿途该 PDU 超出原上限的峰值；其他 PDU 全程仍须满足原上限，插口占用
    与故障标记规则不变。目标接线必须符合原上限（goal 守卫）。

    返回 None 表示：即使对该 PDU 无限增容也无解（终局超载、故障标记或其他
    PDU 卡死）。否则返回：
      {
        "pdu_id": ...,
        "extra_w": 最小增量（浮点，未取整）,
        "peak_load_w": 沿途该 PDU 的峰值负载,
        "steps": 该增量下的步骤（同时也是动作数最少的方案之一）,
        "within_allowance": 是否不超过值班员给定额度,
      }
    """
    if pdu_id not in spec.pdus:
        raise ValidationError(f"PDU {pdu_id} 不存在。")
    start = dict(current)
    if _is_goal(spec, start):
        return {
            "pdu_id": pdu_id,
            "extra_w": 0.0,
            "peak_load_w": pdu_loads(spec, start).get(pdu_id, 0.0),
            "steps": [],
            "within_allowance": True,
        }
    if goal_within_original_limits(spec, blocked):
        return None

    # 放开指定 PDU 的过程上限（足够大即可，取全部服务器功率之和再加余量）
    ceiling = sum(spec.server_power.values()) + spec.pdus[pdu_id] + 1.0
    relaxed_pdus = dict(spec.pdus)
    relaxed_pdus[pdu_id] = ceiling
    relaxed = replace(spec, pdus=relaxed_pdus)
    original_limit = spec.pdus[pdu_id]

    # 堆元素：(峰值越限, 动作数, 递增序号, 状态)；同峰值时步数少的先出，
    # 保证在最小增量前提下拿到最短方案。
    counter = 0
    heap: list[tuple[float, int, int, dict[str, str]]] = [(0.0, 0, counter, start)]
    best: dict[tuple, float] = {_state_key(start): 0.0}
    parents: dict[tuple, Optional[tuple]] = {_state_key(start): None}
    parent_action: dict[tuple, dict] = {}
    depth: dict[tuple, int] = {_state_key(start): 0}

    goal_key: Optional[tuple] = None
    while heap:
        peak, _d, _c, state = heapq.heappop(heap)
        key = _state_key(state)
        if peak > best.get(key, float("inf")) + EPS:
            continue
        if _is_goal(spec, state):
            goal_key = key
            break
        for action in _legal_actions(relaxed, state, blocked):
            nxt = _apply(state, action)
            nkey = _state_key(nxt)
            load_on_pdu = pdu_loads(spec, nxt).get(pdu_id, 0.0)
            edge_extra = max(0.0, load_on_pdu - original_limit)
            npeak = max(peak, edge_extra)
            if npeak + EPS < best.get(nkey, float("inf")):
                best[nkey] = npeak
                parents[nkey] = key
                parent_action[nkey] = action
                depth[nkey] = depth[key] + 1
                counter += 1
                heapq.heappush(heap, (npeak, depth[nkey], counter, nxt))

    if goal_key is None:
        return None

    required = best[goal_key]
    rev_actions: list[dict] = []
    k = goal_key
    while parents[k] is not None:
        rev_actions.append(parent_action[k])
        k = parents[k]  # type: ignore[assignment]
    actions = list(reversed(rev_actions))

    # 用恰好所需的增量构建有效规格，渲染每步负载（该 PDU 有效上限=原上限+增量）
    extra_limits = {pdu_id: required} if required > EPS else None
    work_spec = effective_spec(spec, extra_limits)
    steps = _render_steps(spec, work_spec, start, actions)

    # 峰值负载与增量自洽校验
    peak_load = max(step["pdu_loads_w"].get(pdu_id, 0.0) for step in steps) if steps else 0.0
    if allowance is None:
        within = True
    else:
        # 单次 EPS 容差：与动作合法性的容量判定同口径，不额外叠加第二次容差。
        # 启用时记录的是 required 本身（而非 allowance），因此近边界额度不会
        # 因浮点表示产生无效计划。
        within = required <= allowance + EPS
    return {
        "pdu_id": pdu_id,
        "extra_w": required,
        "peak_load_w": peak_load,
        "steps": steps,
        "within_allowance": within,
    }


def _render_steps(
    spec: ScenarioSpec,
    work_spec: ScenarioSpec,
    start: dict[str, str],
    actions: list[dict],
) -> list[dict]:
    """把动作序列渲染为带每步 PDU 负载的步骤。

    spec 为原规格（原上限），work_spec 为叠加临时增容后的有效规格；
    负载数值与接线无关只取一次，两套上限同时给出以便核对。
    """
    state = dict(start)
    steps = []
    for index, action in enumerate(actions, start=1):
        before = pdu_loads(spec, state)
        state = _apply(state, action)
        loads = pdu_loads(spec, state)
        cord = spec.cord_index[action["cord"]]
        if action["type"] == "unplug":
            description = f"拔下电源线 {action['cord']}（服务器 {cord.server_id}）"
        else:
            kind = "中转口" if action["socket"] == spec.transit else "目标插口"
            description = (
                f"将电源线 {action['cord']}（服务器 {cord.server_id}）插入{kind} {action['socket']}"
            )
        steps.append(
            {
                "index": index,
                "action": action,
                "description": description,
                "pdu_loads_w": {pdu: round(w, 6) for pdu, w in loads.items()},
                "pdu_limits_w": dict(work_spec.pdus),
                "pdu_original_limits_w": dict(spec.pdus),
                "within_limits": all(
                    loads[pdu] <= work_spec.pdus[pdu] + EPS for pdu in work_spec.pdus
                ),
                "within_original_limits": all(
                    loads[pdu] <= spec.pdus[pdu] + EPS for pdu in spec.pdus
                ),
                "cord_load_w": round(cord_contribution(spec, action["cord"], state), 6),
                "locations_after": dict(state),
            }
        )
    return steps
