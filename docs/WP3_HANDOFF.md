# WP3 离线产物与验收交接

城市规则从 `config/cities/<city>.yaml` 加载。以下步骤使用仓库根目录与现有 `pytorch` 环境。所有坐标输入为具名 WGS-84 `{lat, lng}`，所有示例键均为字段约定。

## WP1 向 WP3 提供的本地输入

| 输入 | 必须字段与责任 |
|---|---|
| 城市换乘证据 | 配置的 `metro_build.transfer_evidence` 文件。JSON 包含 `schema_version: 1`、`city`。可选 `station_groups[]` 的记录含 `station_id, stop_ids[], evidence_id`，可附 `name`。同时提供 `walk_minutes, wait_minutes` 才授权组内换乘。单成员组可明确授权同一原始站点上的多线路换乘 |
| 核验通道 | 上述文件的 `transfers[]` 记录含 `from_stop_id, to_stop_id, walk_minutes, wait_minutes, evidence_id`，可显式设 `bidirectional: true`。原始站点 ID 用 `n:<OSM node id>` 或 `w:<OSM way id>`。交通质检追溯 `evidence_id` 对应的站区或已核验通道 |
| 计费范围和站对 | 换乘证据文件的 `fare_scopes` 以 OSM 线路关系 ID 为键，值为核验的计费范围 ID。独立站对证据 JSON 包含 `schema_version: 1, city, station_pairs[]`。每条含 `board_station_id, alight_station_id, fare_scope_id, evidence_type, evidence_id`。运营方公示用 `operator_station_pair` 与 `fare_fen`。官方计费里程用 `official_billed_distance` 与整数 `billed_distance_m`。绝不以 OSM 运行边里程充当计费里程 |
| 住宅与公共地点 | 住宅目录 JSON 包含 `city, catalog_version, communities[]`，成员为 `community_id, point`。公共地点文件是经批准的 JSON 数组，成员为 `place_id, name, aliases, district, type, point`。地铁站点随构图导出 |

同一物理线路按 OSM 关系区分方向与服务模式。合站前逐对校验距离，换乘逐条校验门户距离。构图以有向边保存换乘步行和候车。 `predecessor_edge` 保留最后乘车边的全部等时项，`intermediate_predecessor_edge` 补充可包含换乘的最短前缀。图的 `schema_version` 为 2，仍可读取旧矩阵。单线或共享计费范围使用原范围 ID，多范围按排序后的 `multi:<scope1>|<scope2>` 查核验记录。除外范围以及包含未确定范围的路径保持未知票价。

## WP4 构建与不可变发布

```powershell
conda run --no-capture-output -n pytorch python -m backend.scripts.build_metro_graph --city nanjing --version metro-v1 --evidence-dir data/local/transport --catalog data/local/transport/catalog_nanjing.json --access-version access-v1 --walk-model-version walk-v1 --public-places data/local/transport/places_nanjing.json --output-dir data/local/transport/build
conda run --no-capture-output -n pytorch python -m backend.scripts.build_fare_matrix --city nanjing --version fare-v1 --metro data/local/transport/build/metro_nanjing.json --evidence data/local/transport/fares_nanjing.json --output data/local/transport/build/fare_nanjing.json
conda run --no-capture-output -n pytorch python -m backend.scripts.validate_metro_truth --city nanjing --metro data/local/transport/build/metro_nanjing.json --truth data/local/transport/truth_nanjing.json --report data/local/transport/build/truth_report_nanjing.json
```

上海用同一命令和独立版本。各版本文件都登记 SHA-256 与字节数。 `traffic[city]` 注册 `metro_path, fare_path, access_path, places_path` 及各自版本，站点聚合绑定同一 `metro_version`。生产 SQLite 住宅目录的 `catalog_version` 必须与住宅接驳索引一致。旧版过渡快照没有票价产物时返回未知。WP4 在交通与租金证据通过后切换活跃指针，保留历史版本供详情和路线接口复现。

独立真值文件包含 `schema_version: 1, city, version, cases[]`。每条包括 `case_id, source_id, home, workplace, observed_minutes`。评估对每组离线路由计算绝对误差，P90 使用线性分位数。至少 100 组独立门到门真值、全部可评估、MAE ≤ 5 分钟且 P90 ≤ 10 分钟才通过，未通过返回进程退出码 1。真实快照、交通真值、来源授权与性能材料由 WP4 验收。

当前仓库仅有旧版路网矩阵与本地 OSM 切片。测试使用独立拓扑、票价规则及真值夹具。双城核验换乘证据、正式住宅目录和运营方计费资料齐备后再构建并发布正式产物。
