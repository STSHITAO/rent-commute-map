# WP0 技术契约

依据 [PRD V1.3](PRD.md) §4、§6–9、§12–14。本文冻结 WP1–WP4 的文件、字段及判定语义。南京、上海为双城配置验证样本。配置示例、DDL 与接口均为后续实现契约。

## 1. 城市配置

`config/cities/<city>.yaml` 以 UTF-8 保存，由同一严格配置模型加载。城市 ID 匹配 `^[a-z][a-z0-9_-]*$`，与文件名一致且全局唯一。业务坐标为 `Point{lat, lng}`，内部 WGS-84。坐标仅在 H3、GeoJSON、Valhalla 适配处显式拆包。服务范围使用具名 `bbox` 字段，或带校验和的 WGS-84 GeoJSON Polygon/MultiPolygon。边界点包含，外部点返回 `OUTSIDE_SERVICE_AREA`。

| 字段 | 类型与规则 |
|---|---|
| `city_id, display_name, timezone` | ID、显示文本、IANA 时区 |
| `service_area` | `{kind: bbox, status, west_lng, south_lat, east_lng, north_lat}` 或 `{kind: geojson, status, path, sha256}`。`status = draft / verified`，生产只接受 `verified` |
| `validation_layouts, open_layouts` | 户型枚举列表，开放名单必须来自已验收单元，且与当前版本及时效求交集。MVP 只允许 `entire + listing` 进入正式优化 |
| `metro_build` | 有序 OSM 来源 ID、允许的运营网络、`station_merge_max_m`、`transfer_max_m`、显式换乘证据文件、常规/外围速度、外围阈值、停车及进站候车分钟数。统一解析器读取数值，无城市分支 |
| `access` | 步速与绕行倍率，住宅离线索引上界 25 分钟，覆盖率标准接驳固定 15 分钟，步行校验产物可选 |
| `baseline.min_qualified_communities` | 1 km 或 3 km 区域租金基准的最少合格小区数，示例为 3，由配置记录 |
| `fare` | `policy_id, effective_from, passenger, source_url, covered_scope_ids, excluded_scope_ids, tiers, tail`。按适用计费范围匹配，未覆盖范围需独立规则或官方站对证据 |

以下为两份配置的**示例内容**。边界沿用旧构图样本，速度和步速为初始模型参数。空开放清单等待独立验收。计费单位为人民币分和官方计费米，阶梯 `[upper_m, fare_fen]` 的上界包含，长尾用 `尾档价 + ceil((计费米 - after_m)/step_m) × add_fen`。长尾仅在超过 `after_m` 时使用，阈值比较无显示舍入。

```yaml
# config/cities/nanjing.yaml
city_id: nanjing
display_name: 南京
timezone: Asia/Shanghai
service_area: {kind: bbox, status: draft, west_lng: 118.27, south_lat: 31.17, east_lng: 119.36, north_lat: 32.62}
validation_layouts: [1br, 2br]
open_layouts: []
metro_build:
  extract_ids: [jiangsu]
  network_ids: [nanjing_metro]
  transfer_evidence: nanjing_transfers.json
  station_merge_max_m: 300
  transfer_max_m: 250
  speeds_kmh: {urban: 35, outer: 50}
  outer_min_km: 2.5
  dwell_minutes: 0.5
  initial_wait_minutes: 3
access: {walk_speed_kmh: 4.5, detour_factor: 1.3, home_index_max_minutes: 25, coverage_walk_minutes: 15, verified_walk_artifact: null}
baseline: {min_qualified_communities: 3}
fare:
  policy_id: nj-base-2019-03-31
  effective_from: '2019-03-31'
  passenger: adult_full
  source_url: https://fgw.nanjing.gov.cn/njsfzhggwyh/202501/P020250208545960526096.pdf#page=5
  covered_scope_ids: [nanjing_unified_base]
  excluded_scope_ids: []
  tiers: [[4000, 200], [9000, 300], [14000, 400], [21000, 500], [28000, 600], [37000, 700], [48000, 800], [61000, 900]]
  tail: {after_m: 61000, step_m: 15000, add_fen: 100}
```

```yaml
# config/cities/shanghai.yaml
city_id: shanghai
display_name: 上海
timezone: Asia/Shanghai
service_area: {kind: bbox, status: draft, west_lng: 120.85, south_lat: 30.65, east_lng: 122.10, north_lat: 31.89}
validation_layouts: [1br, 2br]
open_layouts: []
metro_build:
  extract_ids: [shanghai, jiangsu]
  network_ids: [shanghai_metro]
  transfer_evidence: shanghai_transfers.json
  station_merge_max_m: 300
  transfer_max_m: 250
  speeds_kmh: {urban: 35, outer: 50}
  outer_min_km: 2.5
  dwell_minutes: 0.5
  initial_wait_minutes: 3
access: {walk_speed_kmh: 4.5, detour_factor: 1.3, home_index_max_minutes: 25, coverage_walk_minutes: 15, verified_walk_artifact: null}
baseline: {min_qualified_communities: 3}
fare:
  policy_id: sh-base-2026-12-01
  effective_from: '2026-12-01'
  passenger: adult_full
  source_url: https://jtw.sh.gov.cn/zxzfxx/20261120/cf0d77dcb4414d5dbdc13b0edb455bba.html
  covered_scope_ids: [shanghai_unified_base]
  excluded_scope_ids: [maglev, jinshan_railway, airport_link, later_suburban_rail]
  tiers: [[4000, 300], [8000, 400], [12000, 500], [16000, 600], [23000, 700], [30000, 800], [40000, 900], [50000, 1000]]
  tail: {after_m: 50000, step_m: 15000, add_fen: 100}
```

南京示例采用基本票价。上海示例采用 2026-12-01 生效的基准票价及适用范围。实际站对计费范围及计费里程由 WP3 核验，缺乏适用规则或证据的线路保持未知。 [南京市发改委价目表](https://fgw.nanjing.gov.cn/njsfzhggwyh/202501/P020250208545960526096.pdf#page=5) · [南京地铁发行资料](https://static.sse.com.cn/disclosure/bond/announcement/corporate/c/new/2024-06-19/152288_20240619_EP0Q.pdf#page=11) · [上海市交通委批复](https://jtw.sh.gov.cn/zxzfxx/20261120/cf0d77dcb4414d5dbdc13b0edb455bba.html)

## 2. 双库 DDL 与原子发布

租金为元/月、面积为平方米、通勤为单程分钟。枚举由 ETL、发布器和接口同时校验：`layout = 1br / 2br / 3br`，`rental_type = entire / shared / serviced_apartment`，`price_type = listing / transaction`。日期用 `YYYY-MM-DD`，时间戳用 UTC RFC 3339，观测日期和季节按城市时区归属。所有必需字段应拒绝非法值。仅字段定义允许时用 `null` 表示未知。

### 2.1 本地 `data/local/raw_observations.db`

```sql
PRAGMA foreign_keys = ON;
CREATE TABLE collection_batches (
  batch_id TEXT PRIMARY KEY NOT NULL, source_id TEXT NOT NULL, city TEXT NOT NULL,
  window_from TEXT NOT NULL, window_to TEXT NOT NULL CHECK(window_to >= window_from),
  declared_scopes_json TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT,
  status TEXT NOT NULL CHECK(status IN ('pending','partial','complete','rejected')),
  input_sha256 TEXT NOT NULL
);
CREATE TABLE community_catalog (
  community_id TEXT PRIMARY KEY NOT NULL, city TEXT NOT NULL, name TEXT NOT NULL,
  aliases_json TEXT NOT NULL, district TEXT NOT NULL, subdistrict TEXT,
  lat REAL NOT NULL CHECK(lat BETWEEN -90 AND 90), lng REAL NOT NULL CHECK(lng BETWEEN -180 AND 180),
  h3_res8 TEXT NOT NULL, h3_res9 TEXT NOT NULL, coordinate_source TEXT NOT NULL,
  verification_status TEXT NOT NULL CHECK(verification_status IN ('pending','verified','rejected')),
  catalog_version TEXT NOT NULL, UNIQUE(city, community_id)
);
CREATE TABLE rent_observations (
  observation_id TEXT PRIMARY KEY NOT NULL, city TEXT NOT NULL,
  source_id TEXT NOT NULL, source_listing_id TEXT NOT NULL, observed_at TEXT NOT NULL,
  batch_id TEXT NOT NULL REFERENCES collection_batches(batch_id),
  community_id TEXT NOT NULL, layout TEXT NOT NULL, rental_type TEXT NOT NULL, price_type TEXT NOT NULL,
  area_sqm REAL CHECK(area_sqm > 0), monthly_rent REAL NOT NULL CHECK(monthly_rent > 0),
  coordinate_source TEXT, listing_status TEXT NOT NULL CHECK(listing_status IN ('active','inactive','unknown')),
  data_tier TEXT NOT NULL CHECK(data_tier IN ('observed','benchmark_seed')),
  FOREIGN KEY(city, community_id) REFERENCES community_catalog(city, community_id),
  UNIQUE(source_id, source_listing_id, observed_at)
);
CREATE TABLE unmatched_observations (
  unmatched_id TEXT PRIMARY KEY NOT NULL, batch_id TEXT NOT NULL REFERENCES collection_batches(batch_id),
  source_id TEXT NOT NULL, source_listing_id TEXT NOT NULL, observed_at TEXT NOT NULL,
  normalized_payload_json TEXT NOT NULL, reason_code TEXT NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('pending','matched','rejected')),
  community_id TEXT REFERENCES community_catalog(community_id), resolved_at TEXT,
  UNIQUE(source_id, source_listing_id, observed_at)
);
CREATE INDEX idx_obs_segment ON rent_observations(city, layout, rental_type, price_type, observed_at);
CREATE INDEX idx_obs_latest ON rent_observations(source_id, source_listing_id, observed_at DESC);
CREATE INDEX idx_catalog_city_cell ON community_catalog(city, h3_res8);
CREATE INDEX idx_unmatched_queue ON unmatched_observations(status, batch_id);
```

`declared_scopes_json` 是本批次的区县及户型/租赁类型/价格口径清单，完成批次与完整发布单元分别验收。 `data_sources.yaml` 按 `source_id` 登记提供者、获取地址、许可/批准状态、核验日期、用途、署名要求、坐标系。未识别的租赁口径、坐标或 ID 进入待匹配/拒绝队列。队列只保留允许的结构化字段，位置先转换为 WGS-84。同名异地使用独立目录 ID，坐标变更须核验。窗口内按来源和稳定房源 ID 取最新状态及有效报价，明确失效的挂牌不回退到旧报价。可证实跨来源同一房源的记录归一为一个独立样本，保留匹配证据。

### 2.2 生产 `releases/<release_id>/rent_map.db`

```sql
PRAGMA foreign_keys = ON;
CREATE TABLE communities (
  city TEXT NOT NULL, community_id TEXT NOT NULL, name TEXT NOT NULL, district TEXT NOT NULL,
  subdistrict TEXT, lat REAL NOT NULL CHECK(lat BETWEEN -90 AND 90),
  lng REAL NOT NULL CHECK(lng BETWEEN -180 AND 180),
  h3_res8 TEXT NOT NULL, h3_res9 TEXT NOT NULL, catalog_version TEXT NOT NULL,
  PRIMARY KEY(city, community_id)
);
CREATE TABLE community_rent_snapshots (
  city TEXT NOT NULL, community_id TEXT NOT NULL, layout TEXT NOT NULL,
  rental_type TEXT NOT NULL, price_type TEXT NOT NULL, rent_version TEXT NOT NULL,
  observed_from TEXT NOT NULL, observed_to TEXT NOT NULL CHECK(observed_to >= observed_from),
  rent_p25 REAL NOT NULL CHECK(rent_p25 > 0), rent_median REAL NOT NULL, rent_p75 REAL NOT NULL,
  independent_sample_count INTEGER NOT NULL CHECK(independent_sample_count > 0),
  area_p25 REAL, area_p75 REAL,
  confidence TEXT NOT NULL CHECK(confidence IN ('qualified','reference')),
  approved_source_ids_json TEXT NOT NULL,
  CHECK(rent_p25 <= rent_median AND rent_median <= rent_p75),
  CHECK((area_p25 IS NULL AND area_p75 IS NULL) OR
        (area_p25 IS NOT NULL AND area_p75 IS NOT NULL AND area_p25 > 0 AND area_p75 >= area_p25)),
  CHECK(confidence <> 'qualified' OR independent_sample_count >= 6),
  PRIMARY KEY(city, layout, rental_type, price_type, rent_version, community_id),
  FOREIGN KEY(city, community_id) REFERENCES communities(city, community_id)
);
CREATE TABLE coarse_grid_snapshots (
  city TEXT NOT NULL, layout TEXT NOT NULL, rental_type TEXT NOT NULL, price_type TEXT NOT NULL,
  rent_version TEXT NOT NULL, h3_cell TEXT NOT NULL,
  rent_p25 REAL, rent_median REAL, rent_p75 REAL, independent_sample_count INTEGER NOT NULL CHECK(independent_sample_count >= 0),
  community_count INTEGER NOT NULL CHECK(community_count >= 0), coverage TEXT NOT NULL CHECK(coverage IN ('qualified','reference','missing')),
  PRIMARY KEY(city, layout, rental_type, price_type, rent_version, h3_cell)
);
CREATE TABLE coarse_station_snapshots (
  city TEXT NOT NULL, layout TEXT NOT NULL, rental_type TEXT NOT NULL, price_type TEXT NOT NULL,
  rent_version TEXT NOT NULL, metro_version TEXT NOT NULL, station_id TEXT NOT NULL,
  rent_p25 REAL, rent_median REAL, rent_p75 REAL, independent_sample_count INTEGER NOT NULL CHECK(independent_sample_count >= 0),
  community_count INTEGER NOT NULL CHECK(community_count >= 0), coverage TEXT NOT NULL CHECK(coverage IN ('qualified','reference','missing')),
  PRIMARY KEY(city, layout, rental_type, price_type, rent_version, metro_version, station_id)
);
CREATE INDEX idx_release_communities_grid ON communities(city, h3_res8);
CREATE INDEX idx_release_qualified ON community_rent_snapshots(city, layout, rental_type, price_type, rent_version, confidence);
```

生产只读挂载，并用 SQLite URI `mode=ro` 打开。正式推荐要求小区至少 6 个独立有效样本且来源、坐标、口径和质量合格。3–5 个样本或质量不足的小区仅作参考，1–2 个样本只参与真实区域参考。区域行与 manifest 单元关联，并由发布器检查分位数、缺失值和覆盖状态。粗站点集合按同版本接驳模型的固定 15 分钟覆盖圈聚合，一个小区可属于多个站点。服务层据 manifest 添加 `stale`，不改快照。粗网格和站点仅供展示。

### 2.3 `release_manifest.json`

```text
ReleaseManifest {
  schema_version: 1, release_id: str, assembled_at: UTC timestamp,
  algorithm_version: str,
  rent_units: [{
    city: CityId, layout: Layout, rental_type: RentalType, price_type: PriceType,
    rent_version: str, window_from: date, window_to: date,
    observed_from: date, observed_to: date, published_at: UTC timestamp,
    approved_source_ids: list[str],
    quality: {accepted: bool, independent_sample_count: int, qualified_communities: int,
              eligible_stations: int, covered_stations: int, coordinate_match_rate: float,
              holdout_count: int, rent_mdape: float},
    evidence_path: RelativePath
  }],
  traffic: {CityId: {
    metro_version: str, fare_version: str, access_version: str, places_version: str,
    metro_path: RelativePath, fare_path: RelativePath,
    access_path: RelativePath, places_path: RelativePath
  }},
  artifacts: {RelativePath: {sha256: str[64 hex], size_bytes: int}}
}
ActiveManifest { release_id: str, manifest_sha256: str[64 hex] }
```

- `rent_units` 的四元业务键唯一。 `observed_from/to` 取该租金单元有效聚合观测的实际最早/最晚日，包含在批准且处于本季度的 7–14 个日历日采样窗口内。新采样窗口位于首次发布前，重打包沿用原窗口。单元 `published_at` 记录该租金版本首次发布，`assembled_at` 记录本次整包生成。日龄 = 城市当地今天减 `observed_to`。0–90 天正常、91–120 天显著警告、121 天起仅保留历史参考。禁止未来观测。
- 只替换经审核确认完整且独立达标的单元。区县数据只增量写本地库，同次完整发布排除窗口外和上一季记录。其他单元及未达标单元携带此前合格数据、`rent_version` 和观测日期，旧版仍按日龄熔断。交通、票价、地点或算法更新保留租金口径和日期。交通更新后只有匹配 `metro_version` 的站点聚合可展示。
- 发布器校验证据、来源授权、零模拟、数据口径、SQLite 完整性/外键、文件哈希及交通产物引用后，写入不可变目录并原子替换 `active_manifest.json`。相对路径不得越过版本目录。回滚只切已验证指针。每个请求进入时固定版本，直至返回，禁止混读新旧文件。公共静态缓存键包含数据版本和查询口径，精确个人位置不落库、不进日志与公共缓存。

## 3. 交通产物

三个产物均带 `schema_version, city, version`、稳定 ID 与明确单位。可使用等价的 JSON 或二进制表示，manifest 登记每个文件哈希。 `places_<city>` 随发布包提供本地检索记录 `{place_id, name, aliases, district, type, point: Point}`，仅包含许可允许公开的地点。

| 产物 | 冻结结构 |
|---|---|
| `metro_<city>` | `stations: [{station_id, name, point, operating}]`，`states: [{state_id, station_id, line_id, direction_id, service_pattern_id}]`，`edges: [{edge_id, from_state_id, to_state_id, kind: ride/transfer, minutes, evidence_id}]`。 `state_ids` 为矩阵轴顺序，`time_matrix[from][to]` 与 `predecessor_edge[from][to]` 可还原所选线路、方向、支线和换乘，断开为 `null`。如等时路径有不同计费范围，保留足以比较费用的等时前驱或等价状态，禁止提前唯一化 |
| `fare_<city>` | `fare_version, compatible_station_ids_hash, policies[]`，有向索引 `board_station_id × alight_station_id × fare_scope_id`。单元 `{fare_fen: int|null, status: official_rule/verified/unknown, policy_id: str|null, evidence_id: str|null, billed_distance_m: int|null}`。 `verified` 来自运营方站对公示或可核验证据，`official_rule` 来自适用规则和可核验计费里程，`unknown` 必须为 `null` |
| `access_<city>` | `access_version, metro_version, catalog_version, walk_model_version, index_max_minutes: 25`，`homes[community_id] = [{station_id, walk_minutes, estimate_status, evidence_id?}]`。完整存储所有 25 分钟内站点，运行时按 10–25 分钟用户上限筛选。可选步行校验索引或本地校验器按起讫具名点、校验版本和证据返回结果 |

站名只用于候选匹配。物理站合并、同站换乘及跨站换乘须有同一站/站区、已核验步行连接或明确换乘证据，并检查配置距离阈值。近邻与同名均不能单独创建换乘边。库内时间矩阵对角的 0 只表示状态恒等。正式地铁路径必须实际乘车，或作为下述已核验直走返回。候车与接驳不得和图边重复加计。

**运行查询。** 住宅侧枚举 `walk_minutes <= max_home_walk_minutes` 的全部站点。工作侧枚举全站或仅排除 `work_walk_minutes > L_i`，因为其余路段非负。离最近站超过 15 分钟返回提示，仍正常评估。单程 = 住宅步行 + 首次进站候车 + 乘车 + 换乘步行候车 + 公司步行。约束放宽时补算新增接驳、原先剪枝的公司侧站和直走资格，或重筛覆盖新阈值的完整缓存。

**直走接口。** `check_direct_walk(home: Point, work: Point) -> {status: verified/unverified/unreachable, minutes: float|null, evidence_id: str|null}`。本地可用步行路网或已核验路径确认连通性和耗时才返回 `verified`。仅当全段步行同时满足住宅步行上限及个人上限，才与地铁路线竞争，单程票价真实为 0。无路网、无证据时返回 `unverified` 和空耗时，直线距离只可用于排除或提示。可能影响最优性的未核验直走需要标记搜索结论只覆盖已核验路径。MVP 无独立步行模式，也无需常驻 Valhalla。

**选路与成本。** 每个小区/工作地只选最快有效路线。等时且所有候选费用已知时先比价，再按稳定路径 ID。等时集合有未知票价时按稳定 ID 选路并标注费用次序未完全核验。地铁计费不使用最快路线几何里程替代官方计费距离。每人月交通费 `2 × commuting_days_per_month × one_way_fare`，月现金成本为房租加交通费，广义成本再加 `Σ(2 × D_i × T_i × V_i / 60)`。费用缺失保留 `null`，无法声明全量综合成本最低，可单列已知费用子集及覆盖数。

## 4. FastAPI / Pydantic v2

### 4.1 `POST /api/v1/optimize`

以下类型定义为接口字段契约。Pydantic v2 启用 `extra="forbid"`、严格类型及有限数校验，边界归一化后再校验服务范围。 `NonNegative` 为有限非负数。 `PointInput` 为 `{lat, lng, coord_type: wgs84|gcj02|bd09}`，度数合法且具名，内部剥离坐标系标签转为 WGS-84。响应 `DisplayPoint` 为 WGS-84 `{lat,lng}` 加 API 展示字段 `{gcj02_lat,gcj02_lng}`。GeoJSON 的几何数组按其标准显式使用 `[lng,lat]`。

```text
OptimizeRequest {
  city: CityId, mode_type: single|couple, commute_mode: metro,
  workplaces: [{
    workplace_id: A|B, name: str, lat: float, lng: float, coord_type: CoordType,
    max_commute_minutes: NonNegative, commuting_days_per_month: int[0..31] = 22,
    time_value_yuan_per_hour: NonNegative = 0
  }],
  layout: Layout, rental_type: RentalType = entire, price_type: PriceType = listing,
  max_monthly_rent: NonNegative,
  max_total_commute_minutes: Optional[NonNegative] = None,
  max_home_walk_minutes: float[10..25] = 15,
  hypothetical_curve_limit_minutes: NonNegative|null = null,
  moving: MovingInput|null = null
}
MovingInput {
  current_home: PointInput|null = null, current_monthly_rent: NonNegative|null = null,
  current_actual_commutes: [{
    workplace_id: A|B, one_way_minutes: NonNegative|null, monthly_fare: NonNegative|null
  }] = [],
  no_increase_total_commute: bool = false, no_increase_each_commute: bool = false,
  expected_stay_months: int[1..36] = 12,
  costs: { moving_fee: NonNegative|null, agency_fee: NonNegative|null,
           early_termination_penalty: NonNegative = 0, overlap_extra_cost: NonNegative = 0,
           other_nonrefundable_loss: NonNegative|null, deposit_loss: NonNegative = 0,
           refundable_deposit: NonNegative|null } | null = null
}
```

单人只能有 A，非空总上限非法。双人 A/B 各一且上限缺省或 `null` 即关闭，达到两人上限之和可等价省略判定。45 分钟是 UI 建议值，后端不补写也不限制滑块范围。已开放户型与通勤人数无关。重复工作地 ID、未支持模式、未知城市/户型、生产 `candidates` 或语法错误返回 `INVALID_INPUT`。配置存在但单元未开放、已过期或无合格小区时返回 `INSUFFICIENT_DATA`，分别报告 `CITY_NOT_OPEN`、`UNIT_NOT_OPEN`、`UNIT_STALE` 或 `NO_QUALIFIED_COMMUNITIES`。搬家附加限制只在所需当前基准时间已知时生效，实际字段按人覆盖同口径估算。当前住址通勤不受新房预算或住宅端上限截断。如果当前住址超出模型范围又无实测，相关基准保持未知。

```text
OptimizeResponse {
  status: OK|NO_FEASIBLE|INSUFFICIENT_DATA|OUTSIDE_SERVICE_AREA|
          ROUTING_UNAVAILABLE|PARTIAL_ROUTING|INVALID_INPUT,
  reason_code: str|null, issues: [{code: str, field: str|null}],
  effective_constraints: EffectiveConstraints|null, metadata: ResultMetadata|null,
  baseline: {theoretical_rent: TheoreticalRent|null, current_home: CurrentBaseline|null},
  schemes: {lowest_rent: Scheme|null, shortest_commute: Scheme|null,
            most_balanced: Scheme|null, best_value: Scheme|null},
  pareto: {objectives: list[str], items: list[Scheme], total_nondominated: int, truncated: bool,
           fare_complete_count: int, scope: str},
  time_rent_curve: TimeRentCurve|null,
  hypothetical_time_rent_curve: TimeRentCurve|null,
  diagnostics: {single_dimension_unlocks: bool, alternatives: [Diagnostic]} | null,
  feasible_h3_cells: list[H3Res8Id]
}
Scheme {
  community: {id, name, district, point: DisplayPoint, rent_median, rent_p25, rent_p75,
              independent_sample_count, observed_from, observed_to, confidence},
  commute_by_workplace: [{workplace_id, route_id, mode: metro|direct_walk, one_way_minutes,
                          home_walk_minutes, work_walk_minutes, one_way_fare, monthly_fare,
                          estimate_status, fare_status}],
  total_commute_minutes, commute_gap_minutes: float|null,
  monthly_cash_cost: float|null, monthly_time_cost: float, generalized_monthly_cost: float|null,
  comparison: {theoretical_rent_difference, actual_rent_difference, commute_changes_by_workplace,
               monthly_cash_net_saving, one_time_nonrefundable_cost, refundable_deposit,
               payback_months, horizon_net_cash_gain, payback_status}
}
ResultMetadata {
  city, layout, rental_type, price_type, release_id, rent_version, metro_version,
  fare_version, access_version, algorithm_version, observed_from, observed_to, published_at,
  freshness: current|warning|stale,
  coverage: {qualified_communities: int, covered_stations: int, eligible_stations: int},
  route_strategy: fastest_valid, optimality_scope: released_verified_routes|verified_subset,
  eligible_count, safely_excluded_count, evaluated_count, unreachable_count, feasible_count,
  routing_failed_count, unverified_direct_walk_count, fare_complete_count, warnings
}
TimeRentCurve {
  kind: current|hypothetical, limit_minutes: float,
  steps: [{threshold_minutes: float, min_rent: float|null, community_id: str|null}]
}
Diagnostic {
  changes: [{field: budget|person_time|total_time|home_walk, workplace_id: A|B|null,
             old_value: float, new_value: float}],
  verified: bool, newly_feasible_count: int, recomputed_scope: str
}
```

- `EffectiveConstraints` 回显生效的预算、各人上限、可选总上限、住宅上限及搬家限制，不回显精确的私人位置。通勤单程分钟、费用以元、月租为元/月。方案各自保留键，即使命中同一小区。单人 `most_balanced=null`。未知数使用 `null`。
- 各独立目标的排序键依次为租金最低 `(rent,total,cash,id)`、通勤最短 `(total,rent,cash,id)`、均衡 `(gap,total,rent,id)`、综合成本 `(generalized,total,rent,id)`。未知现金次级键仅在前序键并列时置于已知之后，并报告该排序覆盖限制。全量费用不足时 `best_value=null`。Pareto 单人使用现金成本与单程时间，双人再加入实际绝对通勤差。在费用完整子集计算，按 `(generalized,total,rent,id)` 截取最多 20 个，带范围和总数。
- 阶梯曲线仅单人默认返回且免费，除扫描的个人阈值外保留其他约束。阈值升序计算累计最低租金，空区间以 `null` 表示。只有单人显式传入大于当前个人上限的 hypothetical_curve_limit_minutes 才为独立的 hypothetical_time_rent_curve 扩大搜索边界，当前曲线及当前方案保持各自阈值。诊断默认只调整一个硬条件并验证增量，双人仅诊断已启用的总上限。单项均无解时可附有限、已重算的双项例子。诊断不改变请求。
- `TheoreticalRent` 含基准类型（单人公司周边、双人几何中点）、半径、合格小区数、独立样本数、观测日期和同口径小区参考租金中位数。达到配置样本门槛才取 1 km，仍不足扩至 3 km，最后返回 `null`。此基准仅给理论租金差。 `CurrentBaseline` 独立保留用户实际租金和逐人实测/同模型估算及来源，缺失项不由理论基准填充。
- 搬家净节省为当前月租加月交通费减新月租和月交通费。一次性成本仅累计不可退支出，押金损失仅计不可追回的部分。净节省大于 0 才返回回本月数，期限净收益为期限乘月净节省减一次性成本。非正净节省返回 `payback_status=not_recoverable`、空回本月数，未知必要费用为 `insufficient_cost_data`。默认建议搬家与中介合计 `0.5 × 推荐月租 + 600` 仅供界面提示，确认前不计入现金收益。
- HTTP 422 为 `INVALID_INPUT`，503 为 `ROUTING_UNAVAILABLE`，其他上述业务状态使用 HTTP 200。 `NO_FEASIBLE` 只在全部合格候选已求值或安全排除且无正式可行候选时返回。计算失败而非已证实不可达的候选触发 `PARTIAL_ROUTING` 或 `ROUTING_UNAVAILABLE`，不得宣称全量最优或全量无解。 `feasible_h3_cells` 必须由至少一个实际可行小区导出，网格质心不参与判定。

### 4.2 读取与路线接口

所有读取接口返回 `release_id`，依产品口径附适用的租金/交通版本，版本缺省取进入请求时的活跃指针。后续详情或路线可以传入原 `release_id` 以复现结果，已不保留版本返回 404 和理由。私人查询结果使用非公共缓存策略。

| 接口 | 请求与响应 |
|---|---|
| `GET /health` | `{ready, release_id, cities: [{city, open_layouts, rent_status, traffic_status}]}`，就绪只依赖已发布且可服务的单元，不探测道路引擎。未就绪返回 503 |
| `GET /api/v1/cities` | 开放城市 ID/名称、经核验范围、开放户型、模式及各发布单元覆盖率、观测日期和时效 |
| `GET /api/v1/places/search?city=&q=&limit=` | 只查询本地允许公开的站点、商圈或地点，返回 ID、类型、行政区和展示坐标。同名保留独立 ID。无匹配时 `items=[]` |
| `GET /api/v1/cities/{city}/heatmap?room_type=2br` | 可选 `rental_type`、`price_type`、具名 WGS-84 `bbox` 四边及 `release_id`。返回版本、口径、GeoJSON/WGS-84 网格与按需 GCJ-02 展示几何、站点圈统计、样本及 `qualified/reference/stale/missing`。缺失租金为 `null`，过期仅标明日期参考 |
| `GET /api/v1/communities/{id}` | `city, layout, rental_type, price_type, release_id?`。返回同版本同口径小区统计、面积 P25/P75 或 `null`、独立样本量、置信度、观测日期和来源说明。无此口径返回 404，地址及位置遵守数据许可 |
| `POST /api/v1/routes/metro` | `{release_id, city, community_id, workplace: Workplace, max_home_walk_minutes, route_id?}`，按同版本同约束复算，或与随结果发回的稳定路径 ID 比对。不匹配返回 409。返回 `{route_id, status, estimate_status, segments[], one_way_minutes, one_way_fare, fare_status, versions}`。有向分段包括住宅/公司接驳、进站候车、线路/方向、换乘站及分钟数，直走区分已核验、未核验和不可达。估计接驳不绘制虚构实线路径 |
| `GET /api/v1/data/status` | 可选 `city, layout, rental_type, price_type`。返回每个单元观测起止日期、租金版本、发布日期、日龄与状态、覆盖质量和来源披露，地铁/票价/算法版本独列 |

## 5. 守卫和回归验收

以下为 PRD §14 的验收落点。新增测试名写作后续实现目标。离线测试固定时钟、输入、矩阵及来源授权夹具。真实质量、性能和人工资格材料用录入的离线核验集及验收报告留证。

| PRD §14 验收项 | `backend/tests/` 目标文件与断言 |
|---|---|
| 来源授权、零模拟、零明细和 PII，以及低样本、过期 | `test_release_guards.py` — 逐表拒绝模拟、未批准来源、原始表/字段，缺失及 3–5 条仅参考、1–2 条仅区域、过期不参加优化。 `test_rent_observations.py` — 跨页/批次按稳定 ID 去重，已失效不复用，待匹配与相同名称不同位置独立 |
| 样本量、户型与真实租金精度 | `test_release_quality.py` — 南京首季目标 ≥3,000 条去重有效整租观测，每开放户型 ≥200 个合格小区、每小区 ≥6 条独立样本，匹配率 ≥90%，免污染留出样本每户型 ≥100 条且 MdAPE ≤20%。所有指标按相同单元核验，未达标保持关闭 |
| 地铁站覆盖 | `test_release_quality.py` — 每开放户型 ≥70%，分母为服务区运营物理站，分子固定 15 分钟模型接驳内存在至少一个合格小区，不用最近站归属代替 |
| 地铁通勤与票价 | `test_metro_truth_validation.py` — ≥100 组独立门到门真值，绝对误差 MAE ≤5 分钟、P90 ≤10 分钟。 `test_fare_matrix.py` — ≥50 组站对与官方规则一致，检查阶梯边界、长尾、规则除外、未知非 0、最快路径与最低票价不同及等时未知票价 |
| 全量最优与 Pareto | `test_full_optimizer.py` — 旧排名第 33 名以后的网格含全局最低租金，网格质心越界也不能排除可行小区。所有硬约束同比无显示舍入，四方案与独立穷举 100% 一致，分别验证稳定并列、不同人数的现金成本 Pareto 和费用缺失 |
| 两端接驳 | `test_metro_access.py` — 住宅与公司端各有第 4+ 近站更快，公司到最近站 >15 分钟仍可计算，公司侧安全剪枝与全站结果一致 |
| 放宽补算和无解单维诊断 | `test_infeasibility_diagnostics.py` — 放宽住宅步行解锁新接驳/直走，放宽个人总时限补算公司端站点。只调整一个条件，逐个对比完整重算可行数量，验证单项均无解、未启用总上限和未确认条件不生效 |
| 直走与拓扑 | `test_direct_walk.py` — 合法短距直达、限值、实测免费及未核验不参加正式排名，同站矩阵 0 不产生虚假线路。 `test_metro_graph.py` — 远距同名和近邻无证据不连边，方向/支线、断网、换乘及前驱还原 |
| 单双人和单人曲线 | `test_optimize_api.py` — 请求显式单/双人、总上限省略/null、切回单人拒绝残留 B 与总上限、任意已开放户型、模式禁用、状态和约束回显。 `test_time_rent_curve.py` — 各阈值与逐一穷举一致，单调、空集 null、假设情景补算、免费。滑块/手输及首屏默认单人由 WP5 复用同一 API 夹具并做交互验收 |
| 基准与搬家 | `test_moving_baseline.py` — 区域基准无通勤/现金/回本差，1/3 km 与空结果，实际基准独立、实测覆盖、附加限制、未知费用、非正节省、期限及可退押金 |
| 季度窗口、独立时效及发布 | `test_release_manifest.py` — 跨季/窗口外拦截，7–14 天与观测取值，90/91、120/121 天，旧版回滚，分区不覆盖整城，单户型/价格口径独立，交通/算法更新不改租金日期，失败回滚、校验和及并发请求版本一致 |
| 配置化、端点与隐私 | `test_city_config.py` — 南京/上海及第三个夹具城市无需代码分支，未验收服务区不会开启。 `test_read_api.py` — 城市/地点/热力/详情/路线/数据状态及无 Valhalla 就绪。 `test_request_privacy.py` — 捕获访问日志和缓存键，精确地址与坐标不泄露，生产拒绝自选候选 |
| 性能及真实验收记录 | `test_performance_report.py` — 离线检查 WP4 报告包含 2C4G、真实快照版本、并发、单/双人 P95、覆盖与失败原因。真实双人未命中优化 P95 ≤1.5 秒、静态缓存命中 ≤300 毫秒、热力 ≤1 秒。在 WP5 另验真机首屏 ≤3 秒，运行期统计可用性 ≥99% |
| 支付幂等 | `test_payment_idempotency.py` — Gate 4 / WP6 预留，验证验签通知、主动查单、重复事件不重复发货、退款，以及客户端回调不能直接发货 |

WP1 交付真实目录、观测链及发布校验基础。WP2 交付全量求解、接驳枚举、诊断和 API 主契约。WP3 交付状态图及计费校验、基准/搬家。WP4 交付真实季度快照、发布验证、覆盖和性能证据。
