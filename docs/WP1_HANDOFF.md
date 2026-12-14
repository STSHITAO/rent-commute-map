# WP1 季度采样与发布交接

本地观测默认写入 `data/local/raw_observations.db`。采集输入、匹配证据和留出样本保存在本地。线上应用通过 `active_manifest.json` 固定一个只读聚合版本。生产发布由 `ReleasePublisher` 从原始观测重新统计，演示库和月度统计不作为发布输入。

## WP4 准备输入

- 在 `config/data_sources.yaml` 核验并登记真实授权及用途。生产聚合要求 `production_aggregation`，留出核验要求 `validation`。来源模板默认待批准。以文件交接的来源可以用空 `acquisition_url`，授权依据仍必填。
- 在城市 YAML 核验服务范围，填全 `rent_collection.required_districts` 的规范区县名称。默认空清单会阻止整城验收。每个发布单元必须有完整批次的区县声明，并且每个必采区县都有有效匹配样本。通过审核的户型再纳入 `open_layouts`。
- 住宅目录文件为 JSON 数组。每项包含 `community_id, name, aliases, district, subdistrict, lat, lng, coord_type, coordinate_source, verification_status, catalog_version`。同名异地使用不同 ID。只有已核验目录可自动匹配。补录坐标变更需要新目录版本。
- 批次 JSON 含 `batch_id, source_id, city, window_from, window_to, declared_scopes, started_at, finished_at, status`，可携带 `input_sha256`。每项 `declared_scopes` 含 `district, layout, rental_type, price_type`。原始行提供 `source_listing_id, observed_at, layout, rental_type, price_type, listing_status, monthly_rent`。另附 `area_sqm`、核验的 `community_id` 或小区名、区县与坐标。未知口径或无法唯一匹配的有效身份进入待核验队列。部分批次可以追加后重试，相同文件与元数据重跑幂等。
- `units.json` 是待替换单元数组。每项包含 `city, layout, rental_type, price_type, rent_version, window_from, window_to, batch_ids, review_id`。样本窗按城市时区计，含首尾须为 7～14 天，窗口结束后在同一季度首次发布。可以在计划中纳入其他同窗整租挂牌批次，以独立核对整城 3,000 条门槛。
- `holdouts.json` 是独立留出数组。每项包含 `city, layout, rental_type, price_type, source_id, source_listing_id, community_id, monthly_rent, evidence_id, observed_at`。观测时间使用带偏移的 RFC 3339，同窗且训练与留出必须来自独立来源族（登记表 source_family）。预测值取该合格小区的训练期租金中位数。 `matches.json` 可登记已核验的跨来源同一房源，结构为 `[{evidence_id, listings: [{source_id, source_listing_id}]}]`。留出身份按同一匹配表与入选批次比对。
- `traffic.json` 以城市 ID 为键，每条提供 `metro_path, fare_path, access_path, places_path` 和对应的 `*_version`。路径相对于该 JSON 所在目录。产物按 [WP3 交接](WP3_HANDOFF.md) 构建。覆盖率按服务区运营物理站与住宅侧 15 分钟模型计算，面积分位数需要至少 3 条有效面积样本。

### 本地命令

在仓库根目录运行。以下路径仅演示已审核输入。WP4B 的 publish 必须先对相同参数执行 prepare，在隔离候选旁完成独立验收与绑定审查。交通更新也要重新验收。详见[预检与回滚](reports/wp4b/WP4B_5_RELEASE_ACCEPTANCE_REPORT.md)。

```powershell
conda run --no-capture-output -n pytorch-gpu python -m backend.scripts.etl_rent_data import-catalog --city nanjing --input data/local/catalog_nanjing.json
conda run --no-capture-output -n pytorch-gpu python -m backend.scripts.etl_rent_data import-batch --batch data/local/batch.json --input data/local/observations.jsonl
conda run --no-capture-output -n pytorch-gpu python -m backend.scripts.publish_release assess --plans data/local/units.json --holdouts data/local/holdouts.json --matches data/local/matches.json --traffic data/local/traffic.json --report data/local/quality.json
conda run --no-capture-output -n pytorch-gpu python -m backend.scripts.publish_release publish --release-id 2026Q4-01 --algorithm-version wp3 --plans data/local/units.json --holdouts data/local/holdouts.json --matches data/local/matches.json --traffic data/local/traffic.json
conda run --no-capture-output -n pytorch-gpu python -m backend.scripts.publish_release publish --release-id 2026Q4-02 --traffic data/local/traffic_v2.json
conda run --no-capture-output -n pytorch-gpu python -m backend.scripts.publish_release rollback --release-id 2026Q4-01
```

`assess` 返回逐单元报告。未通过的单元保留此前合格版本。交通或算法单独更新沿用租金元数据，旧站点汇总只有在地铁版本匹配时展示。 `coverage_metro_version` 标记质量报告使用的地铁版本。

发布器在同一目录下先打包并校验，再原子切换活跃指针。保留发布机上的 `.release-receipts` 和私有验收目录 `data/local/wp4b/candidates`，供回滚校验历史清单及审查证据。部署服务所需的是已校验的 `releases/<release_id>` 和活跃指针。原始库、批次目录、跨源匹配及独立留出数据留在本地。

待匹配记录可用 `etl_rent_data resolve --unmatched-id ID --community-id ID` 核验转正，必要时通过 `--corrections` 提供结构化口径修订。旧版月统计入口显式使用 `etl_rent_data legacy-demo`，模拟生成器默认使用独立的 `benchmark_rent_map.db`。
