# 治理提案票权核对

按快照块、截止块在合成区块流水上复算一份治理提案的票权归属：
每份快照余额沿委托链计给链上第一个仍有投票的地址，汇总**赞成**、**反对**和**未计入**。
页面可点选任一持有人查看完整路径与最终归属。

## 规则（实现口径）

| 规则 | 实现 |
| --- | --- |
| 快照块 | 只回放 `block <= 快照块` 的余额与委托；快照块**含**块内全部记录。 |
| 同块次序 | 所有记录按 `(block, seq)` 排序后生效；`seq` 缺省为录入位置，显式给出时必须唯一。 |
| 余额 | 非负整数，记录是**绝对余额更新**，窗口内最后一条生效。 |
| 委托 | 每个地址任意时刻**只有一个受托人**，窗口内最后一条委托生效（可改为别人，不存在多受托人叠加）。 |
| 回执窗口 | 只取 `快照块 < block <= 截止块` 的回执；每个地址只看其中**最后一条**（同块内同样按录入次序）。 |
| 投票 | `choice` 为 `for` / `against`（也接受 `yes` / `no`）。 |
| 撤回 | `withdraw`（别名 `unvote` / `revoke`）——该地址视为未投，之后若再投票则以新投票为准。 |
| 计算归属 | 从持有人自己开始沿**快照时点**的委托链前进，第一个有有效投票的地址即归属。 |
| 未计入 | 链走完仍无投票、链尾地址已撤回未再投、或委托链绕回走过的地址（循环）。 |
| 解耦 | 委托链固定在快照时点，截止块之前的委托变更不影响本次归属；只有投票/撤回回执影响结果。 |
| 上限 | 最多 500 个地址、2000 条记录；金额与总票权限制在 2^53-1 内，保证页面显示精确。 |

余额记录带 `amount` 的写法：

```json
{"block": 5, "kind": "balance",  "address": "alice", "amount": 1200}
{"block": 3, "kind": "delegate", "address": "bob",   "delegate": "alice"}
{"block": 6, "kind": "vote",     "address": "judy",  "choice": "for"}
{"block": 7, "kind": "withdraw", "address": "alice"}
```

顶层可以是一个数组，也可以是带 `records`（以及可选 `defaults.snapshot_block` /
`defaults.deadline_block`）的对象，见 `sample_ledger.json`。

## 用 Docker Compose 启动

```bash
docker compose up --build
# 打开 http://localhost:8000
```

换端口：`TALLY_PORT=9000 docker compose up --build`。
页面默认就带内置流水（18 个地址、45 条记录），打开即可试跑；也可以编辑文本框或点
「导入流水文件」上传自己的 JSON。

## 本地直接运行

```bash
pip install -r requirements.txt
python3 app.py            # http://127.0.0.1:8000
```

## 命令行自测

```bash
python3 tally.py sample_ledger.json
# 快照块 5 / 截止块 9
#   赞成：360
#   反对：490
#   未计入：3635
#   快照总票权：4485

python3 tally.py sample_ledger.json --snapshot 3 --deadline 9 --json
```

## 测试

```bash
python3 -m unittest discover -s tests -v
```

- `tests/test_tally.py`：计票规则（窗口边界、同块次序、委托覆盖、撤回、循环、
  上限、确定性、内置流水定值）。
- `tests/test_app.py`：页面渲染与 `/api/tally` 的正常与错误路径。
- 另外用一份独立编写的朴素实现做了 300 组随机流水的交叉比对（见交付说明）。

## HTTP 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 核对页 |
| GET | `/healthz` | 健康检查（容器 HEALTHCHECK 使用） |
| GET | `/api/sample` | 内置流水 |
| POST | `/api/tally` | `{"records": [...], "snapshot_block": 5, "deadline_block": 9}`，成功 200，输入错误 400 `{"error": "..."}` |

## 目录

```
app.py              Flask 入口（页面 + JSON 接口）
tally.py            纯 Python 计票逻辑 + CLI
sample_ledger.json  内置合成流水
templates/ static/  页面
tests/              单元测试与接口测试
Dockerfile docker-compose.yml
```
