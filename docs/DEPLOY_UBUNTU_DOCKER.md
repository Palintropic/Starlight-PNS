# Ubuntu Server + Docker 部署边界（DEPLOY-1）

本文是 Starlight-PNS 在**独立 Ubuntu Server 虚拟机 + Docker Engine + Compose** 上的部署契约。
第一节到第三节是边界与验收条件（写在实现之前，用来判定实现有没有成立）；第四节起是操作手册。

运维边界：ESXi、虚拟机、网络、DNS、TLS 和真实凭据属于操作者。本仓库只交付文件和步骤，
不登录、不改动任何服务器。

---

## 1. 固定拓扑

```text
ESXi
└─ Ubuntu Server VM（本地 ext4，linux/amd64）
   └─ Docker Engine + Docker Compose
      └─ starlight-pns 容器（FastAPI + 已构建的 Dashboard，同一个源）
         ├─ 具名卷 pns-data     → /app/data     （世界存档、所有权锁、评分与审核记录）
         └─ 具名卷 pns-history  → /app/history  （会话归档 Markdown）
```

不引入、也不支持：WSL、Windows 容器、Docker Desktop、Kubernetes、多机编排、
共享网络文件系统（NFS/SMB）、ESXi 自动化层。Sekai Times / WordPress 集成属于 `ST-1`，不在本板。

P12 的耐久性建立在**本地文件系统**语义上：`flock` 排他锁、`os.replace` 原子替换、目录 `fsync`。
把 `/app/data` 放到 NFS/SMB 上会让这三条同时失去意义，本板不声称支持那种拓扑。

运行架构是 `linux/amd64`。在这台虚拟机上构建时它是默认值，不用管；只有在别的机器上构建再把
镜像搬过来的时候才需要显式指定，见第 6.1 节。

---

## 2. 安全与生命周期边界

| # | 边界 | 机制 |
|---|---|---|
| B1 | 构建期没有任何密钥 | `.dockerignore` 排除 `.env` 与所有运行时数据；镜像里没有 `.env`；凭据只在运行时由 Compose 注入 |
| B2 | 管理操作必须鉴权 | 默认拒绝：除显式公开清单外的每一条路径（含 `/ws/run`）都要求已认证主体 |
| B3 | 鉴权在服务端且 fail-closed | 生产模式下缺少/不合法的 `PNS_ADMIN_TOKEN`、或者一个启用着的管理员账户都没有，都让**进程起不来**，不回落到开发模式；浏览器拿到的是服务端签发的 HttpOnly 会话 Cookie，凭据不进 JS 包、不进 URL |
| B3a | 人与自动化是两种主体 | 浏览器登录只认账户（用户名 + Argon2id 密码）；`PNS_ADMIN_TOKEN` 只走 `Authorization: Bearer`，是 break-glass / 自动化的**非人类**主体，登录框不收它 |
| B3b | 权限默认拒绝写 | 判据来自方法和路径而不是路由挂没挂依赖：非安全方法与 WebSocket 默认要求 `operate`，账户管理再加一层 `accounts:manage`；`observer` 改不了任何东西 |
| B3c | 撤销即时且可离线 | 停用/改角色/改密码推进账户库里的安全修订号，目标手上的会话在**下一次请求**就失效——不依赖进程内的一次通知，也不需要重启服务 |
| B4 | 运行时数据在镜像之外 | 存档、锁文件、评分与审核记录、会话归档全部落在具名卷上；重建容器、换镜像都不碰它们 |
| B5 | 文件系统语义诚实 | 单写者：一个数据目录同时只允许一个应用容器；重复启动必须响亮失败，不是静默共写 |
| B6 | 重启不等于 Start | 进程启动、容器重建、恢复世界都不会开启认知；**只有**已认证操作者显式 Start 才开始花模型额度。世界时间与现实 1:1，打开期间一直在走，与 Start 无关 |
| B7 | 停机有界且不说谎 | SIGTERM → 停止接新工作 → 等生命周期边界 → 最后一次 checkpoint → 如实报告；存不下去的世界不会被说成"干净关闭"，也不会被 release。Compose 的 `stop_grace_period` 大于应用停机预算；SIGKILL 之后能恢复到的只有最后一次成功 checkpoint |
| B8 | 健康检查不是耐久性表演 | `/healthz` 只回答"进程还能应答"，`/readyz` 只回答"启动配置完成了"；两者都不调用模型、不推进时间、不重载配置、不获取世界所有权、不泄露任何密钥或状态 |
| B9 | 一个生产源 | Dashboard 与 API 同源，由同一个 uvicorn 进程提供；生产不用 Vite dev server，不用自动重载的开发服务器，不靠 CORS 拼凑拓扑 |

### 2.1 生产模式与开发模式

两种模式**显式分开**，由 `PNS_ENV` 决定，生产镜像在 Dockerfile 里把它固化成 `production`：

- `PNS_ENV=production`：`PNS_ADMIN_TOKEN`（≥32 字符）、模型 provider 凭据、已构建的 Dashboard、
  **至少一个启用着的管理员账户**，四者缺一不可，缺任何一样**启动失败**；写回仓库源码的接口
  （World Editor、`POST /api/config`）一律拒绝，因为镜像层的写入在下一次重建时就没了。
  第一个管理员怎么来，见第 8 节。
- 其它取值（默认 `development`）：保持既有本地开发行为不变——既没有 `PNS_ADMIN_TOKEN`、账户库
  里也没有任何账户时不鉴权。账户库**只在有理由时才被创建**（生产、配了引导变量、或者库文件
  已经存在），所以一台从没配过账户的本地机器不会凭空多出一个空库。这条路径永远不会被生产镜像
  走到。

---

## 3. 可证伪验收条件

每一条都写明**怎么让它失败**。绿灯本身不算证据，能被证伪的绿灯才算。

| # | 断言 | 证伪方法 |
|---|---|---|
| A1 | 一次干净构建能通过 Compose 起来，Dashboard 与 API 同源可用，`/readyz` 只在配置可用之后才 healthy | 拿掉必填配置起容器：如果它仍然 healthy，或 Dashboard 打得开却调不通 API，A1 就是假的 |
| A2 | 重建容器不丢世界 | 建世界、提交可辨认状态、`docker compose down` 后重建镜像与容器、恢复；如果 revision 或状态回退，或状态其实来自镜像层（`docker diff` / 镜像内搜索能找到活数据），A2 就是假的 |
| A3 | 重启不会自动开始模型调用 | 把 provider 指向一个会计数的本地假端点；重启进程/容器、恢复世界、等待若干个 tick 周期，计数必须是 0；同一个假端点在显式 Start 之后必须计到 ≥1（否则计数器本身没有证伪能力） |
| A4 | 每个特权端点在做任何变更之前拒绝缺失/畸形/错误的凭据 | 无头、错 scheme、错值、重复头、错 Cookie 各打一次；拒绝之后世界目录的文件指纹、revision、活动状态必须逐字节不变 |
| A5 | 运行时密钥不出现在镜像、前端包、健康/状态响应或日志里 | 在 `docker history`、镜像文件全文搜索、`dashboard/dist` 全文搜索、所有公开与私有响应正文、以及捕获的 stdout/stderr（**含异常路径**）里搜索金丝雀密钥，命中任意一处 A5 就是假的 |
| A6 | SIGTERM 走文档写明的生命周期，容器不在边界落定之前报告已停止 | 空闲时与一次有界操作进行中各发一次 SIGTERM：进程必须在 grace 内退出、打印如实的关闭报告、磁盘上是最后一次成功 checkpoint；强杀之后恢复出来的必须正好是最后一次成功 checkpoint，不多不少 |
| A7 | checkpoint 失败不会被说成干净关闭，也不会丢掉唯一的恢复证据 | 让最后一次 checkpoint 失败：如果进程仍打印"干净关闭"、或锁记录被写成 `released`（等于告诉下一个拥有者上一个是干净走的），A7 就是假的 |
| A8 | 两个应用容器不能静默写同一个世界目录 | 对同一个数据目录起第二个写者：必须在 Compose 层（容器名冲突）或应用层（`409 world_already_open`）响亮失败，不允许两个进程同时持有同一个世界 |
| A9 | 生产缺少必填安全/配置项时启动失败，测试不能靠宽松默认值拿绿灯 | 逐项删掉 `PNS_ADMIN_TOKEN`、模型凭据、Dashboard 产物，各起一次：任何一次起得来，A9 就是假的。同时：把鉴权中间件摘掉之后，A4 的用例必须变红 |
| A10 | 公开面是一份显式清单，不是"忘了保护"的默认继承 | 新增一条路由而不改清单：它必须默认被保护。`dashboard/dist` 里出现清单没覆盖的顶层文件时，测试必须失败 |
| A11 | 健康检查没有权威副作用 | 连续打 `/healthz`、`/readyz`：世界存档根不许被创建，配置 revision 不许前进，模型假端点计数必须是 0，不许有世界被打开 |
| A13 | 登录失败之间无法区分 | 用未知用户名、错密码、被停用的账户各登一次：三次响应的状态码和正文必须逐字节相同；任何一处区别（含耗时上的分支）都让 A13 变假 |
| A14 | `observer` 改不了任何东西 | 用只读账户对**全表**每一条非安全方法路由各打一次，必须全是 403；再新加一条路由而不改任何清单，它必须仍然是 403 |
| A15 | 权威一变，会话立刻失效 | 用 A 的会话确认可用 → 由管理员停用/降级/重置 A 的密码 → A 的下一次请求必须是 401。绕过进程内的会话表、只改账户库（模拟离线命令或另一个进程），结论必须不变 |
| A16 | 最后一个管理员挪不走 | 停用/降级最后一个启用着的管理员必须 409；两个并发的降级请求只有一个能成功，之后启用着的管理员数必须仍然 ≥1 |
| A17 | 引导幂等，且不能复活权威 | 带着引导变量启动两次：账户只能有一个；对一个已经有账户的库启动，引导必须什么都不做 |
| A18 | break-glass 与人类账户互不相干 | 停用全部人类账户之后 bearer 仍然可用；bearer 不出现在用户列表里、没有密码可改；`PNS_ADMIN_TOKEN` 当密码从登录框登录必须失败 |
| A19 | 跨源写请求在认证之前被拒 | 带着有效会话 Cookie、`Origin` 指向别处发一次 POST 和一次 WebSocket 握手：必须 403 / 握手失败，且服务器侧没有发生任何变更 |
| A20 | 明文与哈希不出现在任何一处 | 在账户库文件、所有响应正文、前端产物和日志里搜索明文密码与 `$argon2`：命中任意一处 A20 就是假的 |
| A12 | 既有验证全绿 | 全量 Python 测试、Dashboard 测试与构建、`compileall`、`git diff --check` |

### 3.1 每条断言由什么盯着

| 断言 | 自动化验证 |
|---|---|
| A1 A2 A3 A5 A6 A8 | `scripts/docker_smoke.sh`（真镜像 + 真容器）与 `tests/test_deployment_process.py`（真进程 + 真信号）|
| A4 A9 A10 A11 | `tests/test_deployment_security.py` |
| A13–A20 | `tests/test_auth_api.py`（接口边界）与 `tests/test_accounts.py`（存储层不变量）|
| A5（日志与镜像层） | `tests/test_deployment_state.py`、`tests/test_deployment_package.py` |
| A7 | `tests/test_world_lifecycle.py`（P12 既有）与 `tests/test_deployment_process.py` |
| 交付包本身 | `tests/test_deployment_package.py` |

静态验证与一次真实的容器运行是两件事。交付报告要分开写明各跑了哪些，不允许把前者说成后者。

跑一遍真容器验收：

```bash
./scripts/docker_smoke.sh          # 跑完自动清理
KEEP=1 ./scripts/docker_smoke.sh   # 留下容器和卷供人工查看
```

它用独立的 Compose 项目名、独立的临时 env 文件和独立的卷，不碰仓库里的 `.env`，也不碰
默认部署；provider 指向一个不可路由的地址，所以整个过程不可能发生一次真实模型调用。

---

## 4. 前置条件

Ubuntu Server（22.04 / 24.04 LTS 均可），本地 ext4 根盘，虚拟机上装 Docker Engine 与 Compose 插件。
**不要**用 `docker.io` 那个发行版包，也不要装 Docker Desktop：

```bash
# Docker 官方仓库（Ubuntu）
sudo apt-get update
sudo apt-get install -y ca-certificates curl
sudo install -m 0755 -d /etc/apt/keyrings
sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
sudo chmod a+r /etc/apt/keyrings/docker.asc
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] \
https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo "$VERSION_CODENAME") stable" \
  | sudo tee /etc/apt/sources.list.d/docker.list > /dev/null
sudo apt-get update
sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin

sudo usermod -aG docker "$USER"   # 重新登录后生效
docker compose version            # 确认插件在（不是 docker-compose 那个老脚本）
```

再确认三件跟耐久性直接相关的事：

```bash
findmnt -no FSTYPE /var/lib/docker   # 应当是 ext4（或别的本地文件系统），不能是 nfs/cifs
timedatectl                          # 时钟同步开着——世界时间与归档时间戳都来自宿主时钟
df -h /var/lib/docker                # 卷装在这里；存档会随世界一起长大
```

存档增长的预算：1:1 运行的世界每个现实分钟记一条时间推进事件，实测约 1.3 MB / 模拟日，
也就是约 40 MB / 月、约 475 MB / 年（每个世界）。这是"一条事件都不丢"的代价，目前是刻意的。
已经过去的事件按模拟日封存成不再改动的分卷（`history/events-NNNNNN.jsonl`），每分钟一次的 checkpoint
不再重写这些事件。**但目前只有事件分卷**：曝光判定、排期投递箱与 Agency 记录仍整份留在 `world.json`
里，正式世界实测它们让 `world.json` 每模拟日多约 0.9 MB、checkpoint 每天慢约 30 ms。在它们也分卷
（或不再为时间事件写曝光判定）之前，不要让世界长期连续运行而不看这笔账。后台世界详情里的存档大小
就是它，看着它涨。

想收紧的时候，在后台世界详情里把「记录安静的分钟」拨成「不再记录」
（`POST /api/persistent-worlds/<world_id>/quiet-time-events`，`{"record": false}`，需要 operate）：
此后没有到期、没有作息变化的时钟步照样推进世界时钟，但不再写成时间事件。只影响之后，
已经存下的一条都不动；每次拨动记进世界的运维账本并立即存盘，重启不会拨回去。恢复时会核对：
时间事件之间的空档必须落在"不记录"生效的那段时间里，否则当作存档缺了事件，拒绝加载。

## 5. 目录与卷布局

```text
/opt/starlight-pns/          ← 克隆到哪里由你决定，这里用它举例
├── compose.yaml
├── Dockerfile
├── .env                     ← 你从 .env.example 复制出来的，chmod 600，不进版本库
└── ...仓库其余内容

Docker 具名卷（不在上面这棵树里）
├── starlight-pns_pns-data     → /app/data
│   ├── worlds/<world_id>/world.json    世界存档（状态 + 最近的事件 + 分卷清单）
│   ├── worlds/<world_id>/history/      已封存的事件分卷，封存后不再改动
│   ├── worlds/<world_id>/OWNER.lock    所有权锁
│   ├── usage/YYYY-MM-DD.jsonl          模型用量账本，按北京日期分文件（见 9.1）
│   ├── usage/balance_anchor.json       旧版本的单一余额锚点（新版本只在首次启动时迁移它，之后不再读写）
│   ├── usage/balance_anchors.json      按计费账户的余额锚点（见 9.3）
│   ├── usage/version_switch.json       最近一次旧版本 → 新版本切换的时刻（只用于提醒重填锚点）
│   ├── settings/provider.json          面板存的模型卡片和当前启用哪张，**含 token**（0600，见 9.3）
│   ├── settings/accounts.json          计费账户目录（不含 token）
│   ├── settings/provider.json.prev / provider.txn   保存事务的中间文件，正常情况下不存在
│   ├── accounts.sqlite3                账户与安全审计（0600，见第 8 节）
│   ├── drift_scores.jsonl              判分记录
│   └── review_decisions.jsonl          人工审核决策
└── starlight-pns_pns-history  → /app/history   会话归档 Markdown
```

镜像里的 `/app/data` 与 `/app/history` 是空目录且归 10001:10001 所有，具名卷首次挂载会继承这份
属主——所以用具名卷时宿主上**不需要**任何 `chown`。

想改用宿主绑定挂载（便于直接备份/查看）时，把 `compose.yaml` 的 volumes 换成：

```yaml
    volumes:
      - /srv/pns/data:/app/data
      - /srv/pns/history:/app/history
```

并且**必须**先把属主交给容器里的应用用户，否则非 root 的进程写不进去：

```bash
sudo mkdir -p /srv/pns/data /srv/pns/history
sudo chown -R 10001:10001 /srv/pns
```

绑定挂载的目标必须在本地文件系统上。NFS/SMB 会同时废掉 `flock`、原子替换和目录 `fsync` 这三条，
本板不声称支持那种拓扑。

## 6. 首次部署

```bash
sudo mkdir -p /opt/starlight-pns && sudo chown "$USER" /opt/starlight-pns
git clone https://github.com/Palintropic/Starlight-PNS.git /opt/starlight-pns
cd /opt/starlight-pns

cp .env.example .env
chmod 600 .env

# 生成管理凭据（至少 32 字符；示例占位串会被服务器拒绝）
openssl rand -hex 32
$EDITOR .env        # 填 PNS_ADMIN_TOKEN、provider 那四行、模型名

# 第一个管理员账户（生产模式没有它起不来，详见第 8 节）
docker compose run --rm --entrypoint "" app python scripts/accounts.py hash-password
$EDITOR .env        # 填 PNS_BOOTSTRAP_ADMIN_USERNAME 和 PNS_BOOTSTRAP_ADMIN_PASSWORD_HASH

docker compose up -d --build
docker compose ps   # STATUS 应当从 starting 变成 healthy
```

第一次构建要拉两个基础镜像并装依赖，通常几分钟。

**默认只绑回环。** 想从别的机器访问，正确做法是在这台虚拟机上装反向代理（nginx / Caddy）
终结 TLS 再转发到 127.0.0.1:7860，并把 `.env` 里的 `PNS_SESSION_COOKIE_SECURE` 改成 `true`。
只有在你明确清楚这条端口上是什么的情况下，才把 `PNS_BIND` 改成 `0.0.0.0`。

### 6.1 虚拟机构建不了时：在别的机器上构建再投送

虚拟机的出站路径如果到不了 Docker Hub（DNS 被污染、国际路由不通），上面那句 `up -d --build`
会卡在拉基础镜像那一步。**不要为此加一个来路不明的 registry 镜像源**——那等于把整条供应链交给
一个你没有审计过的第三方。正路是在一台网络正常的机器上构建，再把镜像整个搬过来。

**先看清楚架构。** 虚拟机是 `linux/amd64`。构建机如果是 Apple Silicon 或别的 arm64 机器，
`docker build` 默认产出 `linux/arm64`，搬过去起不来，报 `exec format error`。

这个错的麻烦之处在于**它不在构建阶段出现**：构建会成功，`docker save` / `docker load` 会成功，
一直到虚拟机上第一次 `up` 才炸。所以要在投送之前就把架构验出来，别等到生产上。

优先使用下文的本机构建步骤。需要 Actions 备用构建时，在 `main` 上手动运行 Python tests 工作流，确认提交后下载并解压 `starlight-pns-linux-amd64-<commit>-attempt-<n>`。
这个产物由 Docker 容器冒烟通过后上传。用同目录的校验文件验证压缩包，再加载镜像。

```bash
sha256sum -c SHA256SUMS && docker load -i starlight-pns-linux-amd64.tar.gz
```

`image.txt` 记录源提交、镜像 ID、架构和加载后的标签 `starlight-pns:git-<commit>`。
在部署机上将仓库切到对应提交，升级前按第 12 节备份。将加载的镜像标记为
`starlight-pns:local`，再按下文的部署机启动步骤操作。

需要手动构建时，在构建机上执行以下命令。

```bash
# --platform 不是可选项：要的是虚拟机的架构，不是构建机的架构
docker buildx build --platform linux/amd64 -t starlight-pns:local --load .

# 投送之前先验，别信默认值
docker image inspect starlight-pns:local --format '{{.Architecture}}/{{.Os}}'   # 必须是 amd64/linux
```

搬过去（走 SSH，中间不落地文件）：

```bash
docker save starlight-pns:local | ssh <虚拟机> 'docker load'
```

在虚拟机上再验一次并启动。`compose.yaml` 里的 `image:` 就叫 `starlight-pns:local`，镜像已经在
本地的时候**用 `up -d`，不要用 `up -d --build`**——后者会重新触发那次拉不动的构建：

```bash
docker image inspect starlight-pns:local --format '{{.Architecture}}/{{.Os}}'   # amd64/linux
docker compose up -d
docker compose ps   # 等 healthy
```

第 10 节的升级和第 11 节的回滚在这种拓扑下同样走这条路：先在构建机上按目标 tag 构建、验架构、
投送，再在虚拟机上 `up -d`。

**这是权宜之计，不是目标状态。** 它让每一次部署都依赖某一台特定的构建机——那台机器换了、坏了或者
架构变了，部署链路就跟着断。正事是把虚拟机的 DNS / 出站路径修好，让它能自己构建。

## 7. 验证

一次成功的首次部署应当能逐条复现下面这些。它们直接对应第 3 节的验收条件。

```bash
BASE=http://127.0.0.1:7860
TOKEN=$(grep '^PNS_ADMIN_TOKEN=' .env | cut -d= -f2-)

# A1 就绪与同源。/readyz 公开，Dashboard 和 API 是同一个源。
curl -s $BASE/readyz            # {"status":"ready","mode":"production",...}
curl -s -o /dev/null -w '%{http_code}\n' $BASE/      # 200，Dashboard 首页

# A4 未授权请求执行不了管理操作
curl -s -o /dev/null -w '%{http_code}\n' $BASE/api/persistent-worlds          # 401
curl -s -o /dev/null -w '%{http_code}\n' -X POST $BASE/api/config/reload      # 401
curl -s -o /dev/null -w '%{http_code}\n' \
  -H "Authorization: Bearer wrong" $BASE/api/persistent-worlds                # 401

# 带凭据才做得了事
curl -s -H "Authorization: Bearer $TOKEN" $BASE/api/persistent-worlds

# A5 凭据不在镜像、不在前端包、不在日志里
docker history --no-trunc starlight-pns:local | grep -c "$TOKEN"              # 0
docker compose exec app grep -rl "$TOKEN" /app/dashboard/dist                 # 无输出
docker compose logs --no-color | grep -c "$TOKEN"                             # 0

# A2 活数据不在镜像层上：不挂卷跑一个新容器，data 是空的
docker run --rm --entrypoint sh starlight-pns:local -c 'ls -A /app/data'      # 无输出
```

浏览器打开 `http://127.0.0.1:7860`（或你的反代域名），会先看到登录框；用第 8 节创建的
**用户名和密码**进去。密码换成一张 HttpOnly Cookie，此后不再经过浏览器。

`PNS_ADMIN_TOKEN` **不能**从登录框进——它只走 `Authorization: Bearer`，上面那几条 curl 用的
就是它。这是刻意的分工，理由见第 8 节开头。

> **恢复和 Start 都是手动的。** 容器起来之后不会自动打开任何世界。打开（恢复）一个世界之后，
> 它的时间立刻开始跟着现实走：离线的那段会逐个边界补跑，作息照常发生，但那段时间里角色的
> 决定一律记为"停机期间没能做"。要让角色开始自己做决定：确认状态之后按「开始认知」。
> 这是刻意的——重启一次就自己开始花模型额度是这套系统明确不做的事。
>
> 生产模式下世界时间必须与现实 1:1；配置了别的倍率（`PNS_CLOCK_RATE`）进程会拒绝启动。

**正式世界「夜明け前」（`yoake-mae`）的开局。** 它不从场景建，只有一个入口：「持久世界」页的
「建立「夜明け前」」按钮，或者

```bash
curl -fsS -X POST -H "Authorization: Bearer $PNS_ADMIN_TOKEN" \
  http://127.0.0.1:7860/api/persistent-worlds/yoake-mae/bootstrap
```

开局时刻默认是**按下时东京时间当天的 19:00**，之后世界与现实会一直差着按下时刻到 19:00 的距离；
`.env` 里设 `PNS_FORMAL_START=now` 则从按下的那一分钟开局，世界时间与东京现实时间对齐。居民是 25 時的四个人（瑞希、
绘名、奏、真冬），每人按各自作息表在开局时刻所在的那一段放好，不写任何开场事件。谁在什么时候、用哪一版内容开的局
记在世界的开局来源里。已经有存档时这个入口返回 409，不会覆盖。

**夜明け前的认知额度按世界日续。** 在这个世界里按「开始认知」，意思是"开着，每个世界日最多
N 次"：用完了等下一个世界日（东京 05:00）自动续满，旧日剩下的不结转。N 写在「开始认知」旁边那一格里；
空着就用 `.env` 的 `PNS_AUTONOMY_ACTIVATIONS_PER_RUN`（1–100000 的整数）。
05:00 整点触发的那些仍算前一天。只有「停止认知」或进程重启能收回授权；用完之后也可以按停止，
停了就不再续。续满的是按 Start 那一刻记下的次数：要换 N，先停止，再写新的数按一次 Start；
改 `.env` 的默认值则要重启进程，边界上不会重读配置。故障、现实时钟落后、世界动作上限在续额之后照旧生效：额度回来了不等于能调用模型。
其他（非正式）世界还是一次 Start 一份额度，用完再按。

居民名单只在开局时写入。CONTENT-2 之前开的局只有瑞希、绘名两人，升级镜像不会让它多出奏和真冬；要四个人，只能
关闭世界、备份 `pns-data` 与 `pns-history` 两个卷、删掉 `worlds/yoake-mae/`，再重新开局。删存档之前先确认备份可用。

之后内容包里某人的作息表若换了新版本，世界下次打开时只会记一条"待决"冲突、继续用已采用的那一版（这个人
暂时不受作息驱动），要由项目所有者明确采用才生效。这一步目前没有界面，只能在服务器侧调用
`WorldControlPlane.decide_content_conflict()`。

### 大存档恢复

在运行中的生产容器里执行以下命令。以标准输入传入脚本，已部署的镜像也可以用。

```bash
docker compose exec -T app python - yoake-mae --timeout 900 < scripts/restore_world.py
```

脚本先检查轻量总览，确认世界未打开后只提交一次恢复。成功响应之后再用总览核对版本。
从发起恢复到验收完成，关闭所有 PNS 浏览器标签页，或先登出。世界总览在发现世界关闭时会自动查询世界列表，
而列表和单世界状态在世界未打开时可能完整解析存档。
恢复成功不会启动认知。

退出码 0 表示总览确认世界已打开。1 表示前置检查失败、连接确定未建立，或服务端明确拒绝恢复。
收到 `content_not_adopted` 时按 §10.1 处理内容决定后重试。2 表示同一世界已有脚本实例在运行，
或恢复结果仍待核实，包括恢复返回 200 但总览暂时不可用。

结果不明时，脚本在数据卷保留 `/app/data/.restore-operations/<world_id>.pending`。
可以先等服务端完成，再运行同一命令。总览确认世界已打开时会清掉标记。若仍显示 `world_not_open`，
先从服务端日志确认上一条请求已结束，或确认处理该请求的进程已退出。
实际内核锁可辅助排查。下面的检查返回 0 表示当时锁空闲，锁被占用时会抛出 `BlockingIOError`。
锁空闲也可能表示请求尚未走到拿锁的阶段。

```bash
docker compose exec -T app python -c 'import fcntl, os; from pathlib import Path; p = Path(os.getenv("PNS_WORLD_ROOT") or "/app/data/worlds") / "yoake-mae" / "OWNER.lock"; f = p.open("rb"); fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)'
```

确认无相关请求或脚本仍在执行后，才手动清除该世界的 `.pending` 文件。保留 `.lock` 文件和目录，
脚本实例通过同一个锁文件互斥。

## 8. 账户与角色（AUTH-1）

浏览器登录用的是**账户**（用户名 + 密码），不是 `PNS_ADMIN_TOKEN`。那把 token 仍然有效，
但它只走 `Authorization: Bearer`，是给自动化和 break-glass 用的**非人类主体**。

让它同时当网页口令的代价很具体：那是一把不属于任何人、不会过期、撤销要重启进程的钥匙。
一旦它是网页口令，账户体系里的停用、改角色、改密码就全都绕得过去。

### 8.1 三种角色

| 角色 | 权限 | 能做什么 |
|---|---|---|
| `admin` | `read` `operate` `accounts:manage` | 账户管理 + 下面两档的全部 |
| `operator` | `read` `operate` | 建/恢复/推进/停止/关闭世界、改活动、重载配置、审核判定、World Editor 写入 |
| `observer` | `read` | 只读。任何非安全方法（POST/PUT/PATCH/DELETE）和 `/ws/run` 都是 403 |

授权判据来自**方法和路径**，不是"这条路由记得挂依赖"：任何一条非安全方法默认要求 `operate`，
任何 WebSocket 默认要求 `operate`，账户管理那一组再显式加一层 `accounts:manage`。所以以后
新加的路由默认对 `observer` 是关着的。Dashboard 会按角色隐藏入口，但那只是体验——服务端
独立地拒绝，直接 curl 过来的 `observer` 拿到的一样是 403。

### 8.2 第一个管理员

**生产模式要求至少一个启用着的管理员账户，否则进程起不来。**这跟 `PNS_ADMIN_TOKEN` 是同一
条纪律：一台没有管理员的生产服务器，浏览器那一侧彻底不可用，而它会安静地退化成"只能用 curl
管"，运维要到真的需要登录那天才发现。

两条创建路径，任选其一。

**(A) 环境变量引导（推荐，适合首次部署和升级）。** 在**这台机器上**先生成哈希——
明文密码不进 `.env`、不进日志、不进任何一次网络请求：

```bash
cd /opt/starlight-pns
docker compose run --rm --entrypoint "" app python scripts/accounts.py hash-password
# 输入两遍密码（不回显），它只打印一行 $argon2id$... 的哈希
```

把结果写进 `.env`——**哈希要用单引号包起来**：

```dotenv
PNS_BOOTSTRAP_ADMIN_USERNAME=mizuki
PNS_BOOTSTRAP_ADMIN_PASSWORD_HASH='$argon2id$v=19$m=65536,t=3,p=4$...'
```

单引号不是可选的。哈希里有好几个 `$`，而 Docker Compose 会对 env_file 里没引号（或用双引号）
的值做一次变量替换，`$argon2id`、`$v`、`$m` 这些段会被当成未定义变量换成空串。结果是服务器
起不来并如实报"不是 Argon2id 哈希"——方向是安全的，但那半小时的排查完全可以省掉。这条对
`.env` 里**任何**含 `$` 的值都成立。

`docker compose up -d` 之后第一个管理员就建好了。**这两行可以一直留在 `.env` 里**：引导是
幂等的，账户库里只要已经有任何一个主体，它就什么都不做——所以它既不会重复创建，也**不能**
被用来把一个已存在账户的密码改回去。（正因如此，它也不是一条"改一行环境变量就重新拿到管理员"
的提权路径。）

**(B) 离线命令（适合已经有库、要加人或救急）。** 一次性容器，不要 exec 进正在跑的那个：

```bash
docker compose run --rm --entrypoint "" app python scripts/accounts.py create-admin --username mizuki
docker compose run --rm --entrypoint "" app python scripts/accounts.py list
docker compose run --rm --entrypoint "" app python scripts/accounts.py create --username ena --role operator
docker compose run --rm --entrypoint "" app python scripts/accounts.py set-role --username ena --role observer
docker compose run --rm --entrypoint "" app python scripts/accounts.py disable --username ena
docker compose run --rm --entrypoint "" app python scripts/accounts.py reset-password --username ena
docker compose run --rm --entrypoint "" app python scripts/accounts.py audit --limit 50
```

改权威（角色、停用、重置密码）**不需要重启服务**：账户库里的安全修订号前进之后，那个账户
手上的会话在下一次请求就失效了。

### 8.3 撤销与会话

- 会话是服务端签发的 HttpOnly / SameSite=Strict Cookie，进程重启就没了——它是这台进程的
  东西，不是这个世界的状态。
- 停用、改角色、改密码、管理员重置密码，四种都会**立刻作废该账户的全部会话**。判据是账户库
  里的安全修订号，所以离线命令做的改动同样即时生效。
- 改自己的密码之后**当前这张会话也没了**，要重新登录。改密码最常见的理由是"我怀疑它泄露
  了"，那种时候留着手上这张恰好留错了。
- 登录失败按账户分桶节流，另有一个宽得多的全局桶。一次成功登录只清掉自己那个桶。

### 8.3.1 服务账户（给桌面端用）

桌面端（Accord feed 的客户端、桌宠）不要用观察者的密码登录，也不要放 `PNS_ADMIN_TOKEN`。在
用户管理 →「服务账户」里新建一个，把只显示一次的 `pns_svc_…` token 填进桌面端，它用
`Authorization: Bearer` 访问。

- 只能是观察者，而且只能读 Accord feed（`/api/accord/**`）：审核、配置、用量这些观察者能看的
  东西它也看不到。登不了网页，没有密码。
- 停用或"换 token"在下一次请求生效，开着的流也会断；PNS 重启不用重新配。
- 审计里它是自己的名字，跟人分得开。
- token 丢了或者怀疑泄露了就换一把，旧的当场作废。服务端只存摘要，找不回原来那串。
- `scripts/accounts.py list` 会一起列出服务账户；`disable` / `enable --username` 对它也管用。

### 8.4 最后一个管理员

最后一个可用的本地管理员（启用、有密码、不归 SSO 管）**不能**被停用或降级，API 会返回 409 `last_admin`，并发的两次降级也
只有一个能成功（裁决发生在数据库写锁之下）。真把自己锁在门外时，还有两条路：`PNS_ADMIN_TOKEN`
的 bearer 路径，以及需要文件系统访问的 `scripts/accounts.py`。

### 8.5 账户库在哪

`/app/data/accounts.sqlite3`，也就是 `pns-data` 卷里面，权限 0600，跟世界存档一起被第 12 节
那套备份覆盖。它不在镜像里，重建容器不会动它。位置可以用 `PNS_ACCOUNTS_DB` 改，改之前先确认
新位置也在本地文件系统的持久卷上。

账户库保存账户（密码为 Argon2id 哈希、服务 token 为摘要）、安全审计，以及 AUTH-2 的 `sso_identities` 映射表。审计记录登录成功/失败类别、登出、改密码、
建号、改角色、停用启用和重置密码；**记录里没有密码、没有哈希、没有 bearer 值，连尝试过的用户名
都不记**——把密码打进用户名框每天都在发生，记下来就等于把明文写进磁盘。

### 8.6 反向代理与跨源

对非安全方法和 WebSocket，服务端会在认证**之前**检查 `Origin` 是否与 `Host` 同源，不同源就
403（`SameSite=Strict` 是第一把锁，这是第二把）。所以反向代理必须把原始 Host 透传下来：

```nginx
proxy_set_header Host $host;
```

比较的是 **host[:port]，不比 scheme**。这一条是为终结 TLS 的代理留的：浏览器发来的是
`https://amia-nightcord-ubuntu.lan`，而应用在回环上看到的 scheme 是 `http`；按完整源比较的话
每一台正常的内网 TLS 部署上所有写操作都会 403。换来的风险是窄的——能在
`http://<同一个 host>` 上放东西的攻击者已经站在这个局域网的中间人位置上了。服务端**不**去信
`X-Forwarded-Proto`，那把判据交给了一个谁都能伪造的请求头。

代理如果按 `proxy_pass` 的默认行为把 Host 改写成上游地址（`127.0.0.1:7860`），浏览器发来的
`Origin` 一样对不上，所有写操作都会 403。那种情况把浏览器实际访问的源写进 `.env`：

```dotenv
PNS_TRUSTED_ORIGINS=https://amia-nightcord-ubuntu.lan,https://192.168.3.115
```

不做的是"对不上就放行"。curl 和运维脚本不发 `Origin`，不受这条影响。

升级到 AUTH-1 之后，值得在浏览器里**真的点一次**写操作（比如按一下「重新加载配置」）：
403 `cross_origin` 就是代理没透传 Host，按上面两条之一修。

### 8.7 Palintropic SSO（AUTH-2）

SSO 是可选的网页登录方式；本地密码、break-glass bearer、服务 token 都保留。
生产启用前核验本地管理员的密码确实能登录。`.env.example` 的五项全部注释时关闭；
issuer / client id / secret / redirect URI 必须配齐，会话分钟数可省略，默认 60，范围 1–720。
只配置部分、空值、非 HTTPS URL、SSO 配齐而鉴权门关闭、生产没设
`PNS_SESSION_COOKIE_SECURE=true`，都会拒绝启动。
issuer 按 discovery 原文填写（`https://account.palintropic.cn/`，末尾 `/` 不可省略）。

固定回调：`https://amia-nightcord-ubuntu.lan/api/auth/sso/callback`；登出回同一 origin 的 `/`。
从 IP 等别名页面发起会先撤销请求携带的该地址会话，再跳规范地址。第三个地址上的会话、
跨站直达别名而没带 Strict Cookie 的会话不在这次撤销范围内。
反代需透传原始 Host（含非默认端口时使用 `$http_host`），生产设置 `PNS_SESSION_COOKIE_SECURE=true`。
SSO 请求不依赖上游识别 HTTPS，地址只从配置拼出。

身份只按 `(issuer, sub)` 绑定，不按邮箱关联本地账户；`pns:admin/operator/observer` 必须恰有一个。
SSO 账户在 PNS 可停用/启用，角色和密码在 Palintropic 管理。PNS 停用立即阻止新请求；
SSO ungrant/revoke 最晚在会话寿命后生效，长连接另有 5 秒缓存 + 2 秒复核超时。
正在进行的模型调用不打断，返回后经复核才提交；连接关闭还需等待调用返回。
世界自主运行不随操作者会话停止。无 refresh token、无 back-channel logout。
SSO 故障不会阻止启动或本地登录；登录框不自动跳 SSO。登出先撤本地会话，
拿不到 IdP 登出地址时提示“PNS 已退出，Palintropic 账户可能还登着”；已跳到 IdP 后的网络错误需在浏览器检查。

**访问日志必须同时处理应用和反代。** `scripts/server.py` 过滤 Uvicorn 的 `/api/auth/sso/` query。
nginx 默认 `$request` 含 code/state/ticket；在 `http {}` 中配置如下，并让 PNS 的 server 使用此格式，
检查继承及 location 级日志，避免另有一份 combined/debug 日志留下原始 URL：

```nginx
map $uri $pns_log_target {
    ~^/api/auth/sso/ $uri;
    default $request_uri;
}
log_format pns_auth_safe '$remote_addr - $remote_user [$time_local] '
                         '"$request_method $pns_log_target $server_protocol" '
                         '$status $body_bytes_sent';
# 放在 PNS 的 server {} 中；不要同时启用含 $request / $request_uri 的其他访问日志。
access_log /var/log/nginx/pns.access.log pns_auth_safe;
```

此格式刻意省略 Referer；否则旧的自定义格式可能经 Referer 再记一次票。callback/finish 也返回
`no-store` 和 `no-referrer`。反代配置及实际日志仍需部署验收，不能由应用测试替代。

待部署者实测（本地假端点测试不代表以下通过）：

- 在隔离的本机 Hydra/Kratos compose 注册 `.lan` HTTPS 回调，确认 Hydra 接受；不改真实 IdP。
- Chrome、Safari 各从本地管理员切 SSO：中转页 meta refresh 的 finish 请求携带旧 Strict Cookie，
  新 Cookie 存下且跳转后已登录；用保存的旧 sid 调 `/api/auth/session` 必须未登录。
  若任一浏览器不成立，再按设计改为用户点击的 POST 领取表单。
- 两浏览器从 IP 页面发起，核验发起地址与规范地址上旧 sid 均失效；第三地址不作此承诺。
- 真浏览器 passkey 回来为 `via: session / login: sso`；ungrant 后会话到期重登得到 `no_role`。
- 实际 nginx/Uvicorn 日志无 code、state、ticket，且确实点一次写操作（§8.6）。

容量是 256 条十分钟 pending，满了拒绝新流程，不驱逐在途登录。
这不防饥饿：能访问入口的客户端可持续占满，后续需可信入口来源控制；本地登录不受此表影响。
每请求可见绑定 Cookie 达到 8 张时清理后重开，重叠请求可短暂超过阈值。

回滚：只新增映射表，schema 版本仍为 1，旧镜像能开库。旧镜像不能用 SSO，但会把 SSO 行当无密码人类账户，
且仍能给它设密码、改角色。新镜像拒绝这些行的密码登录，下一次 SSO 登录覆盖角色。
回滚前验证本地管理员密码；回滚期间不要停用/降级本地管理员（旧镜像会误把 SSO 管理员算作保底）。
换回新镜像时若本地保底已丢，启动会失败；非空库不会 bootstrap，使用数据卷上的
`scripts/accounts.py create-admin` 修复。账户库照常随数据卷备份。

## 9. 日常操作

```bash
docker compose ps                  # 状态与健康
docker compose logs -f --tail 100  # 跟日志（日志按 20MB × 5 份轮转）
docker compose stop                # 正常停机，见下
docker compose start               # 再起来
docker compose restart             # 停 + 起
docker compose down                # 停机并删掉容器；**卷保留**
```

> **`docker compose down -v` 会连同两个卷一起删掉——所有世界存档、判分记录和
> 会话归档就没了，而且没有回收站。** 需要重建容器时用 `down` 或
> `up -d --build`，`-v` 只在你确实想清空这台服务器上的一切时才用，并且用之前
> 先做第 12 节的备份。

**正常停机会发生什么**（`docker compose stop` / `docker compose down`）：

1. Docker 发 SIGTERM，容器里的 python 是 PID 1，直接收到；
2. uvicorn 停止接受新连接，等已有连接收尾，上限 `PNS_GRACEFUL_TIMEOUT`（30 秒）；
3. 应用请所有世界的时钟 worker 停下。等模型调用有上限（合计约 13 秒）；正好在写存档时会等它写完，
   这段不计入上限；
4. 对本进程打开的每个世界走 P12 的安全关闭：停准入 → 等事务落定 → 最后一次 checkpoint →
   归还所有权；
5. 日志里给出逐个世界的结果。

500 MB 的存档写一版约 36 秒。最坏情形是时钟线程手上还有两版要写（补跑目标、定时存档），
写完再等进行中的事务让路（最多 30 秒）、写最后一版，一个世界的停机预算合计约 181 秒
（30 + 13 + 36 × 2 + 30 + 36）。同时开着几个世界时逐个写最后
一版，每多一个最多再加 66 秒。`stop_grace_period` 给的是 240 秒——余量是刻意的，因为写盘的耗时
取决于世界有多大。**改小它之前先想清楚**：宽限不够的后果是容器在最后一次 checkpoint 完成
之前被 SIGKILL，一次本可以干净的关闭变成一次崩溃恢复。

日志里应当看到：

```text
[persistent-worlds] 世界 'nightcord' 已干净关闭（第 42 版）
```

看到下面这句则表示**没有**关干净——那一版没存下去，能恢复到的仍然是上一次成功的 checkpoint：

```text
[persistent-worlds] 世界 'nightcord' **没有**干净关闭：…
```

这种情况下服务器不会把所有权标成"干净释放"。下一次恢复时状态里的 `recovered_from` 会带着
上一个拥有者的记录——那是实话，不要把它当成故障残留清掉。

> `docker compose ps -a` 里正常停机的退出码是 **143**（128 + SIGTERM）。这是 `docker stop`
> 期望看到的形状，不是失败。

### 9.1 模型用量与断供（COST-1）

服务器把每一次生成、判分调用记进 `/app/data/usage/`：一行一次调用，按北京日期分文件。记的只有
世界、住民、路径、配置里的模型名、拿没拿到响应、失败分类（`payment` / `auth` / `rate_limited` / `usage_limited` /
`bad_request` / `server` / `network` / `unknown`）、四类 token 数和按 `config.yaml` 的 `pricing:`
估算的花费。provider 的报错原文不进账本。账本不是世界数据，不在任何存档里；丢了只影响统计。

- **断供提示**：连续 `PNS_PROVIDER_FAILURE_ALERT`（默认 6）次调用没有产出能用的结果，后台「世界」页
  顶上标红，写明从几点起、失败几次、原因。MiMo 余额不足返回 HTTP 402，显示为「欠费」。拿到 HTTP 200
  但没有文本、判分解析失败也算失败，不会让计数归零。
- **余额估算**：按计费账户分开算（见 9.3）。在「持久世界」页选账户，填一次**控制台上看到的余额本身**
  （不是充值额，账户原币种），之后服务器只从这个账户自己的调用里往下扣；`.env` 那把 key 的账户叫
  `env`，升级前的账本行都算它的。人民币账户低于 `PNS_BALANCE_WARN_YUAN`（默认 10 元）时标黄；美元
  账户只显示锚点和"之后花了 ¥x"，不相减。它永远是估算：计费有延迟；超时、5xx 的请求可能扣了钱但
  没有用量（单独计数）；SDK 内部的自动重试看不见。充值后重新填一次。
- **价目表**：`config.yaml` 的 `pricing:`，单位元 / 百万 token。表里没有的模型照常调用，花费记为
  「未定价」，不当成 0。换模型（例如 v2.6）之前先确认表里有它。
- **写不进账本**（磁盘满、权限错）：调用照常进行，日志里打一行
  `[usage-ledger] 用量账本写入失败…`，后台显示次数。这个计数只在当前进程里，重启后归零。
- 读账本（最新那天的最后 5 行）：
  `docker compose exec -T app sh -c 'tail -n 5 "$(ls /app/data/usage/*.jsonl | tail -n 1)"'`。

### 9.2 提示词缓存续命（COST-2）

MiMo 的提示词缓存只活几分钟（`mimo-v2.5-pro` 约 5 分钟），命中价是未命中价的 1/120。一个住民沉默几分钟
再开口，那段两三千 token 的人设就要按全价重付。所以服务器在每个住民**最后一次成功的生成或判分之后**
`PNS_CACHE_WARM_WINDOW_SECONDS`（默认 1200）秒内，每隔 `PNS_CACHE_WARM_INTERVAL_SECONDS`（默认 180）
秒发一次续命请求：同一份人设 + 一句固定的话 + 关思考 + 只要 1 个输出 token，每次约 ¥0.0004。

- 只在认知可用时续：没 Start、Stop、额度用完、故障时一次都不发。续命不产生任何世界事件、记忆或存档写入。
- 账本里记作 `path: warm`，`/api/usage` 的 `by_path` 里单独一项（面板目前不分路径显示，总花费里已含续命）；
  它的成败不算进断供提示的连续失败。
- 窗口填 `0` 关掉续命。迁到 `mimo-v2.6` 后缓存活得更久，间隔可以放宽到 240–300。
- 看效果：账本里生成 / 判分两路的 `cache_read` 占比应该上升；`warm` 那一行的花费应明显小于省下的部分。

### 9.2.1 ChatGPT 套餐撞限就停（COG-2）

只对走 ChatGPT 套餐的卡片有效，别的卡片不受影响。

- 套餐返回用量到上限的错误码时，这条线路立刻暂停，不重试。世界时间照走，暂停期间到期的活动按「认知不可用」
  收尾，不占当天次数，恢复后也不补说。
- 等 30 分钟，放行一条真实的到期去试。成了就恢复；又撞限就等 60、120 分钟，之后每 120 分钟一次。
  按 Stop 之后不试探；重启、再按 Start、05:00 续额都不会提前解除暂停。
- 别的失败连续 3 次也会暂停，原因分开写。账号没有资格（403 `…user_not_eligible`）时不自动试探，处理好后按 Start。
- 「持久世界」页的「套餐额度」一行写明原因、从几点起、几点之后再试。暂停记在
  `/app/data/usage/siwc_pause.json`；世界存档的格式没有变，时间线上显示为 `fault`。
- 账本的失败行多了 `status_code` 和 `error_code`（只记白名单里的码，其余写 `unlisted`）。旧镜像不认识
  `usage_limited`，回滚后会把这些行计入损坏行，不影响世界。
- `PNS_CODEX_QUOTA_FILE` 指向额度读数文件时，同一行会显示 5 小时和每周的已用百分比。
  `PNS_CODEX_QUOTA_CONTROL` 默认 `observe`，只展示；改成 `enforce` 后，5 小时窗用到 85% 或读数说不可用就暂停，
  并按下一节安排每天的次数。2026-12-30 在生产上证实过：套餐线路的花费算在这份读数里。

### 9.2.2 按周额度安排每天的次数（COG-2）

只在 `PNS_CODEX_QUOTA_CONTROL=enforce`、世界走 ChatGPT 套餐卡片、并且按世界日续额时生效。

- Start 时填的 N 变成**天花板**：实际次数只会比 N 少。想让它自己往上调，N 要填得比平时大（比如 500）。
- 每个世界日（05:00 起）算一次：周额度用到 90% 为止还剩多少，除以离重置的天数，再除以每次花多少。
  每次花多少按这个周窗里的读数和账本次数算；数字还太小时先按 0.04% 一次。
- 23:00（世界时间）之前最多用掉当天的一半，剩下的留到 05:00。用不完的不带到第二天，会回到周额度里重新分。
- 白天那一半每两小时放出一段（共九段），没用完的往后累积；一段用完就安静到下一段。23:00 之后不分段。
- 没有可信读数（容器挂了、登录过期、账号对不上、超过 15 分钟没更新）时，当天按固定 200 次算；读到之后重算。
  周额度中途被重置，也会重算。
- 份用完时，时间线上显示为 `fault`，跟撞限暂停一样；面板会写明等到几点。存档格式没有变。
- 当天的安排记在 `/app/data/usage/siwc_pace.json`，重启不重算。删掉它，当天会按剩下的时间重算一次。
- 同时有几个世界走同一个套餐时，每个世界都会按整份周额度来算，加起来会超；次日会按实际读数收回来。
- 退回：把 `PNS_CODEX_QUOTA_CONTROL` 改回 `observe`（或删掉这一行）并重建容器。

### 9.3 模型卡片与计费账户（CFG-1）

管理员在后台「模型」页管理一排**卡片**：每张卡片是一家配好的服务商（显示名、协议、Base URL、模型名、
access token、判分时 thinking），挂在一个**计费账户**下：余额属于账户，token 属于卡片。点一下卡片，
**生成**（住民开口）就切到它；**判分**（Router 验收）平时跟着生成走，也可以指定任意一张卡片并覆盖
模型名。`.env` 是一张内建的只读卡片。不用改 `.env`、不用重建容器。

- **切换、添加、编辑、删除卡片都要先关闭所有世界**，否则返回 409 `world_open`、什么都不写；改完照
  第 7 节恢复世界再 Start。完成的判据和 10.3 一样：至少一条台词生成并判分成功，审计记录里是新模型名。
- **没有任何卡片时**（`settings/provider.json` 不存在），生效的是 `.env` 卡片：协议、地址、key 来自
  `API_FORMAT`、`BASE_URL`、`PNS_API_KEY_NAME` 指向的 key，生成模型是 `GENERATOR_MODEL or MODEL`，
  判分模型是 `EVALUATOR_MODEL or MODEL`（判分"跟着生成"且生成用 `.env` 时也是这样），账户是 `env`。
- **添加服务商只保存、不启用**；新建时 token 必填，之后编辑留空表示沿用这张卡片已存的。面板从不回显
  token，只给末四位。默认同时新建一个同 id 的计费账户（可在"高级"里改挂到已有账户、设币种和倍率）。
  账户建好了而卡片没写成时，响应会带上账户 id，面板会改成挂到这个账户上重试。
- **计费账户**在「模型」页"高级"里：id 建了不能改、退役了也不能再用；币种和服务商不能改（要换就新建）；
  倍率是服务商在价目表之上的加价或折扣，只影响之后的调用，并且对挂在这个账户下的所有卡片生效。只有
  正在被生成或判分使用的卡片的账户不能退役；没启用的卡片可以留着已退役的账户，但启用它会被拒绝。
- **判分时 thinking**：经转发地址使用 MiMo 时，把卡片的这一项设成"关"。"自动"只认 MiMo 官方地址，
  转发地址下会让判分把输出预算花在思考上、解析失败。
- **换回 .env**：点 `.env` 卡片，其它卡片都保留。`.env` 那一套本身无效时会被拒绝。
- **删掉全部卡片**（"高级"里，DELETE）：删掉 `settings/provider.json`，回到 `.env`。账户目录和余额
  锚点不受影响。
- `settings/provider.json` 是 v2 格式。CFG-1 之前的开发版本存过的 v1 文件不再识别（生产上没有这种
  文件）；遇到时启动会失败，开发机上先用旧代码 `scripts/provider_resolve.py` 收尾残留的
  `provider.txn`，再删掉 `provider.json`、`.prev`、`.txn` 三个文件。
- **隔离**：保存中途出错且没法确认结果时，设置进入隔离状态，面板不能再保存，生产重启也会拒绝起来
  （`provider.txn` 还在）。在容器里看、选定保留哪一份：

  ```bash
  docker compose exec app python scripts/provider_resolve.py show
  docker compose exec app python scripts/provider_resolve.py resolve --keep previous   # 或 current
  ```

  不要直接删 `provider.txn`。
- **`.env` 凭据不完整时**，「模型」页常驻"当前不可直接回滚"：旧镜像只认 `.env`，见第 11 节。
- **使用 ChatGPT 套餐（SIWC，`scripts/siwc_connect.py`）时的权限与属主**：容器以 UID `10001` 运行，而 `siwc_profiles.json` 每次写入（包括 `login` 与 `refresh`）都会先建新的 `0600` 临时文件再原子替换。若在宿主机以 root 或普通用户运行过 `siwc_connect.py`，即使以前 `chown` 过旧文件，新替换上去的 `0600` 文件仍归宿主机该用户所有，容器 UID `10001` 会读不到。请确保登录与刷新使用 UID `10001` 对同一数据卷的可写 `settings/` 目录执行，或者在**每次**宿主机执行 `siwc_connect.py login` / `refresh` 后立即执行并核对属主（不要放宽 `0600` 权限）：

  ```bash
  sudo chown -R 10001:10001 /srv/pns/data/settings
  ls -la /srv/pns/data/settings/siwc_profiles.json
  ```

## 10. 升级

卷不动，只换镜像。

```bash
cd /opt/starlight-pns
docker compose logs --no-color --tail 200 > /tmp/pns-before-upgrade.log   # 留一份现场
# 升级前先备份（见第 12 节），跨版本的存档兼容性没有承诺
git fetch origin
git checkout <目标 tag 或 commit>
docker compose up -d --build
docker compose ps            # 等 healthy
```

`up -d --build` 会重建镜像、替换容器，两个卷原封不动。容器换了之后世界仍然是关着的：
按第 7 节末尾那段手动恢复、确认，再决定要不要开始推进。

升级后至少确认三件事：`/readyz` 是 200、无凭据请求仍然是 401、世界恢复出来的 revision
不低于升级前记下的那个。

> **从 DEPLOY-1 升到 AUTH-1 的那一次要多做一步。** 旧版本用 `PNS_ADMIN_TOKEN` 当网页口令，
> 所以老的 `.env` 里没有任何账户配置，而新版本在生产模式下**没有管理员就起不来**。升级前
> （或者看到容器起不来之后）按第 8.2 节生成一次哈希、往 `.env` 里加两行、再 `up -d` 即可。
> 这一步不碰数据卷，世界存档不受影响；`PNS_ADMIN_TOKEN` 也照旧有效，只是从此只走 bearer。

### 10.1 内容待决时的维护

升级带来新版本的作息时，正式世界不会带着残缺的作息集合运行。按"恢复"之后，服务器会把每一条
新版本记成待决冲突并存盘，然后关闭世界、释放所有权，返回 409 `content_not_adopted`，逐人列出原因：

| 原因 | 含义 |
|---|---|
| `pending` | 新版本等待决定 |
| `declined` / `deferred` | 新版本被驳回 / 暂缓，内容包里没有已采用的那一版 |
| `missing_definition` | 内容包里没有这个人的作息 |
| `adopted_absent` | 已采用的就是"没有作息"，这个人仍然无法被作息驱动 |

世界此时是关着的：时钟不走，离线时间留着，门齐之后的那次恢复会整段补跑。决定在同一个容器里用
维护脚本记录（容器要保持运行；关的是世界，不是容器）：

```bash
# 只读：列出冲突（不拿所有权、不写任何东西）
docker compose exec app python scripts/content_decisions.py yoake-mae
# 记决定：每个 id 都要从上面的列表里抄，不按名字猜
docker compose exec -T app python scripts/content_decisions.py yoake-mae \
    --adopt <conflict_id> [<conflict_id> ...]
```

- 不要加 `-e` 去覆盖存档根或内容包：脚本必须和服务器看同一个世界。
- 世界正被服务器打开着时，脚本会报"先在 dashboard 关闭世界"并退出，什么都不改。
- 退出码 0 只表示：这次运行没有任何一步报错，要求的决定都在重新读出的磁盘账本里，关闭是 clean、
  耐久、目录同步有证据的。其他情况一律非 0；照输出处理之后原样重跑。重跑从磁盘起步，已经记下的
  决定不会再记一次。持续的 I/O 故障或不支持目录同步的文件系统，重跑也不会变成 0。
- `--decline` / `--defer` 对这一版内容是终局的：世界会一直被挡住，只有内容包里重新出现已采用的那一版、
  或者出一个新版本，才能解除。

退出码 0 之后回 dashboard 再按一次"恢复"：门齐，世界正常运行，补跑离线时间。认知照旧不会自动 Start。

### 10.2 居民入住（WORLD-2）

给运行中的正式世界加地点、让新居民入住。接口与结果档位见 `API.md` 第 4.2 节。前提：

- 新居民的内容（作息、授予、冷图里的新地点）已随镜像部署，并且世界是在这次部署之后**恢复**的——
  入住只用世界打开时那份冻结的内容快照；
- 世界打开、在运行、没有被内容待决搁置（第 10.1 节）；
- **先按第 12 节停机备份**。入住写进世界历史之后，旧版本代码会拒绝打开这份存档（不认识的事件类型），
  回滚只能连同备份一起恢复（第 11 节）；
- 认知额度 N 已经定好：加人不会自动加额度，全世界共用一个计数。

入住窗口是新居民作息里的睡眠段（MMJ 宿舍是东京时间 23:00 前后到早上出发之前），房里已有的人
都必须是声明的室友而且睡着。一次执行一笔，按顺序：

```bash
# 在容器里跑，凭据从容器环境里来，不写在命令行上
docker compose exec -T app python scripts/admit_residents.py preflight extension

# 1. 地点扩展（世界上第一笔 WORLD-2 操作同时记下重放基准）
docker compose exec -T app python scripts/admit_residents.py \
    execute extension --operation-id mmj-ext-1 --record /app/data/world2-mmj-ext-1.json

# 2. 四人逐个入住；ordinal 是这一批里的固定序位（0–3），决定首次排期的错开
docker compose exec -T app python scripts/admit_residents.py preflight admission \
    --character airi --roommates minori,haruka,shizuku --ordinal 0
docker compose exec -T app python scripts/admit_residents.py execute admission \
    --operation-id mmj-airi --character airi --roommates minori,haruka,shizuku --ordinal 0 \
    --record /app/data/world2-mmj-airi.json
# minori（1）、haruka（2）、shizuku（3）同上
```

- `execute` 先预检，预检不可行就什么都不发、退出码 2；可行就把要发的请求体写进 `--record`
  文件，再发送。
- 退出码 0 = `durable`。退出码 3（`committed` / `visible_not_durable`）**先停下来**，看
  `docker compose exec app python scripts/admit_residents.py status <operation_id>` 和世界状态面的
  `last_error`，不要自动重试到底。要补存时用同一份记下来的请求重发：
  `execute --request /app/data/world2-<operation_id>.json`（只查询或补存，不重新判断）。
  不要改 operation_id 重发——那会被当成一笔新的入住，而她已经在世界里了，会被前身检查拒绝。
- 中间一笔失败（例如第三个人此刻醒着），已成功的不会撤销，后面的人可以独立执行；失败的那位等
  下一个窗口（预检的 `next_window`）再来。
- 完成后手动 checkpoint 一次，看 overview 里新居民的位置，第二天早上看她们是否按作息起床、移动。

### 10.3 只换模型

**启用了面板卡片（9.3）之后，换模型在「模型」页做，本节的 `.env` 只影响 `.env` 卡片**（生效的是
`.env` 卡片、或删掉全部卡片之后才用它）。下面是生效的是 `.env` 卡片时的做法。

模型名只来自 `.env` 的 `MODEL`、`GENERATOR_MODEL`、`EVALUATOR_MODEL`，后两个优先于 `MODEL`。换模型
不需要新镜像：

```bash
cd /opt/starlight-pns
docker compose logs --no-color --tail 200 > /tmp/pns-before-model-switch.log
cp -p .env backups/pns-env-$(date +%Y%m%d_%H%M%S)
# 编辑 .env：三个模型名一起改
docker compose up -d          # .env 变了，compose 会重建容器；不加 --build
```

容器重建后世界是关着的，照第 7 节恢复，再按 Start。

**容器 healthy 不代表换成功。** 模型名写错时开机不报错，第一次调用才失败，而且错误看起来像
provider 或凭据问题。完成的判据是：Start 之后至少有一条台词生成并判分成功，且它的审计记录里
`generator_model` 和 `evaluator_model` 都是新模型名：

```bash
docker compose exec app grep -oE '"(generator|evaluator)_model": ?"[^"]*"' \
    /app/data/worlds/<world_id>/world.json | tail -2
```

只看 `.env` 不够：只改了 `MODEL`、漏改另外两个时，`.env` 看起来对，实际调用的仍是旧模型。
研究会话（模拟）用的是同一套模型配置，换完也跑一次确认。

回滚就是把 `.env` 改回去再 `up -d`。**回滚目标必须仍在服务期内**：MiMo 的 `mimo-v2.5-pro` /
`mimo-v2.5` 在北京时间 2026-10-21 10:00 下线，官方不做自动路由，过点之后回滚到它们只会让每次
调用失败。

## 11. 回滚

```bash
cd /opt/starlight-pns
git checkout <上一个已知可用的 tag 或 commit>
docker compose up -d --build
```

**回滚前必须知道的一件事**：世界存档带格式版本号（`world.json` 的 `version`），进程只读它认识
的版本。一份由新版本写出来的存档，旧版本读不回来——它会以 `archive_unusable` 拒绝，而不是
猜着读。（例如存档版本 3 引入了事件分卷；只认版本 2 的旧进程会拒绝它。）因此：

- 升级之前一定要按第 12 节备份卷；
- 从带续命（COST-2）的版本回滚到之前的版本时，旧进程不认识账本里 `path: warm` 的行，会逐行跳过并计入
  「损坏行数」。生成 / 判分的花费和余额估算不受影响，面板上的损坏行数会变大，这是预期的；
- 回滚时如果新版本已经写过存档，正确顺序是**先回滚代码，再把备份恢复回去**，而不是让旧代码
  去读新存档；
- 只跑过读操作、没写过存档的升级可以直接回滚。

**从带模型卡片（CFG-1）的版本回滚到之前的版本**，还有三件事：

1. **旧镜像不读 `settings/`，只认 `.env`**，生产启动时照旧强制检查 `.env` 里那一套凭据。只在面板里
   配过卡片、`.env` 不完整时，旧镜像会按预期拒绝起来。所以回滚前先在宿主 `.env` 补齐旧镜像支持的
   `API_FORMAT`、`BASE_URL`、模型名和 key，并在**新镜像下**点 `.env` 卡片确认这一套能用（无效
   会被拒绝），再回滚代码。「模型」页没有"当前不可直接回滚"的红字时，`.env` 才是完整的。
2. **余额估算在旧镜像里失效**：旧代码用一个锚点扣全部账本行（不分账户）。回滚期间要看余额，就在旧
   面板上重新填一次。
3. **再升级回来时**，新版本在启动时发现回滚期间旧代码写过账，会把早于这次切换的按账户锚点标上
   "早于最近一次版本切换"，对照控制台重新填。回滚期间一次模型调用都没发过的话不会提醒，那段时间
   也没有花费。

## 12. 备份与恢复

具名卷的备份用一个临时容器打包，宿主上不需要 root 去翻 `/var/lib/docker`：

`pns-data` 里有面板存的 token（`settings/provider.json`），所以备份包和它一样按秘密对待：目录
0700，包在创建时就是 0600，属主是你自己。

```bash
cd /opt/starlight-pns
docker compose stop                     # 停机备份，拿到的是一致快照

mkdir -p backups && chmod 700 backups
STAMP=$(date +%Y%m%d_%H%M%S)
docker run --rm \
  -v starlight-pns_pns-data:/data:ro \
  -v "$PWD/backups:/backup" \
  alpine sh -c "umask 077 && tar czf /backup/pns-data-$STAMP.tar.gz -C /data ."
docker run --rm \
  -v starlight-pns_pns-history:/history:ro \
  -v "$PWD/backups:/backup" \
  alpine sh -c "umask 077 && tar czf /backup/pns-history-$STAMP.tar.gz -C /history ."
sudo chown "$(id -u):$(id -g)" backups/pns-*-"$STAMP".tar.gz
chmod 600 backups/pns-*-"$STAMP".tar.gz

docker compose start
```

热备份（不停机）拿到的是一个**跨越写入边界**的快照，可能落在一次 checkpoint 中间。真要做，
先在后台对每个开着的世界按一次 checkpoint，再立刻备份，并且明白这份备份只到那一刻为止。

恢复：

```bash
docker compose down                     # 容器必须先停，否则会跟活着的写者抢同一份数据
docker run --rm \
  -v starlight-pns_pns-data:/data \
  -v "$PWD/backups:/backup" \
  alpine sh -c 'rm -rf /data/* /data/..?* 2>/dev/null; tar xzf /backup/pns-data-<STAMP>.tar.gz -C /data'
docker compose up -d
```

恢复完之后先核一下面板存的线路文件的属主和权限（应该是 `10001` 和 `600`；文件不存在说明面板没存过，
也正常）：

```bash
docker compose exec app stat -c '%u %a' /app/data/settings/provider.json
```

再进后台恢复世界，确认 revision 和世界时钟是你期望的那一份，再决定要不要 Start。

账户库（`accounts.sqlite3`）在 `pns-data` 里，所以上面这套备份已经把用户和安全审计一起
带走了。它是 SQLite 且刻意不开 WAL，所以"拷走这一个文件"就等于"拷走这个库"——前提仍然是
停机备份，热备份拿到的可能是一次写入中间的样子。

`.env` 不在卷里，它在仓库目录下。它是唯一一份**没有**被上面这套备份覆盖的东西——单独备份它，
并且不要备份到任何会被别人读到的地方。里面现在还多了一份 `PNS_BOOTSTRAP_ADMIN_PASSWORD_HASH`：
它不是明文，但它是可以拿去离线猜的凭据材料，同样按秘密对待。

## 13. 异常停机之后

虚拟机断电、`docker kill`、OOM killer——这几种都属于强杀。此时的承诺**只有一条**：能恢复到的
是最后一次成功的 checkpoint，一次不多、一次不少。checkpoint 之后提交的东西没了。

强杀之后要做的事：

```bash
docker compose up -d
docker compose logs --tail 50
```

然后在后台恢复世界，看两个字段：

- `recovered_from` 非空 → 上一个拥有者是崩掉的，不是干净走的。这是实话，正常现象；
- `residue` 非空 → 磁盘上留了写到一半的临时文件，或 `history/` 里清单之外的分卷（封存写好了、
  `world.json` 还没来得及指向它时断电）。它们不影响读回最后一份完整存档，清单外的分卷会在下一次
  封存同一序号时被覆盖；确认服务正常之后也可以在卷里删掉。

分卷是恢复的一部分：`world.json` 的清单列着每一卷的字节数与 sha256。任何一卷缺失、被改、截断，
恢复都会以 `archive_corrupt` 失败并点名那一卷，不会跳过。备份与恢复必须连同 `history/` 一起。

进程锁（`OWNER.lock`）是 `flock`，随进程死亡由内核释放，所以强杀**不会**留下一把需要人工
清理的死锁。如果恢复时报 `world_already_open`，那说明真的还有另一个写者活着——先去找它，
不要去删锁文件。

## 14. 启动失败

生产模式缺必填项时进程会直接起不来，这是**设计如此**：一台配置坏掉的服务器应该起不来，
而不是带着一个开着的管理面跑起来。

```bash
docker compose ps          # STATUS 一直在 Restarting
docker compose logs --tail 30
```

日志末尾会写明缺什么。常见几种：

| 日志里的话 | 原因 | 修法 |
|---|---|---|
| `PNS_ADMIN_TOKEN 至少要 32 个字符` | 凭据太短 | `openssl rand -hex 32` 重新生成 |
| `PNS_ADMIN_TOKEN 还是示例占位串` | `.env` 是照抄的 | 换成真随机值 |
| `生产模式必须提供 PNS_ADMIN_TOKEN` | 没设 | 见上 |
| `生产模式必须注入模型凭据 <VAR>` | provider key 变量名和值对不上 | 核对 `PNS_API_KEY_NAME` 与那一行 key |
| `生产模式要求已构建的 Dashboard` | 镜像构建阶段出了问题 | `docker compose build --no-cache` |
| `生产模式需要至少一个启用着的管理员账户` | 还没建第一个管理员（从 DEPLOY-1 升级上来最常见） | 见第 8.2 节：生成哈希、往 `.env` 加两行，或者跑一次 `create-admin` |
| `PNS_BOOTSTRAP_ADMIN_USERNAME 与 …HASH 必须一起给` | 只写了一半 | 两行都写；只写一个不会创建任何账户 |
| `PNS_BOOTSTRAP_ADMIN_PASSWORD_HASH 不是 Argon2id 哈希` | 把明文密码填进去了 | 用 `scripts/accounts.py hash-password` 生成，明文永远不进 `.env` |
| `账户库 … 打不开` | 路径不可写，或者文件坏了 | 检查卷属主（10001:10001）；坏了就按第 12 节从备份恢复 |
| `账户库 … 的 schema 版本是 N` | 用旧代码去开新版本写过的库 | 回滚到匹配的版本，或按第 12 节恢复升级前的备份 |
| `环境变量 … 不是合法数值` | 某个可选项写错了 | 按提示改，服务器不会悄悄回落到默认值 |

`restart: unless-stopped` 会让它一直重试，Docker 按指数退避（不是热循环）。修好 `.env`
之后 `docker compose up -d` 就能起来；确认恢复之前想让它停下就 `docker compose stop`——
`unless-stopped` 的意思正是"人工停的就别自己起来"。

## 15. 这套部署里做不了的事

写下来是为了不让人在生产上试：

- **World Editor 保存和 Setup Wizard 保存在生产模式下返回 409。** 它们写的是镜像层里的
  `pns/world/*.py` 和 `.env`——前者下次 `up --build` 就没了，后者还会盖住 Compose 注入的
  配置。改内容和改 provider 的正确做法是改仓库/改 `.env` 再重新部署。读接口不受影响。
- **一份数据同时只能有一个应用容器。** 固定的 `container_name` 让第二次 `up` 撞名字失败；
  就算绕过去，世界层面的所有权锁也会让第二个写者拿到 `409 world_already_open`。
- **不支持 NFS/SMB 上的数据目录**，理由见第 1 节。
- **没有零停机部署、没有横向扩展、没有集中式日志或自动异地备份**，这些都不在本板范围内。
- **反向代理必须把服务挂在路径根上。** 公开面是按精确路径匹配的，代理如果带着
  `/pns` 这样的前缀转发进来（不剥掉前缀），连 `/readyz` 都会变成 401——方向是安全的，
  但那台服务器不会正常工作。用 `proxy_pass http://127.0.0.1:7860/;` 这种剥前缀的写法。
- **登录节流按账户分桶，不按来源 IP。** 一分钟内对同一个账户失败 10 次，那个账户这一分钟内
  登不进来；另有一个宽得多的全局桶挡住"每个用户名试 9 次"这种横扫。不按来源分桶是刻意的：
  反向代理之后的来源地址未必可信，按来源分桶只会给攻击者一个绕过维度。代价是任何能碰到这个
  端口的人都能让某个账户卡一分钟——所以默认只绑回环。用 `Authorization: Bearer` 的 curl 路径
  不受节流影响，运维脚本不会被这一条挡住。
- **可选 OIDC/SSO 见 §8.7；本地密码入口没有 MFA/WebAuthn、邮箱验证或自助找回密码。** 忘了密码的正路是
  找管理员重置；管理员全丢了的正路是 `PNS_ADMIN_TOKEN` 或 `scripts/accounts.py`（都需要对这台
  机器的访问权）。
- **账户是控制面主体，不是世界里的角色。** 用户名叫 mizuki 不会让谁变成那个 mizuki，也不会让
  谁能以角色身份发言。Sekai Times 的 service principal 是 `ST-1` 的事，这里只把 principal、
  scope 和审计词汇准备好。
- **Sekai Times / WordPress 集成不在这里**，那是 `ST-1`。

### CAL-1A 安排维护

CAL-1A 写出的存档为 v4；旧代码不能读取。部署前保存完整存档备份，回滚时连同该备份恢复。
v2/v3 恢复只补空安排簿，不采用当前 YAML。首批住民安排的星期、钟点和日期须由内容维护者明确决定。

先关闭服务器中对应世界，再在同一部署环境执行 `python scripts/arrangement_decisions.py WORLD` 只读列出待采用定义。
采用使用 `--action adopted --character CHARACTER --id ARRANGEMENT`；修订使用 `--action revised`，
撤销使用 `--action revoked`，后二者都加 `--version CURRENT_VERSION`。撤销不要求定义仍在 YAML 中。
每笔操作写盘并关闭后重读核对；退出码 0 和 `durable: true` 才表示本次操作完成。
出现已发布未耐久错误时保留已发布版本并报错，不能把同一操作当成未发生重做；先读回当前簿和版本。
CAL-1A 只提供认知上下文资格，不改变 Nightcord 动作选择或作息重新加入规则。
