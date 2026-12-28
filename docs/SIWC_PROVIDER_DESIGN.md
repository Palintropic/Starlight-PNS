# SIWC 提供方设计（CFG-1 扩展）

> 状态：v1 已实现（分支 `cfg/siwc-provider`，默认模型按实测为 `gpt-5.6-luna`，因为 ChatGPT 套餐 token 在 Responses API 上拒收 `gpt-4o`；面板「模型」页显示内建 ChatGPT 套餐卡片并可切换，卡片状态由 GET 接口现读 `siwc_profiles.json`；连接本身仍由 `scripts/siwc_connect.py` 完成，面板内 OAuth 为后续 v2）。
>
> 目的：给 PNS 加一条**可选**的模型线路来源 —— OpenAI「Sign in with ChatGPT」（SIWC）套餐 token 共用。操作者偶尔要跑一小时研究会话或短时世界时，用自己的 ChatGPT 订阅额度，而不是去烧 Platform / MiMo 的 API Key。对齐点是 OpenClaw 的 SIWC 生命周期 + Responses API，不是把 OpenClaw 整条 Gateway 抄过来。

本文只约束「怎么长在现有 CFG-1 上」。实现时以 `pns/runtime/provider_settings.py`、`pns/interfaces/composition.py` 的 `build_adapters`、`pns/logic/router.py` 的 `create_client` 为准，不另开一套凭据系统。

---

## 1. 定位

| 维度 | 决定 |
|------|------|
| 面板名称 | **ChatGPT 套餐（Sign in）** |
| 线路身份 | 内建卡片 id `siwc`（与内建 `env` 并列，不是普通面板卡片） |
| 适用 | 本机 / 自托管上**操作者自己**的短时测试（约一小时、几轮到几十轮 WS） |
| 计费 | ChatGPT 套餐里分给第三方应用的额度，**不是** OpenAI Platform 账单，也**不是**「完全免费」 |
| 价值 | 连一次 ChatGPT → 把生成（及 v1 的判分）切到这张测试线路 → 跑完切回 API Key。全程可以不碰 `MIMO_API_KEY` |

PNS 今天的两条线路（生成、判分）各自是 `{ 账户, 协议, Base URL, 模型名, token }`。SIWC 是第三种**凭据种类**，不是第三家「填一把 sk- 的服务商」。它和 `.env` / 面板 API Key 卡片**并列可选**，默认线路、生产推荐路径仍然是 API Key。

### 1.1 明确不是什么

- 不是给 Dashboard 加「用 ChatGPT 登录 PNS 账号」（那是网站 OIDC；PNS 已有自己的账户）。
- 不是多租户「每个玩家各连各的 ChatGPT」。v1 整台服务器只有一份 SIWC profile，跟现在整台服务器共用一套模型卡片同一粒度。
- 不是 Codex login、不是 Platform API Key、不是 OpenClaw 的个人账户 / managed runtime。
- 不是把现有 `chat.completions` / Anthropic `messages.create` 换个 Base URL。套餐 token **只能**走 Responses API 预览约束（§7）。

---

## 2. 产品范围

### 2.1 v1（要能落地的一小时测试）

做：

1. `scripts/siwc_connect.py`：本机 loopback OAuth，按开源 SIWC 文档注册 / 换 token，写入 `data/settings/siwc_profiles.json`。
2. CFG-1 内建卡片 `siwc` + 内建账户 `siwc`；`active.generation`和判分可一起指向它。
3. 新调用路径：`POST https://api.openai.com/v1/responses`，`store: false`、`stream: true`。
4. **生成和判分都走 SIWC**（判分默认跟随生成，可另选模型，见 §4.3）。研究会话 `/ws/run` 完整能跑。
5. 持久世界：允许创建 / 恢复，但 **CacheWarmer 关闭**；token 过期响亮失败，不回退 API Key。
6. 面板：GET 能看见只读槽位（已连接 / 过期 / 邮箱掩码）；PUT `active` 能切到 `siwc`。连接动作本身在脚本里，不在 Dashboard 里走完整 OAuth。

不做（以后再说）：

| 以后 | 原因 |
|------|------|
| Dashboard 内嵌 OAuth 按钮 | 开源流程强制 `127.0.0.1` 回调；远程纯浏览器要 partner `redirect_uri` |
| 每管理员各连各的 ChatGPT | 与 CFG-1「一台服务器一套生效线路」冲突，且 profile 文件权限更复杂 |
| 生成 SIWC + 判分 API Key 双轨 | 测试场景不需要；双轨会让「没烧 Key」这句话变假 |
| 把 SIWC 当生产默认线路 | 预览限制、每周每应用上限、采样参数被禁、行为与 MiMo 不一致 |
| 完全对齐 OpenClaw 多账户 / Codex / 托管插件 | PNS 只要多一种 provider 来源 |
| 流式把 token 推给浏览器 | PNS 生成是同步收齐再提交；SIWC 的 `stream: true` 只在进程内聚合 |

验收一句话：**连 SIWC → 选场景跑 8～20 轮 → 看 history / drift → 切回 Key；全程没动 `MIMO_API_KEY`。**

### 2.2 以后可以长的

- 申请 partner client，Dashboard「连接 ChatGPT」。
- 生成走 SIWC、判分走廉价 API Key（低温 Router）。
- 持久世界长时自治的专门策略（预刷新、额度提示、禁止当默认）。
- Business 工作区 External access 的运维说明做成面板文案。

---

## 3. 与 OpenClaw 的对齐点

抄生命周期和调用约束，不抄产品形态。

```text
操作者在「能打开系统浏览器」的那台机器上
    → python scripts/siwc_connect.py
    → Continue with ChatGPT
    → 首次 client_id=dynamic_agent_client
         + agent_name_hint=Starlight-PNS
         + 稳定的 ext_agent_host_id
    → 回调落在 http://127.0.0.1:<port>/auth/callback（不能用 localhost）
    → 下发 oaiapp_…，连同 access / refresh / id_token 存本地（0600）
    → 推理走 https://api.openai.com/v1/responses
         必须 store:false + stream:true + Bearer（套餐 token）
```

OpenClaw 三种方式并存（SIWC / Codex login / API key）；PNS v1 只加 SIWC，API Key 路径原样不动。

参考：

- [Registration and sign-in](https://developers.openai.com/siwc/token-sharing-open-source/sign-in)
- [Preview limitations](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations)
- [OpenClaw OpenAI authentication](https://docs.openclaw.ai/providers/openai/authentication)

---

## 4. CFG-1 怎么长出来

CFG-1 的权威在 `pns/runtime/provider_settings.py`。下游从不看卡片，只看展开后的两条 `Line`（生成、判分）。SIWC 必须从这条路上长出来：多一种**内建卡片**，展开成普通 `Line`，凭据种类不同、协议不同。

### 4.1 不把 OAuth token 写进 `provider.json`

`provider.json` 是**卡片 API Key** 的唯一权威主文件（它的 `.prev`、写盘临时文件和备份同样装着 token）。OAuth 的 access / refresh / id_token 形状不同、会轮转、不能当「新建卡片必填的 token」字段。

因此：

| 文件 | 职责 | 版本 |
|------|------|------|
| `data/settings/provider.json` | 普通卡片 + `active`（可指向 `siwc`） | 仍为 **v2**，不升版本 |
| `data/settings/accounts.json` | 账户目录；补内建 `siwc` 账户 | 仍为 v1 |
| `data/settings/siwc_profiles.json` | SIWC 凭据的唯一权威 | **新文件，version 1** |
| `data/settings/siwc_host.id` | 本机 `ext_agent_host_id`（稳定 UUID） | 纯文本一行 |

`siwc_profiles.json` 走与 `settings_files.durable_write` 相同的合同：POSIX 下临时文件创建即 `0600` → fsync → rename → 目录 fsync（Windows 下 `chmod` 不收紧 NTFS ACL，需依靠用户目录权限保护）。Docker 部署时容器以 UID `10001` 运行（见 `Dockerfile`）：由于每次 `login` / `refresh` 都是先建新临时文件再原子替换，**即使之前改过属主，以 root 或普通宿主机 UID 再次运行 `siwc_connect.py` 仍会把新 `siwc_profiles.json` 写成该宿主 UID 所有的 `0600` 文件，容器 UID `10001` 将无法读取**。因此建议直接以 UID `10001` 对同一数据卷运行登录与刷新（`settings/` 目录对 UID `10001` 可写），或者在**每一次**宿主机侧 `login` / `refresh` 之后立刻对整个 `settings/` 目录执行 `sudo chown -R 10001:10001 <settings_dir>` 并用 `ls -la` 核对属主，**不要**放宽 `0600` 权限。锁文件以只读方式打开加锁（本地文件系统上 `flock` 不需要写权限；NFS 例外，NFS 本来也不受支持，见 DEPLOY_UBUNTU_DOCKER.md），所以别的用户创建的锁文件只要容器可读就不会卡住后续刷新；`settings/` 目录本身必须对容器可写（原子替换要在目录里建临时文件）。对外投影、日志、异常消息**从不**带 token 原文（与 `Secret` 纪律一致）。

`provider.json` 的 `version` 保持 2：active 多认一个保留名，形状校验向后兼容。旧镜像读到 `active.generation = "siwc"` 会当「生成用的卡片不存在」失败 —— 这是预期；回滚前先把 active 切回 `env` 或普通卡片（与 CFG-1 §9 回滚纪律同类：新功能依赖新代码）。

### 4.2 内建卡片 `siwc`、内建账户 `siwc`

与 `env` 对称：

```text
ENV_CARD = "env"          ENV_ACCOUNT = "env"
SIWC_CARD = "siwc"        SIWC_ACCOUNT = "siwc"
```

- `siwc` 是保留的卡片 id / 账户 id，不能用作面板新建。
- 卡片**不出现**在 `provider.json` 的 `cards` 里（同 `env`）。
- 账户可以落进 `accounts.json`（同 `ensure_env_account`），kind 为 `siwc`，币种建议 `USD`（套餐额度在 ChatGPT Usage 页，本机账单只做外账标记），`balance` 仍是 `manual`。倍率默认 `"1"`，花费估算仍可记，面板文案标明「计入 ChatGPT 套餐，不在本服务器账单」。
- `ACCOUNT_KINDS` 增加 `"siwc"`。面板新建账户不许选 kind=`siwc`（与不许选 `env` 相同）。

公开投影（`siwc_card_view`，仿 `env_card_view`）：

```json
{
  "id": "siwc",
  "name": "ChatGPT 套餐（Sign in）",
  "account": "siwc",
  "builtin": true,
  "available": true,
  "api_format": "openai_siwc",
  "base_url": "https://api.openai.com/v1",
  "model": "gpt-5.6-luna",
  "has_token": true,
  "token_hint": null,
  "connected": true,
  "email_hint": "u***@example.com",
  "expires_at": "2030-01-01T00:00:00+00:00",
  "scopes_ok": true,
  "problem": null
}
```

`token_hint`：OAuth access token 往往不够长或不宜给末四位；v1 **不给 hint**，只给 `connected` / `expires_at` / 邮箱掩码。`available` 为假时 `problem` 是固定措辞（未连接、缺 `chatgpt.tokens.use.direct`、refresh 失败），不含 token。

`ModelSettings.public_dict()` 增加 `siwc_card` 字段，与现有 `env_card` 并列。GET `/api/settings/provider` 原样带出。

### 4.3 `Line` 与 `Secret`

现有 `Line` 字段够用，加两个：

```text
Line.api_format   现有 "anthropic" | "openai"
                  新增 "openai_siwc"（只由内建 siwc 卡片展开出来）

Line.credential   新增，缺省 "api_key"
                  SIWC 线路为 "siwc"

Line.token        仍是 Secret。SIWC 用 SiwcSecret：
                  只记 profile_id，reveal() 从内存中的 profile 取当前 access_token
                  （过期则先 refresh 再取）。repr / pickle 纪律与 EnvSecret 相同。
```

**面板卡片的 `API_FORMATS` 仍是 `("anthropic", "openai")`。** `_parse_card` 不接受 `openai_siwc`：那是展开产物，不是一张可手填的卡片。这样不会出现「普通卡片填一把 sk-、协议却走 Responses」的错配。

`validate_line`：`openai_siwc` 的 Base URL 必须是 `https://api.openai.com/v1`（host `api.openai.com`、https、无用户名密码）。模型名非空。账户存在且未退役。`require_token` 时 `SiwcSecret` 要能 `reveal()` 出非空 access token（profile 不存在或 refresh 失败 = 没有可用 token）。

展开（`expand()`）在 `card_id == SIWC_CARD` 时走 `_siwc_line()`，**不读 `.env` 的 API Key**。没选 `siwc` 时，缺 profile 不否决合法的 API Key 卡片（与「没选 env 时坏掉的 env 不否决合法卡片」同一条）。

判分模型：默认跟随。generation 是 `siwc` 时，`active.judge` 可以是 `{ "follow": "generation" }`，或 `{ "card": "siwc", "model": "<模型名>" }`（同一个登录、同一条通道，只换模型；省略 `model` 等于用登录里的模型）。不允许「生成 siwc、判分用另一张卡片」，也不允许「判分 siwc、生成用别的卡片」，两种都在保存时拒绝。

回滚注意：旧版本不认 `{ "card": "siwc" }` 的判分，会把整份设置当成损坏。换回旧镜像之前，先把判分改回跟随生成。

`parse_active`：`generation` / `judge.card` 除 `env` 和 `cards` 里的 id 外，允许 `siwc`。

### 4.4 `siwc_profiles.json` 形状

v1 只支持一个 profile，id 固定为 `default`（文件仍做成 map，免得以后加账户时改版本语义）。

```json
{
  "version": 1,
  "host_id": "urn:uuid:…",
  "profiles": {
    "default": {
      "email": "user@example.com",
      "issuer": "https://auth.openai.com",
      "subject": "<validated sub>",
      "client_id": "oaiapp_…",
      "ext_agent_host_id": "urn:uuid:…",
      "id_token": "<redacted on disk as plaintext, never in logs>",
      "access_token": "…",
      "refresh_token": "…",
      "token_type": "Bearer",
      "expires_at": "<UTC, 由 expires_in 算出来>",
      "scopes": [
        "chatgpt.tokens.use.direct",
        "email",
        "offline_access",
        "openid",
        "profile",
        "resource.invoke"
      ],
      "model": "gpt-5.6-luna",
      "saved_at": "<UTC>"
    }
  }
}
```

约束：

- 明文 token **只**在此文件。进内存一律 `Secret` / `SiwcSecret`。
- 成功 refresh 时 **access_token、expires_at、granted scopes、轮转后的 refresh_token 一起替换**（OpenAI 文档要求）。
- 校验 ID token：JWKS 验签、issuer、audience=issued `client_id`、exp、nonce。`sub` 是账户身份。返回登录时 `sub` 对不上就拒绝覆盖。
- 没有 `chatgpt.tokens.use.direct` 的 profile **不算可推理**：`available=false`，`expand` 出来的线路 `token` 为空。身份登录成功但没开 token sharing，与 OpenClaw 一样：能存账号，不能调模型。
- 文件不存在 = 未连接，不是配置损坏。文件存在但 JSON 坏了 / version 不认识 = `ProviderSettingsError`，**不能**当成空的接着写（会把 refresh token 抹掉）。恢复方式仿 `provider_resolve.py`：停手、核对、必要时删文件后重新 `siwc_connect.py`。

### 4.5 加载 vs 发布

沿用 CFG-1 对 env 的宽严：

| 时机 | SIWC 是生效线路时 |
|------|-------------------|
| 普通加载（开发机起来、Dashboard 能开） | 缺 profile 不让整个 `ContentRegistry` 构建失败；`siwc_card.available=false` |
| `validate_for_publish`（PUT active 切到 siwc） | 必须已连接、scope 含 `chatgpt.tokens.use.direct`、能 refresh 或 access 未过期 |
| `SessionRuntime.create` / `build_adapters` | `line.token` 为空 → 现有固定文案路径，SIWC 用更明确的一句（§9） |

这样：连过又过期、被登出、或者文件损坏，服务仍然能起来，面板也能进（且可新建/编辑备用救援卡），操作者能从面板切回 `env` 或其它卡片。不会出现「SIWC 坏了整台生产起不来，而 API Key 其实还在」。

**严格 fail-closed 边界**：`siwc_profiles.json` 存在但损坏时，所有**推理入口**（`SiwcSecret.reveal()` / 会话 / 持久世界）、**发布校验**（`PUT /active` 切到 `siwc`、`.txn` 恢复）以及**写盘入口**（`save_profile` / `siwc_connect.py`）仍然一律 fail-closed，绝不把坏文件当空文件覆盖，也不静默回落到 API Key。

### 4.6 重载边界

`ContentRegistry` 构建时读 `siwc_profiles.json` 的**非机密投影**（connected、expires_at、model、scopes_ok）。access token 不进快照。`SiwcSecret.reveal()` 用到时才问 profile 模块。

`pns/runtime/content_registry.py` 的 `RELOADABLE_SOURCES` 应加上 `data/settings/siwc_profiles.json`（实现时同时改 `docs/ARCHITECTURE.md` 与 `tests/test_config_reload.py`）。连接 / 刷新写盘后，下一次 reload 更新投影；**已经开着的研究会话和持久世界**仍锁在创建时的线路对象上，但 `SiwcSecret.reveal()` 读的是活的 profile，所以同一条 SIWC 线路上 refresh 对已开世界生效（这是 OAuth 的必要例外，与「重载不改 WorldState」不冲突：改的是凭据，不是世界真相）。

---

## 5. `scripts/siwc_connect.py`

与 `scripts/oobe.py`、`scripts/provider_resolve.py` 同类：人在服务器（或开发机）上跑的一次性动作，不是 FastAPI 路由。v1 **不**把授权码交换放进 Dashboard。

### 5.1 职责

1. 读或生成 `ext_agent_host_id`，写入 `data/settings/siwc_host.id`（已有则复用；同一主机永远不要换）。
2. 在本机起 HTTP loopback，路径固定 `/auth/callback`，host 必须是 `127.0.0.1`，**禁止**写成 `localhost`。端口可选（文档示例 1455；占用则换，例如 17860）。**同一次**授权请求与 code exchange 的 `redirect_uri` 必须字节级相同。
3. 打开系统浏览器：
   - 首次：`client_id=dynamic_agent_client`，带 `agent_name_hint=Starlight-PNS`、`ext_agent_host_id`。
   - 已有 issued `oaiapp_…`：用它，**不要**再把 `dynamic_agent_client` 当 client_id 去换 token。可带 `login_hint`；**不带** `id_token_hint`（授权 URL 会进浏览器历史和启动参数，原始 ID token 不能出现在那里）。
4. PKCE S256、随机 `state`、OIDC `nonce`，都绑在这一次尝试上，回调时校验。
5. scope：`openid profile email offline_access resource.invoke chatgpt.tokens.use.direct`；`resource=https://api.openai.com/v1`。
6. 回调：`error=access_denied` 则停，不换 code。新注册必须带回 issued `client_id`；回调里的 client_id 若与待处理的不一致，拒绝。
7. `POST https://auth.openai.com/api/accounts/oauth/token`，`authorization_code`，无 client secret。`invalid_grant` 则丢 code、用 issued client_id 重开授权。
8. 验 ID token；确认 granted scopes 含 `chatgpt.tokens.use.direct`。
9. 原子写入 `siwc_profiles.json`。
10. 打印下一步（固定措辞）：已连接；请在面板把生成线路切到「ChatGPT 套餐」，或 `PUT /api/settings/provider/active` `{"generation":"siwc","judge":{"follow":"generation"}}`。跑完切回 `.env` 或其它卡片。

子命令建议：

```text
python scripts/siwc_connect.py            # 登录 / 首次注册
python scripts/siwc_connect.py status     # 已连接？过期？scope？不打印 token
python scripts/siwc_connect.py logout     # 删 profile（保留 host_id）；不自动改 active
python scripts/siwc_connect.py refresh    # 只刷新，不打开浏览器
```

`logout` 若当前 `active` 仍指向 `siwc`，只删凭据、不改 `provider.json`。下一次生成会响亮失败（§9），面板仍能切走。不在 logout 里偷偷改 active：那是模型设置保存，要走闸门和关世界。

### 5.2 部署约束（v1 故意收窄）

开源 SIWC **没有** device code。浏览器必须能打到这台机器上的 `127.0.0.1`。

| 跑法 | v1 |
|------|----|
| 开发机 `PNS_BIND=127.0.0.1`，浏览器同一台 | 支持。脚本与进程同机，写 `data/settings/` |
| Docker，数据卷挂着 `data/` | 脚本在**宿主机**跑，写入卷里的 `settings/`；不要在无端口映射的容器里听 127.0.0.1 再指望远程浏览器回调 |
| 远程 VPS，只开 Dashboard | **不支持。** 需要以后的 partner redirect 或 SSH 反向把浏览器开在服务器上（不推荐写成功能） |

Business / 工作区：管理员要在 OpenAI Admin Console 打开该应用的 External access，且「Use ChatGPT plan」为 Allowed。个人 Plus/Pro 以 OpenAI 当时的预览资格为准。文档里写清，PNS 不探测、不绕过。

`agent_name_hint` 全安装一致用 `Starlight-PNS`。用户在同意屏上改显示名只影响 ChatGPT 侧展示，不是身份。

---

## 6. Responses API 调用路径

### 6.1 为什么不能复用现有 openai 分支

今天两处真正发请求的地方：

- 生成：`pns/logic/simulation.py` 的 `call_character` —— `api_format == "openai"` 走 `client.chat.completions.create`（带 `max_tokens`、`temperature`、`messages` 里的 `role: system`）。
- 判分：`pns/logic/router.py` 的 `_call` —— 同样 `chat.completions.create`，`temperature=0.1`。
- 计量：`MeteredClient` 只拦 `chat.completions.create` / `messages.create`。
- 续命：`CacheWarmer` 同样打这两条。

SIWC 预览（官方 [Preview limitations](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations)）要求：

| 必须 | 禁止 |
|------|------|
| `POST /v1/responses` | `chat.completions` |
| `store: false` | `store: true` / 默认存储 |
| `stream: true`（进程内收齐） | 非流式 |
| `instructions` 或 developer 消息承载现在的 system | `input` 里 `{type:"message", role:"system"}` |
| 每次把所需上下文放进 `input` 数组 | `previous_response_id`（HTTP） |
| | `temperature`、`max_output_tokens`、`top_p`、`metadata`、`user`、`prompt`、缓存保留等一长串字段 |

用套餐 token 打 `chat.completions` 会失败或违规。所以 **`openai_siwc` 必须是独立分支**，现有 `openai` / `anthropic` 一行都不改语义。

### 6.2 新模块 `pns/logic/openai_responses.py`

唯一一处知道 Responses 形状的地方（与「`call_character` 是唯一按 provider 分支生成」同一条纪律：再写一份就会一条路修好、另一条还走 completions）。

职责：

1. `create_responses_client(access_token) -> OpenAI`：`base_url=https://api.openai.com/v1`，Bearer 为套餐 access token。
2. `complete_text(client, *, model, instructions, input_items) -> ResponsesResult`：
   - 发 `responses.create(..., store=False, stream=True)`；
   - 在进程内把 SSE 收成完整文本 + usage + 结束原因；
   - **不**把 `temperature` / `max_output_tokens` 传上去。
3. `complete_json(...)`：判分用，同样的通道，只是调用方解析 JSON。
4. 结束原因映射：预览没有 `max_output_tokens`，截断检测改看流结束 / `incomplete` 状态。若能判断「没说完」，抛现有的 `GenerationTruncated`（世界仍然不许提交半句话）。判断不了就当普通失败，不将就。
5. 401 / `token_expired`：交给 profile 模块 refresh，**同一请求只重试一次**（对齐 OpenClaw：refresh 后 retry once）。refresh 失败不再试、不换别的线路。

`create_client`（`router.py`）增加分支：

```text
api_format == "openai_siwc"
    → 用 settings.token.reveal() 得到 bearer
    → 返回能被 MeteredClient 拦住 responses.create 的 client
       （SDK 的 client.responses.create）

其它格式
    → 现有逻辑，零改动
```

`composition.build_adapters` 继续调用 `self._client_factory(line.token.reveal(), settings=line)`。工厂失败的对外文案仍然完全固定、不含 str(e) / 类型名（密钥边界，CFG-1 已有）。

### 6.3 `call_character` / `_call` 的映射

生成（`simulation.call_character`）：

```text
system  → 请求的 instructions
history → input[]：role 仅 user / assistant（现有 history 已是这个形状）
correction 仍拼进 instructions 末尾（现有「【注意】」）
temperature / max_tokens 参数保留在函数签名里（研究会话和自主路径都在传），
          SIWC 分支显式忽略，不假装生效
```

判分（`router._call`）：

```text
ROUTER_SYSTEM → instructions
user_msg      → input 里一条 user
不再发送 temperature=0.1
judge_thinking 对 SIWC 无意义，忽略
```

v1 接受：Router 不再是低温分类器，drift 分布会和 MiMo API Key 判分不同。测试小时可以看「角色会不会说话、会不会被拒」；**不能**把这次 drift 和正式评测混在一张表里。记录里 `generator_provider` / 线路 `card=siwc` 必须能把这批数据筛出去。

### 6.4 计量、续命、价目

`MeteredClient`：`protocol == "openai_siwc"` 时拦 `responses.create`（或内部聚合函数，但必须是「唯一真正碰到 provider」的那一层）。流式聚合后的对象上要有 `usage`，供 `normalize_usage` 读。

`normalize_usage`：为 `openai_siwc` 增加 Responses 的 usage 形状（`input_tokens` / `output_tokens` 等；以 SDK 实际字段为准，测不准就记 `None`，不要把 Anthropic 的缓存公式套上来）。估算失败 = 账本该字段空，不编造。

账本行：`line` / `card=siwc` / `account=siwc` / `host=api.openai.com`。面板显示「计入 ChatGPT 套餐，不在本服务器账单」。ChatGPT 侧的每周每应用上限 PNS **看不到**（OpenClaw 也不展示 SIWC quota）；超限就是上游 4xx，按现有 `classify_failure` 记账。

`CacheWarmer`：SIWC 线路 **强制不挂续命**（预览禁一串 cache / 会话字段；续命请求形状对不上）。`build_adapters` 里 `generation.api_format == "openai_siwc"` 时视同 `warm_window_seconds=0`。

价目表：没有 Platform 单价。`estimate_cost` 对 `openai_siwc` 返回 `None` 或 0，并由账户文案说明。不要用 gpt-4o 的 Platform 价去吓操作者或反向「省了多少」。

---

## 7. 接到 PNS 的哪些入口

凭据、client、策略仍然只从服务器侧来，不进请求体、不进存档。SIWC 不改变这条。

### 7.1 研究会话：`SessionRuntime.create`

`pns/runtime/session_runtime.py` 已经按两条 `Line` 调 `create_client`。`openai_siwc` 只要 `create_client` 与 `call_character` / `router.judge` 认新格式即可，编排不用分叉。

空 token 的现有文案是「找不到 API Key，请刷新页面完成配置向导…」。SIWC 生效但未连接时改为固定句：

> ChatGPT 套餐未连接或已过期，请在这台机器上运行 python scripts/siwc_connect.py，或在模型设置里换回 API Key 线路

客户端工厂异常仍用现有固定句，不把 OAuth 错误原文带过边界。

研究会话是 v1 的主路径：短、同步、有轮次上限，和「测一小时」匹配。

### 7.2 持久世界：`WorldControlPlane.build_adapters`

`build_adapters` 今天：

1. 两条线路都要有 token、生成要有模型名，否则 `AdaptersUnavailable`。
2. `_client_factory(line.token.reveal(), settings=line)` 各建一次。
3. 每条线路一个 `MeteredClient` + `UsageMeter`（协议决定怎么读 usage）。
4. 生成线路上可能挂 `CacheWarmer`。

SIWC 时：

- (1)(2)(3) 同构：`reveal()` 可能触发 refresh；失败 → `AdaptersUnavailable`，固定文案同 §7.1。
- (4) 不挂续命。
- 世界入口仍受 `ProviderSwitchGate.world_entry` 保护。adapters 仍然只在 create / create_formal / restore 时按当时的 registry 建一次。
- 已打开的世界：线路对象是当时的 `openai_siwc` Line；活的是 `SiwcSecret` 背后的 profile。中途 refresh 成功则继续；refresh 失败则下一次生成 / 判分响亮失败，**不**改去 `.env`。操作者 Stop、关世界、切线路、再恢复。

v1 **允许**短时持久世界，但文档标明：不适合长时自治（额度、过期、采样不可控、与正式评测不可比）。不在代码里再加「SIWC 禁止开世界」的硬开关，除非实现时发现 restore 半路过期无法安全表达 —— 那时再 fail-closed 拒绝入口，固定文案说明。

### 7.3 面板与 `provider_api`

现有写操作顺序不变（CFG-1 §5）：`ProviderSwitchGate` → 所有持久世界已关闭 → 读当前 `provider.json` → 内存里改 → 校验 → `provider_txn`。

| 操作 | 是否走闸门 / 关世界 | 说明 |
|------|---------------------|------|
| `siwc_connect.py` 写 profile | 否 | 只增 / 换凭据，不改 active。已开世界的 SIWC 线路下次 `reveal()` 能用新 token |
| `PUT /api/settings/provider/active` 切到或切走 `siwc` | **是** | 与换任何一张卡片相同：409 `world_open` |
| `DELETE /api/settings/provider` 回到 env | 是 | 现有行为；不删 `siwc_profiles.json` |
| `siwc_connect.py logout` | 否 | 见 §5.1 |

GET 增加 `siwc_card`。不新增「把 OAuth token POST 给服务器」的接口。v1 也不做 `POST /api/settings/provider/siwc/connect`。

面板 UI（v2，可后于脚本）：只读槽 +「生成用这个」按钮（就是 PUT active）+ 文案「请在服务器上运行 siwc_connect.py」。未实现 UI 时，用 API 或临时 curl 也能完成验收。

### 7.4 `ProviderSwitchGate` / `provider_txn`

切到 `siwc` 就是一次普通的 `set_active`：候选 document 的 `active.generation = "siwc"`，cards 原样。`validate_for_publish` 走 §4.5。事务文件、隔离、`scripts/provider_resolve.py` **不**为 SIWC 另开一套；坏的是 `provider.json` 仍走原恢复。坏的是 `siwc_profiles.json` 则手修 / 重连，不塞进 `provider.txn`（两种文件的权威不同，混进同一个 txn 会把 API Key 卡片和 OAuth 轮转绑死）。

设置隔离期间世界入口仍然拒绝（现有 §5.4）。SIWC 刷新写 profile **不是**模型设置保存，不进隔离。

### 7.5 其它调用方

| 调用方 | v1 |
|--------|----|
| 研究会话 WS | 支持 |
| 持久世界时钟 / 自主开口 | 支持，关续命 |
| `scripts/model1_compare.py` 等离线脚本 | 不主动接 SIWC；仍用当时的 registry。若 active 已是 siwc，行为跟随，不特殊处理 |
| 缓存预热 | 关闭 |
| oobe.py | 不改；SIWC 不是首次向导里的服务商选项 |

---

## 8. 失败模式（不许悄悄烧 API Key）

原则：**SIWC 线路失败就失败。** 不回退 `.env`，不换备用卡片，不把判分偷偷改去 MiMo。否则「没烧 Key」无法保证，账本也会记错账户。

| 情况 | 行为 |
|------|------|
| 未运行 `siwc_connect.py` | 卡片 `available=false`；切过去的保存拒绝；已是 active 则 create / build_adapters 固定文案失败 |
| 身份登录成功但未授予 `chatgpt.tokens.use.direct` | 同上，`scopes_ok=false` |
| access 过期，refresh 成功 | 静默（写盘），当次调用继续 |
| access 过期，refresh 失败 / 无 refresh_token | 固定文案，要重新 `siwc_connect.py` |
| 调用 401，refresh 后再 401 | 不再试，同上 |
| 上游额度 / 每周每应用上限 | 按现有传输失败记账；文案可写「ChatGPT 套餐额度或应用限额已用尽，请到 ChatGPT Settings → Usage 查看」 |
| 预览拒了禁字段 | 视为实现 bug：请求构造不得带那些字段；测试锁请求形状 |
| `siwc_profiles.json` 损坏 | 加载报 `ProviderSettingsError`；不能当空文件覆盖 |
| 操作者期望的 temperature / max_tokens 未生效 | 不报错、不回退。文档与面板小字说明「套餐线路不能设置采样参数」 |

对外文案仍然固定措辞，不带 token、不带 refresh 响应原文。原始异常留 `__cause__`，不打进会出界的日志。

---

## 9. 用量与「不烧 API」的边界

不烧的是 **Platform / MiMo API Key**。烧掉的是 ChatGPT 订阅里划给「Starlight-PNS」这个应用的额度（可能有每周每应用上限、Business 工作区共享上限）。一小时、8～20 轮通常够；把 `PNS_AUTONOMY_ACTIVATIONS_PER_RUN` 拉满更容易撞上限 —— 这也是「别当生产默认线」的理由。

Business：Tenant settings → External access 允许该应用，Usage limits → ChatGPT plan → Usage in other services 设共享上限。超限时让操作者找工作区管理员，PNS 不伪造额度数字。

---

## 10. 建议实现顺序

1. 本文落地（已完成）。实现前若官方预览约束有变，先改本文 §6。
2. `pns/runtime/siwc_profile.py`：读盘、公开投影、refresh、`SiwcSecret`。单测用固定 JSON fixture，不联网。
3. `scripts/siwc_connect.py`：可先打通授权 + 落盘 + `status` / `logout`；用一次真实登录手工验。
4. CFG-1：`SIWC_CARD` / `SIWC_ACCOUNT`、`parse_active`、`expand`、`public_dict`。测试扩 `tests/test_provider_settings.py`、`tests/test_provider_api.py`。
5. `pns/logic/openai_responses.py` + `create_client` / `call_character` / `_call` / `MeteredClient` / `normalize_usage`。请求形状用 mock 锁死：必有 `store=False, stream=True`，必无 `temperature`。
6. `SessionRuntime` 文案；`build_adapters` 关续命。
7. 面板只读槽 + 切换（可后做）。
8. 手工验收：§2.1 那句话。

不把 OAuth 流程写进 unittest 里打真 `auth.openai.com`。

---

## 11. 验收清单

操作者本机已有 ChatGPT 套餐、预览资格允许 token sharing。

- [ ] 不配置 / 撤销 `MIMO_API_KEY`（或故意配错）时，`.env` 线路不可用。
- [ ] `python scripts/siwc_connect.py` 能在浏览器完成 Continue with ChatGPT，`siwc_profiles.json` 为 `0600`（或 Windows 等价），`status` 显示 connected 且 `chatgpt.tokens.use.direct`。
- [ ] `PUT active` 到 `siwc` + judge follow：未关世界则 409；关世界后保存成功，GET 的 generation.card 为 `siwc`。
- [ ] 开研究会话 8～20 轮：角色有台词，Router 有 JSON 结果（允许分数分布与 MiMo 不同），账本行 `card=siwc`、`account=siwc`、`host=api.openai.com`。
- [ ] 过程中抓请求：只有 `/v1/responses`，带 `store=false` 与流式；没有 `/v1/chat/completions`，没有对 MiMo 主机的调用。
- [ ] `logout` 或删 profile 后下一轮生成失败，文案指向 `siwc_connect.py`；没有对 `.env` Key 的请求。
- [ ] 切回 `env` 或普通卡片后，行为与改动前一致。
- [ ] `siwc_profiles.json` 未进 git；日志 / API / 异常类型名里没有 access_token。

---

## 12. 参考

OpenAI：

- [Sign in with ChatGPT — 网站登录](https://developers.openai.com/siwc/website)（身份 OIDC；PNS v1 不用它当用户登录）
- [开源注册与登录](https://developers.openai.com/siwc/token-sharing-open-source/sign-in)
- [预览限制（Responses 必填 / 禁字段）](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations)
- [申请商业 client id](https://developers.openai.com/siwc/request-client-id)
- [在其它应用使用 ChatGPT 套餐](https://help.openai.com/en/articles/20001542-using-your-chatgpt-plan-in-other-apps-and-sites)

OpenClaw：

- [OpenAI authentication（SIWC / Codex / API key 对照）](https://docs.openclaw.ai/providers/openai/authentication)

PNS 现有边界：

- `pns/runtime/provider_settings.py` — 卡片、线路、`Secret`、env 派生
- `pns/runtime/provider_switch.py` — 保存与世界入口互斥
- `pns/runtime/provider_txn.py` — 模型设置文件事务
- `pns/interfaces/provider_api.py` — 面板 API
- `pns/interfaces/composition.py` — `build_adapters`
- `pns/runtime/session_runtime.py` — 研究会话建 client
- `pns/logic/router.py` — `create_client` / 判分调用
- `pns/logic/simulation.py` — `call_character`
- `pns/interfaces/usage_meter.py` — 传输层拦截
- `docs/DEPLOY_UBUNTU_DOCKER.md` §9.3 — 模型卡片运维
- `docs/ARCHITECTURE.md` — 重载边界与卡片展开
