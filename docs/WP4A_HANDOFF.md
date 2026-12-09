# WP4a 工具交接

WP4a 提供本地数据桥接、审核工具、压测和报告。正式来源授权、真实数据与生产发布由 WP4b 完成。以下示例在仓库根目录执行，使用现有 `pytorch` 环境。产物放在已忽略的 `data/local/` 或 `wp4a-output/`。运行其他城市时替换城市 ID 与对应文件，城市规则由 YAML 读取。

## 住宅目录与地铁证据

```powershell
conda run --no-capture-output -n pytorch python -m backend.scripts.extract_osm_communities --city nanjing --input data/valhalla/jiangsu-261207.osm.pbf --catalog-version catalog-v1 --output data/local/catalog_draft.json
conda run --no-capture-output -n pytorch python -m backend.scripts.etl_rent_data import-catalog --city nanjing --input data/local/catalog_reviewed.json
conda run --no-capture-output -n pytorch python -m backend.scripts.etl_rent_data export-transport-catalog --city nanjing --catalog-version catalog-v1 --output data/local/transport/catalog.json

conda run --no-capture-output -n pytorch python -m backend.scripts.extract_metro_evidence_draft draft --city nanjing --output data/local/transport/metro_draft.json --review data/local/transport/metro_review.md
conda run --no-capture-output -n pytorch python -m backend.scripts.extract_metro_evidence_draft finalize --city nanjing --input data/local/transport/metro_reviewed.json --output data/local/transport/nanjing_transfers.json
conda run --no-capture-output -n pytorch python -m backend.scripts.build_metro_graph --city nanjing --version metro-v1 --catalog data/local/transport/catalog.json --evidence-dir data/local/transport --access-version access-v1 --walk-model-version walk-v1 --output-dir data/local/transport/build
```

社区候选是 WP1 顶层 JSON 数组，带 OSM 署名。OSM 缺少行政区标签时标为待核验。候选默认 `pending`。核准坐标、名称和区县后才改为 `verified`。目录桥接只读对应城市和版本的已核验记录。

地铁草稿提取可用 `--input` 显式指定本地 PBF，缺省依城市配置寻找切片。审核单顶部列出远距同名站，候选换乘仅含阈值以内的点对。建议步行和候车时间供审核填写。可保留不附换乘时间的物理合站。每条启用的站群、换乘和计费范围须填写证据 ID，并设 `needs_review: false`。其他项设 `enabled: false`。正式文件名按城市配置的 `metro_build.transfer_evidence` 保存。

## 官方票价与真值

```powershell
conda run --no-capture-output -n pytorch python -m backend.scripts.import_fare_evidence init-templates --output-dir data/local/wp4a_templates
conda run --no-capture-output -n pytorch python -m backend.scripts.import_fare_evidence import --metro data/local/transport/build/metro_nanjing.json --input data/local/operator_fares.csv --aliases data/local/station_aliases.json --output data/local/transport/fares_nanjing.json --unmatched data/local/fare_unmatched.json
conda run --no-capture-output -n pytorch python -m backend.scripts.build_fare_matrix --city nanjing --version fare-v1 --metro data/local/transport/build/metro_nanjing.json --evidence data/local/transport/fares_nanjing.json --output data/local/transport/build/fare_nanjing.json
conda run --no-capture-output -n pytorch python -m backend.scripts.import_fare_evidence verify --metro data/local/transport/build/metro_nanjing.json --fare data/local/transport/build/fare_nanjing.json --input data/local/independent_fare_truth.csv --report data/local/fare_verification.json
conda run --no-capture-output -n pytorch python -m backend.scripts.validate_metro_truth --city nanjing --metro data/local/transport/build/metro_nanjing.json --truth data/local/metro_truth.csv --truth-version metro-truth-v1 --report data/local/metro_truth_report.json
```

[空白模板](templates/wp4a/)包含票价、门到门真值和租金留出样本的 CSV 及 JSON。票价按成人全价填写分或元，计费里程用运营方公示的整数米。站名采用精确匹配。别名 JSON 的键是别名，值是已核验站点 ID 或 ID 数组。同名歧义可通过已核验的站点 ID 消解。未匹配与冲突均进入审计报告，导入命令返回非零。只有核验对称后才加 `--symmetric`。独立票价核验要求至少 50 个有向站对，任何偏差、重复抽样或复用矩阵证据 ID 都无法通过。

CSV 门到门真值需要显式 `--truth-version`。JSON 真值继续用 WP3 信封格式。WP1 的 `publish_release assess/publish --holdouts` 可读取两种留出格式。租金导入、质量预验收、发布和回滚参见 [WP1 交接](WP1_HANDOFF.md)。

## 性能压测

```powershell
conda run --no-capture-output -n pytorch python -m backend.scripts.benchmark_performance run --releases-dir releases --release-id 2026Q4-01 --city nanjing --layout 2br --queries 200 --concurrency 1 5 --report wp4a-output/performance.json --markdown wp4a-output/performance.md
conda run --no-capture-output -n pytorch python -m backend.scripts.benchmark_performance verify --releases-dir releases --release-id 2026Q4-01 --city nanjing --layout 2br --report wp4a-output/performance.json
```

省略版本时固定活跃指针。每场景、每并发级别默认 200 请求。单人与双人使用实测全量优化接口，工作地、预算与接驳组合由固定种子生成。公共静态测试对固定版本的 `/api/v1/cities` 响应先预热再实测命中。热力走应用接口。计时层为进程内 ASGI，记录有效 CPU、内存、进程峰值 RSS、矩阵规模、覆盖和失败分布。它不包含反向代理、TLS 或客户端网络时间。

`run` 可生成诊断跑分。生产验收用 `verify`，要求完整、通过守卫的发布证据及 2C4G 规格，并校验双人未命中 ≤1500 ms、静态命中 ≤300 ms、热力 ≤1000 ms。夹具与 `benchmark_seed` 无法通过。带发布目录和 ID 可复核清单哈希、版本及来源。独立部署层测量留给 WP4b。

## 发布案例

```powershell
conda run --no-capture-output -n pytorch python -m backend.scripts.export_case_report --releases-dir releases --release-id 2026Q4-01 --cases data/local/cases.yaml --output-dir wp4a-output/cases
```

案例清单为 JSON 或 YAML 数组。每项含文件安全的 `id` 和与 `OptimizeRequest` 同结构的 `request`。工作地可用公开 `station_name`、`station_id`，或用具名坐标与坐标系。可选 `--aliases` 接受按城市分组的站名别名映射。精确私人坐标和私人工作地名称只用于输入计算，不写入报告。

|案例|填写方式|
|---|---|
|双人场景一|南京，A 用新街口，B 用软件大道|
|双人场景二|南京，A 用元通，B 用仙林中心|
|单人阶梯|只填 A，可附 `hypothetical_curve_limit_minutes`|
|搬家回本|按接口填写 `moving` 的真实基准、一次性不可退成本与预期居住期限|
|无解诊断|填写要核验的预算和通勤约束，报告保留实际求解状态|

所有案例都要填写户型、预算、个人上限和适用接驳约束。HTML 自带折叠表格和时间阶梯滑块，可以离线打开。可读的测试或演示包、不可证明已发布的包及不可正式优化的单元会显示“非生产验收快照”。校验和或库结构损坏时，工具拒绝读取。也可显式加 `--fixture` 强制该标记。
