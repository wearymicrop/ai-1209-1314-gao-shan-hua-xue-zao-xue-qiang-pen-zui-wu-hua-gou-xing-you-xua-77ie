> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# snowgun-opt · 高山滑雪造雪枪喷嘴雾化构型优选微批梯度累积与批不变引擎

面向高山雪场多雪道造雪枪喷嘴雾化构型优选场景的 Python 3.11 纯标准库批处理数值对齐服务。引擎基于 `10^12` 缩放定点数整数累加器与二进制指数规范缩放，实现多雪道微批梯度累积、停枪空位掩码、冻堵异常雪道拦截、临界湿球工况保留以及 SQLite WAL 乐观锁快照回滚。

## 快速开始（本机 Python 3.11 直跑）

项目无任何第三方依赖，可在本机 Python 3.11+ 环境直接运行测试与 CLI 诊断命令：

```bash
# 1. 执行 unittest 全量单测
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 2. 执行 pytest 快速回归
PYTHONPATH=src pytest -q

# 3. 执行造雪构型优选演示、吞吐基准与故障回放
PYTHONPATH=src python3 -m snowgun_opt.cli demo --batch-span 3
PYTHONPATH=src python3 -m snowgun_opt.cli bench --items 400 --batches 8
PYTHONPATH=src python3 -m snowgun_opt.cli fault-replay
```

## 七模块物理隔离架构

全部业务模块遵循严格有向无环图（DAG：`resort_store -> slope_intake -> wetbulb_scale -> nozzle_reduce -> spray_accum -> ice_guard -> config_reconcile`）：

- `resort_store`：SQLite WAL 优选策略代次表、定点数权重快照、幂等重放键表、冻堵预警与回滚日志。
- `slope_intake`：多雪道工况遥测接入、停枪空位掩码、截止时间窗裁剪与规范去重。
- `wetbulb_scale`：湿球温度、水气压比、核子喷嘴孔径、雾化射程的版本化定点数缩放与极端指数防上下溢。
- `nozzle_reduce`：多雪道分片精排打分与梯度归约，基于 `10^12` 整数刻度和规范排序归并确保结合律等价。
- `spray_accum`：喷嘴构型权重微批梯度累积、权重衰减步进与策略代次隔离。
- `ice_guard`：冻堵高危雪道降权或阻断，同时对临界湿球区间（`-2.5°C ~ -0.5°C`）的稳定构型实施专项保留；每枪处置刻度（`BLOCKED=0` / `MARGINAL_SHIELDED=1` / 其余取雪道缩放）作为排位审计值与梯度累加权重的唯一同源 `gun_scales`，并输出雪道级联防（Joint Defense）决策与依据。
- `config_reconcile`：护栏前后排序对账（含“降权不得抬高原本落后高风险构型”的无反超不变量）、五态等价回放与 `O(N)` 吞吐/P95/内存基准。

## 防冻处置与联防决策不变量

1. **排位与权重同源**：`IceGuardScreen.screen_reduction` 对每支枪给出唯一 `scale_used` 并汇总为 `GuardedConfigResult.gun_scales[(piste_zone, gun_tag)]`；`SnowgunOptimizationEngine` 与五态对拍均把该映射传入 `SprayGradientAccumulator`。硬冻堵枪（`BLOCKED`，刻度 0）既不进梯度分子也不进均值分母，即“退出更新”；临界湿球保护枪（`MARGINAL_SHIELDED`，刻度 1）保留完整贡献；普通枪按雪道 `PASS=1.0` / `DAMPENED=dampen_scale` 加权。
2. **降权不反超**：护栏排位以归约器规范原始分序（`-raw_score_ticks, piste_zone ASC, gun_tag ASC`）为保留段裁决权威，`BLOCKED` 一律沉到榜尾；乘性降权只体现在 `effective_*` 审计值与更新权重上，因此带负分的低分高风险构型不会因 `raw * scale` 向零收缩而反超健康构型。`RankingReconcileReport.rank_invariant_ok` 对该结构做自动校验。
3. **分批/整批一致**：单条、微批、整批、乱序、空位填充五态的护栏排位标签、`gun_scales` 加权后的系数刻度与联防决策完全一致（0 tick 漂移）；引擎入口对 `batch_span=1 / 微批 / 整批` 同样给出相同排位与 `coeff_ticks`。
4. **联防由系统裁决并给出依据**：`ice_guard.joint_defense.decide_joint_defense` 对每条雪道评估“已拦截冻堵枪 / 雪道降权或阻断 / 放行编队均值与峰值风险 / 临界湿球窗口”等触发码，结合联防产量损失率（`joint_yield_loss_rate`）与风险规避收益做确定性成本-收益裁决，输出 `JointDefenseDecision`（`activate`、`action`、`trigger_codes`、`basis` 中文依据、`evidence` 结构化指标、预计产量损失与风险暴露前后值）。已发生冻堵拦截时默认安全优先强制联防（`joint_safety_preempts_cost` 可关）；低暴露或产量代价占优时维持放行并说明原因。裁决随 `/api/nozzle/rank` 响应的 `joint_defense` 字段返回，并写入 `opt_event_log` 审计。
5. **性能与内存**：新增映射与联防裁决均为 `O(N)` 常量因子扫描，不引入额外排序或数据拷贝；`bench` 的吞吐/P95/`peak_heap_kb` 与修复前同量级。

## 关键工程特性

- **零漂移五态等价**：单条流、微批切分、整批运行、乱序重排与注入停枪空位五种模式输出完全一致的定点数刻度与排名序列。
- **极端尺度与退化轴保护**：大偏移输入（`1e9 + delta`）、极端量级（`1e120` / `1e-120`）以及恒定零方差维度均在纯整数指数域中安全归一。
- **并发冲突与回滚无脏残留**：乐观锁冲突拒绝时同步还原内存权重；回滚到历史代次时彻底清空未提交梯度缓冲。
- 完整架构演进边界与数据契约请参阅 `docs/DESIGN.md` 与 `docs/SPEC.md`。

## HTTP 诊断服务与接口

本地启动标准库 `ThreadingHTTPServer` 服务：

```bash
PYTHONPATH=src python3 -m snowgun_opt.cli serve --host 127.0.0.1 --port 8000
```

公开端点：`GET /healthz`、`GET /routes`、`GET /api/nozzle/state`、`POST /api/nozzle/rank`、`POST /api/nozzle/rollback`、`POST /api/nozzle/policy`、`POST /api/nozzle/parity`。

## 可选容器部署

如需通过容器拉起单实例服务（宿主机端口 `18523` 映射至容器 `8000`）：

```bash
docker compose up -d --build
curl -s http://127.0.0.1:18523/healthz
docker compose down --remove-orphans
```
