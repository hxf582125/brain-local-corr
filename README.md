# brain-local-corr

WorldQuant BRAIN 本地相关性独立服务：可复用 Python 内核 + 常驻 HTTP API + MCP 工具服务。
从旧项目「全部获取工具」剥离，代码完全独立，只读写本能力依赖的两张 MySQL 缓存表，
不关联业务结果表，不带 GUI。

**当前运行方式：Docker Compose 以同一镜像起两个常驻容器**，HTTP 接口与 MCP 服务分离部署：

| 服务 | 端口 | 启动命令 | 用途 |
| --- | --- | --- | --- |
| `brain-local-corr` | `8900` | `python -m brain_local_corr.cli serve` | FastAPI REST 接口，地址 `http://<host>:8900` |
| `brain-local-corr-mcp` | `8901` | `python -m brain_local_corr.cli mcp --transport streamable-http --host 0.0.0.0 --port 8901` | MCP HTTP 端点 `/mcp`，地址 `http://<host>:8901/mcp`，供 agent 接入 |

两套接口共用同一套 `CorrelationService` 内核与同一批 MySQL 缓存表，但运行在独立容器中，
内存参考池各自维护、互不共享。`.env` 中的凭据在容器启动时注入，不进入镜像。

## 快速开始（Docker，当前部署方式）

### 前置条件

- Docker 与 Docker Compose；
- 宿主机 MySQL 的 `brain_local` 库，且存在允许容器来源连入的最小权限账号（如 `brain_local@'%'`）；
  `root@localhost` 只能本机回环登录，容器无法连入；
- 项目根目录的 `.env`：

```bash
cp .env.example .env   # 填写 DB_USER / DB_PASSWORD / DB_NAME 与 BRAIN_EMAIL / BRAIN_PASSWORD
```

`.env` 中的 `DB_HOST=localhost` 仅供本机裸跑；compose 对两个服务均覆盖为 `host.docker.internal`，
并配置 `host-gateway` 让容器访问宿主机 MySQL。密码填明文即可，特殊字符由代码统一 URL 编码
（`.dockerignore` 已排除 `.env`，不会打进镜像）。

### 启动

在项目根目录执行：

```bash
docker compose -f deploy/docker-compose.yml up -d --build
```

两个服务均设置 `restart: always`。实际容器名随 compose 项目目录而定：在 `deploy/` 目录启动时项目名为 `deploy`，
对应 `deploy-brain-local-corr-1`（8900）与 `deploy-brain-local-corr-mcp-1`（8901）；在项目根目录用 `-f` 启动时项目名为 `brain-local-corr`。
两种启动方式操作的是同一份 `deploy/docker-compose.yml`。

只跑 REST 时可单独启动 `docker compose -f deploy/docker-compose.yml up -d brain-local-corr`。

### agent 接入 MCP（streamable-http）

容器常驻后，客户端直接连 `http://<host>:8901/mcp`，无需各自拉起子进程。

**Claude Code**

```bash
# 用户级（所有项目可见）
claude mcp add --transport http brain-local-corr http://localhost:8901/mcp --scope user

# 或项目级（写入 .mcp.json）
claude mcp add --transport http brain-local-corr http://localhost:8901/mcp --scope project
```

手动写入项目级 `.mcp.json`：

```json
{
  "mcpServers": {
    "brain-local-corr": {
      "type": "http",
      "url": "http://localhost:8901/mcp"
    }
  }
}
```

**Codex**（`~/.codex/config.toml`，Windows 在 `%USERPROFILE%\.codex\config.toml`）：

```toml
experimental_use_rmcp_client = true

[mcp_servers.brain-local-corr]
url = "http://localhost:8901/mcp"
```

远程部署时将 `localhost` 替换为实际宿主机地址。

### 常用启停

```bash
docker compose -f deploy/docker-compose.yml up -d --build   # 启动 / 重建
docker compose -f deploy/docker-compose.yml logs -f         # 跟随两个服务的日志
docker compose -f deploy/docker-compose.yml down            # 停止
```

## HTTP 接口

服务默认监听 `0.0.0.0:8900`（由 `.env` 中 `SERVICE_HOST` / `SERVICE_PORT` 覆盖）。所有 POST 接口的 `Content-Type` 均为 `application/json; charset=utf-8`，响应除校验失败外均为 JSON。

### 通用约定

- **基础地址**：`http://<host>:8900`（本机即 `http://localhost:8900`）。
- **错误响应**：业务错误统一为 `{"error": {"code": "<错误码>", "message": "<说明>"}}`：

  | HTTP 状态码 | `code` | 含义 |
  | --- | --- | --- |
  | 400 | `BAD_REQUEST` | 参数或业务校验失败（地区/PnL 不足、无目标 PnL、详情无效等） |
  | 409 | `CACHE_NOT_READY` | 本地缓存尚未同步或数据不完整，需先调 `/correlation/sync` |
  | 502 | `UPSTREAM_BRAIN` | 上游 BRAIN 不可用（登录失败、请求异常、5xx 等） |
  | 502 | `UPSTREAM_RATE_LIMITED` | 上游 BRAIN 限流（429），应退避后重试或走降级，不要当作硬失败 |
  | 422 | — | 请求体未通过 Pydantic 校验（字段缺失、类型错误），返回 FastAPI 默认 `detail` 列表 |

- **region**：字符串，按平台地区填写（如 `USA`、`EUR`、`CHN`）；内部统一转大写，空串会报 400。
- **相关性取值**：`[-1, 1]`，保留 4 位小数；样本不足或非有限值时对应字段为 `null`。

---

### GET `/health`

健康检查，不依赖数据库与 BRAIN 登录，用于探活。

**请求参数**：无。

**200 响应**：

```json
{"status": "ok"}
```

**示例**：

```bash
curl http://localhost:8900/health
```

---

### GET `/correlation/status`

返回当前登录账号，以及各 region 已在内存中加载的参考池状态。服务刚启动、尚未对任何 region 执行过计算时，`pools` 为空对象。

**请求参数**：无。

**200 响应**：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `account` | string \| null | 当前 BRAIN 账号 ID；尚未发起登录时为 `null` |
| `pools` | object | 按 region 分组的池状态，键为大写地区码 |
| `pools.<REGION>.alpha_count` | int | 池内个人 Alpha 数量 |
| `pools.<REGION>.reference_count` | int | 基础池 PC 参考数，不含按目标曲线筛选的本地补充参考 |
| `pools.<REGION>.source` | string | 池来源：`prodmemo_mysql`（ProdMemo 镜像优先）或 `local_correlation_cache`（回退本地整池） |

**示例**：

```bash
curl http://localhost:8900/correlation/status
```

```json
{
  "account": "123456",
  "pools": {
    "USA": {"alpha_count": 48, "reference_count": 61, "source": "prodmemo_mysql"}
  }
}
```

---

### POST `/correlation/calculate`

目标 PnL 优先使用调用方传入值，再依次尝试数据库、进程缓存和 BRAIN 实时查询。服务使用最近 4 年的曲线，按插件规则分别计算 Pool、Self 和 Prod Corr 下界。下界只用于本地预筛。服务会忽略标有 `downsampled: true` 的抽样曲线。核对插件时请省略 `pnl` 或传入同一条完整日频曲线。

默认启用 `include_local_pc`。服务保留插件镜像的 PC 参考和交易日，再用当前账号、同地区的本地实测 PC 补充下界。只取有效下界的最大值。补充曲线不改变原参考的日期对齐，也不影响 Pool 和 Self。与插件核对时可传 `include_local_pc=false`，镜像完全为空时仍沿用原本地清单兜底。

补充参考会跳过目标自身、镜像已有 PC 的 ID、同 ID 与镜像 PnL 不匹配的记录、带抽样标记的曲线，以及本地 PC 记录里多个 ID 共用的相同曲线。补充曲线在最近四年的有效交易日须与目标一致。这些检查无法证明历史 PC 全部正确，最终判定仍以平台为准。

每次计算先检查该地区的 MySQL 镜像版本。同步完成后，下一次计算会自动重载有变化的池。`status` 显示最近一次加载的状态。回源并发受限，遇到 429 后，冷却期内重复预检直接返回限流错误。

会话口径：自建长驻会话按 TTL（默认 1800 秒，`BRAIN_SESSION_TTL_SECONDS` 覆盖，0 禁用）在到期前主动重建，不依赖被动 401 触发；收到 401，或收到配额已尽 / 限流文本的 429（失效 token 掉进匿名共享桶）时，先重建会话再重试，刷新独立计数最多 3 次；账号桶仍有余量的普通 429 只退避，不重建。注入的外部会话生命周期归调用方，服务端不按 TTL 管理。

**请求体**：

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `alpha_id` | string | 是 | 目标 Alpha ID，非空 |
| `region` | string | 是 | 地区码（如 `USA`），非空，内部转大写 |
| `pnl` | object \| null | 否 | 调用方已从平台取回的 PnL（`{"records": [[date, value], ...]}`）；传入且序列有效时直接用于计算，不再回源，避免重复消耗账号配额 |
| `include_local_pc` | bool | 否 | 默认 `true`，传 `false` 关闭本地 PC 补充 |

**`pnl` 字段约定（可选，用于复用已取回的序列）**

- 结构与平台 `/alphas/{id}/recordsets/pnl` 响应体一致，只需含 `records`：

  ```json
  {"records": [["2022-01-03", 0.123], ["2022-01-04", -0.051], ["2022-01-05", 0.088]]}
  ```

  - 每条 `[date, value]`：`date` 为 `YYYY-MM-DD` 字符串（取前 10 位），`value` 为当日 PnL 数值；`null`、非有限值、非法日期的行会被跳过。
  - 至少 2 条有效记录才算有效；不足则忽略该入参，回退到本地缓存 / 进程内缓存 / 实时回源。
- 来源：可直接放 `get_alpha_pnl`、`fetch_multi_simulation_result` 取回的平台响应体（`schema` 等多余字段会被忽略）；若调用方手里是转换后的序列（returns 列表、数组等），需包装回上述 `records` 结构再传入。
- 作用域：传入 PnL 仅当次计算使用，**不写入**本地缓存表；同一批内重复预检由服务端进程内缓存复用。
- 兼容性：不传 `pnl` 或传 `null`，行为与旧版完全一致（本地池命中用本地池，缺失才回源）。

**200 响应**：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `pool` | float \| null | 与 `POWER_POOL` 同类同行的最大 Pearson 相关性；无有效样本为 `null` |
| `self` | float \| null | 与 OS 阶段或 `POWER_POOL` 同行的最大相关性；无有效样本为 `null` |
| `prod_lower_bound` | float \| null | 由已知平台 PC 参考算出的相关性下界最大值；无有效参考为 `null` |

**示例**：

```bash
curl -X POST http://localhost:8900/correlation/calculate \
  -H "Content-Type: application/json" \
  -d '{"alpha_id": "12345", "region": "USA"}'
```

传入已取回的 PnL（不回源）：

```bash
curl -X POST http://localhost:8900/correlation/calculate \
  -H "Content-Type: application/json" \
  -d '{"alpha_id": "12345", "region": "USA", "pnl": {"records": [["2022-01-03", 0.123], ["2022-01-04", -0.051]]}}'
```

```json
{"pool": 0.3125, "self": 0.4021, "prod_lower_bound": 0.1877}
```

**可能错误**：400（地区或 PnL 不足）、409（缓存未同步/不完整）、502 `UPSTREAM_BRAIN`（上游不可用）、502 `UPSTREAM_RATE_LIMITED`（上游 429 限流，应退避后重试或走降级）。

---

### POST `/correlation/references/save`

把平台实测 PC 写回 `local_correlation_cache`。下次计算其他目标时，符合条件的曲线会参与下界计算。回写不会修改插件镜像。

> 请先在同一进程对相同地区和 Alpha 调用 `/correlation/calculate`。服务保留最近 256 个计算成功的目标用于回写，找不到匹配曲线时返回 400。

**请求体**：

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `alpha_id` | string | 是 | 目标 Alpha ID，非空 |
| `region` | string | 是 | 地区码，非空 |
| `value` | float | 是 | 平台实测 PC，取值 `[-1, 1]` |

**200 响应**：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `ok` | bool | 恒为 `true` |
| `alpha_id` | string | 回写的 Alpha ID |
| `region` | string | 回写的地区 |
| `value` | float | 写入的 PC 值 |

**示例**：

```bash
curl -X POST http://localhost:8900/correlation/references/save \
  -H "Content-Type: application/json" \
  -d '{"alpha_id": "12345", "region": "USA", "value": 0.6132}'
```

```json
{"ok": true, "alpha_id": "12345", "region": "USA", "value": 0.6132}
```

**可能错误**：400（无目标 PnL 等业务校验失败）、502（上游 BRAIN 不可用）。

---

### POST `/correlation/alpha/cache`

Alpha 提交成功后，拉取平台 Alpha 详情与 PnL，写入本地相关性缓存及 ProdMemo 个人镜像。本地缓存是本写路径的权威；镜像写入失败不回滚本地缓存，原因放入 `mirror_warning`。

**请求体**：

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `alpha_id` | string | 是 | 已提交 Alpha ID，非空 |
| `prod_corr` | float \| null | 否 | 平台实测 PC；不传或无法解析时回退取详情 `metrics.prodCorrelation`；非有限值置 `null`，最终裁剪到 `[-1, 1]` |

**200 响应**：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `ok` | bool | 恒为 `true` |
| `alpha_id` | string | 缓存的 Alpha ID |
| `region` | string | 从详情解析出的地区；解析不到为空串 |
| `cached` | bool | 恒为 `true` |
| `mirror_warning` | string \| null | ProdMemo 个人镜像写入失败原因；成功为 `null` |

**示例**：

```bash
curl -X POST http://localhost:8900/correlation/alpha/cache \
  -H "Content-Type: application/json" \
  -d '{"alpha_id": "12345", "prod_corr": 0.6132}'
```

```json
{"ok": true, "alpha_id": "12345", "region": "USA", "cached": true, "mirror_warning": null}
```

**可能错误**：400（读不到有效 Alpha 详情）、502（上游 BRAIN 不可用）。

---

### POST `/correlation/sync`

分页拉取当前账号已提交 Alpha，把 Alpha 详情与 PnL 落库，并发布同步清单。存在 PnL 下载失败时不发布新清单（保留旧清单与已落库数据供下次复用），并返回错误。

**请求体**：

| 字段 | 类型 | 必填 | 默认 | 说明 |
| --- | --- | --- | --- | --- |
| `refresh` | bool | 否 | `false` | `false` 增量：只补库中缺失 PnL；`true` 全量：重新获取全部已提交 Alpha 的 PnL |

**200 响应**：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `ok` | bool | 恒为 `true` |
| `synced` | int | 本次同步的已提交 Alpha 总数 |
| `refresh` | bool | 实际使用的刷新模式 |

**示例**：

```bash
# 增量同步
curl -X POST http://localhost:8900/correlation/sync \
  -H "Content-Type: application/json" \
  -d '{"refresh": false}'

# 全量重取 PnL
curl -X POST http://localhost:8900/correlation/sync \
  -H "Content-Type: application/json" \
  -d '{"refresh": true}'
```

```json
{"ok": true, "synced": 137, "refresh": false}
```

**可能错误**：409（缓存不完整）、502（上游 BRAIN 不可用；部分 PnL 失败时汇总失败 ID 返回错误）。同步确有变更时清空内存池。未发生变更时保留缓存。

## MCP 接口（agent 工具）

同一套 `CorrelationService` 内核以 MCP server 暴露，供 agent 直接作为工具调用。当前容器以 `streamable-http` 常驻，端点为 `http://<host>:8901/mcp`；工具与 HTTP 接口一一对应，出入参与错误口径一致，不重复业务逻辑，读写同一批 MySQL 缓存表。

### 传输方式

| | streamable-http（当前 Docker 部署） | stdio（本机开发调试可选） |
| --- | --- | --- |
| 进程形态 | 容器常驻，客户端连 URL | 客户端拉起子进程，用完即退 |
| 适用 | 多客户端共享、容器 / 远程部署 | 本机单个 agent 调用、开发调试 |
| 配置 | `url` | `command` / `args` / `cwd` / `env` |
| 内存池 | 常驻实例，池在进程内复用 | 每次拉起都是全新实例 |

传输方式与连接参数取 `.env`：`MCP_TRANSPORT`（`stdio` / `sse` / `streamable-http`，默认 `stdio`）、`MCP_HOST`、`MCP_PORT`、`MCP_STREAMABLE_HTTP_PATH`、`MCP_SSE_PATH`；命令行参数优先于环境变量。容器通过 compose `command` 显式指定 `--transport streamable-http --host 0.0.0.0 --port 8901`，因此不受 `.env` 中 `MCP_TRANSPORT=stdio` 影响。`sse` 为旧版 HTTP 传输，保留兼容；新接入优先用 `streamable-http`。

可选的本地 stdio 配置（仅在本机裸跑、不经 Docker 时使用，工作目录需为项目根目录以读取 `.env` 与 `src`）：

```json
{
  "mcpServers": {
    "brain-local-corr": {
      "command": "C:\\Users\\Administrator\\miniconda3\\envs\\brain-local-corr\\python.exe",
      "args": ["-m", "brain_local_corr.cli", "mcp"],
      "cwd": "D:\\code\\ai_mcp\\brain-local-corr",
      "env": { "PYTHONPATH": "src" }
    }
  }
}
```

也可用 `conda run -n brain-local-corr python -m brain_local_corr.cli mcp` 作为启动命令；凭据仍走项目根目录的 `.env`，不在配置里明文填写。

### 工具清单

| 工具名 | 对应 HTTP 接口 | 用途 |
| --- | --- | --- |
| `calculate_correlation` | `POST /correlation/calculate` | 计算目标 Alpha 的 Pool / Self 相关性与 PC 参考下界 |
| `correlation_status` | `GET /correlation/status` | 查询账号与各 region 内存参考池状态 |
| `save_reference_pc` | `POST /correlation/references/save` | 回写平台实测 PC 到本地缓存 |
| `cache_submitted_alpha` | `POST /correlation/alpha/cache` | 提交成功后回写 Alpha / PnL 缓存 |
| `sync_local_cache` | `POST /correlation/sync` | 全量 / 增量同步本地缓存 |

### 工具参数与返回

**`calculate_correlation(alpha_id, region, pnl=None, include_local_pc=True)`**

| 参数 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `alpha_id` | string | 是 | 目标 Alpha ID，非空 |
| `region` | string | 是 | 地区码（如 `USA`），非空，内部转大写 |
| `pnl` | object \| null | 否 | 调用方已取回的 PnL（`{"records": [[date, value], ...]}`）；传入且序列有效时不再回源。字段格式、有效判定与作用域同 [`/correlation/calculate` 的 `pnl` 约定](#post-correlationcalculate) |
| `include_local_pc` | bool | 否 | 默认 `true`，传 `false` 可对照插件镜像的 PC 下界 |

返回 `{"pool", "self", "prod_lower_bound"}`：各项为 `[-1, 1]` 的相关性（保留 4 位小数），无有效样本时为 `null`。字段含义同 `/correlation/calculate`。

**`correlation_status()`**

无参数。返回 `{"account", "pools"}`，结构同 `/correlation/status`。

**`save_reference_pc(alpha_id, region, value)`**

| 参数 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `alpha_id` | string | 是 | 目标 Alpha ID，非空 |
| `region` | string | 是 | 地区码，非空 |
| `value` | float | 是 | 平台实测 PC，取值 `[-1, 1]` |

同一进程最近计算的 256 个目标中必须有该地区、该 ID 的 PnL。返回 `{"ok", "alpha_id", "region", "value"}`。

**`cache_submitted_alpha(alpha_id, prod_corr=None)`**

| 参数 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `alpha_id` | string | 是 | 已提交 Alpha ID，非空 |
| `prod_corr` | float \| null | 否 | 平台实测 PC；缺省回退取详情 `metrics.prodCorrelation`，非有限值置 `null`，裁剪到 `[-1, 1]` |

返回 `{"ok", "alpha_id", "region", "cached", "mirror_warning"}`；镜像写入失败不回滚本地缓存，原因放在 `mirror_warning`。

**`sync_local_cache(refresh=False)`**

| 参数 | 类型 | 必填 | 默认 | 说明 |
| --- | --- | --- | --- | --- |
| `refresh` | bool | 否 | `false` | `false` 增量补缺失 PnL；`true` 全量重取全部已提交 Alpha 的 PnL |

返回 `{"ok", "synced", "refresh"}`。

### 错误口径

工具失败时不抛异常，统一返回：

```json
{"error": {"code": "BAD_REQUEST | CACHE_NOT_READY | UPSTREAM_BRAIN | UPSTREAM_RATE_LIMITED", "message": "说明"}}
```

`code` 与 HTTP 层一致：`BAD_REQUEST` 参数/业务校验失败，`CACHE_NOT_READY` 缓存尚未同步或不完整，`UPSTREAM_BRAIN` 上游 BRAIN 不可用，`UPSTREAM_RATE_LIMITED` 上游 429 限流（退避后重试或降级）。MCP 不以 HTTP 状态码表达，仅用上述错误码字符串区分。

> 每个进程内持有一份内核实例，内存池按 region 缓存，生命周期随进程结束。HTTP 容器（8900）与 MCP 容器（8901）是两个独立进程，各自从 MySQL 缓存加载池，不共享内存池；因此 `save_reference_pc` 依赖的「同一进程最近计算目标」以及 `/correlation/status` 的池状态，均只对调用所在的那一个容器有效。

## 本地裸跑（开发调试）

不作为生产运行方式；如需脱离 Docker 直接调试，使用 conda 环境 `brain-local-corr`（Python 3.12）：

```bash
conda activate brain-local-corr
cp .env.example .env   # 本机裸跑时 DB_HOST=localhost，填写 MySQL 与 BRAIN 凭据
pip install -r requirements.txt
```

### 命令行入口

```bash
# 启动常驻 HTTP 服务（子命令缺省时即 serve，监听 0.0.0.0:8900）
python -m brain_local_corr.cli serve

# 直接执行一次缓存同步后退出
python -m brain_local_corr.cli sync            # 增量：只补库中缺失的 PnL
python -m brain_local_corr.cli sync --refresh   # 全量：重新拉取全部已提交 Alpha 的 PnL

# 以 MCP 服务暴露工具（默认 stdio，供 agent 子进程拉起）
python -m brain_local_corr.cli mcp
python -m brain_local_corr.cli mcp --transport streamable-http --port 8901
```

| 子命令 | 参数 | 说明 |
| --- | --- | --- |
| `serve` | 无 | 启动 FastAPI + uvicorn 常驻服务，地址/端口取 `.env` 的 `SERVICE_HOST` / `SERVICE_PORT` |
| `sync` | `--refresh`（可选标志） | 一次性同步本地缓存；不带标志为增量，带标志为全量重取 PnL；失败时退出码为 1 |
| `mcp` | `--transport` / `--host` / `--port` / `--path`（均可选） | 启动 MCP 服务；传输方式取 `MCP_TRANSPORT`（默认 `stdio`），HTTP 传输的地址/端口/路径取 `MCP_HOST` / `MCP_PORT` / `MCP_STREAMABLE_HTTP_PATH` |

### Python 内核

不经过 HTTP，可在其他 Python 项目中直接 import 内核（出入参均为普通 dict / 数据结构，不绑定 Web 框架）：

```python
from brain_local_corr import load_config, CorrelationService

service = CorrelationService(load_config())
try:
    result = service.calculate(alpha_id, region)   # -> {"pool", "self", "prod_lower_bound"}
finally:
    service.close()
```

`CorrelationService` 主要方法：

| 方法 | 签名 | 说明 |
| --- | --- | --- |
| `calculate` | `calculate(alpha_id, region, pnl=None, *, include_local_pc=True)` | 计算本地相关性，返回 `{"pool", "self", "prod_lower_bound"}`，含义同 `/correlation/calculate` |
| `status` | `status() -> dict` | 返回账号与各 region 内存池状态，结构同 `/correlation/status` |
| `save_pc` | `save_pc(alpha_id: str, region: str, value: float) -> None` | 回写平台实测 PC；需先调用过 `calculate` |
| `cache_submitted` | `cache_submitted(alpha_id: str, prod_corr: float \| None = None) -> dict` | 提交成功后回写 Alpha/PnL 缓存，返回 `{"ok", "alpha_id", "region", "cached", "mirror_warning"}` |
| `sync` | `sync(refresh: bool = False) -> dict` | 全量/增量同步，返回 `{"ok", "synced", "refresh"}` |
| `close` | `close() -> None` | 释放数据库连接，进程退出前调用 |

## 运维与验证

以下命令均在项目根目录执行（compose 文件位于 `deploy/docker-compose.yml`）。

**1. 容器状态**

```bash
docker compose -f deploy/docker-compose.yml ps
```

`brain-local-corr`（8900）与 `brain-local-corr-mcp`（8901）两行 `STATUS` 均为 `Up`；若为 `Exited` / `Restarting`，看日志定位。

**2. HTTP 健康检查**（最直接的程序存活验证）

```bash
curl http://localhost:8900/health
```

返回 `{"status":"ok"}` 即 FastAPI + uvicorn 已启动。PowerShell 也可用：

```powershell
Invoke-WebRequest http://localhost:8900/health -UseBasicParsing
```

**3. MCP 端点探活**（验证 streamable-http 已就绪）

```bash
curl -i -X POST http://localhost:8901/mcp \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"probe","version":"1.0"}}}'
```

返回 `200 OK`，`content-type: text/event-stream`，响应体 `serverInfo.name` 为 `brain-local-corr`。

**4. 启动日志**（两个服务分别查看）

```bash
docker compose -f deploy/docker-compose.yml logs --tail 30 brain-local-corr
docker compose -f deploy/docker-compose.yml logs --tail 30 brain-local-corr-mcp
```

HTTP 正常应看到 `Application startup complete.` 与 `Uvicorn running on http://0.0.0.0:8900`；
MCP 正常应看到 `[mcp]` 请求日志与 `POST /mcp HTTP/1.1" 200 OK`。

**5. 端口监听**

```powershell
Get-NetTCPConnection -LocalPort 8900,8901 -State Listen
```

能看到 `8900` 与 `8901` 均处于 Listen 即端口已暴露。

**6. 路由清单**

```bash
curl http://localhost:8900/openapi.json
```

`paths` 中应包含 `/health`、`/correlation/status`、`/correlation/calculate`、`/correlation/references/save`、`/correlation/alpha/cache`、`/correlation/sync`。

**7. 数据库连通**（容器内执行）

```bash
docker compose -f deploy/docker-compose.yml exec brain-local-corr python -c "from brain_local_corr.config import load_config; from brain_local_corr.repository import Repository; from sqlalchemy import text; r=Repository(load_config().db); c=r.engine.connect(); print(c.execute(text('SELECT 1')).scalar()); r.close()"
```

输出 `1` 即容器到宿主机 MySQL 连通正常；MCP 容器可用同样命令把服务名换成 `brain-local-corr-mcp`。

**8. 业务状态**

```bash
curl http://localhost:8900/correlation/status
```

判断优先级：`ps` 两个服务均为 `Up` → `/health` 返回 ok → MCP `initialize` 返回 200 → 日志出现 `startup complete`，四条满足即双服务正常启动。

日志中以下提示可忽略：

- `No supported WebSocket library detected`：纯 HTTP 服务，不需要 WebSocket；
- `GET / 404 Not Found`：根路径无根页面（不带 GUI），属正常；
- MCP 容器偶发的 `WebSocket / 403`：客户端探测根路径 WebSocket，非业务请求；
- slim 镜像不含 `ps` 命令，容器内查进程会报找不到，不代表进程异常。

## 边界

- 数据源只有 MySQL：`local_correlation_cache`、`prodmemo_mysql_cache`；
- 采用 `prodmemo_mysql_cache` 的个人及共享镜像。只按当前账号、当前地区的已提交 Alpha 计算 Pool 和 Self。共享参考只参与 PC 下界。缺少已提交个人镜像时才补入本地已提交候选。下界默认另用本地 PC 补充。镜像完全为空时使用本地清单。
- 不读、不写 `alpha_results` 等业务表；不引入本地快照 / pickle / pkl 文件；
- 单账号；HTTP 与 MCP 端点均不鉴权，当前通过 Docker 暴露宿主机 `8900` / `8901` 端口，仅应在可信内网使用；
- 每个地区分别检查镜像行数、最大 ID、来源哈希和 PC。桥接更新 `source_hash` 时，即使条数没变也能触发重新加载。没有哈希的旧记录按内容检查。本地补充参考独立检查更新时间、清单和 PC，刷新时无需重载共享镜像。同步确有变更时清空内存池，空跑保留缓存。
- HTTP 与 MCP 两套接口共用同一内核与两张缓存表，行为口径一致；不同容器/进程之间不共享内存池，各自从 MySQL 缓存加载；
- 历史缺失 PC 由独立脚本 `scripts/sync_history_pc.py` 回填，不在服务调用链路内；
- 会话：服务端自登录会话受 TTL 管理并在 401 / 会话失效类 429 时自动重建；上游原始状态码、限流余量与响应体摘要会写入日志与异常 message，避免只留下一个笼统的 502。
