# v5 世界恢复内存实测（A + A2）

**建议在 6 GB 限额下复测，暂不放行 8 GB 主机上线。** 两组均完成恢复、首次 checkpoint、关闭、再恢复。修订号从 40619 到 40620，两次各有 124,516 条事件。改后整轮进程 RSS 高水位从 3,107.5 降至 2,685.3 MiB，减少 422.2 MiB（13.6%）。首次恢复从 107.14 秒缩短到 82.29 秒，首次 checkpoint 从 27.90 秒缩短到 20.24 秒。

## 峰值与容量判断

各阶段 RSS 单位为 MiB，耗时单位为秒。每组一次实测，数值受操作系统内存压力和缓存影响。

| 阶段 | 基线 RSS | 改后 RSS | 基线耗时 | 改后耗时 |
|---|---:|---:|---:|---:|
| 首次 load | 2506.9 | 2218.9 | 18.75 | 11.99 |
| 首次 archive.from_dict | 1982.8 | 1652.1 | 10.15 | 3.01 |
| 首次 attach_history | 2475.4 | 2218.9 | 3.25 | 4.24 |
| 首次 restore_state | 2924.0 | 2685.3 | 55.49 | 43.41 |
| 首次 session.from_dict | 2924.0 | 2685.3 | 44.66 | 40.79 |
| 首次 world2 replay | 1066.5 | 1879.3 | 2.94 | 2.47 |
| 首次 publish | 1865.4 | 2390.0 | 32.06 | 26.50 |
| 首次 restore total | 2924.0 | 2685.3 | 107.14 | 82.29 |
| 首次 checkpoint | 2418.5 | 2532.0 | 27.90 | 20.24 |
| 首次 close | 1983.7 | 1883.2 | 0.07 | 0.06 |
| 再次 load | 2579.5 | 2206.0 | 16.47 | 14.47 |
| 再次 archive.from_dict | 2196.7 | 1530.7 | 8.86 | 4.31 |
| 再次 attach_history | 2579.4 | 1680.4 | 3.31 | 5.49 |
| 再次 restore_state | 3107.5 | 2288.9 | 53.82 | 48.19 |
| 再次 session.from_dict | 3107.5 | 2288.9 | 43.45 | 45.48 |
| 再次 world2 replay | 1239.7 | 1683.1 | 2.90 | 2.55 |
| 再次 publish | 2073.5 | 2123.5 | 30.03 | 27.11 |
| 再次 restore total | 3107.5 | 2288.9 | 100.95 | 90.25 |
| 再次 close | 1621.9 | 1237.7 | 0.07 | 0.06 |

首次重放、发布及 checkpoint 的采样 RSS 分别上升 812.8、524.6 和 113.5 MiB。阶段值包含当时仍驻留的全部进程内存，不能由它倒推某一段分配了多少对象。改后最高点出现在首次 SessionState 构造，原始日志与领域对象仍会同时存在。完整事件历史和派生表仍常驻内存，历史继续增长会减少余量。

macOS 压缩或换出页面时，RSS 单独用于估算 Linux 容器需求有偏差。补测同一进程的 `proc_pid_rusage(RUSAGE_INFO_V4).ri_lifetime_max_phys_footprint`，基线由外部采样器在首次发布期间开始读取累计峰值并跟到进程退出，改后由脚本在阶段结束时读取。基线在 checkpoint 期间升至 **5,727.8 MiB**，改后首次恢复达到 **3,391.7 MiB**，其后未再刷新，下降 **40.8%**。该指标和 RSS 统计范围不同，不应相加。

按 6 GB 十进制约 5,722 MiB 计算，改后与较大的 footprint 指标相差约 2,330 MiB。这个差额支持进行受限验证。此次没有施加 Linux cgroup 限额，也没有同时运行生产服务的内容绑定、时钟补跑和状态查询。放行前应在生产 Python 3.12、同一启动配置和 6 GB 限额下用副本重走闭环，检查容器的 `memory.peak`、`memory.events` 与同时运行的其他服务，确认没有 OOM、仍有余量。大档恢复期间应避免额外轮询触发重复加载。

## 测量范围

- 基线是 `main` 与 `perf/restore-memory-a` 共有的 `3e74a32`。在当前工作树先跑原代码，再跑改后的相同流程。各用一个新 Python 进程，每个进程内连续恢复两次。
- 同一份 `yoake-mae` 备份，`world.json` 为 443,885,509 字节，另有 73 卷。脚本每次在指定的 `wj-run/` 下新建临时目录，只复制主文件和历史卷，锁、封卷、保存都在副本上进行。原备份不拿锁、不写入。报告不含存档内容。
- macOS arm64、CPython 3.14.7。生产是 Linux 容器、Python 3.12。用 `FileWorldStore` 和 `WorldLifecycleService.restore(start=False)`，传入离线判分器，不启动时钟、模型或状态轮询。显式 checkpoint 后正常关闭，指定 `CheckpointPolicy(on_close=False)` 避免关闭时再写一版。释放句柄并收集循环引用，再恢复、核对修订号、关闭。
- `scripts/bench_restore_memory.py:29–125` 以 `resource.getrusage` 取进程 RSS 高水位，同时每 20 ms 采样当前 RSS，并在阶段边界取值。某阶段刷新高水位时计入新纪录。其余阶段的峰值是采样下界，持有 GIL 的短时峰值可能漏采。父阶段包含子阶段，各行不能相加。脚本用普通函数包裹原调用，不用会保留参数的 Mock。
- 复跑命令为 `python -m scripts.bench_restore_memory /path/to/wj/worlds/yoake-mae /path/to/wj-run`，从仓库根运行。流程见 `scripts/bench_restore_memory.py:127–175`。

## 实现边界

下表文件路径相对 `pns/runtime/`。仍写 v5，读取 v2–v5，不调整分卷规则、全量历史、各日志顺序或发布前校验。

| 改动 | 位置 | 行为与保留的约束 |
|---|---|---|
| A · 释放恢复输入 | `persistence/archive.py:793–818` | `SessionState.from_dict` 成功后立即释放临时根。身份、时钟、孤儿曝光和 WORLD-2 互验仍读恢复出的状态。 |
| A · 释放信封 | `persistence/lifecycle.py:1114–1119,1141–1172` | 提取 revision、saved_at、segments 后释放 archive，早于绑定、publish 及两种恢复期 checkpoint。 |
| A · Picshare 正向索引 | `world2_replay.py:59–90,129–172` | 从真实事件类型取 ID，只收集指向这些 ID 的判定和观察，保持列表顺序，逐事件取出比较。无 Picshare 事件时跳过正向分组。仍反向检查全部曝光和所有声明为 `picshare.*` 的观察，包含未知子类型。 |
| A · 封存事件 | `persistence/archive.py:785–794` | 新建拼接列表，只借用条目。仍由 EventStore 检查严格整数序号、顺序和身份，Event 重新深冻结 payload 与 provenance。 |
| A2 · 读取 | `persistence/store.py:296–315`、`persistence/archive.py:82–118,318,621–664` | 顺次释放原字节和解码文本。接管新解析的普通 dict/list，仍逐项检查深度、键类型、有限数值和纯数据形状。公开构造默认复制，元组仍转列表。 |
| A2 · 恢复输入隔离 | `persistence/archive.py:62–64,777–794` | 只借用 events、observations、exposures、scheduler、agency。这些解析器重建记录并冻结嵌套数据。v2/v3 迁移时额外深拷贝 Agency，根字段独立。其余字段和未来新增字段保守复制，防止自由字段被会话直接引用。 |
| A2 · 快照 | `persistence/lifecycle.py:602–610,691–701,928–936`、`persistence/archive.py:535–572,603–617` | 仍在事务边界内取独立快照。只对内部快照复用上述五段新生成的容器，仍校验全树。公开 to_dict 返回独立深拷贝。 |
| A2 · 写盘 | `persistence/store.py:401–457` | 只读快照，json.dump 按原参数分块写 UTF-8 临时文件。flush 后按文件大小记字节数，保留文件 fsync、原子替换、目录同步和失败清理。 |

## 新增回归

| 文件及行号 | 检查内容 |
|---|---|
| `tests/test_world_lifecycle.py:208` | 用弱引用检查进入重放前临时输入已释放、发布前信封已释放。旧实现会在第一个检查处失败。 |
| `tests/test_world3_picshare_s1.py:966,981` | 有基准且无 Picshare 事件时，伪造未知子类型指向不存在或类型不符的来源都被拒绝。合法作者观察之外再塞一条自称普通消息的观察，也会在正向重算时被拒绝。 |
| `tests/test_archive_segments.py:71`、`tests/test_world_lifecycle.py:258` | 重复恢复不改原档。事后改封存和活动事件、曝光、观察、提案、安排证据、投递箱及元数据，不污染已恢复状态。 |
| `tests/test_world_lifecycle.py:244,275` | 两个公开构造入口隔离输入并归一化元组。v2/v3 迁移成功和中途失败都不回写。 |
| `tests/test_world_lifecycle.py:460,476,1212` | 未使用字段中的非有限数和超深嵌套仍拒绝。带非 BMP 字符的输出与原编码逐字节一致，编码失败保留旧版且无残留。取快照后推进时钟、修改活状态不会改变该版，非法快照拒写。 |

另有一处既有故障测试调整。`tests/test_world2_admission.py:426–428` 将故障注入点从已退出写盘路径的公开 `WorldArchive.to_dict` 移到实际编码入口 `json.dump`。原断言保留，要求入住已提交、查询不补存、同一操作重试后耐久且事件序号不变。

## 测试与提交

- 已用离线依赖构建 Dashboard，测试前确认工作树无 `.env` 并移除环境变量 `PNS_ADMIN_TOKEN`。运行 `PNS_REQUIRE_DIST=1 python -m unittest discover -s tests`，包含生产进程测试。
- `test_world_lifecycle`、`test_archive_segments`、`test_world3_picshare_s1` 共 189 项通过。调整故障注入点后，`test_world2_admission.SaveFaultTests` 的 7 项通过。
- `python -m unittest discover -s bench/tests -t .` 的 27 项通过。`compileall` 与 `git diff --check` 通过。
- 最终全量复跑共 2,946 项，耗时 161.122 秒。0 个断言失败、45 个错误、1 个跳过，结果为 **FAILED**。逐个检查错误堆栈，45 处均在绑定本机回环端口时出现 `PermissionError: [Errno 1] Operation not permitted`，涉及 24 个测试方法（含子用例）。其中 `test_deployment_package` 2 处、`test_deployment_process` 12 处、`test_provider_settings` 30 处、`test_siwc_profile` 1 处。无 `.env` 时本地密钥泄漏检查按设计跳过。
- 沙箱外重跑的审批请求返回 `approval request failed`，未给出进一步原因。没有更改网络用例或跳过它们。需在允许监听本机回环端口的环境重新通过全量测试。

**提交列表为空。** 全量测试未通过，遵守提交前置条件，所有改动留在 `perf/restore-memory-a` 工作树，HEAD 仍为 `3e74a32`。未推送。
