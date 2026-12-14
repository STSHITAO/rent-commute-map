# 聚合数据发布与回滚

双城研究接口和正式发布独立运行。正式数据发布须通过来源、数据质量、交通和审批证据核验。查看[最新进度](../../PROGRESS.md)。

## 发布路径与边界

1. backend/scripts/publish_release.py 的 assess 按独立单元计算质量和留出分层。prepare 与 publish 均调用 backend/app/db/release_publisher.py 的 ReleasePublisher.publish。前者在本地私有目录另存候选快照、清单和 binding.json，不写活跃指针。正式流程先读同一事务内的租金、真实观测日期和批次，再校验暂存产物，重算候选摘要，执行 production_preflight.verify，最后写不可变版本、私有台账、回执及原子指针。没有生产跳过开关。
2. 原 release_guards.validate_release 继续核来源资格、必采区、采样窗、城市总量、每户型合格小区、坐标、挂牌级误差、严格表结构、白名单、实物摘要、聚合数量和交通引用。未合格单元不替换原合格快照。保留单元同样需要新包的绑定证据。交通更新按新图运营站重新测算 15 分钟合格小区覆盖，不刷新租金日期。旧地铁版本的站点汇总不得当作新版本统计。
3. 最终包仅含租金聚合库 rent_map.db、逐单元质量、交通图、票价、接驳、地点及清单。合规审查、原始材料、匹配和留出保留本机。候选目录为 data/local/wp4b/candidates/<release_id>/。候选与发布重建必须在首次发布的当地同一日，组装时刻固定以重现哈希。如跨日或改变输入，换新 ID 重建和重审。窗口必须同季度，首次发布为结束后第 1 至 14 天。超过 14 天触发 LATE_FIRST_RELEASE 拦截，保留旧候选，重新评估采样，不回填。按 observed_to 计龄的 0–90、91–120、超过 120 天规则继续执行。
4. 证据以城市/户型/租赁类型/价格类型作键，例如 nanjing/1br/entire/listing。每个键独立绑定 UnitPlan、批次 ID、输入和元数据 SHA-256、观测日、留出与跨源映射摘要。总绑定还有城市配置、来源表、清单、交通、票价、接驳、地点、算法及每个产物描述。用 prepare 返回的 binding_sha256。它是规范化 JSON 的摘要，不等于含换行的文件摘要。
5. 回滚读取 .release-receipts/<id>.json 和 <id>.preflight，重新核验历史包、现有配置及证据。缺台账、外部材料被改动、来源失效或验证失败均不会写指针。老版本无 WP4B 台账不能直接回滚，须重新审查。部署端仅分发通过验收的聚合包和对应指针，发布端应保存本地证据及备份。

## 每单元六份材料

在候选根目录下建立与单元键同名的四级子目录。每份报告原始文件字节使用小写十六进制 SHA-256。独立核验者在根目录保存 approval.json，字段为 binding_sha256、非空 reviewer、reports。reports 的键为全部候选单元键，每个值为以下六个文件名去掉 .json 后到文件 SHA-256 的映射，不能缺项。程序读取实物复算。清单键、字段与维度详见 production_preflight.inputs、binding、validate_unit、review。

|文件|依据和检查|
|---|---|
|collection.json|从实际正式全城页级审计取得 campaign_id、与 binding.json 单元 batches 一致的 batch_inputs、gaps 空列表、unreviewed 为 0、entity_audit_passed 和 holdout_independence_reviewed 的明确结论。rounds 按 1、2 列 round_no、date、declared_pages、done_pages、complete。要求非空逐轮全页完成、日期在同一窗且递增，并在去重前的同户型有效观测日中存在。试采 partial 不能转为完成证明。|
|compliance.json|人工核对 review_id、production_use、privacy、attribution、license、zero_simulated、operating_network_verified。需原始授权、换乘及运营核验材料和抽检链路支持，不能因程序可读而自认许可。|
|metro.json|独立测试输出及校准清单摘要。城市、交通版本、图哈希及 100/5/10 门槛，未评记录为零。|
|fare.json|独立官方方向、输入与命中数一致且 ≥50，偏差清单为空。校验版本、交通与票价文件摘要及真值摘要格式。|
|optimization.json|固定清单、户型、非夹具、案例摘要、单人与双人全量穷举一致、无路由失败。校验有向站对、可行路线、best_value 比例的计数关系及缺价、等时未核比例。实际案例场景完整性仍需人工核对。|
|performance.json|同一候选的 2C4G、并发 1 和 5、8 种负载、每组至少 200 条、零错误、全量路由核算、P95 目标、版本及首发时间、来源和覆盖一致。禁止把已发布版本或夹具实测挪作候选报告。|

审查是本地文件与人员可信边界。摘要能识别错绑、遗漏和审查后的改动。它不验证审查者真实身份，也无法独立证明外部输入的真实性。真实合同、采样完整性、坐标正确性、独立性和许可仍需人工核原件。不要自动生成批准意见。尚无获准的全城切片树，collection.json 必须待正式采样后形成。证据缺失时保持阻塞。

## 运行与回滚手册

在仓库根目录的 PowerShell 中按实际版本设置变量。以下仅适用于已核准物料，未对生产实跑。先按 [WP1](../../WP1_HANDOFF.md) 入库，依据 [WP3](../../WP3_HANDOFF.md) 核验交通图与票价，准备 traffic.json 相对文件映射。版本号与路径仅示意，每次换新 ID。准备前在离线配置核准服务区、必采区和相应开放户型，不提前更改在服配置。

```powershell
$env:PYTHONUTF8='1'
$id='nj-reviewed-candidate-01'
$inputs=@('--plans','data/local/units.json','--holdouts','data/local/holdouts.json','--matches','data/local/matches.json','--traffic','data/local/traffic.json')
$version=@('--release-id',$id,'--algorithm-version','wp4b-01')
python -m backend.scripts.publish_release assess @inputs --report data/local/wp4b/quality.json
python -m backend.scripts.publish_release prepare @version @inputs --report data/local/wp4b/prepare.json
```

确认 prepared 为真。准备的根目录不包含活跃指针。下例针对一个单元，全部保留及新增单元均需实测。实际证据置于 data/local/wp4b/verified/ 中。命令示例要求校准和真值为 JSON。各次实测前后复核输入摘要。性能命令在目标资源上用相同候选内容执行。

```powershell
$c="data/local/wp4b/candidates/$id"
$a="$c/releases/$id/traffic/nanjing"
$u="$c/nanjing/1br/entire/listing"
$v='data/local/wp4b/verified'
$pinned=@('--releases-dir',"$c/releases",'--release-id',$id)
python -m backend.scripts.validate_metro_truth --city nanjing --metro "$a/metro.json" --truth "$v/metro_truth.json" --calibration "$v/calibration.json" --report "$u/metro.json"
python -m backend.scripts.import_fare_evidence verify --metro "$a/metro.json" --fare "$a/fare.json" --input "$v/independent_pairs.csv" --report "$u/fare.json"
python -m backend.scripts.audit_optimization @pinned --city nanjing --layout 1br --cases "$v/1br.json" --report "$u/optimization.json"
python -m backend.scripts.export_case_report @pinned --cases "$v/1br.json" --output-dir "$u/cases"
python -m backend.scripts.benchmark_performance run --candidate @pinned --city nanjing --layout 1br --queries 200 --concurrency 1 5 --report "$u/performance.json" --markdown "$u/performance.md"
python -m backend.scripts.benchmark_performance verify --candidate @pinned --city nanjing --layout 1br --report "$u/performance.json"
```

完成独立复核和 approval.json 后才执行下列第一条。在合规的本地验收环境核对 active_manifest.json 与 .release-receipts 的版本和清单摘要，保持已固定请求继续读原版本，对新请求核实租金、交通、票价和算法版本一致。有第二个通过验收的包时才以第二条切回已知历史 ID。失败时保留证据，禁止手工覆盖活跃指针。

```powershell
python -m backend.scripts.publish_release publish @version @inputs
python -m backend.scripts.publish_release rollback --release-id nj-reviewed-prior
```
