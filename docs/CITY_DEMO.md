# 住哪划算 · 南京和上海后端联调

本机服务使用 [交互式接口](http://127.0.0.1:8765/docs) 和 [OpenAPI](http://127.0.0.1:8765/openapi.json)。仅供本地开发，未挂到生产服务。HTTP 回环地址适用于本电脑。手机上的 127.0.0.1 指向手机本身，真机接入还需要独立部署可访问的服务地址。客户端请将 API 根地址作为配置项。

[后端入口](../backend/app/demo.py) · [接口模型](../backend/app/schemas/demo.py) · [双城配置](../config/city_demo.json) · [验证结果](PROGRESS.md)

## 准备数据

从仓库根目录运行。使用安装了 [Demo 依赖](../backend/requirements-demo.txt) 的独立 Python 环境。仓库没有分发真实数据库、平台页面、地图提取文件或浏览器数据。只检查接口和离线测试时可跳过本节，见[快速验证](../README.md#快速验证)。

1. **构建交通数据。** 准备合法取得的 OSM PBF 文件。核对 [城市配置](../config/city_demo.json) 的 `extracts`、每个城市的 `poi_extract` 和 [采集计划](../config/collection/citywide.yaml) 的 `pbf` 与本机路径一致。当前交通图同时引用江苏、上海和安徽提取文件。构图产物在 `data/local/wp4b/demo/`。

```bash
python -m backend.scripts.build_city_demo
python -m backend.scripts.measure_demo_tracks
python -m backend.scripts.build_demo_walk
python -m backend.scripts.build_demo_entrances
python -m backend.scripts.build_wide_catalog --osm-only
```

2. **准备租金数据。** 已有本地聚合时可直接启动。新批次使用独立的 `run` 名称，核对[登记来源](../config/data_sources.yaml)的访问和使用条件。下方第一条命令访问已登记的公开列表，复用同一批次已完成页面。后两条只读本机采集结果和住宅区目录，输出到 [Demo 配置](../config/city_demo.json) 中的 `rents_dir`。如需保留原聚合，后两条都加 `--preview`，结果进入城市的 `preview/` 子目录，服务仍使用原版本。

```bash
python -m backend.scripts.catchment_collect --plan config/collection/citywide.yaml --run local-sample
python -m backend.scripts.wide_observations --run local-sample --current-only --osm-only
python -m backend.scripts.wide_prices
```

`--current-only` 跳过过往 SQLite 快照，`--osm-only` 不要求历史地理目录或人工别名。复算[历史验证](PROGRESS.md)需同时具备原始列表缓存、`previous` 指定的同一季度 14 天内快照和对应的坐标目录。仅在这些本机输入齐备时省略对应选项。动态网页和不同批次的结果会有差异。

| 每个城市的输出 | 用途 |
|---|---|
| `research.db`、`collection.json` | 挂牌历史、去重、复核原因、坐标证据和采集量 |
| `combined-rents.csv` | 有挂牌小区的分户型价格与样本数 |
| `area-rents.csv` | 无样本住宅区的邻近租金参考 |
| `holdout.csv`、`validation.json` | 小区级留出结果与误差汇总 |

## 启动与检查

```bash
python -m uvicorn backend.app.demo:app --host 127.0.0.1 --port 8765 --no-access-log
```

`GET /health` 应返回 `ready=true`、`production_ready=false` 和本次加载的 `release_id`。所有接口返回 `X-Data-Tier: local-demo` 与 `Cache-Control: private, no-store`。搜索与选址不保存用户输入。文件里的示例只使用公开地点。正式入口 `backend.app.main:app` 的发布和服务范围控制保持原样。

## 快速验证双人选址

另开 PowerShell，在仓库根目录运行。示例直接查询工作地点，使用相同的数据版本调用推荐和路线接口。

```powershell
$api = 'http://127.0.0.1:8765/api/v1'
$catalog = Invoke-RestMethod -Uri "$api/cities"
$works = foreach ($item in @(@{id='A'; name='新街口'}, @{id='B'; name='元通'})) {
  $q = [Uri]::EscapeDataString($item.name)
  $places = Invoke-RestMethod -Uri "$api/places/search?city=nanjing&q=$q&release_id=$($catalog.release_id)"
  if (!$places.items) { throw '未找到工作地点' }
  $p = $places.items[0]
  @{ workplace_id=$item.id; name=$p.name; lat=$p.point.lat; lng=$p.point.lng
     coord_type='wgs84'; max_commute_minutes=45; time_value_yuan_per_hour=30 }
}
$body = @{
  city='nanjing'; mode_type='couple'; commute_mode='metro'; workplaces=@($works)
  max_monthly_rent=3500; max_home_walk_minutes=15; max_total_commute_minutes=75
  release_id=$catalog.release_id
}
$json = $body | ConvertTo-Json -Depth 8 -Compress
$r = Invoke-RestMethod -Method Post -Uri "$api/optimize" -ContentType 'application/json; charset=utf-8' -Body ([Text.Encoding]::UTF8.GetBytes($json))
$r.demo_coverage
$best = $r.schemes.best_value
if (!$best) { throw "未找到满足约束的方案 $($r.status)" }
$best.community
$best.commute_by_workplace
$route = @{
  city = $body.city
  release_id = $r.metadata.release_id
  community_id = $best.community.id
  route_id = $best.commute_by_workplace[0].route_id
  workplace = $body.workplaces[0]
  max_home_walk_minutes = $body.max_home_walk_minutes
}
$json = $route | ConvertTo-Json -Depth 8 -Compress
$d = Invoke-RestMethod -Method Post -Uri "$api/routes/metro" -ContentType 'application/json; charset=utf-8' -Body ([Text.Encoding]::UTF8.GetBytes($json))
$d.station_names
$d.segments | Format-Table kind,line_id,direction_id,minutes
```

## 小程序调用顺序

| 方法与路径 | 关键输入 | 读取结果 |
|---|---|---|
| GET `/api/v1/cities` | 无 | 保存 `release_id`，根据 `cities[].rent_units` 生成城市、整租户型和单间选项。研究数据的 `accepted` 为 false |
| GET `/api/v1/places/search` | `city`、`q`、可选 `limit` 1 至 50、`release_id` | 读取 `items[]` 的地点名、类型、别名、ID、坐标。空数组表示本地点库未命中 |
| POST `/api/v1/optimize` | 下方 JSON，单人和双人共用 | 四类方案、费用、可行数、非支配解、单人时间换租金阶梯、无解诊断 |
| POST `/api/v1/routes/metro` | 原工作地对象、同版本、城市、小区 ID、路线 ID、原步行上限 | 逐站分段、两端步行、进出站参考、线路方向、换乘、基准票价估计 |
| GET `/api/v1/communities/{id}` | `city`、选中方案的 `layout`、原 `rental_type`、`price_type`、`price_mode`、`min_samples`、`release_id` | 租金中位数和四分位、观测日、去重样本数、来源数、坐标出处和置信标识 |
| GET `/api/v1/data/status` | 可筛选城市和租赁单元 | 单元样本、交通版本、站点和出入口数量、票价依据 |
| GET `/api/v1/cities/{city}/heatmap` | 户型参数为 `room_type`，其余同小区详情，可选 WGS84 的 west_lng、south_lat、east_lng、north_lat 全部四项 | H3 八级网格与 15 分钟步行站点按每个小区的入选价格取中位数。默认与推荐使用相同样本门槛，仅作背景 |

地点选择时区分 `type=metro_station` 与 `university`、`commercial`。例如“复旦大学”与“复旦大学地铁站”会返回不同位置。搜索结果 `point.lat/lng` 为 WGS84，原值放入工作地并写 `coord_type=wgs84`。地图展示使用 `gcj02_lat/gcj02_lng`。若直接使用 GCJ02 点，传入名为 `lat/lng` 的对应值和 `coord_type=gcj02`。也支持 `bd09`。不要把整份展示点或地点 ID 当作坐标传入。用同样精度回传，避免路线 ID 失配。

```json
{
  "city": "nanjing",
  "mode_type": "couple",
  "commute_mode": "metro",
  "workplaces": [
    {"workplace_id": "A", "name": "新街口", "lat": 32.043713075, "lng": 118.77879737500001, "coord_type": "wgs84", "max_commute_minutes": 45, "commuting_days_per_month": 22, "time_value_yuan_per_hour": 30},
    {"workplace_id": "B", "name": "元通", "lat": 31.99763905, "lng": 118.71629657500002, "coord_type": "wgs84", "max_commute_minutes": 45, "commuting_days_per_month": 22, "time_value_yuan_per_hour": 30}
  ],
  "rental_type": "entire",
  "price_type": "listing",
  "max_monthly_rent": 3500,
  "max_home_walk_minutes": 15,
  "max_total_commute_minutes": 75,
  "price_mode": "hybrid"
}
```

- 单人用 `single`，仅传 A，取消总时长上限。双人用 `couple`，必须各有一个 A 和 B。总时长上限可为空。住宅端步行上限 10 至 25 分钟，工作端步行计入个人总时长。默认每人每月 22 天，时间价值默认 0 元/小时。示例按 30 元/小时演示时间和租金的取舍。
- 省略 `layout` 或传 `any` 即不限户型。默认 `rental_type=entire`。可按城市的 `open_layouts` 指定 `1br`、`2br`、`3br` 等。统计始终分户型。相同小区的通勤相同，先过滤样本数，再取该小区月租最低的合格户型，价格相同时优先样本多的单元。实际户型见 `schemes.*.community.layout` 和 `pareto.items[].community.layout`。`demo_coverage` 各阶段都按去重小区计数。
- `rental_type=shared` 表示租一个房间，传 `any` 或 `1br`，与整租分开。原始整套住宅的室数不等于单间出租数。南京口径不明确的分租已排除，上海保留平台“按间”口径。价格均按元/月。
- `price_mode=hybrid` 为默认。至少 3 条采用挂牌中位数（`method=observed`），1 至 2 条有足够近邻时采用收缩估价（`shrunk`），近邻不足保留挂牌原值（`thin_observed`）。`price_mode=observed` 只用原始挂牌中位数。两种方式均可传 `min_samples` 为 1、3 或 6，默认 1。1 至 5 条标为 `low_sample`，至少 6 条为 `reference`。切回上版查询口径可显式传户型和 3 条门槛。
- `price_mode=area_only` 只查询无本小区挂牌的区域参考。省略 `min_samples` 或传 0。本地样本数与来源数均为 0，`observed_rent_median=null`，`confidence` 与 `method` 均为 `area_reference`。此时户型表示近邻估算所用的户型，日期和四分位取自近邻。无法证明该小区有对应户型、在出租或符合预算，请另起分区展示。无足够近邻不报价。
- `rent_median` 兼容原有预算、排序和成本字段，表示本次采用的月租。若 `method=shrunk`，另显 `observed_rent_median` 和原挂牌四分位 `rent_p25`、`rent_p75`，估价可以落在原区间外。建议同时显示 `independent_sample_count`、`observed_to`、`neighbors`（邻近小区数）、`support_n`（邻近去重挂牌数）与 `max_distance_m`。面积分位单位为平方米，缺失为 null。正式入口沿用自身 OpenAPI。
- `schemes.lowest_rent`、`shortest_commute`、`most_balanced`、`best_value` 分别最小化月租、单程分钟之和、双方单程分钟差的绝对值和综合月成本。单人均衡方案为空。方案可能是同一个小区。月现金成本等于月租加每人单程票价乘 2 再乘通勤天数的合计。综合成本再加每人往返小时折价。
- 按 `workplace_id` 对应本人，回传完整工作地和 `commute_by_workplace[].route_id`。按顺序读取 `segments`，`home_walk → initial_wait → ride → transfer → ride → work_walk`。用 `station_names` 映射站名。换乘时间已含走行和等车，`access` 给出的站内分钟已计入接驳。切勿重复加总。出入口缺失时显示站中心参考，不承诺指定出口开放。
- `fare_status=estimated` 表示按 OSM 最短轨道里程估算的成人单程票价，未知金额用 null。等时费用排序仅在模型内有效。直接步行未核实，`unverified_walk_estimate_minutes` 有值时允许提示附近可考虑步行，不纳入最优方案。工作地为站点中心时末段可以为零。
- 对 `NO_FEASIBLE` 读取 `demo_coverage` 的可用、样本合格、预算内、可步行到站、最终可行数量。只展示 `diagnostics.alternatives` 中实际重新计算过的建议，调整需用户确认。分钟上限若以整数显示，应向上取整后重新请求。数据不足 `INSUFFICIENT_DATA`、范围外 `OUTSIDE_SERVICE_AREA`、部分计算失败 `PARTIAL_ROUTING` 分开提示。版本或路线冲突 HTTP 409 时重查，参数错误 HTTP 422，路由不可用 HTTP 503。

## 复验

以下命令针对具有两城完整输入的本地数据执行。前两条使用进程内测试客户端，最后一条回放本机 8765 端口相同版本的服务。未向房源平台发请求。演示用例和接口契约由验证脚本生成，输出目录为 `data/local/wp4b/demo/`。

```bash
python -m backend.scripts.check_city_demo
python -m backend.scripts.check_wide_demo
python -m backend.scripts.smoke_city_demo
```

`openapi.json` 可供小程序端生成接口类型。`wide-examples.json` 包含不限户型等查询，`wide-coverage.json` 和各城市的站点与地标 CSV 用于检查覆盖。`localhost-smoke.json` 保存仅使用公开测试地点的回放。

© [OpenStreetMap contributors](https://www.openstreetmap.org/copyright)，ODbL 1.0。实际房源和坐标的用途受各自数据来源条件限制。
