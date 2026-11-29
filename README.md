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

```bash
# 启动 HTTP 服务（默认 0.0.0.0:8900）
python -m brain_local_corr.cli serve

# 或直接执行一次缓存同步
python -m brain_local_corr.cli sync [--refresh]
```

也可在其他 Python 项目中直接 import 内核：

```python
from brain_local_corr import load_config, CorrelationService

service = CorrelationService(load_config())
service.calculate(alpha_id, region)
```

## HTTP 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| GET | `/correlation/status` | 账号与各地区池状态 |
| POST | `/correlation/calculate` | 计算 `{pool, self, prod_lower_bound}` |
| POST | `/correlation/references/save` | 回写已知平台 PC |
| POST | `/correlation/alpha/cache` | 提交成功后回写 Alpha/PnL 缓存 |
| POST | `/correlation/sync` | 全量/增量同步本地缓存 |

错误统一为 `{"error": {"code", "message"}}`：400 参数错误 / 409 缓存未同步 / 502 上游 BRAIN 不可用。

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
- 不读、不写 `alpha_results` 等业务表；不引入本地快照 / pickle / pkl 文件；
- 单账号；本期不鉴权，仅分发代码/镜像，不暴露本机服务入口；
- 历史缺失 PC 由独立脚本 `scripts/sync_history_pc.py` 回填，不在服务调用链路内。
