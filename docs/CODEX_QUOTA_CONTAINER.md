# Codex 读额度容器运维手册

这份文档说明 `codex-quota` 容器的构建、登录、看状态、登出和退回步骤。

它是一个独立小容器，只做一件事：按间隔向本容器内的 `codex app-server` 读取一次账号额度，并把脱敏后的 JSON 写进共享卷 `pns-codex-quota` 的 `/app/quota/codex_quota.json`。它不开对话、不开放网络端口、不挂 `pns-data` / `pns-history`、不读 `.env`。

PNS 主容器（`app`）只在叠加 `compose.codex-quota.yaml` 时只读挂载 `/app/quota`，并且不 `depends_on` 它。`codex-quota` 未登录、挂掉或不健康，都不会影响 PNS 启动和运行。

---

## 1. 构建镜像

`deploy/codex-quota/Dockerfile` 不给 `CODEX_VERSION` 和 `CODEX_SHA512` 设默认值，构建时必须显式传入；缺任何一个或 sha512 对不上都会直接构建失败。

先从 npm 官方元数据取 linux-x64 那一份的 sha512（支持 128 位十六进制或 npm 的 `sha512-<base64>`）。
2026-12-30 查到 0.180.0 的值是
`sha512-J4NDVus5omTCK+onN+a8KFUcXmP2ddc3FB/FPikrGQfIU5eJyMZ/5gu5bvp49+9pbbvx2YwO6VDMqmT+arcyQg==`，应当一致：

```bash
export CODEX_VERSION="0.180.0"
export CODEX_SHA512="$(npm view @openai/codex@${CODEX_VERSION}-linux-x64 dist.integrity)"
```

在目标机器（Ubuntu Server，`linux/amd64`）上直接构建：

```bash
docker compose -f compose.yaml -f compose.codex-quota.yaml build codex-quota
```

如果是在 Mac 上构建再传到 Ubuntu 虚拟机：

```bash
docker build \
  --platform linux/amd64 \
  --build-arg CODEX_VERSION="$CODEX_VERSION" \
  --build-arg CODEX_SHA512="$CODEX_SHA512" \
  -f deploy/codex-quota/Dockerfile \
  -t starlight-pns-codex-quota:local \
  .

docker save starlight-pns-codex-quota:local | gzip > starlight-pns-codex-quota.tar.gz
```

传到 Ubuntu 后导入：

```bash
gunzip -c starlight-pns-codex-quota.tar.gz | docker load
```

---

## 2. 启动与首次登录

如需通过代理访问 OpenAI，在执行 `docker compose` 前导出 `HTTPS_PROXY`、`HTTP_PROXY`、`NO_PROXY`（未设则传空，不会读 `.env`）。轮询间隔默认 300 秒，可通过 `PNS_CODEX_QUOTA_INTERVAL_SECONDS`（范围 60–900）调整。

首次启动建议先拉起 `codex-quota` 初始化两个具名卷的属主，再拉起整个叠加栈：

```bash
docker compose -f compose.yaml -f compose.codex-quota.yaml up -d codex-quota
docker compose -f compose.yaml -f compose.codex-quota.yaml up -d
```

启动时容器会自动把镜像里固定的 `config.toml` 覆盖写入 `/app/codex-home/config.toml`（凭据落文件）。首次未登录时探测会记 `not_logged_in` 并按退避重试，容器不会退出打转。

由人工执行设备码登录（个人 ChatGPT 号若未开启设备码登录，先在 ChatGPT 安全设置中打开；子命令参数以所钉死版本的 `codex login --help` 为准）：

```bash
docker compose -f compose.yaml -f compose.codex-quota.yaml exec -it codex-quota codex login --device-auth
```

按终端提示在手机或浏览器打开链接并输入一次性代码。登完后重启一下 `codex-quota`，立刻做一次探测而不必等退避结束：

```bash
docker compose -f compose.yaml -f compose.codex-quota.yaml restart codex-quota
```

---

## 3. 查看状态

查看容器和健康状态（读数文件存在且 20 分钟内更新过才算 `healthy`，`start_period` 预留了 15 分钟给首次登录）：

```bash
docker compose -f compose.yaml -f compose.codex-quota.yaml ps
```

查看最近日志（正常行只有 5 小时 / 周百分比和 `usage_allowed`，失败行只有固定原因码，不带邮箱和服务端原文）：

```bash
docker compose -f compose.yaml -f compose.codex-quota.yaml logs --tail 50 codex-quota
```

从 `app` 侧确认只读挂载能读到脱敏后的读数文件（文件权限 `0600`，两容器同为 `10001:10001`）：

```bash
docker compose -f compose.yaml -f compose.codex-quota.yaml exec -T app cat /app/quota/codex_quota.json
```

手动执行一次健康检查（退出码 `0` 表示健康，`1` 表示文件不存在、损坏或超过 20 分钟未更新）：

```bash
docker compose -f compose.yaml -f compose.codex-quota.yaml exec -T codex-quota \
  python /app/scripts/codex_quota_loop.py --healthcheck
```

---

## 4. 登出

由人工在容器内执行登出：

```bash
docker compose -f compose.yaml -f compose.codex-quota.yaml exec -T codex-quota codex logout
```

如果要连同令牌卷一起清空（例如换号或彻底撤销本地凭据）：

```bash
docker compose -f compose.yaml -f compose.codex-quota.yaml rm -sf codex-quota
docker volume rm starlight-pns_pns-codex-home
```

---

## 5. 退回（停用读额度容器）

退回不影响 `pns-data` 和 `pns-history`，主服务回到纯 `compose.yaml`：

```bash
# 1. 停掉并删除读额度容器
docker compose -f compose.yaml -f compose.codex-quota.yaml rm -sf codex-quota

# 2. 只用原 compose.yaml 重建 app，去掉 /app/quota 只读挂卷和 PNS_CODEX_QUOTA_FILE
docker compose up -d app
```

确认不再需要令牌和历史读数后，可按需删掉两个专用卷：

```bash
docker volume rm starlight-pns_pns-codex-home starlight-pns_pns-codex-quota
```
