# 值班告警抑制台

值班员在网页上上报服务故障/恢复，系统按服务依赖表抑制级联告警：服务故障时沿依赖链查找仍在故障的上游，有则暂缓通知，无则立即通知；上游恢复后为仍故障且已无故障上游的服务补发通知。支持整份依赖表的"提交校验 → 待确认 → 确认启用"两阶段换表。

## 快速开始

### Docker Compose（推荐）

```bash
docker compose up --build
```

打开 http://localhost:8000

### 本地运行

```bash
pip install -r requirements.txt
python run.py          # 或 gunicorn -b 0.0.0.0:8000 --workers 1 --threads 8 run:app
```

> 状态保存在进程内存中，必须以**单 worker** 运行（可多线程）。

### 运行测试

```bash
pip install pytest
python -m pytest tests/ -q
```

## 功能规则

| 场景 | 行为 |
| --- | --- |
| 服务故障，无故障上游 | 立即通知，进入网页收件箱 |
| 服务故障，存在故障上游（含传递上游） | 暂缓通知（抑制） |
| 上游恢复 | 为所有仍故障且已无故障上游的服务补发通知 |
| 同一服务一次故障 episode | 最多通知一次；恢复后再次故障可重新通知 |
| 提交依赖表 | 先校验（格式、有环则拒绝），通过后进入"待确认" |
| 校验 / 待确认期间 | 告警继续按**原表**处理 |
| 确认换表 | 按**整份新表 + 当时故障状态**计算补发，原子切换 |
| 换表失败（如确认时发现环） | 沿用原表，本次换表不留下任何通知 |

## 依赖表格式

行格式（`A -> B` 表示 A 依赖 B，即 B 是 A 的上游）：

```
web -> db
web -> cache
db -> disk
standalone        # 单独一行：无依赖服务
# 井号开头为注释
```

或 JSON：`{"dependencies": {"web": ["db"]}}`、`{"edges": [["web", "db"]]}`、`{"web": ["db"]}` 均可。

## HTTP API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 网页控制台 |
| GET | `/api/state` | 状态快照（服务/两表/收件箱） |
| POST | `/api/fault` | 上报故障 `{"service": "web"}` |
| POST | `/api/recovery` | 上报恢复 `{"service": "web"}` |
| POST | `/api/table/submit` | 提交并校验依赖表 `{"text": "..."}` |
| POST | `/api/table/confirm` | 确认启用待确认的表 |
| POST | `/api/table/discard` | 放弃待确认的表 |
| POST | `/api/inbox/clear` | 清空收件箱 |
| POST | `/api/reset` | 重置全部状态 |

## 项目结构

```
app/
  alert_core.py   # 核心告警逻辑（纯 Python，与框架解耦）
  routes.py       # Flask 路由
  templates/index.html
run.py            # 入口，暴露 gunicorn 需要的 app
tests/            # pytest 测试（23 个用例）
Dockerfile / docker-compose.yml
```
