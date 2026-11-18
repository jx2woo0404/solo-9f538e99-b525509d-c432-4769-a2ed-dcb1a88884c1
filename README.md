# svc.test. 区域发布系统

面向运维的内网 `svc.test.` 区域发布平台：FastAPI 操作网页 + dnslib UDP 权威 DNS + SQLite 版本存储。
网页整版提交 A/CNAME 记录、查看当前版本、按 A 地址配置 HTTP `/health` 探测、发起真实 UDP 查询；
发布原子生效，查询永不被发布打断，探测在后台线程执行、永不阻塞 UDP 应答。

## 快速开始

```bash
docker compose up --build
# 网页:  http://localhost:8000
# DNS:   dig @127.0.0.1 -p 5353 app.svc.test. A
```

单容器同时运行网页（8000/tcp，含可切换的本机示例目标 `/health`）与权威 DNS（5353/udp），
SQLite（区域版本 + 探测配置）落在命名卷 `zone-data` 里，重启不丢版本与配置。

本地直跑（Python 3.11+）：

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt
ZONE_DB=data/zone.db DNS_BIND=127.0.0.1 DNS_PORT=5353 WEB_PORT=8000 .venv/bin/python -m app.main
```

## HTTP 健康探测（按 A 地址）

同名多条 A 中有节点停机时，权威 DNS 默认仍会把它交给客户端。本系统可为已发布名称的**每个 A
地址**配置一个 HTTP 探测端口，探测始终请求 `http://<ip>:<port>/health`，**仅 HTTP 200 视为健康**。

规则：

- **后台探测不阻塞查询**：探测由后台调度器 + 线程池执行，UDP 查询路径只做带锁的内存读取，
  目标再慢或已关机也不会拖慢 DNS 应答。
- **健康须经确认**：地址只有在一次成功探测后才会被返回；刚配置、改端口、重发区域、进程重启后
  都处于“待确认”状态，期间不返回该地址。
- **确认失败后只返回健康地址**：新查询剔除未确认/失败地址；经 CNAME 链指向该名称的查询同样筛选。
- **全部不可用 → 无地址的 SERVFAIL**：某名称所有受探测地址均不可用时，A/ANY 查询返回 SERVFAIL
  且回答区不含任何 A 记录（经 CNAME 时保留 CNAME 链、仅省略地址段）。
- **未配置探测的名称照旧**：完全不配置探测的名称行为与以前一致；同一名称下未配置探测的地址
  始终照常返回。
- **旧结果不能复活新地址**：健康状态按区域版本号隔离，区域重发后同名同 IP 也必须重新确认；
  端口改动立即丢弃该地址的旧状态。重启后只恢复探测**配置**，健康状态一律重新确认。
- **配置写入失败保持原状**：探测配置在单事务内写 SQLite，失败时回滚，运行中的旧配置与 DNS
  应答完全不变（网页返回 500 并提示）。

### 本机示例目标

网页进程自身就是一个可切换的示例目标：`GET /health` 健康时返回 200，故障时返回 503。
网页上可一键切换其状态，并通过“一键配置示例区域与探测”发布 `demo.svc.test. A 127.0.0.1`
并自动配置探测端口，端到端验证筛选与 SERVFAIL 行为。

## 区域文本格式

每行一条记录，`#` 起为注释，名称可写相对名或 FQDN：

```
web A 10.0.0.10 60
web A 10.0.0.11 60        # 同名多 A 轮询
api CNAME web             # 别名只能指向本区域已定义的名称
app CNAME api             # 允许多级链，必须终结于 A 记录
```

每次提交即一个**完整新版本**（不是增量）。规则：

- CNAME 目标必须是本版本内已定义的 `svc.test.` 区域内名称；悬空、循环（含自环）、指向区域外，整版拒绝；
- 同一名称不能同时有 A 与 CNAME；A 值必须是合法 IPv4；
- 校验或写入任一失败，整版不生效，当前版本继续服务。

## 一致性与原子性设计

- **整版原子发布**：版本行 + 全部记录行 + `current_version` 指针在同一个 SQLite 事务
  （`BEGIN IMMEDIATE … COMMIT`）中落库；任何写入失败整体回滚，库中不会留下半版，
  重启后按指针恢复的只会是完整版本。
- **发布期间照常解析**：DNS 线程只读内存中的不可变 `Snapshot`；发布提交成功后一次性
  原子换引用，查询不等待、不阻塞。
- **单次查询同一版本**：每个查询在开始时捕获一次快照引用，整条 CNAME 链与最终 A
  地址都来自这同一个版本，绝不跨版本拼接。
- **重启恢复**：启动时从 SQLite 读取 `current_version` 指向的版本重建快照；另有每
  2 秒（`REFRESH_INTERVAL`）的对账线程兜底，DB 指针与内存快照不一致时以库为准。

## 网页与 API

| 入口 | 说明 |
| --- | --- |
| `GET /` | 当前版本记录、示例目标控制、各 A 地址探测配置与实时状态、查询/发布表单、版本历史 |
| `POST /publish` | 表单 `zone_text` + `note`；校验失败 400、写入失败 500、成功 303 |
| `POST /probes` | 表单 `name` + `ip` + `port`：为当前版本中的 A 地址配置/修改探测端口（失败 400/500，成功 303） |
| `POST /probes/clear` | 表单 `name` + `ip`：清除探测，该地址恢复照旧返回 |
| `GET /api/probes` | 探测配置与当前版本下的实时确认状态（healthy/unhealthy/unknown） |
| `GET /health` | 本机示例目标：健康 200 / 故障 503 |
| `POST /demo/toggle` | 切换本机示例目标的健康状态 |
| `POST /demo/setup` | 一键发布 `demo.svc.test. A 127.0.0.1` 并配置探测端口 |
| `GET /query?name=&qtype=` | 网页发起真实 UDP 查询（A/CNAME/ANY） |
| `GET /api/current` | 当前版本 JSON |
| `GET /api/versions` | 版本历史 JSON |

## 环境变量

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `ZONE_DB` | `./data/zone.db`（镜像内 `/data/zone.db`） | SQLite 路径（区域版本 + 探测配置） |
| `DNS_BIND` / `DNS_PORT` | `0.0.0.0` / `5353` | UDP 权威 DNS 监听 |
| `WEB_HOST` / `WEB_PORT` | `0.0.0.0` / `8000` | 网页监听（也是示例目标端口） |
| `DNS_QUERY_HOST` | `127.0.0.1` | 网页发起查询的目标地址 |
| `DEMO_TARGET_PORT` | 同 `WEB_PORT` | 示例目标探测使用的端口（容器内即网页端口） |
| `REFRESH_INTERVAL` | `2.0` | 内存快照与 DB 对账周期（秒） |
| `PROBE_INTERVAL` | `2.0` | 后台探测周期（秒） |
| `PROBE_TIMEOUT` | `1.0` | 单次 HTTP 探测超时（秒） |
| `PROBE_FAIL_THRESHOLD` | `2` | 连续失败多少次后标记为 unhealthy |
| `PROBE_INITIAL_DELAY` | `0.0` | 首轮探测前的宽限（仅测试用，生产保持 0） |

## 验证

```bash
.venv/bin/python tests/e2e_test.py
```

覆盖：事务原子性（唯一约束触发半途失败 → 无半版）、整版校验拒绝（悬空/循环/外部目标/
类型冲突/非法地址/区域外名称）、链式解析与 NXDOMAIN/REFUSED/NODATA、发布期间并发查询的
单版本一致性、写入失败（DB 路径被替换为目录 → 500、旧版照常应答、恢复后可继续发布）、
重启后版本与记录完整恢复；以及健康探测全流程：未确认不返回、仅返回确认健康的地址、
CNAME 链同步筛选、全部不可用返回无地址 SERVFAIL、探测不阻塞 UDP、区域重发/改端口后
同名同 IP 须重新确认、探测配置写入失败保留原配置与应答、清除探测恢复旧行为、本机示例
目标 200/503 切换、重启后配置保留但健康状态重新确认。
