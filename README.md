# brain-local-corr

WorldQuant BRAIN 本地相关性独立服务：可复用内核包 + 常驻 HTTP API。
从旧项目「全部获取工具」剥离，代码完全独立，只读写本能力依赖的两张 MySQL 缓存表，
不关联业务结果表，不带 GUI。

## 环境

- conda 环境：`brain-local-corr`（Python 3.12）
- 依赖：`requirements.txt`

```bash
conda activate brain-local-corr
cp .env.example .env   # 填写 MySQL 与 BRAIN 凭据
pip install -r requirements.txt
```

## 运行

### 命令行入口

```bash
# 启动常驻 HTTP 服务（子命令缺省时即 serve，监听 0.0.0.0:8900）
python -m brain_local_corr.cli serve

# 直接执行一次缓存同步后退出
python -m brain_local_corr.cli sync            # 增量：只补库中缺失的 PnL
python -m brain_local_corr.cli sync --refresh   # 全量：重新拉取全部已提交 Alpha 的 PnL
```

| 子命令 | 参数 | 说明 |
| --- | --- | --- |
| `serve` | 无 | 启动 FastAPI + uvicorn 常驻服务，地址/端口取 `.env` 的 `SERVICE_HOST` / `SERVICE_PORT` |
| `sync` | `--refresh`（可选标志） | 一次性同步本地缓存；不带标志为增量，带标志为全量重取 PnL；失败时退出码为 1 |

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
| `calculate` | `calculate(alpha_id: str, region: str) -> dict` | 计算本地相关性，返回 `{"pool", "self", "prod_lower_bound"}`，含义同 `/correlation/calculate` |
| `status` | `status() -> dict` | 返回账号与各 region 内存池状态，结构同 `/correlation/status` |
| `save_pc` | `save_pc(alpha_id: str, region: str, value: float) -> None` | 回写平台实测 PC；需先调用过 `calculate` |
| `cache_submitted` | `cache_submitted(alpha_id: str, prod_corr: float | None = None) -> dict` | 提交成功后回写 Alpha/PnL 缓存，返回 `{"ok", "alpha_id", "region", "cached", "mirror_warning"}` |
| `sync` | `sync(refresh: bool = False) -> dict` | 全量/增量同步，返回 `{"ok", "synced", "refresh"}` |
| `close` | `close() -> None` | 释放数据库连接，进程退出前调用 |

## HTTP 接口

服务默认监听 `0.0.0.0:8900`（由 `.env` 中 `SERVICE_HOST` / `SERVICE_PORT` 覆盖）。所有 POST 接口的 `Content-Type` 均为 `application/json; charset=utf-8`，响应除校验失败外均为 JSON。

### 通用约定

- **基础地址**：`http://<host>:8900`（本机裸跑即 `http://localhost:8900`）。
- **错误响应**：业务错误统一为 `{"error": {"code": "<错误码>", "message": "<说明>"}}`：

  | HTTP 状态码 | `code` | 含义 |
  | --- | --- | --- |
  | 400 | `BAD_REQUEST` | 参数或业务校验失败（地区/PnL 不足、无目标 PnL、详情无效等） |
  | 409 | `CACHE_NOT_READY` | 本地缓存尚未同步或数据不完整，需先调 `/correlation/sync` |
  | 502 | `UPSTREAM_BRAIN` | 上游 BRAIN 不可用（登录失败、请求异常等） |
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
| `pools.<REGION>.reference_count` | int | 池内 PC 参考条目数量（个人镜像 + 全局共享 + 本地缓存个人 PC） |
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

计算目标 Alpha 与参考池的本地相关性。目标 PnL 优先取本地缓存，缺失时实时从 BRAIN 拉取；4 年时间窗，Pool / Self 分组，下界按已知平台 PC 参考推算。

**请求体**：

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `alpha_id` | string | 是 | 目标 Alpha ID，非空 |
| `region` | string | 是 | 地区码（如 `USA`），非空，内部转大写 |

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

```json
{"pool": 0.3125, "self": 0.4021, "prod_lower_bound": 0.1877}
```

**可能错误**：400（地区或 PnL 不足）、409（缓存未同步/不完整）、502（上游 BRAIN 不可用）。

---

### POST `/correlation/references/save`

把平台实测的 PC（prod correlation）回写到 `local_correlation_cache`，并追加进当前内存参考池，供后续下界计算复用。

> 前置条件：必须先对该 Alpha 调用过 `/correlation/calculate`，服务内存中保留了目标 PnL；否则返回 400「尚无目标 Alpha 的 PnL，无法回写 PC」。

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

**可能错误**：409（缓存不完整）、502（上游 BRAIN 不可用；部分 PnL 失败时汇总失败 ID 返回错误）。同步成功后服务会清空内存池，下次计算按新库数据重新加载。

## 部署

```bash
docker compose -f deploy/docker-compose.yml up -d --build
```

- 容器内通过 `host.docker.internal` 访问宿主机 MySQL（compose 已覆盖 `DB_HOST`，`.env` 里的 `localhost` 仅用于本机裸跑）；
- MySQL 需有一个允许容器来源连入的账号（如 `brain_local@'%'`），仅授权 `brain_local` 库；`root@localhost` 只能本机回环登录，容器无法连入；
- 凭据走 `.env`，不进代码包；密码填明文，特殊字符由代码统一编码。

## 运维与验证

以下命令均在项目根目录执行（compose 文件位于 `deploy/docker-compose.yml`）。

**1. 容器状态**

```powershell
docker compose -f deploy/docker-compose.yml ps
```

`STATUS` 列为 `Up` 表示进程在跑；若为 `Exited` / `Restarting`，看日志定位。

**2. 健康检查**（最直接的程序存活验证）

```bash
curl http://localhost:8900/health
```

返回 `{"status":"ok"}` 即 FastAPI + uvicorn 已启动。PowerShell 也可用：

```powershell
Invoke-WebRequest http://localhost:8900/health -UseBasicParsing
```

**3. 启动日志**

```powershell
docker compose -f deploy/docker-compose.yml logs --tail 30
```

正常应看到 `Application startup complete.` 与 `Uvicorn running on http://0.0.0.0:8900`。

**4. 端口监听**

```powershell
Get-NetTCPConnection -LocalPort 8900 -State Listen
```

能看到 `8900` 处于 Listen 即端口已暴露。

**5. 路由清单**

```bash
curl http://localhost:8900/openapi.json
```

`paths` 中应包含 `/health`、`/correlation/status`、`/correlation/calculate`、`/correlation/references/save`、`/correlation/alpha/cache`、`/correlation/sync`。

**6. 数据库连通**（容器内执行）

```powershell
docker compose -f deploy/docker-compose.yml exec brain-local-corr python -c "from brain_local_corr.config import load_config; from brain_local_corr.repository import Repository; from sqlalchemy import text; r=Repository(load_config().db); c=r.engine.connect(); print(c.execute(text('SELECT 1')).scalar()); r.close()"
```

输出 `1` 即容器到宿主机 MySQL 连通正常。

**7. 业务状态**

```bash
curl http://localhost:8900/correlation/status
```

**常用启停**

```bash
docker compose -f deploy/docker-compose.yml up -d --build   # 启动 / 重建
docker compose -f deploy/docker-compose.yml logs -f         # 跟随日志
docker compose -f deploy/docker-compose.yml down             # 停止
```

判断优先级：`ps` 为 `Up` → `/health` 返回 ok → 日志出现 `startup complete`，三条满足即服务正常启动。

日志中以下提示可忽略：

- `No supported WebSocket library detected`：纯 HTTP 服务，不需要 WebSocket；
- `GET / 404 Not Found`：根路径无根页面（不带 GUI），属正常；
- slim 镜像不含 `ps` 命令，容器内查进程会报找不到，不代表进程异常。

## 边界

- 数据源只有 MySQL：`local_correlation_cache`、`prodmemo_mysql_cache`；
- 参考池由两路合并：`prodmemo_mysql_cache`（个人镜像 + 全局共享参考）**加上** `local_correlation_cache` 里已知的个人平台 PC——提交链路把平台实测 PC 回写到后者，只读前者会让参考池变小、下界被系统性低估；
- 不读、不写 `alpha_results` 等业务表；不引入本地快照 / pickle / pkl 文件；
- 单账号；本期不鉴权，仅分发代码/镜像，不暴露本机服务入口；
- 服务在内存里按 region 缓存池：`/correlation/sync` 成功后会自动清空内存池、下次计算按新库重载；但 `/correlation/alpha/cache`、`/correlation/references/save` 的写库结果不会刷新其他已加载 region 的内存池，库被外部脚本改动或多副本部署时，需重启容器使各实例重新加载；
- 历史缺失 PC 由独立脚本 `scripts/sync_history_pc.py` 回填，不在服务调用链路内。
