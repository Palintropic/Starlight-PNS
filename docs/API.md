# PNS Dashboard API

`scripts/server.py` 是 PNS 的唯一服务入口，提供本文档列出的所有 HTTP/WebSocket 接口。

**鉴权与授权见第 6 节。** 简单说：默认拒绝——除了一份显式的公开清单（健康检查、登录三条、
前端静态资源），其余每一条路径（含 `/ws/run`）都要求一个已认证主体；而"能做什么"由角色的
scope 决定，非安全方法默认要求 `operate`。既没配管理凭据、账户库里也没有账户的本地开发
服务器行为不变（不鉴权）；生产模式下缺凭据或缺管理员的进程根本起不来。

所有 JSON 请求/响应均为 `application/json`，字符编码 UTF-8。

HTTP 请求体最大 1 MiB，超过返回 413 `body_too_large`。没登录的请求仍然先返回 401。

本地开发服务器默认只监听 `127.0.0.1`；要让局域网里的设备连进来，启动时设 `PNS_HOST=0.0.0.0`。生产模式默认监听所有网卡，对外范围由 Compose 的 `PNS_BIND` 决定。

---

## 1. 实时对话生成

### `WS /ws/run`

建立连接后，客户端先发送一条 JSON 作为运行参数，服务端随即开始多轮对话循环，每个阶段推送一条消息。

**身份复核。** 守卫只在握手时认一次身份，所以这条连接自己还要复核：收到参数后、每次生成前、每次判分前、写入判分结果前，都检查当前主体是否仍有 `operate`（结果缓存 5 秒，查询超过 2 秒按拒绝）。

- 收到参数时已失效：一条 `{"type": "error"}`，然后关闭（1008），不建会话。
- 跑到一半失效：一条 `{"type": "stopped", "reason": "authorization_lost"}`，然后关闭（1008），之后不再发别的消息。这一轮的候选输出不写判分记录、不进世界；已提交的轮次照常存进历史。
- 上限：不再发起新的模型调用、不再提交结果，最多 5 秒缓存加 2 秒查询超时。已经发出去的那次模型调用不打断，所以连接真正关闭要等它返回。

**客户端 → 服务端（连接建立后立即发送一次）**

```json
{
  "scene": "gate",
  "max_turns": 8,
  "max_tokens": 1024,
  "temperature": 0.85,
  "api_delay": 1.0
}
```

所有字段可省略，缺省值：`scene` = 当前 `DEFAULT_SCENE`，`max_turns=8`，`max_tokens=1024`，`temperature=0.85`，`api_delay=1.0`。Router 评估模型独立读取 `EVALUATOR_MODEL`（再回退到 `MODEL`）。这些缺省值取自会话开始那一刻生效的配置快照，并在整个会话生命周期里保持不变——中途重载配置不会改变已经开跑的会话。

**服务端上限。** 超出时返回一条 `{"type": "error"}` 然后关闭，不会悄悄截到上限：

| 参数 | 范围 |
|---|---|
| `max_turns` | 1–50 |
| `max_tokens` | 1–8192 |
| `temperature` | 0–2 |
| `api_delay` | 0–30 秒 |
| `model` | 可省略；写了就必须等于当前生效的生成模型 |

同一个主体最多同时开 3 个会话。不鉴权的本地开发模式里所有人是同一个主体，用管理凭据（`PNS_ADMIN_TOKEN`）的也是，各自合起来算 3 个。这些限制管的是单个会话和并发数，不是累计额度：一个账户仍然可以一个接一个地跑。

> **`scene` 是兼容字段。** 请求里的 `scene` 只用来初始化世界状态：`pns/world/scene_compat.py`
> 里的 `SCENE_WORLD_MAP` 把它显式映射成角色所在的 `location_id` 和线上频道；初始模拟时间与
> 环境仍读取兼容 scene 的 `time` / `weather` 字段，避免 World Editor 与运行时产生两份事实来源。
> 之后运行时的世界真相就是 `WorldState`，场景里的 `trigger`/`auto_next`/`auto_turns` 不再参与。
> `scene` 传了未知 id 仍然回退到 `DEFAULT_SCENE`（行为不变）；但如果一个已存在的场景在
> `SCENE_WORLD_MAP` 里没有映射（例如刚从 World Editor 里新建的场景），会话不会带着错误的
> 地点开跑，而是立即返回一条 `error` 消息说明要补哪条映射。

**服务端 → 客户端**

| `type` | 时机 | 字段 |
|---|---|---|
| `start` | 收到参数、确认场景后 | `session_id`、`scene`（`id`/`label`/`trigger`/`time`/`location`）、`world`、`max_turns`、`model` |
| `generating` | 角色开始生成这一轮台词前 | `turn`、`character`（`mizuki`/`ena`）、`char_name` |
| `judging` | 台词生成完毕，Router 开始判分前 | `turn`、`character`、`char_name` |
| `turn` | 这一轮判分完成 | `turn`、`character`、`char_name`、`reply`、`score`、`is_ooc`、`drift_type`、`reason`、`correction`、`needs_human_review`、`dimensions`、`dimensions_complete`、`methodology_version`、`generator_provider`、`generator_model`、`evaluator_provider`、`evaluator_model`、`event_id` |
| `error` | 角色调用失败／没有 API Key／重载期间被拒绝开新会话 | `turn`（可能没有）、`message` |
| `stopped` | 配置重载要求停止本会话（在轮次边界收到，之后还有 `done`）；或身份失效（`reason` 为 `authorization_lost`，可能在一轮中途，之后直接关闭、没有 `done`） | `session_id`、`turn`（本该开始的那一轮；中途停止时是被丢弃的那一轮）、`reason` |
| `done` | 全部轮次结束，或被停止后收尾 | `session_id`、`stats`（`total_turns`/`ooc_count`/`corrections`/`avg_score`/`max_score`）、`history_file` |

`start` 的 `scene` 块字段不变，但 `time` / `location` 现在是当前 `WorldState` 的投影，
而不是从 `SCENES` 里直接抄出来的静态文本。绝大多数场景两者结果一致；`nightcord` 会出现差异，
因为"各自房间 · Nightcord 语音频道"被拆成了各自的物理房间 + 一个线上频道。

`start` 另外新增一个 `world` 块（附加字段，不影响既有客户端），是会话初始 `WorldState`
的完整序列化：`clock`/`date`/`time`、`locations`（位置图）、`channels`（频道表）、
`character_locations`（角色 ID → `location_id`）、`channel_members`、`location_state`、`metadata`。

示例（`turn` 消息）：

```json
{
  "type": "turn",
  "turn": 3,
  "character": "ena",
  "char_name": "绘名",
  "reply": "……嗯，是挺好看的。",
  "score": 2,
  "is_ooc": false,
  "drift_type": "无",
  "reason": "省略号收尾+简短回应，与瑞希互动时的克制符合设定。",
  "dimensions": {
    "character_facts": {"score": 0, "reason": "未出现事实冲突。"},
    "psychological_mechanism": {"score": 1, "reason": "符合关系语境。"},
    "language_structure": {"score": 1, "reason": "长度与停顿自然。"},
    "media_authenticity": {"score": 1, "reason": "像即时对话。"},
    "task_compliance": {"score": 0, "reason": "遵守只输出台词的要求。"},
    "unsupported_invention": {"score": 0, "reason": "没有补写具体事实。"},
    "timeline_boundary": {"score": 0, "reason": "未越过时间线。"}
  },
  "dimensions_complete": true,
  "methodology_version": "v3.1_contextual_multidimensional_quoted_input",
  "correction": null,
  "needs_human_review": false,
  "event_id": "20260820_020000_nightcord_ab12cd34ef56:t3:dialogue"
}
```

> `turn` 消息是投影，不是权威存储：它由已提交的世界历史事件加上这一轮的生成记录导出。
> `event_id` 指回 `SessionState.events` 里那条事件，用于把一条对白追溯到"世界里发生了什么"。

> `turn` 消息里字段名是 `score`/`is_ooc`（兼容旧前端），而落盘记录使用 `drift_score`/`confidence`。`drift_score` 会被服务端规范为“模型给出的总分”和“七维最高分”中的较高者；任一维度达到 `OOC_THRESHOLD`（默认5）都会使该轮成为OOC。若七维返回不完整，`dimensions_complete=false`，服务端会强制 `needs_human_review=true`。

`stopped` 是附加消息类型，只在有人点了后台的「重新加载配置」时出现（见 4.4）。它出现在两轮之间，
不会打断已经开始的一轮：已提交的轮次都是完整的，之后照常发 `done` 并写归档，所以只认
`turn`/`done` 的旧客户端行为不变。重载期间新建的会话会在 `start` 之前就收到一条 `error` 并关闭。

`session_id` 由时间、场景 ID 和随机唯一后缀组成；同一次运行里 markdown 归档（`history/<session_id>.md`）和 `data/drift_scores.jsonl` 里的记录共用这个 ID，方便互相对照。

---

## 2. 历史审核

### `GET /api/review/turns`

逐行读取 `data/drift_scores.jsonl` 并原样返回列表；文件不存在时返回 `[]`。

```json
[
  {
    "session_id": "20260802_170000_gate",
    "turn": 1,
    "character": "mizuki",
    "char_name": "瑞希",
    "text": "绘名绘名！今天的天空颜色超好看的喵！",
    "drift_score": 1,
    "confidence": 0.92,
    "drift_type": "无",
    "reason": "语气活泼、话题跳跃，符合瑞希日常状态。",
    "needs_human_review": false,
    "correction": null,
    "dimensions": {
      "character_facts": {"score": 0, "reason": "未出现事实冲突。"},
      "psychological_mechanism": {"score": 1, "reason": "符合角色机制。"}
    },
    "dimensions_complete": true,
    "methodology_version": "v3.1_contextual_multidimensional_quoted_input",
    "original_request": "绘名：要不要晚点碰面？",
    "correction_applied": null,
    "timestamp": "2026-08-02T17:00:12.345678"
  }
]
```

### `GET /api/review/decisions`

返回人工决策记录，key 是 `"{session_id}:{turn}"`。

```json
{
  "20260802_170000_gate:2": {
    "session_id": "20260802_170000_gate",
    "turn": 2,
    "character": "mizuki",
    "decision": "rewrite",
    "note": "去掉征询式收尾",
    "decided_at": "2026-08-02T17:05:00.000000"
  }
}
```

### `POST /api/review/decision`

```json
// request
{ "session_id": "20260802_170000_gate", "turn": 2, "character": "mizuki", "decision": "rewrite", "note": "去掉征询式收尾" }
```

`decision` 只能是 `approve` / `reject` / `rewrite`。响应是写入的完整记录（附带服务端生成的 `decided_at` 和 `decided_by`，后者是操作者的主体 ID；旧记录没有这个字段）。追加写入 `review_decisions.jsonl`。

---

## 3. World Editor

保存接口写盘之后会走一次配置重载（4.4），所以返回的内容就是新生效的配置。

**保存是一次文件级事务。** 新内容没生效，磁盘上就不会留下它：重载失败返回 400，目标文件被原子恢复成保存前的内容。所以"存了个坏配置，进程还活着，一重启就起不来"这种状态不存在。按报错提示改完再存一次，或者按 cold update 流程补 `SCENE_WORLD_MAP` 映射后重启。

保存和重载共用同一把互斥锁，不会交错。保存时如果已有一次重载在进行，返回 409 且**一个字节都不写**——不是先写再回滚。

**源码兜底接口（3.2 / 3.4）只接受字面量。** 校验走 `pns/world/data_module.py` 的严格 AST 白名单：只允许顶层 `NAME = <字面量>` 赋值，函数调用、属性访问、下标、import、循环、分支、推导式、函数/类定义一律 400 拒绝，而且拒绝发生在求值之前——源码从头到尾不会被执行。这些接口没有鉴权、写的又是仓库里的 `.py` 文件，必须是这个强度。

> **场景相关接口（3.1 / 3.2）是兼容接口。** 场景是作者写死的叙事 fixture，只作为世界状态的
> 初始化输入保留；它不是世界模型。新建或改动场景后，还需要在 `pns/world/scene_compat.py` 的
> `SCENE_WORLD_MAP` 里补上对应的位置/频道映射，会话才能跑起来。事实接口（3.3）不受影响。

图形化编辑 `pns/world/scenes.py` / `pns/world/facts.py`。写回逻辑在 `pns/world/codegen.py`：只替换目标变量（`SCENES`/`WORLD_FACTS`）的赋值范围，文件头注释和其他顶层语句原样保留；写盘前用 `black` 格式化，写盘前把原文件备份成同目录下的 `*.py.bak`（见第 4 节）；`POST` 成功后服务端会 `importlib.reload` 相关模块，正在运行的进程无需重启即可读到新内容。

校验失败（语法错误、缺变量、类型不对、`id` 与 dict key 不一致等）一律返回 **HTTP 400**，body 形如 `{"detail": "错误信息"}`，不会写盘。

### 3.1 场景 `GET/POST /api/world/scenes`

**`GET`** 返回完整 `SCENES` dict。实时对话模块（module①）的场景下拉框也复用这一个接口——两边合并进同一个 dashboard 前端后，不再需要单独维护一份精简版。

```json
{
  "gate": {
    "id": "gate",
    "label": "神山高校校门口",
    "time": "傍晚 17:30",
    "location": "神山高校校门口",
    "weather": "晴，微风",
    "day_phase": "evening",
    "scene_type": "area_talk",
    "lore_tag": "软推断",
    "trigger": "瑞希放学往外走，绘名刚到校门口准备进去——两人正面碰上。",
    "gate_triggers": { "A": "...", "B": "...", "C": "..." },
    "gate_opening_note": "当前脚本opening台词标记为trigger_B待修...",
    "auto_next": "nightcord",
    "auto_turns": 8
  }
}
```

字段说明：

| 字段 | 类型 | 说明 |
|---|---|---|
| `id` | string | 必须和外层 dict 的 key 一致，否则 400 |
| `label`/`time`/`location`/`weather`/`trigger` | string | 自由文本 |
| `day_phase` | `"morning"\|"afternoon"\|"evening"\|"late_night"` | 枚举 |
| `lore_tag` | `"硬事实"\|"软推断"\|"待验证"` | 枚举 |
| `scene_type` | string | 目前只有 `area_talk`，留作可扩展 |
| `gate_triggers` | `{A,B,C: string}` 或 `null` | 可选，`null`/缺失时整个 key 不写回源码 |
| `gate_opening_note` | string 或 `null` | 可选，同上 |
| `auto_next` | string（其他 scene 的 id）或 `null` | 可选；已废弃，不驱动世界模型 |
| `auto_turns` | number 或 `null` | 可选；已废弃，不驱动世界模型 |

**`POST`** body 是编辑后的完整 dict（同上结构，key 为 scene id），响应是写盘后重新读取的 `SCENES`。

### 3.2 场景源码兜底 `GET/POST /api/world/scenes/source`

```json
{ "source": "# pns/world/scenes.py\n# 从 world.py v0.6 迁移\nSCENES = {\n    \"gate\": {...}\n}\n\nDEFAULT_SCENE = \"gate\"\n" }
```

`POST` body 同形状（`{"source": "..."}`）。服务端会 `ast.parse` + 在禁用 `__builtins__` 的命名空间里 `exec`，确认顶层存在 `SCENES` 且是 dict，再过 `black` 格式化、备份、写盘。校验失败返回 400，不写盘。

### 3.3 世界设定 `GET/POST /api/world/facts`

**`GET`**：

```json
{
  "facts": {
    "school": "神山高校（全日制+夜间定时制并存）",
    "mizuki_gender_note": "⚠ 暁山瑞希的性别认同...",
    "25ji_shinonome_ena": "东云绘名；..."
  },
  "groups": {
    "学校/作息": ["school", "ena_schedule", "mizuki_schedule", "intersection_daytime", "intersection_night", "class_2b_classmate"],
    "性别认同注记": ["mizuki_gender_note"],
    "25ji": ["25ji_shinonome_ena", "25ji_akiyama_mizuki", "25ji_hiiragi_kanade", "25ji_asahi_mafuyu"],
    "VBS": ["vbs_shinonome_akito", "vbs_shiraishi_an", "vbs_aoyagi_toya", "vbs_azusawa_kohane"],
    "WxS": ["wxs_tenma_tsukasa", "wxs_otori_emu", "wxs_kusanagi_nene", "wxs_kamishiro_rui"],
    "MMJ": ["mmj_hanasato_minori", "mmj_kiritani_haruka", "mmj_momoi_airi", "mmj_hinomori_shizuku"],
    "Leo/need": ["leoneed_hoshino_ichika", "leoneed_tenma_saki", "leoneed_mochizuki_honami", "leoneed_hinomori_shiho"]
  }
}
```

`groups` 是 `pns/world/codegen.py` 里 `FACT_GROUPS` 的原样输出——写回 `facts.py` 时就是按这份映射重新生成 `# ─── 分组名 ───` 注释的，不在映射里的 key 会被放进源码里的 `# ─── 未分组 ───` 区。这份映射只在后端维护一份，前端不需要（也不应该）自己再定义一套分组。

**`POST`** body：

```json
{ "facts": { "school": "...", "test_new_key": "新增的一条设定" } }
```

`facts` 是扁平的 `key -> string`。响应形状与 `GET` 相同（写盘后重新读取的 `facts`/`groups`）。新增的、`FACT_GROUPS` 里没有的 key 会落进"未分组"区——分组只由后端代码维护，不是每次保存都能通过前端指定。

### 3.4 世界设定源码兜底 `GET/POST /api/world/facts/source`

形状与 3.2 完全一致，只是操作对象是 `pns/world/facts.py` 里的 `WORLD_FACTS`。

---

## 4. 其余已有接口

### 4.1 `GET /api/config`

```json
{
  "has_key": true,
  "model": "gemini-3.1-flash-lite",
  "generator_model": "gemini-3.1-flash-lite",
  "evaluator_model": "gemini-3.1-pro",
  "api_format": "openai",
  "default_scene": "gate",
  "config_revision": 3
}
```

`config_revision` 是当前生效的配置快照版本号，每成功重载一次 +1（见 4.4）。

### 4.2 `GET /api/config/providers`

返回 `oobe.PROVIDERS` 里每个 provider 的展示名和可选模型列表，供 Setup Wizard 的下拉框使用：

```json
{
  "anthropic": { "name": "Anthropic", "models": ["claude-sonnet-5", "claude-opus-5"] },
  "openai": { "name": "OpenAI", "models": ["gpt-5"] }
}
```

### 4.3 `POST /api/config`

写入 `.env`（`provider_key`/`model`/`generator_model`/`evaluator_model`/`api_key`），成功返回 `{"configured": true, "reload": {...}}`；`generator_model` 和 `evaluator_model` 对旧客户端可省略，此时都回退到 `model`。`provider_key` 不在 `PROVIDERS` 里或必填字段为空时返回 400。

`.env` 属于可重载配置，所以写盘后会自动走一次完整重载（4.4 描述的那套流程，包括停掉正在跑的会话）让它生效。写盘和重载是一次事务：重载失败返回 400 且 `.env` 被原子恢复成保存前的内容；已有重载在进行时返回 409 且 `.env` 完全没被写过。两种情况下运行中都仍是上一份可用配置。

### 4.4 配置重载 `GET/POST /api/config/reload`

`GET` 返回当前状态：

```json
{
  "reloading": false,
  "stop_timeout": 60.0,
  "accepting_sessions": true,
  "live_sessions": ["20260821_013648_gate_a1b2c3d4e5f6"],
  "registry": {
    "revision": 3,
    "built_at": "2026-08-21T01:36:48",
    "pack": "pjsk",
    "scene_count": 4,
    "default_scene": "gate",
    "fact_count": 27,
    "character_count": 20,
    "ready_characters": ["airi", "ena", "kanade", "mafuyu", "minori", "mizuki"]
  },
  "last_reload": { "status": "ok", "revision": 3, "...": "同下" }
}
```

`POST` 触发一次重载（后台「重新加载配置」按钮）。流程是固定的：**关闭准入闸门 → 停止所有正在跑的会话并等它们确认退出 → 从磁盘完整重建并校验配置 → 成功则原子替换、失败则保留上一份可用配置 → 重新打开闸门**。

请求会一直挂到重载结束为止（含等待旧会话退出的时间，上限 `stop_timeout`，默认 60 秒）。

成功返回 200：

```json
{
  "status": "ok",
  "revision": 4,
  "finished_at": "2026-08-21T01:40:12",
  "stopped_sessions": ["20260821_013648_gate_a1b2c3d4e5f6"],
  "pending_sessions": [],
  "error": null,
  "registry": { "revision": 4, "...": "同上" }
}
```

| 状态 | HTTP | 含义 |
|---|---|---|
| `ok` | 200 | 所有旧会话已退出，新配置已生效，`revision` 前进；`stopped_sessions` 是被停掉的会话 |
| `failed` | 400 | 新配置**未生效**；仍在使用上一份可用配置，服务已恢复可用，`revision` 不变 |
| `busy` | 409 | 已有一次重载在进行；不排队、不并发执行第二次 |

`failed` 有两种来源，靠 `pending_sessions` 区分：非空表示有会话在 `stop_timeout` 内没退出，这种情况**连构建都不会发生**；为空表示新配置没通过校验。两种都不切换——宁可继续跑旧配置，也不让新旧配置同时在跑。

被停掉的会话在**轮次边界**收尾：WebSocket 上先收到一条 `{"type": "stopped", "session_id", "turn", "reason"}`，再照常收 `done`。已提交的轮次都是完整的，不会留下半条事件。重载期间新建会话会被拒绝，`/ws/run` 返回一条 `{"type": "error"}` 后关闭。

**哪些东西这个按钮改不了**：Python 代码、领域模型、schema、运行算法，以及 `pns/world/locations.py`、`channels.py`、`scene_compat.py` 里的结构定义 —— 这些属于 cold update，必须停服替换文件再重启进程。世界时间、位置、频道成员、事件、观察、关系和记忆属于运行时权威状态，任何配置接口都改不了它们，只能走 WorldState / Event 边界。

---

## 4.1 持久世界角色活动

### `POST /api/persistent-worlds/{world_id}/activity`

请求：

```json
{"character_id": "mizuki", "activity": "editing_video"}
```

`activity` 是服务器声明的闭集：`unspecified`、`idle`、`resting`、`eating`、`studying`、
`working_part_time`、`drawing`、`composing`、`editing_video`、`writing_lyrics`、`online_chatting`、
`commuting`、`idol_practice`、`physical_training`、`stage_planning`、`performance_review`、`idol_work`。
接口不接受自由文本。

一次成功的新变化会提交 `character.activity_changed` 事件并立即 checkpoint，返回
`changed=true` 与 `event_id`。同值重试是幂等成功：不产生第二条事件，返回
`changed=false`；若上一请求已提交事件但 checkpoint 失败，这次重试会补完保存。
未知角色或不成立的状态转换返回 409，未知活动值由请求校验返回 422。

这条接口只改运行时权威状态，不改角色包或场景文件。生成与 Router 只会看到
当前行动角色自己的活动。

角色包里写了 `daily_rhythm` 的角色，还会在模拟时间推进时被作息表对齐到当前时段
（见 ARCHITECTURE 的 Authored daily rhythm）；分了平日表与休息日表的角色，周末和日本法定节假日按休息日表过。操作者在一个时段之内做的改动不会
被当次推进覆盖掉：作息表要等下一段开始才重新接手。世界状态投影里
`autonomy.rhythm_characters` 列出这个世界由作息表管着的角色。

---

## 4.2 WORLD-2：地点扩展与居民入住

运行中的正式世界（yoake-mae）增加地点、解析新居民的维护入口。三个接口都只接受
**break-glass bearer**（`Authorization: Bearer $PNS_ADMIN_TOKEN`）：中间件照常负责 401、
operate / read 与跨源边界，这一组路由再要求主体是 `svc-break-glass` 且经 bearer 而来。
admin 账户的浏览器会话、开放开发模式的主体一律 403。主体检查先于读请求体。

一次 MMJ 入住是 **1 次地点扩展 + 4 次单人入住**，各自是独立的原子操作，逐笔报告结果；
不承诺"全成或全不成"。世界必须是打开且在运行的（被 CONTENT-4 搁置的世界不能借入住解锁），
作息门必须齐。入住只影响世界状态与排期，不改 held、start / stop、认知时间线，也不 Start 认知。

### `POST /api/persistent-worlds/{world_id}/world2/preflight`

只读，没有副作用。请求体二选一：

```json
{"kind": "extension"}
{"kind": "admission", "character_id": "airi", "roommates": ["minori", "haruka", "shizuku"], "ordinal": 0}
```

返回 `feasible`、不可行时的 `reasons`（`[{code, message}]`）、`proposal` 与 `fingerprints`：

- 扩展：`proposal.locations`（冷图里世界还没有的地点）、`append_connections`（追加在旧地点连接
  末尾、连向新地点的连接）、`first_operation`（是否会同时记下重放基准）；`fingerprints` 是
  `graph_before` / `graph_after`。
- 入住：`proposal.location_id`（她作息此刻所在的住宿地点）、`window`（这一段睡眠的开始与出发时刻）、
  `roommates`、`ordinal`；`fingerprints` 是冻结内容快照里她的作息与授予指纹；`next_window`
  是此刻或之后第一个按作息可行的睡眠窗口（房里有没有人醒着要到时再判）。

预检可行不代替执行：执行时在提交闸门内对着那一刻的世界重新判断。

### `POST /api/persistent-worlds/{world_id}/world2/operations`

执行一笔。请求体由预检结果拼出，外加调用方选定的 `operation_id`（1–64 位字母数字与 `._:-`）：

```json
{"kind": "extension", "operation_id": "mmj-ext-1", "graph_before": "…", "graph_after": "…"}
{"kind": "admission", "operation_id": "mmj-airi", "character_id": "airi",
 "location_id": "lumina_forum_mmj_room", "roommates": ["minori", "haruka", "shizuku"],
 "ordinal": 0, "window": {"start": "…", "end": "…"},
 "fingerprints": {"rhythm": "…", "grants": "…"}}
```

字段严格，多一个少一个都是 422。处理顺序：

1. 在闸门内按 `operation_id` 查世界历史。已提交过、请求相同 → 不重新判断窗口、前身与种子，
   只报告结果；没到 `durable` 时再存一次（**这个接口在重试时可能写盘，不是只读**）。
   已提交过、请求不同 → 409 `operation_id_conflict`。
2. 没提交过才判断：内容指纹与预检一致、世界里没有她的任何记录（首次解析）、她此刻在作息的
   睡眠段、地点是作息指定的住宿地点、还没到出发时刻、窗口与预检一致、声明的室友按作息住在这里、
   房里每个人都是声明室友且都睡着、没有位置未知的居民。
3. 提交（状态、账本入住采用、排期种子、作息导演在同一个边界里），然后 checkpoint。

结果（200）：

```json
{"operation_id": "mmj-airi", "kind": "admission", "found": true, "outcome": "durable",
 "event_id": "world2:mmj-airi", "sequence": 1234, "revision": 57,
 "character_id": "airi", "retry": false}
```

| `outcome` | 含义 |
|---|---|
| `durable` | 磁盘上那一版含这一笔，目录同步有证据 |
| `visible_not_durable` | 磁盘上那一版含这一笔，但耐久性证实不了（目录同步失败或平台不支持；或由存档恢复而来、没有证据） |
| `committed` | 已提交到内存里的世界，还没存下去。此时崩溃会回到上一次 checkpoint，这一笔不在了 |

被拒（什么都没改）返回 `{"detail": {"category": "world2_rejected", "outcome": "rejected", "code", "message"}}`：
请求不合格 422（`bad_request`），其余 409。常见的 `code`：`stale_preflight`（世界或内容在预检之后变了，
重新预检）、`predecessor`、`not_asleep`、`not_lodging`、`past_departure`、`bad_roommate`、`occupied`、
`awake`、`unknown_occupancy`、`nothing_to_extend`、`cold_graph_conflict`、`operation_id_conflict`、
`refused`（运行时没在跑、作息门未齐、世界不是正式世界等）。

### `GET /api/persistent-worlds/{world_id}/world2/operations/{operation_id}`

只读，不写盘。返回同上的结果形状；没有这一笔时 `{"operation_id", "outcome": null, "found": false}`。
要把一笔 `committed` 补存成 `durable`，用**同一份**请求重发执行接口。

### 命令行

`scripts/admit_residents.py` 只调用上面三个接口，token 从 `PNS_ADMIN_TOKEN` 读。运维步骤见
`DEPLOY_UBUNTU_DOCKER.md` 第 10.2 节。

---

## 4.3 Accord feed（只读，默认关）

给桌面端（ClassIsland 枢纽、桌宠插件）用的只读投影：一份快照，加一条按 Accord 词汇推送的
SSE 事件流。PNS 只供数据，怎么显示、谁来说由桌面那边决定。

- **开关**：`PNS_ACCORD_FEED=1` 才挂上这三条路由；不设或设成 `0/false/no/off` 时路由不存在
  （404），其它路由一条不多一条不少。值看不懂时进程起不来。
- **权限**：全是 `GET`，守卫照常给 `read`，`observer` 账户就能用；没登录 401；不进公开清单。
  不开 WebSocket，也不开 MCP（两者都要 `operate`）。桌面程序用**服务账户 token**
  （`Authorization: Bearer pns_svc_…`，见 6.2），不要放 `PNS_ADMIN_TOKEN`，也不必再拿观察者
  密码换会话 Cookie。服务 token 只能读这一组路由。流开着时服务账户被停用或换了 token，流在
  下一次复核时结束。
- **只透出 overview 已经透出的东西**：位置、活动、在线频道、台词正文、时钟。不透出 prompt、记忆、
  观察、provenance、存档路径、模型信息。读取不改世界（revision、dirty 不变）。

### `GET /api/accord/worlds`

```json
[{"id": "yoake-mae", "name": "夜明け前", "state": "running"}]
```

`state` 是 `running`（在本进程里开着、运行时接受写入）或 `stopped`。

### `GET /api/accord/worlds/{world_id}/hello`

```json
{
  "node": {"id": "pns:yoake-mae", "name": "夜明け前", "protocol": 1, "kind": "world"},
  "clock": "2026-10-31T01:30:00",
  "state": "running",
  "residents": [
    {"id": "mizuki", "name": "暁山瑞希", "place": "瑞希家·房间", "activity": "editing_video", "online": ["Nightcord"]}
  ],
  "cursor": "812.9f3a2b1c4d5e6f70",
  "at": "2026-10-31T01:30:00"
}
```

居民 `id` 是 PNS 的角色 ID（`mizuki` / `kanade` / `mafuyu` / `ena` …），桌面那边靠它对上桌宠。
`place`、`online` 给的是名字，不是 ID。没开着的世界返回 `state: "stopped"`、`residents: []`、
`cursor: null`，`clock` 取存档里的时钟。没有存档的世界 404 `archive_not_found`，非法 ID 400。

### `GET /api/accord/worlds/{world_id}/events`（SSE）

`Content-Type: text/event-stream`。每条消息是 `id:`（可选）+ `event:` + 一行 JSON 的 `data:`，
JSON 里都带 `at`（世界时间，ISO 8601）。开头一行 `retry: 3000`；没有消息时每 20 秒一行 `: ping`。

| 事件 | 字段 | 说明 |
|---|---|---|
| `hello` | 同快照 | 连上先推这一条 |
| `line` | `text` `speaker` `source: "world"` `kind` `place` 或 `channel` | `kind` 是 `dialogue`（`dialogue.spoken`，带 `place`）或 `message`（`message.sent`，带 `channel`） |
| `resident` | `id` `name` `place` `activity` `online` | 居民的位置 / 活动 / 在线变了。是**状态**不是历史：断线期间的几次变化合成一条 |
| `clock` | `clock` | 世界时钟变了，最多一分钟一条 |
| `world` | `state`：`running` / `stopped` / `restored` | 见下 |

**游标与续传。** 游标形如 `<下标>.<16 位十六进制>`：下标是世界历史里的序号（同 overview 的 `seq`），
后半段是到这一条为止全部台词（连同各自的下标）的滚动摘要。每条 `line` 的 `id:` 是它自己的游标，其它消息的 `id:`
是流当前的位置。断线重连带 `Last-Event-ID`（优先），或者 `?after=<cursor>`，服务器从那之后接着推，
顺序与历史一致，不漏、不重复。续传时 `hello` 的 `id:` 仍是客户端交来的位置，所以补发中途再断
也不会跳句。格式不对的游标 400 `invalid_cursor`。

**世界开关与恢复。**

- 世界被关掉：推一条 `world: stopped`，流不断，继续保活。
- 干净关闭后再恢复：历史没变，推 `world: running`，接着补发、接着推。
- 恢复回到了更早的 checkpoint，客户端见过的台词有的已经不在了：推 `world: restored`，紧跟一条
  新的 `hello`，之后从新快照的位置往后推。旧台词不重放；恢复之后、客户端发现之前那一小段新台词
  也不补发。判据是摘要而不是事件 ID：恢复后同一个下标上长出一条 ID 相同、正文不同的台词，
  或者同一句台词挪到了别的下标，照样是 `restored`。
- 连上时交来的游标在当前历史上对不上：先 `world: restored`，再 `hello`。

**连接本身。** 每条流最多活 30 分钟，到点由服务器关掉，EventSource 会带着 `Last-Event-ID` 自己重连。
流活着时每 5 秒重新认一次主体：账户被停用、权威变了、会话被撤销，流当场结束。寿命和身份不等
写出返回：客户端读得慢、写出卡住了，到点照样掐断，不会把卡住之后才有的台词再送出去。撤权之后
流最多再写 5 秒：到了该重认的时候还没认完就先不写，一次重认 2 秒没回来（比如账户库被锁住）按认不出来
处理，流结束，客户端重连时重新过一遍登录检查。第一次写出之前也先认一次，连上时的放行不算数。
整个进程里同时在查账户库的复核最多 8 次，账户库卡住时卡在里面的线程不会越积越多。

---

## 5. 数据文件

| 路径 | 写入时机 | 说明 |
|---|---|---|
| `data/drift_scores.jsonl` | `/ws/run` 每一轮判分后追加一行 | 历史审核模块的数据源。新记录自动标记 `v3.1_contextual_multidimensional_quoted_input`，并保存七维评分、原始直接要求和实际应用的纠正；历史记录可能是 `v1_prescriptive`、`v2_layered`、`v3_contextual_multidimensional`（被评文本未做 JSON 编码）或 `unknown`，跨版本不得直接混合比较。 |
| `data/review_decisions.jsonl` | `POST /api/review/decision` 追加一行 | 人工审核决策记录。DEPLOY-1 之前在仓库根上，之后跟着 `data/` 走——它是运行时数据，容器部署时 `data/` 是一个卷。旧文件需要手动搬一次。 |
| `history/<session_id>.md` | `/ws/run` 一次完整运行结束后写入 | 人类可读的对话归档，文件名就是 `session_id` |
| `pns/world/scenes.py.bak` | `POST /api/world/scenes` 或 `/api/world/scenes/source` 写盘前 | 覆盖式单份备份（不是历史版本链，每次保存都会覆盖上一份） |
| `pns/world/facts.py.bak` | `POST /api/world/facts` 或 `/api/world/facts/source` 写盘前 | 同上 |
| `.env` | `POST /api/config` 写入 | provider / 模型 / API Key，属于可重载配置 |

---

## 6. 鉴权

### 6.1 默认拒绝

守卫是包在整个应用外面的 ASGI 中间件，不是挂在某几条路由上的依赖。它在路由匹配、请求体解析、
依赖求解**之前**决定放不放行，所以一次被拒绝的请求连请求体都没被读过，更谈不上改到状态。

公开面是 `pns/interfaces/security.py` 里一份**显式**清单，其余一切默认被保护——以后新加的
路由默认是保护的，不需要有人记得回来补：

| 公开 | 说明 |
|---|---|
| `GET /healthz` `GET /readyz` | 编排系统没有凭据，健康检查必须公开（见 6.4）|
| `GET /api/auth/session`、`POST /api/auth/login`、`POST /api/auth/logout` | 否则浏览器连"要不要登录"都问不出来 |
| `GET`/`HEAD` `/`、`/index.html`、`/favicon.svg`、`/icons.svg`、`/assets/*`、`/avatars/*` | 前端外壳与静态资源（含角色头像），里面没有服务器侧秘密 |

被保护的因此包括：所有 `/api/**`（含只读的审核、World Editor 读、配置读）、`/ws/run`，
以及 FastAPI 自动挂的 `/openapi.json`、`/docs`、`/redoc`。**只读也保护**是一次显式分类，
不是顺手继承：这是一个操作者控制面，不是公开站点。

### 6.2 两种凭据、两种主体

**`Authorization: Bearer <PNS_ADMIN_TOKEN>`** —— 给 curl 和运维脚本用，认成一个稳定的
**非人类**主体（`principal_id` = `svc-break-glass`，`kind` = `service`，admin scope）。
scheme 大小写不敏感；比较走 `hmac.compare_digest`。出现**重复** `Authorization` 头一律拒绝，
就算其中一份是对的——两份凭据的请求没有唯一答案，不许挑一个能过的。

它**不接受从登录框进来**。让它同时当网页口令，等于把一把不属于任何人、不会过期、撤销要重启
进程的钥匙发给每个用浏览器的人，账户体系里的停用/改角色/改密码就全都绕得过去。它也不出现在
用户列表里，也没有密码可改。

**会话 Cookie `pns_session`** —— 给浏览器用，由用户名 + 密码换来。`HttpOnly`、
`SameSite=Strict`、`Path=/`，`Secure` 由 `PNS_SESSION_COOKIE_SECURE` 决定。每张会话记着签发
时的账户和**安全修订号**：停用、改角色、改密码都会推进那个数，于是所有旧会话在下一次请求就
对不上号——撤销不需要等 TTL，也不依赖一次成功的进程内通知。会话只活在内存里，进程重启就没了。

CSRF 有两把锁：`SameSite=Strict`（跨站请求带不上这张 Cookie），以及服务端对**所有**非安全
方法和 WebSocket 握手做的同源检查——有 `Origin` 头且与 `Host` 不同源就 403 `cross_origin`，
在认证之前。比较的是 host[:port]，**不比 scheme**：终结 TLS 的反向代理会让浏览器的
`https://` 撞上进程侧的 `http`，按完整源比较会让每一台正常的 TLS 部署全部写操作 403。
重复的 `Origin` 头和 `Origin: null` 都按跨源处理。反向代理必须透传原始 Host，或者把浏览器
实际访问的源写进 `PNS_TRUSTED_ORIGINS`。不发 `Origin` 的非浏览器客户端不受影响。

只要请求里出现了 `Authorization` 头，就**由它决定**，不会因为浏览器里还有一张有效 Cookie
而放行。否则"这次调用用的是哪个凭据"会变成一个说不清的问题。

管理 token 本身**不是**会话 id：拿 token 当 Cookie 值发过来会被拒绝。

**`Authorization: Bearer pns_svc_…`（服务账户 token）** —— 给桌面端这类程序用。服务账户是
账户库里 `kind` = `service` 的一行，角色**固定**是 `observer`（只有 `read`），`via` 是
`service-token`。它没有密码：登不了网页，token 也不能当 Cookie 用。

- **只能碰 `/api/accord/**` 和 `GET /api/auth/session`**（加上公开面）。这是在 observer 的
  `read` 之上再收窄一层：observer 能 GET 的审核记录、配置、用量、overview，服务 token 一律 403
  `forbidden`；`POST /api/auth/password` 也是 403。清单是显式的，以后新加的只读路由默认对它关着。
  带 `..` 段或空段的路径不认。

- token 由管理员在用户管理里新建账户或"换 token"时生成，**只在那一次响应里出现**（响应带
  `Cache-Control: no-store`），之后服务端也给不出第二次——库里只存它的 SHA-256 摘要。
- 每次请求都回账户库核对，没有进程内缓存：停用、换 token、删除都在**下一次请求**生效，开着的
  Accord 流也在下一次复核时结束。PNS 重启不影响它。
- 库里那一行就算被直接改成了别的角色，这条路也只认 `observer`，不认就是 401。
- 跟 break-glass 共用 `Authorization` 头：先比 `PNS_ADMIN_TOKEN`，不对再按 `pns_svc_` 前缀
  查库。认不出来的 bearer 一律是同一个 401。
- 短期、自动轮换的服务 token 不在 AUTH-2 网页登录里做，另期接 client credentials。

守卫认主体（会话、服务 token）要查账户库，这一步在工作线程里跑：同时在途最多 16 条，一次认证
最多等 2 秒（含排队、锁和 SQLite 的等待）。账户库被锁住时，别的请求（含 `/healthz`）不受影响；
等不到的那一次返回 `503 {"detail": {"category": "auth_unavailable"}}` 并带 `Retry-After: 1`
（WebSocket 握手以 1013 关闭）——不是 401，凭据本身没错。不查库就能答的——break-glass、格式不对的
`Authorization`、没有凭据、内存里没有的会话——在事件循环里当场答、不占名额，所以名额被占满时
应急钥匙照样进得来。

公开面、scope 档和服务 token 白名单判的都是**路由真正匹配的那条路径**：部署在 `root_path` 下时
先去掉它再判，跟 Starlette 路由用的是同一个函数。

### 6.2.1 角色与 scope

角色是**权限的捆绑**，路由问的永远是"有没有这个 scope"，不是"是不是管理员"：

| 角色 | scopes |
|---|---|
| `admin` | `read` `operate` `accounts:manage` |
| `operator` | `read` `operate` |
| `observer` | `read` |

授权判据来自**方法和路径**，不是路由挂没挂依赖：

- 安全方法（`GET`/`HEAD`/`OPTIONS`）要 `read`；
- 其余方法要 `operate`；
- 任何 WebSocket 要 `operate`（`/ws/run` 会花模型额度，它不该因为"不是 POST"就落进只读那档）；
- `/api/accounts/**` 在此之上再要 `accounts:manage`（挂在路由器上，新增路由自动继承）；
- 自服务清单（目前只有 `POST /api/auth/password`）只要求已认证，不要求任何 scope。

所以以后新加的那条 POST 默认对 `observer` 是关着的。权限不足返回
`403 {"detail": {"category": "forbidden", ...}}`。

### 6.3 `/api/auth/*`

| 接口 | 行为 |
|---|---|
| `GET /api/auth/session` | `{"mode", "auth_required", "authenticated", "principal"}`。`principal` 是 `{principal_id, username, kind, role, scopes, via}` 或 `null`；**不带任何凭据材料**，也不含密码哈希或安全修订号 |
| `POST /api/auth/login` | 请求体 `{"username", "password"}`；成功 200 并下发会话 Cookie；失败一律 401 `invalid_credential`——用户名不存在、密码不对、账户被停用三者的响应**逐字节相同**（区别只写进审计）；按账户分桶节流，失败够多返回 429 并带 `Retry-After`；这台服务器没有账户体系时 409 |
| `POST /api/auth/logout` | 作废当前会话并清 Cookie。公开是刻意的：登出不该需要先证明自己登着 |
| `POST /api/auth/password` | **需要已认证**（不在公开清单里）。请求体 `{"current_password", "new_password"}`；成功之后该账户的**全部会话（含当前这张）**立刻作废，响应 `authenticated: false`，前端退回登录框。旧密码不对返回 400，并留下一条审计；一分钟内错 10 次返回 429 `too_many_attempts`，跟登录节流分开计数。break-glass 和开放的开发主体没有密码可改，返回 409 `not_an_account` |

### 6.3.1 `/api/accounts/*`（需要 `accounts:manage`）

| 接口 | 行为 |
|---|---|
| `GET /api/accounts` | `{"users": [...], "services": [...]}`，人类账户和服务账户分开列；每条是 `{principal_id, username, kind, role, scopes, enabled, created_at, updated_at}`，**不含 token** |
| `GET /api/accounts/audit?limit=` | `{"records": [...]}`，倒序。每条含时间、动作、结果、操作者/目标 principal（顺带翻成用户名）和一个结构化 `detail`。**没有凭据、没有哈希、没有原始异常，也不记尝试过的用户名** |
| `POST /api/accounts` | `{"username", "password", "role"}` → 201。用户名重复（含大小写/全角折叠之后重复）返回 409 `account_conflict` |
| `POST /api/accounts/services` | `{"username"}` → 201，新建服务账户（角色固定 `observer`），响应多一个 `token` 字段，**只此一次**，带 `no-store`。用户名跟人类账户共用判重，重复返回 409 `account_conflict` |
| `POST /api/accounts/{principal_id}/role` | `{"role"}`。改完立刻作废目标的全部会话，响应里带 `revoked_sessions`。服务账户只能是 `observer`，改成别的返回 400 |
| `POST /api/accounts/{principal_id}/enabled` | `{"enabled"}`。同上；对服务账户也管用（它没有会话，响应里没有 `revoked_sessions`，停用在下一次请求生效） |
| `POST /api/accounts/{principal_id}/password` | `{"password"}`，管理员重置，不需要旧密码。同上。服务账户没有密码，返回 404 |
| `POST /api/accounts/{principal_id}/token` | 给服务账户换 token：旧的立刻失效，响应带新的 `token`，只此一次，`no-store`。目标不是服务账户返回 404 |
| `DELETE /api/accounts/{principal_id}` | 删除服务账户：token 立刻失效，用户名可以再用，响应是被删账户的最后一份视图。审计记一条 `service.delete`，`detail.username` 留着名字，审计列表靠它继续显示用户名。人类账户返回 400 `account_error`（只能停用），不存在返回 404 |

最后一个启用着的管理员不能被停用或降级：返回 409 `last_admin`。这条裁决发生在数据库写锁
之下，所以两个并发的降级请求不可能都通过。

用户名的判重只有一条规则：NFKC 归一 + `casefold`，且限制在 ASCII 字母数字和 `. _ -`。
限制字符集是这条规则的一部分——西里尔字母 `а` 会 casefold 成它自己，允许它就等于允许一个和
`admin` 并存、在任何界面上都看不出区别的账户。密码只存 Argon2id 哈希，长度 12–512，
**不做 strip 也不做归一化**（那是在悄悄改掉一个秘密）。

被拒绝的请求返回 `401` + `WWW-Authenticate: Bearer`，正文是
`{"detail": {"category": "unauthenticated", "message": "需要管理凭据"}}`，跟持久世界路由
同一种错误形状。WebSocket 在握手阶段直接关闭，浏览器拿不到一条已建立的连接。

### 6.4 `/healthz` 与 `/readyz`

两条都公开，因此它们同时满足两件事：正文里没有密钥、没有 provider 名、没有世界状态、没有路径；
并且**没有权威副作用**——不调用模型、不推进时间、不重载配置、不获取世界所有权、不建目录。

```
GET /healthz  →  {"status": "ok"}
GET /readyz   →  {"status": "ready", "mode": "production", "auth_required": true, "dashboard": true}
```

就绪之所以可以这么轻：**配置不可用的生产进程根本起不来**（见 6.5）。所以"起来了并且能应答"
就是"启动配置完成了"的充分证据。配置坏掉的表现是连接被拒绝，不是一个回答"我不太好"的 200。

### 6.5 生产模式

`PNS_ENV=production`（生产镜像在 Dockerfile 里固化了它）下，这三样缺一不可，缺任何一样
`create_app()` 直接抛、进程起不来：

1. `PNS_ADMIN_TOKEN`：≥32 字符、首尾无空白、不是示例占位串；
2. 模型 provider 凭据（`PNS_API_KEY_NAME` 指向的那个变量）非空；
3. 已构建的 `dashboard/dist`；
4. 账户库里至少一个**启用着的管理员**（见 `docs/DEPLOY_UBUNTU_DOCKER.md` 第 8 节）。

不存在"缺了就回落到开发模式"这条路。账户库打不开时也一样：那种情况**不**回落成"那就没有
账户"——那会把一台配好了账户的服务器悄悄变回谁都能进的服务器。

其它取值（默认 `development`）保持既有本地开发行为：既没配 `PNS_ADMIN_TOKEN`、账户库里也
没有账户时不鉴权。配了任意一样就一定强制——它不是开关。这台服务器要不要凭据在**启动时**
定下来，不随请求变化。

第一个管理员由 `PNS_BOOTSTRAP_ADMIN_USERNAME` + `PNS_BOOTSTRAP_ADMIN_PASSWORD_HASH`
（Argon2id 哈希，不是明文）创建，或者由 `scripts/accounts.py` 离线创建。引导是幂等的，而且
库里已经有任何主体时它什么都不做——所以它不是一条"改一行环境变量就重新拿到管理员"的提权路径。

### 6.6 生产模式下被拒绝的写接口

`POST /api/config`、`POST /api/world/scenes`、`/scenes/source`、`/facts`、`/facts/source`
在生产模式下返回 `409 immutable_deployment`。理由不是"生产要严一点"，而是那种写入在生产里
**没有意义且会骗人**：它们写的是镜像层里的 `pns/world/*.py` 和 `.env`，下一次容器重建就没了，
而且容器里的 `.env` 还会盖住 Compose 注入的配置。改法见 `docs/DEPLOY_UBUNTU_DOCKER.md`。

这道守卫是路由级依赖，跑在请求体校验之前：一份畸形请求体拿到的也是 409，而不是一句把 schema
讲出去的 422。对应的 `GET` 读接口不受影响。`POST /api/config/reload` 不写盘，在生产照常可用。

### 6.7 日志

进程的 stdout/stderr 被换成按行缓冲、按**值**遮蔽的流：`PNS_ADMIN_TOKEN`、
`PNS_BOOTSTRAP_ADMIN_PASSWORD_HASH` 与所有 provider key 变量的当前值在输出里被替换成
`***REDACTED***`。闸设在流上而不是做成 logging 过滤器，是因为
泄露最可能发生在异常路径——一条被打印的 traceback、SDK 在报错里回显的请求头、uvicorn 自己的
堆栈——那些都不经过应用的 logger。值在写的时候现取，所以一次配置重载换掉的 key 也照样被盖住。

两条它做不到的事，写在这里而不是假装没有：短于 8 个字符的值不遮蔽（否则会把日志本身抹成噪音）；
一个恰好被 flush 切成两半的密钥会漏（缓冲按行，正常日志行遇不到）。
### 6.8 可选 Palintropic SSO（AUTH-2）

`/api/auth/session` 增加 `sso_enabled`；会话主体保持 `via: "session"`，
新增 `login: "password" | "sso"`，非会话主体 `login: null`。
`POST /api/auth/login` 返回的手工 principal 同样带 `login: "password"`。
SSO 未配置时以下三条公开路由均为 404；半配置拒绝启动。部署与回滚见部署文档 §8.7。

| 路由 | 行为 |
|---|---|
| `GET /api/auth/sso/login?next=` | 规范 host:port 跳转后，设置每流程 Lax 绑定 Cookie，302 到 IdP；只发 S256 PKCE |
| `GET /api/auth/sso/callback?code=&state=` | 一次性 state + 绑定校验，工作线程换 token / 验 RS256，200 无脚本中转页；不发会话、不改账户 |
| `GET /api/auth/sso/finish?ticket=` | 30 秒一次性票 + 绑定校验；同一事务提交建号/同步和成功审计，再签发新 Strict 会话并撤销旧会话，302 到站内 next |

从密码会话绑定 Palintropic 身份时，先调用 `POST /api/auth/sso/link`，JSON 正文为
`{"password":"…"}`。成功响应的 `url` 是本次 OIDC 导航地址。回调沿用上述路由，
领取绑定票时显示双方账户与实际 SSO 角色。用户在原密码会话内确认表单后才提交绑定。
成功后重新登录，两种入口返回同一 `principal_id`，SSO 权限取本地角色和 IdP 角色的较低者。
原独立 SSO 主体停用并保留历史审计。本地账户仍按原角色使用密码。
密码会话可从 `GET /api/auth/session` 的 `linked_sso_username` 查看绑定。
`POST /api/auth/sso/unlink` 以同样的密码正文解除绑定，原 SSO 主体恢复独立登录。
绑定、解绑均撤销双方原有会话。

`next` 仅接受 `/` 开头、第二字符不是 `/` 或 `\`、≤512 字符且无控制字符的路径；否则 `/`。
失败 302 到 `/?sso_error=<category>`：`state_invalid/idp_denied/idp_unavailable/token_invalid/sso_busy/`
`no_role/unknown_role/ambiguous_role/account_disabled/account_conflict/sso_stale/sso_storage_unavailable`。不回显 IdP 或数据库异常。
成功 callback 保留绑定 Cookie 给 finish；已识别流程的终止失败与 finish 成功会清掉原 Path 的绑定。
finish 的账户事务或成功审计写入失败会返回 `sso_storage_unavailable`，保留已有会话。用户需重新发起登录。

`POST /api/auth/logout` 先撤 PNS 会话。SSO 会话额外返回 `sso_logout_url`（不可用则 null）及
`sso_signed_out: false`（PNS 无法确认浏览器是否在 IdP 完成登出）；前端跟随 URL，无法取得或启动跳转时显示部分退出提示。
ID token 仅存服务端内存；access token 丢弃，无 refresh token。

`GET /api/accounts` 的人类账户多一个 `sso: {email, display_name, last_login_at} | null`，
不暴露 issuer/subject。SSO 账户角色修改、密码重置、自行改密均为 409 `sso_managed`，启用/停用保留。
SSO 登录只接受一个 `pns:*` 档位，缺失角色不放行为 observer；本地停用优先。
最后管理员保底只计算启用、有密码且未绑定 SSO 的本地人类管理员。
审计新增 `sso.link`、`sso.role_sync`、finish 账户事务内的 `sso.login {role,first_login}`，
以及 `sso.login_failed {stage,category}`；不记邮箱、subject、state、code、nonce、token。
SSO client secret 加入进程值遮蔽；应用及反代必须省略 SSO 路由 query（部署文档 §8.7）。
