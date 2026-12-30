# Starlight-PNS Codex 额度读取容器（只看表，不说话）
#
# 刻意不写 `# syntax=` 前端指令：避免构建时额外拉取前端镜像。
# 构建上下文是仓库根；同目录的 Dockerfile.dockerignore 默认全排除、只放行五个文件。
#
# 两条边界：
#   1. 只用 Python 标准库，不装任何第三方包，也不拷 pns/__init__.py（它会连带
#      import models/logic/world）；只拷 pns/runtime/{__init__.py,codex_quota.py}，
#      靠 Python 3 命名空间包直接跑起来。
#   2. CODEX_VERSION 与 CODEX_SHA512 不设默认值，必须构建时显式传入；下载后先核对
#      sha512 再提取二进制，对不上直接构建失败。

FROM python:3.12.16-slim-bookworm@sha256:935c3c5b12357a7e10caa9c1e6ca5692344d97cf229832ef584be2cec9fc03df

ARG CODEX_VERSION
ARG CODEX_SHA512

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    CODEX_HOME=/app/codex-home \
    HOME=/tmp \
    TMPDIR=/tmp \
    PNS_CODEX_QUOTA_FILE=/app/quota/codex_quota.json \
    PNS_CODEX_CONFIG_TEMPLATE=/app/config.toml

# 核对必填构建参数，从 npm 官方包下载 linux-x64 压缩包、核对 sha512 后只提取 codex 二进制。
# 包名（@openai/codex-linux-x64）与包内二进制路径须按目标版本的真实 tarball 核对。
RUN set -eu; \
    if [ -z "${CODEX_VERSION:-}" ] || [ -z "${CODEX_SHA512:-}" ]; then \
        echo "ERROR: build args CODEX_VERSION and CODEX_SHA512 are required (no defaults)" >&2; \
        exit 1; \
    fi; \
    printf '%s\n' \
        'import base64, hashlib, hmac, os, re, shutil, sys, tarfile, tempfile, urllib.request' \
        'version = os.environ["CODEX_VERSION"].strip()' \
        'expected_sha = os.environ["CODEX_SHA512"].strip()' \
        'if not re.fullmatch(r"[0-9A-Za-z._-]+", version):' \
        '    sys.exit("ERROR: CODEX_VERSION contains unsupported characters")' \
        'if expected_sha.startswith("sha512-"):' \
        '    try:' \
        '        expected_digest = base64.b64decode(expected_sha[7:], validate=True)' \
        '    except Exception:' \
        '        sys.exit("ERROR: CODEX_SHA512 is not valid sha512-<base64>")' \
        '    if len(expected_digest) != 64:' \
        '        sys.exit("ERROR: CODEX_SHA512 decoded length is not 64 bytes")' \
        'elif re.fullmatch(r"[0-9a-fA-F]{128}", expected_sha):' \
        '    expected_digest = bytes.fromhex(expected_sha)' \
        'else:' \
        '    sys.exit("ERROR: CODEX_SHA512 must be 128-char hex or sha512-<base64>")' \
        'url = f"https://registry.npmjs.org/@openai/codex-linux-x64/-/codex-linux-x64-{version}.tgz"' \
        'target_member = "package/vendor/x86_64-unknown-linux-musl/codex/codex"' \
        'with tempfile.TemporaryDirectory() as tmpdir:' \
        '    tgz_path = os.path.join(tmpdir, "codex.tgz")' \
        '    hasher = hashlib.sha512()' \
        '    with urllib.request.urlopen(url, timeout=120) as resp, open(tgz_path, "wb") as out:' \
        '        while True:' \
        '            chunk = resp.read(65536)' \
        '            if not chunk:' \
        '                break' \
        '            hasher.update(chunk)' \
        '            out.write(chunk)' \
        '    actual_digest = hasher.digest()' \
        '    if not hmac.compare_digest(actual_digest, expected_digest):' \
        '        sys.exit(f"ERROR: CODEX_SHA512 mismatch (got hex={actual_digest.hex()})")' \
        '    with tarfile.open(tgz_path, "r:gz") as tf:' \
        '        try:' \
        '            member = tf.getmember(target_member)' \
        '        except KeyError:' \
        '            sys.exit(f"ERROR: expected binary member not found in tarball: {target_member}")' \
        '        if not member.isfile():' \
        '            sys.exit(f"ERROR: tarball member is not a regular file: {target_member}")' \
        '        src = tf.extractfile(member)' \
        '        if src is None:' \
        '            sys.exit("ERROR: failed to extract codex binary")' \
        '        with src, open("/usr/local/bin/codex", "wb") as dst:' \
        '            shutil.copyfileobj(src, dst)' \
        'os.chmod("/usr/local/bin/codex", 0o755)' \
    | python3 -

# 与主 PNS 容器同一 uid/gid 10001，让主容器只读挂卷后读得到 0600 的读数文件。
RUN groupadd --gid 10001 pns \
    && useradd --uid 10001 --gid 10001 --home-dir /tmp --shell /usr/sbin/nologin --no-create-home pns

WORKDIR /app

COPY --chown=10001:10001 pns/runtime/__init__.py pns/runtime/codex_quota.py ./pns/runtime/
COPY --chown=10001:10001 scripts/codex_quota_probe.py scripts/codex_quota_loop.py ./scripts/
COPY --chown=10001:10001 deploy/codex-quota/config.toml ./config.toml

# 预先建好挂载点与空工作目录并设属主，具名卷首次挂载时继承 10001:10001 与 0700。
RUN mkdir -p /app/codex-home /app/quota /work \
    && chown 10001:10001 /app/codex-home /app/quota /work \
    && chmod 0700 /app/codex-home /app/quota /work

USER 10001:10001

# 工作目录固定在空目录（compose 里挂空 tmpfs），不让 codex 看到应用目录。
WORKDIR /work

HEALTHCHECK --interval=60s --timeout=10s --start-period=900s --retries=3 \
    CMD ["python", "/app/scripts/codex_quota_loop.py", "--healthcheck"]

CMD ["python", "/app/scripts/codex_quota_loop.py"]
