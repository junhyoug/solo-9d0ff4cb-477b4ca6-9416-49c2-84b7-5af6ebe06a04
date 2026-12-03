# 机柜双电源改线演练 API（FastAPI）

面向“一个机柜、最多 4 台双电源服务器、每台只移动一根电源线”的本地演练工具。
录入各 PDU 功率上限、服务器功率、当前接线与目标插口（可指定一个空闲中转口），
系统给出逐步拔/插顺序，并计算每一步所有 PDU 的实际负载，全程守住容量约束。

## 业务规则

- 每台服务器两条电源线，演练中**恰好移动一条**，另一条固定不动。
- **双路均分**：两条线都在位时各承担 `power/2`；拔下一路后，剩余一路承担全额 `power`。
- 每个动作后重算全部 PDU 负载，任一 PDU 超过上限即判该动作非法。
- 一个插口最多一根线；移动中的线只能插入**自己的目标插口**或**指定的中转口**。
- 每台服务器始终至少保留一条在线电源线（不允许两路同时拔下导致断电）。
- 逐步回报现场成败：
  - 插入失败 → 线保持拔下状态，目标插口标记为不可用，按**实际接线**重新规划；
  - 拔线失败 → 线保持原位，重新规划；
  - 标记可通过 `clear-block` 解除。
- 排不出可行顺序时返回 `solvable=false` 与中文卡点说明（哪根线拔不下、哪个目标
  PDU 终局超载、中转口为何用不上、已穷举多少状态等）。

规划采用对“接线状态空间”的 BFS：节点是 `每根线 → 插口/手持` 的映射，边是合法的
拔/插动作。BFS 天然给出**步数最少**的方案；规模上限为 4 台（8 根线），状态空间很小。

## 目录结构

```
app/
  planner.py   # 纯函数规划引擎：校验、负载、动作合法性、BFS、卡点诊断
  main.py      # FastAPI 路由、Pydantic 模型、内存场景存储、逐步回报与重排
tests/         # pytest 自测（规划引擎 + API 端到端）
Dockerfile
docker-compose.yml
requirements.txt
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 打开交互文档
#   http://localhost:8000/docs
#   http://localhost:8000/redoc
```

## 在 /docs 里演示完整改线

1. `POST /scenarios` 粘贴下面的示例（见“示例场景”），返回首次规划与 6 步顺序。
2. 反复调用 `POST /scenarios/{id}/advance`：
   - 成功执行传 `{"success": true}`；
   - 第二步会要求把线插入中转口 `A3`，此时传 `{"success": false}`，
     可看到线仍未接上、`A3` 被标记、方案变为无解并给出卡点。
3. 调 `POST /scenarios/{id}/clear-block` 解除 `A3` 标记，恢复可行方案。
4. 继续 `advance` 直到 `goal_reached=true`。
5. `GET /scenarios/{id}` 随时查看实际接线、各 PDU 负载与执行历史。

## 示例场景（中转必需，6 步）

两台服务器、两个 PDU。初始 A=250W、B=1250W；上限 A=1000W、B=1250W；中转口 `A3`。

- `srv1`(1000W)：移动线 `B1 → B2`，固定线在 `B3`
- `srv2`(500W)：移动线 `A1 → A2`，固定线在 `B4`

无中转口时，`s2-moving` 一拔下，`s2-fixed` 故障转移使 B 柜升到 1500W > 1250W，
任何顺序都无解；提供 `A3` 后，先把 `s1-moving` 借 `A3` 中转、把 500W 从 B 柜
挪到 A 柜，B 柜腾出余量，6 步完成：

| 步 | 动作 | A 柜负载 | B 柜负载 |
|----|------|---------|---------|
| 1 | 拔 s1-moving | 250 | 1250 |
| 2 | s1-moving 插中转 A3 | 750 | 750 |
| 3 | 拔 s2-moving | 500 | 1000 |
| 4 | s2-moving 插目标 A2 | 750 | 750 |
| 5 | 拔 s1-moving（离开中转） | 250 | 1250 |
| 6 | s1-moving 插目标 B2 | 250 | 1250 |

请求体：

```json
{
  "pdus": [
    {"pdu_id": "PDU-A", "limit_w": 1000},
    {"pdu_id": "PDU-B", "limit_w": 1250}
  ],
  "sockets": [
    {"socket_id": "A1", "pdu_id": "PDU-A"},
    {"socket_id": "A2", "pdu_id": "PDU-A"},
    {"socket_id": "A3", "pdu_id": "PDU-A"},
    {"socket_id": "B1", "pdu_id": "PDU-B"},
    {"socket_id": "B2", "pdu_id": "PDU-B"},
    {"socket_id": "B3", "pdu_id": "PDU-B"},
    {"socket_id": "B4", "pdu_id": "PDU-B"}
  ],
  "server_power_w": {"srv1": 1000, "srv2": 500},
  "cords": [
    {"cord_id": "s1-moving", "server_id": "srv1", "start": "B1", "target": "B2", "moving": true},
    {"cord_id": "s1-fixed",  "server_id": "srv1", "start": "B3", "target": "B3", "moving": false},
    {"cord_id": "s2-moving", "server_id": "srv2", "start": "A1", "target": "A2", "moving": true},
    {"cord_id": "s2-fixed",  "server_id": "srv2", "start": "B4", "target": "B4", "moving": false}
  ],
  "transit_socket": "A3"
}
```

把 `transit_socket` 改成 `null` 即可观察无解与卡点诊断。

## API 一览

| 方法 | 路径 | 说明 |
|------|------|------|
| POST | `/scenarios` | 录入场景并首次规划 |
| GET | `/scenarios/{id}` | 当前实际接线、PDU 负载、历史、是否达标 |
| GET | `/scenarios/{id}/plan` | 查看当前规划与卡点 |
| POST | `/scenarios/{id}/replan` | 按实际接线重新规划 |
| POST | `/scenarios/{id}/advance` | 执行下一步并回报成败（失败自动重排） |
| POST | `/scenarios/{id}/actions` | 手动施加拔/插动作（模拟现场偏离）后重排 |
| POST | `/scenarios/{id}/clear-block` | 解除插口不可用标记后重排 |
| GET | `/health` | 健康检查 |

## 本地自测（无需 Docker）

```bash
pip install -r requirements.txt pytest httpx
PYTHONPATH=. pytest -q
```

## 设计说明与边界

- 场景存储为**进程内内存**，服务重启即清空，定位为本地单机演练；未做持久化与多实例共享。
- 功率单位统一为瓦（W），负载比较带 `1e-9` 浮点容差。
- 中转口是全局唯一的一个空闲插口；移动线只能去“自己的目标口或该中转口”。
- BFS 找到的是动作数最少的方案；未对“同一根线反复插拔”做额外惩罚，但最短路径
  本身会避免无意义绕路。
