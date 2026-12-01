> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 巡演道具增量索引

巡演道具库管理员在处理跨剧场移库与撤回的巡演道具卡时，需要获得保留冻结单的在库道具检索代际。本服务包含样本登记、变更发布、查询裁决和运行回执，适合在本地进行班次重放。

## 运行演示

使用 Python 3.11。从项目根目录运行以下命令。

```sh
export PYTHONPATH=src
python3 -m propreturn demo
python3 -m propreturn demo --degraded
python3 -m propreturn drill
python3 -m unittest
```

第二条演示发布迟到修订、隔离坏行和撤回旧条目，输出前后决定、采用的版本和退化原因。`drill` 复现“整批发布有误 → 回退上一代际 → 按当前业务事实重判”的开场班次：误发代际里隐患件与已签核好件看起来都可借；回退把内容换回旧修订后，登记的撤回令（覆盖 `through` 所指修订及更早版本）、停办令与实时冻结继续拦截，覆盖当前修订的放行签核把好件放回可借清单。演练输出基线、误发代际、回退后未重判与事实登记后四个检查点，最终 `blocked` 台账逐项标明每件被哪条事实拦住。演示与演练都使用临时目录。若环境已预置 pytest，可再运行 `pytest -q`。日常操作可用 `publish`、`hold`、`rollback`、`recall`、`discontinue`、`signoff`、`outcome` 和 `find-prop` 子命令，参数接受 JSON 文件或标准输入（文件名 `-`）；`sample_data/drill/` 内是按序号执行的完整数据包。

回退只切换内容代际，不回退业务事实：`recall`/`discontinue`/`signoff` 与 `hold` 的台账独立于发版内容快照保存在 `register.sqlite3`，每条登记都比较 `expected_epoch` 并追加代际事件。`find-prop` 响应的 `blocked` 逐项给出原因码与命中的具体事实（撤回令/停办令编号、冻结单、签核要求或有效区间等），`adjudication` 给出裁决计数。

## HTTP

```sh
docker compose up -d --build
curl -fsS http://127.0.0.1:18201/healthz
curl -fsS -H 'Content-Type: application/json' --data-binary @sample_data/register.json http://127.0.0.1:18201/releases
curl -fsS -H 'Content-Type: application/json' --data-binary @sample_data/request.json http://127.0.0.1:18201/find-prop
```

回退重判班次也可经 HTTP 顺序重放：`POST /releases`（`sample_data/drill/01_register.json`、`02_bad_publish.json`）→ `POST /rollback`（`03_rollback.json`）→ `POST /recalls`（`04_recall.json`）、`POST /discontinuations`（`05_stop.json`）、`POST /holds`（`06_hold.json`）、`POST /sign-offs`（`07_signoff.json`）→ `POST /find-prop`（`08_request.json`）。

`GET /routes` 列出入口。两个本地 SQLite 数据库使用 WAL，容器将状态写入专用数据卷；宿主机端口仅监听本机。HTTP 面向受信任的运营调用方，角色声明由受信任的调用方提供，服务部署在受保护的本地网络中。调用方需先核验用户身份再传入相应角色。`GET /activity` 可查看代际、事实台账计数和当天最近的决定编号。

- [接口契约](docs/SPEC.md)
- [模块与故障回归](docs/DEPTH.md)
