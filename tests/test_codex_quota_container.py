# tests/test_codex_quota_container.py — 读额度容器交付物规格守卫
#
# 不联网、不调 docker、不调真 codex。把 Dockerfile、Dockerfile.dockerignore、
# config.toml、compose.codex-quota.yaml 与 compose.yaml 当文本 / YAML / TOML 检查，
# 同时把 Dockerfile 里的必填参数检查与 5 文件极简运行时布局在本地直接跑一遍。
#
# 运行: python -m unittest tests.test_codex_quota_container -v
from __future__ import annotations

import fnmatch
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
MAIN_DOCKERFILE = REPO_ROOT / "Dockerfile"
MAIN_COMPOSE = REPO_ROOT / "compose.yaml"
QUOTA_DOCKERFILE = REPO_ROOT / "deploy" / "codex-quota" / "Dockerfile"
QUOTA_DOCKERIGNORE = REPO_ROOT / "deploy" / "codex-quota" / "Dockerfile.dockerignore"
QUOTA_CONFIG_TOML = REPO_ROOT / "deploy" / "codex-quota" / "config.toml"
QUOTA_COMPOSE = REPO_ROOT / "compose.codex-quota.yaml"
QUOTA_DOC = REPO_ROOT / "docs" / "CODEX_QUOTA_CONTAINER.md"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _parse_duration_seconds(value: object) -> float:
    text = str(value).strip()
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(s|m|h)?", text)
    if match is None:
        raise AssertionError(f"无法解析时长：{value!r}")
    amount = float(match.group(1))
    return amount * {"s": 1.0, "m": 60.0, "h": 3600.0}[match.group(2) or "s"]


def _dockerignore_rules(path: Path) -> list[str]:
    rules = []
    for line in _read(path).splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        rules.append(line)
    return rules


def _path_included_by_dockerignore(rel_path: str, rules: list[str]) -> bool:
    """按 Docker .dockerignore 规则顺序判断相对路径是否进入构建上下文。"""
    rel = rel_path.strip("/")
    parts = rel.split("/")
    included = True
    for rule in rules:
        negated = rule.startswith("!")
        pattern = (rule[1:] if negated else rule).strip("/")
        if not pattern:
            continue
        matched = False
        if pattern == "*":
            matched = True
        elif "/" not in pattern:
            matched = fnmatch.fnmatch(parts[0], pattern) or fnmatch.fnmatch(rel, pattern)
        elif pattern.startswith("**/"):
            sub = pattern[3:]
            matched = any(fnmatch.fnmatch(p, sub) for p in parts) or fnmatch.fnmatch(rel, sub)
        else:
            matched = fnmatch.fnmatch(rel, pattern) or rel.startswith(pattern + "/")
        if matched:
            included = negated
    return included


def _extract_first_run_command(dockerfile_text: str) -> str:
    """从 Dockerfile 中提取第一条 RUN 指令合并后的 shell 命令。"""
    lines = dockerfile_text.splitlines()
    collecting = False
    chunks: list[str] = []
    for raw in lines:
        if not collecting:
            if raw.startswith("RUN "):
                collecting = True
                piece = raw[len("RUN ") :]
            else:
                continue
        else:
            piece = raw
        if piece.endswith("\\"):
            chunks.append(piece[:-1])
        else:
            chunks.append(piece)
            break
    if not chunks:
        raise AssertionError("Dockerfile 里没找到 RUN 指令")
    return "".join(chunks)


class QuotaDockerfileTests(unittest.TestCase):
    def setUp(self):
        self.text = _read(QUOTA_DOCKERFILE)
        self.lines = [line.strip() for line in self.text.splitlines()]

    def test_base_image_matches_root_dockerfile_python_digest_exactly(self):
        root_froms = [
            line.split()[1]
            for line in _read(MAIN_DOCKERFILE).splitlines()
            if line.strip().startswith("FROM ") and "python:" in line
        ]
        self.assertEqual(len(root_froms), 1)
        expected_python_image = root_froms[0]

        quota_froms = [
            line.split()[1] for line in self.lines if line.startswith("FROM ")
        ]
        self.assertEqual(quota_froms, [expected_python_image])
        self.assertRegex(quota_froms[0], r"@sha256:[0-9a-f]{64}$")

    def test_codex_version_and_sha512_args_have_no_defaults(self):
        args = [line for line in self.lines if line.startswith("ARG ")]
        self.assertIn("ARG CODEX_VERSION", args)
        self.assertIn("ARG CODEX_SHA512", args)
        for line in args:
            self.assertNotIn("=", line, f"构建参数不许设默认值：{line}")

    def test_missing_build_args_fail_clearly_in_shell(self):
        run_cmd = _extract_first_run_command(self.text)
        env_base = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        for missing_env in (
            env_base,
            {**env_base, "CODEX_VERSION": "0.177.3"},
            {**env_base, "CODEX_SHA512": "0" * 128},
        ):
            with self.subTest(keys=sorted(missing_env.keys())):
                proc = subprocess.run(
                    ["/bin/sh", "-c", run_cmd],
                    env=missing_env,
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("CODEX_VERSION", proc.stderr)
                self.assertIn("CODEX_SHA512", proc.stderr)

    def test_bad_sha512_format_is_rejected_before_any_network_call(self):
        run_cmd = _extract_first_run_command(self.text)
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "CODEX_VERSION": "0.177.3",
            "CODEX_SHA512": "not-a-valid-sha512",
        }
        proc = subprocess.run(
            ["/bin/sh", "-c", run_cmd],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("CODEX_SHA512", proc.stderr)

    def test_downloads_from_npm_registry_and_verifies_sha512(self):
        self.assertIn("https://registry.npmjs.org/", self.text)
        self.assertIn("hashlib.sha512()", self.text)
        self.assertIn("hmac.compare_digest", self.text)
        # 提取 printf 传给 python3 的内嵌脚本，确保整段代码语法合法。
        run_cmd = _extract_first_run_command(self.text)
        py_lines = re.findall(r"'([^']*)'", run_cmd)
        # 跳过 printf 的格式化参数 '%s\n'。
        script_src = "\n".join(line for line in py_lines if line != "%s\\n")
        compile(script_src, "<dockerfile-download>", "exec")

    def test_runs_as_10001_after_copies_with_no_expose_and_0700_dirs(self):
        users = [line for line in self.lines if line.startswith("USER ")]
        self.assertEqual(users, ["USER 10001:10001"])
        user_idx = self.lines.index("USER 10001:10001")
        copy_idxs = [i for i, l in enumerate(self.lines) if l.startswith("COPY ")]
        self.assertTrue(copy_idxs)
        self.assertGreater(user_idx, max(copy_idxs))

        self.assertFalse(
            any(line.startswith("EXPOSE ") for line in self.lines),
            "读额度容器不许 EXPOSE 端口",
        )
        self.assertIn("chown 10001:10001 /app/codex-home /app/quota", self.text)
        self.assertIn("chmod 0700 /app/codex-home", self.text)
        self.assertIn("COPY --chown=10001:10001 deploy/codex-quota/config.toml ./config.toml", self.text)
        self.assertIn(
            'CMD ["python", "/app/scripts/codex_quota_loop.py", "--healthcheck"]',
            self.text,
        )
        self.assertIn(
            'CMD ["python", "/app/scripts/codex_quota_loop.py"]',
            self.text,
        )

    def test_isolated_five_file_layout_runs_with_stdlib_only(self):
        """验证只拷贝 5 个文件（不含 pns/__init__.py、无第三方包）即可正常启动和健康检查。"""
        with tempfile.TemporaryDirectory() as tmp:
            app_root = Path(tmp) / "app"
            (app_root / "pns" / "runtime").mkdir(parents=True)
            (app_root / "scripts").mkdir(parents=True)
            work_dir = Path(tmp) / "work"
            work_dir.mkdir()

            shutil.copy(
                REPO_ROOT / "pns" / "runtime" / "__init__.py",
                app_root / "pns" / "runtime" / "__init__.py",
            )
            shutil.copy(
                REPO_ROOT / "pns" / "runtime" / "codex_quota.py",
                app_root / "pns" / "runtime" / "codex_quota.py",
            )
            shutil.copy(
                REPO_ROOT / "scripts" / "codex_quota_probe.py",
                app_root / "scripts" / "codex_quota_probe.py",
            )
            shutil.copy(
                REPO_ROOT / "scripts" / "codex_quota_loop.py",
                app_root / "scripts" / "codex_quota_loop.py",
            )
            shutil.copy(QUOTA_CONFIG_TOML, app_root / "config.toml")

            # 故意在空的 /work 下以 -I（隔离模式，不加载 site-packages）运行 --healthcheck。
            proc = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    str(app_root / "scripts" / "codex_quota_loop.py"),
                    "--healthcheck",
                    "--out",
                    str(Path(tmp) / "missing.json"),
                ],
                cwd=str(work_dir),
                capture_output=True,
                text=True,
            )
            # 文件不存在应干净返回 1，而不是 ImportError/Traceback。
            self.assertEqual(proc.returncode, 1)
            self.assertEqual(proc.stderr, "")


class QuotaDockerignoreAndConfigTests(unittest.TestCase):
    def test_dockerignore_is_deny_by_default_and_allows_only_five_files(self):
        rules = _dockerignore_rules(QUOTA_DOCKERIGNORE)
        self.assertEqual(rules[0], "*")

        expected_allowed = [
            "pns/runtime/__init__.py",
            "pns/runtime/codex_quota.py",
            "scripts/codex_quota_probe.py",
            "scripts/codex_quota_loop.py",
            "deploy/codex-quota/config.toml",
        ]
        for rel in expected_allowed:
            with self.subTest(allowed=rel):
                self.assertTrue(_path_included_by_dockerignore(rel, rules))

        forbidden = [
            ".env",
            ".env.local",
            ".git/HEAD",
            "pns/__init__.py",
            "pns/models/session.py",
            "scripts/server.py",
            "data/worlds",
            "history/log.md",
            "tests/test_codex_quota_loop.py",
            "config.yaml",
            "secrets.yaml",
        ]
        for rel in forbidden:
            with self.subTest(forbidden=rel):
                self.assertFalse(_path_included_by_dockerignore(rel, rules))

    def test_config_toml_is_valid_and_sets_file_store_and_disables_web_search(self):
        parsed = tomllib.loads(_read(QUOTA_CONFIG_TOML))
        self.assertEqual(parsed.get("cli_auth_credentials_store"), "file")
        self.assertEqual(parsed.get("web_search"), "disabled")
        self.assertEqual(parsed.get("approval_policy"), "never")
        self.assertEqual(parsed.get("sandbox_mode"), "read-only")


class QuotaComposeOverlayTests(unittest.TestCase):
    def setUp(self):
        self.overlay = yaml.safe_load(_read(QUOTA_COMPOSE))
        self.base = yaml.safe_load(_read(MAIN_COMPOSE))
        self.services = self.overlay["services"]
        self.quota = self.services["codex-quota"]
        self.app_overlay = self.services["app"]

    def test_rule_6_container_hardening_and_limits(self):
        self.assertEqual(str(self.quota.get("user")), "10001:10001")
        self.assertTrue(self.quota.get("read_only"))
        self.assertEqual(self.quota.get("cap_drop"), ["ALL"])
        self.assertIn("no-new-privileges:true", self.quota.get("security_opt") or [])
        self.assertEqual(str(self.quota.get("mem_limit")).lower(), "512m")
        pids_limit = self.quota.get("pids_limit")
        self.assertIsInstance(pids_limit, int)
        self.assertGreater(pids_limit, 0)
        self.assertNotIn("ports", self.quota)
        self.assertNotIn("expose", self.quota)
        self.assertTrue(self.quota.get("init"))
        self.assertEqual(self.quota.get("restart"), "unless-stopped")
        logging_cfg = self.quota.get("logging") or {}
        self.assertEqual(logging_cfg.get("driver"), "json-file")
        self.assertIn("max-size", logging_cfg.get("options") or {})
        self.assertIn("max-file", logging_cfg.get("options") or {})

    def test_rule_7_volume_isolation_and_no_env_file(self):
        quota_vols = set(self.quota.get("volumes") or [])
        self.assertEqual(
            quota_vols,
            {"pns-codex-home:/app/codex-home", "pns-codex-quota:/app/quota"},
        )
        self.assertNotIn("env_file", self.quota)
        for forbidden in ("pns-data", "pns-history", ".env"):
            self.assertNotIn(forbidden, yaml.safe_dump(self.quota))

        app_vols = self.app_overlay.get("volumes") or []
        self.assertEqual(app_vols, ["pns-codex-quota:/app/quota:ro"])
        self.assertEqual(
            self.app_overlay.get("environment"),
            {"PNS_CODEX_QUOTA_FILE": "/app/quota/codex_quota.json"},
        )
        self.assertEqual(
            set((self.overlay.get("volumes") or {}).keys()),
            {"pns-codex-home", "pns-codex-quota"},
        )

    def test_rule_9_compose_build_args_have_no_hardcoded_values(self):
        build = self.quota["build"]
        self.assertEqual(build["context"], ".")
        self.assertEqual(build["dockerfile"], "deploy/codex-quota/Dockerfile")
        args = build["args"]
        self.assertIsInstance(args, list)
        self.assertEqual(set(args), {"CODEX_VERSION", "CODEX_SHA512"})
        for entry in args:
            self.assertNotIn("=", entry)

    def test_rule_11_proxy_passthrough_only_three_uppercase_vars_default_empty(self):
        env = self.quota["environment"]
        proxy_keys = {k for k in env if "proxy" in k.lower()}
        self.assertEqual(proxy_keys, {"HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY"})
        for key in ("HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY"):
            self.assertEqual(env[key], f"${{{key}:-}}")

    def test_rule_12_healthcheck_and_no_app_depends_on(self):
        self.assertNotIn("depends_on", self.app_overlay)
        self.assertNotIn("depends_on", self.base["services"]["app"])

        hc = self.quota["healthcheck"]
        self.assertEqual(
            hc["test"],
            ["CMD", "python", "/app/scripts/codex_quota_loop.py", "--healthcheck"],
        )
        self.assertGreaterEqual(_parse_duration_seconds(hc["start_period"]), 600.0)
        for key in ("interval", "timeout", "retries", "start_period"):
            self.assertIn(key, hc)

    def test_standalone_compose_yaml_is_completely_unchanged(self):
        self.assertEqual(list(self.base["services"].keys()), ["app"])
        self.assertEqual(
            set((self.base.get("volumes") or {}).keys()),
            {"pns-data", "pns-history"},
        )
        base_text = _read(MAIN_COMPOSE)
        for name in ("codex-quota", "pns-codex-home", "pns-codex-quota", "PNS_CODEX_QUOTA_FILE"):
            self.assertNotIn(name, base_text)


class QuotaDocTests(unittest.TestCase):
    def test_operator_doc_covers_build_login_status_logout_and_rollback(self):
        self.assertTrue(QUOTA_DOC.is_file())
        text = _read(QUOTA_DOC)
        for keyword in ("构建", "登录", "状态", "登出", "退回", "docker compose"):
            self.assertIn(keyword, text)


if __name__ == "__main__":
    unittest.main()
