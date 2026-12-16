# v5 世界恢复内存实测（A + A2）

**6 GiB 的 Linux arm64 容器已跑通离线闭环。生产 amd64、完整服务负载和失败重试的容量仍待核实。** 各组实验独立记录，不能用 macOS RSS 或 Linux 单进程高水位推算生产主机余量。

## 2026-12-15 提交前 · macOS arm64 · 3e74a32 与 A + A2 工作树（实测日期待核实）

两组均完成恢复、首次 checkpoint、关闭、再恢复。修订号从 40619 到 40620，两次各有 124,516 条事件。改后整轮进程 RSS 高水位从 3,107.5 降至 2,685.3 MiB，减少 422.2 MiB（13.6%）。首次恢复从 107.14 秒缩短到 82.29 秒，首次 checkpoint 从 27.90 秒缩短到 20.24 秒。

### 峰值与容量判断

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

### 测量范围

- 基线是 `main` 与 `perf/restore-memory-a` 共有的 `3e74a32`。在当前工作树先跑原代码，再跑改后的相同流程。各用一个新 Python 进程，每个进程内连续恢复两次。
- 同一份 `yoake-mae` 备份，`world.json` 为 443,885,509 字节，另有 73 卷。脚本每次在指定的 `wj-run/` 下新建临时目录，只复制主文件和历史卷，锁、封卷、保存都在副本上进行。原备份不拿锁、不写入。报告不含存档内容。
- macOS arm64、CPython 3.14.7。生产是 Linux 容器、Python 3.12。用 `FileWorldStore` 和 `WorldLifecycleService.restore(start=False)`，传入离线判分器，不启动时钟、模型或状态轮询。显式 checkpoint 后正常关闭，指定 `CheckpointPolicy(on_close=False)` 避免关闭时再写一版。释放句柄并收集循环引用，再恢复、核对修订号、关闭。
- `scripts/bench_restore_memory.py:29–125` 以 `resource.getrusage` 取进程 RSS 高水位，同时每 20 ms 采样当前 RSS，并在阶段边界取值。某阶段刷新高水位时计入新纪录。其余阶段的峰值是采样下界，持有 GIL 的短时峰值可能漏采。父阶段包含子阶段，各行不能相加。脚本用普通函数包裹原调用，不用会保留参数的 Mock。
- 复跑命令为 `python -m scripts.bench_restore_memory /path/to/wj/worlds/yoake-mae /path/to/wj-run`，从仓库根运行。流程见 `scripts/bench_restore_memory.py:127–175`。

### 当时的测试记录

- 已用离线依赖构建 Dashboard，测试前确认工作树无 `.env` 并移除环境变量 `PNS_ADMIN_TOKEN`。运行 `PNS_REQUIRE_DIST=1 python -m unittest discover -s tests`，包含生产进程测试。
- `test_world_lifecycle`、`test_archive_segments`、`test_world3_picshare_s1` 共 189 项通过。调整故障注入点后，`test_world2_admission.SaveFaultTests` 的 7 项通过。
- `python -m unittest discover -s bench/tests -t .` 的 27 项通过。`compileall` 与 `git diff --check` 通过。
- 最终全量复跑共 2,946 项，耗时 161.122 秒。0 个断言失败、45 个错误、1 个跳过，结果为 **FAILED**。逐个检查错误堆栈，45 处均在绑定本机回环端口时出现 `PermissionError: [Errno 1] Operation not permitted`，涉及 24 个测试方法（含子用例）。其中 `test_deployment_package` 2 处、`test_deployment_process` 12 处、`test_provider_settings` 30 处、`test_siwc_profile` 1 处。无 `.env` 时本地密钥泄漏检查按设计跳过。
- 沙箱外重跑的审批请求返回 `approval request failed`，未给出进一步原因。没有更改网络用例或跳过它们。需在允许监听本机回环端口的环境重新通过全量测试。

上述结果保留当时的失败记录。A + A2 已于 12 月 15 日提交为 `92d3ee3`。

## 2026-12-16 · Linux arm64 · 92d3ee3 · 受限容器成功路径

据本次复核提供的实测记录，镜像为 `python:3.12.16-slim-bookworm`，容器限额 `--memory=6g`。首次恢复、checkpoint、关闭、再次恢复完成。修订号 40619 → 40620，两次均为 124,516 条事件。进程 RSS 峰值 **2,969 MiB**，cgroup `memory.peak` **4.08 GiB**，`memory.events` 的 `oom` 为 **0**。

本轮只覆盖 arm64 的成功路径。生产 amd64、真实内容绑定、时钟补跑、状态轮询、其他服务共存、Python 3.12 连续写失败后立即重试的 RSS 和 cgroup 峰值均待核实。事件数相等只能验证数量，完整状态另见下节。

## 2026-12-16 · macOS arm64 · 3e74a32 与 8d7e3be · 完整状态对照

使用 CPython 3.14.7 和 12 月 13 日停机备份 `yoake-mae`。从仓库根执行 `python scripts/verify_restore_equivalence.py /path/to/worlds/yoake-mae /path/to/run --base origin/main`。运行目录必须在源目录外。脚本用 git show 分别提取基线和 HEAD 的 pns 包，只向临时副本写入，独立进程依次检查基线冷恢复、修复版绑定前冷恢复、修复版 checkpoint 后冷恢复。与 RSS bench 分开运行。

对完整 `SessionState.to_dict()` 按 JSON 对象键排序，保留数组顺序和标量类型，分段计算 SHA-256。未列出的字段自动进入 session 段。信封的 revision、saved_at 不属于会话状态，另行检查修订号推进及重载。发现差异会输出段名及首个不同的字段路径或数组下标，退出码非零。未序列化的派生索引仍待核实。

基线与修复版首次均为 40619，修复版重载为 40620。三份各 124,516 条事件，**12 段全部一致**。下表每行的摘要同时适用于三份状态。

| 分段 | SHA-256 |
|---|---|
| events | `dc6314d401e89e8c352619b92878ac1d258a13939174fedd043bf76e68bf4868` |
| exposures | `19897532cb465a0c63f117e220829be91ccc0875fdfe23002240d1a46e470db9` |
| observations | `c2feaf43bf19e93579c46b7d26c8584e5efd1d2e0be6caf49f2c853da84378f5` |
| scheduler | `1b8b540090551f99d33033a505253870420241a89457eec1ebe8fe6c3668c84b` |
| agency | `f337ad3eb34987a416c8da40c20e9fd9f63bc2edbcd671bd9c08f118a93981ad` |
| memory | `c398ceeb76fa0b34562bf9002907b97c4a1d897fac62edad0413c58d007722fc` |
| world_state | `c01424ca6959759e5fe60f2b74e312e1a4b1ecebb86c4cbe94fcfcc23d13e55f` |
| histories、pending_corrections | `cceed640e73cb642ee3ff59674610851222aca8c39d200fad813a6c6e153d267` |
| time（anchor、time_events、补跑目标及操作） | `5df1363f8e157dcba8593672a469535c59dd99384a68b6416bb61c8fb1fb29c8` |
| content、cognition、rhythm_dispositions | `310e774e9f3c3e75b9269606ad2b53322e66c67956e5e5081ac90f9ca2e25efc` |
| consumed_browse_obs_index、claimed_browse_wake | `5a047e1fd6af4b917618da5d5f48359971eb102782eac5553422fe2232675e23` |
| session（含 arrangements、turns、stats、metadata 等其余字段） | `9a59fd7ab2cf925f8287592a8be2bb399c29021c24182ace4ac846e9ea7f6a1a` |

负对照另用未经绑定的小档。绑定时生命周期会补齐缺失的台词核验起点，重载后脚本报告 `world_state base != reloaded $.world_state.metadata.speech_occupancy_checked_from` 并以 1 退出。该字段保留在比较范围内。

### 失败路径与结构回归

- `f22ca9f` 在创建和 checkpoint 的同步保存期间，仅对当前线程正在写的、经 `_plain` 校验的独占快照关闭循环检测，退出时在 `finally` 恢复。外部 `save` 仍检查循环引用。
- `tests/test_world_lifecycle.py` 在真实编码器写到 metadata 时注入 ENOSPC。关闭自动 GC 后，`92d3ee3` 异常退出仍持有探针，修复版立即释放、保留旧档且能马上重试。另测外部存档构造后引入环会拒写。
- 四项结构测试在 `92d3ee3` 全过，在 `3e74a32` 全部失败（其中一项因缺少 `_owned` 参数而报错）。在临时副本保留接口、撤掉四处优化，四项测试全部报错或断言失败。去掉 owned 破坏容器身份，恢复时整体 deepcopy 使五段身份断言逐一失败，写盘改用公开 to_dict 触发禁止复制的断言，回退至基线 Picshare 分组使曝光日志读取两次。恢复优化后全部通过。

### 2026-12-16 · macOS arm64 · 8d7e3be · 测试

用 rsync 排除 .env 的临时副本，移除进程环境中的 PNS_ADMIN_TOKEN，保留 Dashboard 构建产物。首轮所选环境缺 PyJWT，运行 2,891 项，2 个失败、456 个错误、1 个跳过。两处失败及 411 个错误涉及 jwt 缺失，其余 45 个错误涉及回环端口。换用已有 PyJWT 2.15.1 的本地环境重跑。

`PNS_REQUIRE_DIST=1 python -B -m unittest discover -s tests` 两次均运行 2,954 项。首次（197.945 秒）0 个断言失败、45 个错误、1 个跳过。最终版加 -v 复跑（186.968 秒）1 个断言失败、45 个错误、1 个跳过。无 .env 的本地密钥检查按设计跳过。45 个错误均在绑定回环端口时被沙箱拒绝，分布为 test_deployment_package 2、test_deployment_process 12、test_provider_settings 30、test_siwc_profile 1。沙箱外重跑及本机 Docker 复测审批均返回 `approval request failed`。全量仍未通过。bench/tests 的 27 项全过。

最终版全量唯一断言失败为 `test_auth_api.GuardLookupTests.test_break_glass_does_not_queue_behind_stuck_lookups`，耗时 217.4 ms，阈值 150 ms。失败后单独启动三个进程各跑一次该方法，3/3 通过。此前独立跑整组 GuardLookupTests 三次，每次 9 项全过。偶发超时的原因待核实。

## 92d3ee3 实现边界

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

| 测试文件 | 检查内容 |
|---|---|
| `tests/test_world_lifecycle.py` | 用弱引用检查进入重放前临时输入已释放、发布前信封已释放。旧实现会在第一个检查处失败。 |
| `tests/test_world3_picshare_s1.py` | 有基准且无 Picshare 事件时，伪造未知子类型指向不存在或类型不符的来源都被拒绝。合法作者观察之外再塞一条自称普通消息的观察，也会在正向重算时被拒绝。 |
| `tests/test_archive_segments.py`、`tests/test_world_lifecycle.py` | 重复恢复不改原档。事后改封存和活动事件、曝光、观察、提案、安排证据、投递箱及元数据，不污染已恢复状态。 |
| `tests/test_world_lifecycle.py` | 两个公开构造入口隔离输入并归一化元组。v2/v3 迁移成功和中途失败都不回写。 |
| `tests/test_world_lifecycle.py` | 未使用字段中的非有限数和超深嵌套仍拒绝。带非 BMP 字符的输出与原编码逐字节一致，编码失败保留旧版且无残留。取快照后推进时钟、修改活状态不会改变该版，非法快照拒写。 |

另有一处既有故障测试调整。`tests/test_world2_admission.py:426–428` 将故障注入点从已退出写盘路径的公开 `WorldArchive.to_dict` 移到实际编码入口 `json.dump`。原断言保留，要求入住已提交、查询不补存、同一操作重试后耐久且事件序号不变。
