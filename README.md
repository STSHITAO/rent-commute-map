# 住哪划算 · Rent Commute Map

**在预算和通勤上限内，为一个人或两个人寻找合适的居住小区。**

后端把小区挂牌租金、步行接驳、地铁换乘和票价放在一起计算。给定工作地后，分别返回月租最低、通勤最短、双方通勤最均衡和综合月成本最低的方案。双城 Demo 覆盖南京、上海，支持整租与合租单间。

[接口和数据准备](docs/CITY_DEMO.md) · [覆盖与留出验证](docs/PROGRESS.md) · [产品需求](docs/PRD.md) · [技术设计](docs/TECH_SPEC.md)

## 快速验证

在仓库根目录使用 Python 3.11+ 的独立环境。以下测试使用离线夹具，不需要房源库、地图文件或 Docker。

```bash
python -m pip install -r backend/requirements-demo.txt
python -m pytest -q backend/tests
```

查看小程序接口契约，无需启动服务或读取租金数据。

```bash
python -c "from backend.app.demo import app; print(*app.openapi()['paths'], sep='\n')"
```

## 运行双城 Demo

真实数据与源码分开管理。先按[准备数据](docs/CITY_DEMO.md#准备数据)构建本机聚合、地铁和步行图，然后启动本地服务。

```bash
python -m uvicorn backend.app.demo:app --host 127.0.0.1 --port 8765 --no-access-log
```

打开 [交互式文档](http://127.0.0.1:8765/docs)。用 `GET /api/v1/places/search` 搜索工作地，再调用 `POST /api/v1/optimize`。省略 `layout` 即不限户型。整租与合租分开查，原始挂牌中位数与用于排序的估价分别返回。没有本地挂牌的小区只在显式选择 `area_only` 时返回。

## 代码导航

| 目录 | 职责 |
|---|---|
| [backend/app](backend/app) | FastAPI 入口、地点搜索、路线详情与接口模型 |
| [backend/app/engine](backend/app/engine) | 地铁路线、通勤成本、全量选址与非支配方案 |
| [backend/collection](backend/collection) | 列表解析、字段标准化、小区身份匹配、去重与租金估计 |
| [backend/scripts](backend/scripts) | 本地采集、离线构图、数据构建与验证命令 |
| [backend/tests](backend/tests) | 离线回归、接口契约和独立穷举对照 |
| [config](config) | 城市、来源登记、采集范围和交通参数 |

## 数据边界

- 本仓库包含代码、配置、输入模板和测试夹具。原始挂牌、SQLite 数据库、地图提取文件、浏览器状态和本地依赖不随代码分发。
- 双城 Demo 提供挂牌价格参考，通勤时间和票价为模型估计。正式入口 `backend.app.main:app` 只读取通过独立验收的发布版本。
- 采集前应核对[来源登记](config/data_sources.yaml)和使用条件。仅处理获准的列表结构字段。地图数据来源为 © [OpenStreetMap contributors](https://www.openstreetmap.org/copyright)，遵循 ODbL 1.0。
