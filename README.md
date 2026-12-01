# 两线加权良率对比演示（Flask + SQLite + Docker Compose）

两条封装产线产品组合不同，本系统用**指定基准月两线各型号合计检验数作为同一组型号权重**，
逐月对比两线加权良率，并保留每次发布的不可变结果版本。

## 业务规则

1. **基准权重**：型号 `m` 的权重 = 基准月 A、B 两线该型号检验数之和
   `w_m = inspected_A,m + inspected_B,m`。
2. **入选条件（比较月份 t）**：型号同时满足
   - 基准权重 `w_m > 0`；
   - 当月两条产线都有该型号的检验（报送存在且检验数 > 0）。
3. **同一组归一化权重**：对入选型号 `p_m = w_m / Σ w_j`，两线完全共用；
   线加权良率 `= Σ p_m × (合格数 / 检验数)`。
4. **覆盖率**：入选型号基准权重之和 / 全部基准权重之和；
   入选型号为空（零覆盖）时明确标记「无法比较」，两线良率为空。
5. **批量更正 + 发布原子化**：一次发布在单个 SQLite 事务内完成
   报数 upsert（按 产线+月份+型号 覆盖）→ 全量重算 → 版本指针切换；
   任一步失败整体回滚，沿用原数据与原结果。
6. **基准月换报传播**：基准月报数更正后重新发布，所有月份均按新权重重算。
7. **查询读已发布结果**：查询接口只读结果表，不做即时计算；重算事务提交前，
   读者始终读到上一版结果（WAL + 原子指针切换）。

## 目录结构

```
app/
  __init__.py        Flask 工厂、页面与 JSON API
  db.py              SQLite 连接、WAL 配置、schema、写事务封装
  services.py        校验、加权良率计算、原子发布、已发布结果查询
  cli.py             init-db / seed-demo / publish 命令与演示数据
  templates/         结果总览、月度明细、报数/发布页面
  static/style.css
tests/test_service.py  21 个端到端测试
Dockerfile, docker-compose.yml, entrypoint.sh
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 打开 http://localhost:8000
```

- 首次启动自动建表并写入演示数据（基准月 2026-01，含零覆盖月份 2026-04）。
- SQLite 文件位于命名卷 `yield-data`（容器内 `/data/yields.db`），重建容器数据不丢。
- 重复启动不会重复播种（检测到已有版本即跳过）。

## 本地运行（无 Docker 时）

```bash
python3 -m venv --without-pip .venv        # 若 ensurepip 可用可省略 --without-pip
.venv/bin/pip install -r requirements.txt
export YIELD_DB_PATH=./data/yields.db
.venv/bin/python -m app.cli init-db
.venv/bin/python -m app.cli seed-demo
.venv/bin/flask --app app run --port 8000
# 生产方式：.venv/bin/gunicorn --bind 0.0.0.0:8000 'app:create_app()'
```

## 网页操作

- `/`：各月两线加权良率、覆盖率、可比较/无法比较标记、版本历史。
- `/months/<YYYY-MM>`：型号级明细，含基准权重、归一化权重、各线检验/合格数与排除原因。
- `/reports`：原始报数浏览 + JSON 批量更正表单（可同时变更基准月）。

## JSON API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/health` | 健康检查 |
| GET | `/api/baseline` | 当前基准月与生效版本 |
| GET | `/api/results?version_id=` | 当前/指定版本的各月已发布结果 |
| GET | `/api/results/<month>?version_id=` | 单月明细（含型号排除原因） |
| GET | `/api/versions` | 版本历史 |
| GET | `/api/reports?month=` | 原始报数 |
| POST | `/api/publish` | 批量更正并发布（事务） |

发布请求体：

```json
{
  "baseline_month": "2026-01",
  "note": "更正说明（可选）",
  "records": [
    {"line_code": "A", "month": "2026-03", "model": "M3",
     "inspected": 100, "qualified": 95}
  ]
}
```

校验失败返回 `400` 与 `{"rolled_back": true, "current_version_id": N}`，原数据与结果不变。

## 测试

```bash
.venv/bin/pytest -q
```

覆盖：权重定义、归一化权重两线一致、手算加权良率、部分/零覆盖、零检验数与零权重排除、
upsert 批量更正、失败整体回滚、基准月换报向全部月份传播、版本切换与重算期间读旧版、
API/表单/404。
