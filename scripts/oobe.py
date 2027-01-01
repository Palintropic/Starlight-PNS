# scripts/oobe.py — 首次运行配置向导
import os
import sys
from pathlib import Path

ENV_FILE = Path(__file__).resolve().parent.parent / ".env"

PROVIDERS = {
    "1": {
        "name": "Xiaomi MiMo API（按量付费）",
        "format": "anthropic",
        "base_url": "https://api.xiaomimimo.com/anthropic",
        "key_name": "MIMO_API_KEY",
        "models": ["mimo-v2.6-pro", "mimo-v2.6-flash"],
    },
    "2": {
        "name": "Xiaomi MiMo Token Plan（中国区）",
        "format": "anthropic",
        "base_url": "https://token-plan-cn.xiaomimimo.com/anthropic",
        "key_name": "MIMO_API_KEY",
        "models": ["mimo-v2.6-pro", "mimo-v2.6-flash"],
    },
    "3": {
        "name": "Xiaomi MiMo Token Plan（新加坡区）",
        "format": "anthropic",
        "base_url": "https://token-plan-sgp.xiaomimimo.com/anthropic",
        "key_name": "MIMO_API_KEY",
        "models": ["mimo-v2.6-pro", "mimo-v2.6-flash"],
    },
    "4": {
        "name": "Xiaomi MiMo Token Plan（欧洲区）",
        "format": "anthropic",
        "base_url": "https://token-plan-ams.xiaomimimo.com/anthropic",
        "key_name": "MIMO_API_KEY",
        "models": ["mimo-v2.6-pro", "mimo-v2.6-flash"],
    },
    "5": {
        "name": "Anthropic 直连",
        "format": "anthropic",
        "base_url": "https://api.anthropic.com",
        "key_name": "ANTHROPIC_API_KEY",
        "models": ["claude-sonnet-4-6", "claude-opus-4-8", "claude-haiku-4-5-20251001"],
    },
    "6": {
        "name": "DeepSeek",
        "format": "openai",
        "base_url": "https://api.deepseek.com",
        "key_name": "DEEPSEEK_API_KEY",
        "models": ["deepseek-v4-flash", "deepseek-v4-pro"],
    },
    "7": {
        "name": "Gemini",
        "format": "openai",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "key_name": "GEMINI_API_KEY",
        "models": ["gemini-3.5-flash", "gemini-3.1-pro", "gemini-3.1-flash-lite"],
    },
}


def print_banner():
    print()
    print("  ╔══════════════════════════════════════╗")
    print("  ║   Project Nightcord Sanctuary        ║")
    print("  ║   首次运行配置 / First-time Setup     ║")
    print("  ╚══════════════════════════════════════╝")
    print()


def choose_provider() -> dict:
    print("  选择模型提供商：\n")
    for k, v in PROVIDERS.items():
        print(f"    {k}. {v['name']}")
    print()

    while True:
        choice = input(f"  输入编号 [1-{len(PROVIDERS)}]：").strip()
        if choice in PROVIDERS:
            return PROVIDERS[choice]
        print(f"  请输入 1 到 {len(PROVIDERS)} 之间的数字")


def choose_model(provider: dict) -> str:
    print(f"\n  可用模型（{provider['name']}）：\n")
    for i, m in enumerate(provider["models"], 1):
        print(f"    {i}. {m}")
    print(f"    {len(provider['models']) + 1}. 手动输入")
    print()

    while True:
        choice = input(f"  输入编号 [1-{len(provider['models']) + 1}]：").strip()
        if choice.isdigit():
            idx = int(choice)
            if 1 <= idx <= len(provider["models"]):
                return provider["models"][idx - 1]
            if idx == len(provider["models"]) + 1:
                return input("  输入模型名称：").strip()
        print("  无效输入，请重试")


def _masked_input(prompt: str) -> str:
    print(prompt, end="", flush=True)
    buf = []
    try:
        import tty, termios
        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        try:
            tty.setraw(fd)
            while True:
                ch = sys.stdin.read(1)
                if ch in ("\r", "\n"):
                    print()
                    break
                elif ch in ("\x7f", "\x08"):  # backspace
                    if buf:
                        buf.pop()
                        print("\b \b", end="", flush=True)
                elif ch == "\x03":  # ctrl-c
                    raise KeyboardInterrupt
                else:
                    buf.append(ch)
                    print("*", end="", flush=True)
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)
    except Exception:
        # Windows或不支持termios时降级
        import getpass
        return getpass.getpass(prompt)
    return "".join(buf)

def input_api_key(key_name: str) -> str:
    print(f"\n  输入 {key_name}：")
    while True:
        key = _masked_input("  > ").strip()
        if not key:
            print("  API Key 不能为空")
        elif not key.isprintable():
            print("  API Key 里混进了不可见字符，请重新输入")
        else:
            return key


def check_env_value(field: str, value: str) -> None:
    """拒绝换行和其他控制字符：.env 一行一项，值里带换行就能多写出一项。

    报错不带原值，它可能是 API Key。
    """
    if not value.isprintable():
        raise ValueError(f"{field} 不能包含换行或其他不可见字符")


def write_env(
    provider: dict,
    model: str,
    api_key: str,
    generator_model: str = None,
    evaluator_model: str = None,
):
    generator_model = generator_model or model
    evaluator_model = evaluator_model or model
    for field, value in (
        ("model", model),
        ("generator_model", generator_model),
        ("evaluator_model", evaluator_model),
        ("api_key", api_key),
    ):
        check_env_value(field, value)
    lines = [
        f"PROVIDER={provider['name']}",
        f"API_FORMAT={provider['format']}",
        f"BASE_URL={provider['base_url']}",
        f"MODEL={model}",
        f"GENERATOR_MODEL={generator_model}",
        f"EVALUATOR_MODEL={evaluator_model}",
        f"{provider['key_name']}={api_key}",
        "PNS_API_KEY_NAME=" + provider["key_name"],
    ]

    # 保留 .env 里其他已有的条目（不覆盖无关变量）
    existing = {}
    if os.path.exists(ENV_FILE):
        with open(ENV_FILE) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, _, v = line.partition("=")
                    existing[k.strip()] = v.strip()

    managed_keys = {"PROVIDER", "API_FORMAT", "BASE_URL", "MODEL",
                    "GENERATOR_MODEL", "EVALUATOR_MODEL",
                    provider["key_name"], "PNS_API_KEY_NAME"}

    for k, v in existing.items():
        if k not in managed_keys:
            lines.append(f"{k}={v}")

    with open(ENV_FILE, "w") as f:
        f.write("\n".join(lines) + "\n")


def main():
    print_banner()

    provider = choose_provider()
    generator_model = choose_model(provider)
    print("\n  选择 Router 评估模型：")
    evaluator_model = choose_model(provider)
    api_key = input_api_key(provider["key_name"])

    write_env(
        provider,
        generator_model,
        api_key,
        generator_model=generator_model,
        evaluator_model=evaluator_model,
    )

    print()
    print("  ✅ 配置已保存到 .env")
    print(f"     提供商：{provider['name']}")
    print(f"     生成模型：{generator_model}")
    print(f"     评估模型：{evaluator_model}")
    print(f"     格式：  {provider['format']}")
    print()
    print("  现在可以运行：python scripts/server.py")
    print()


if __name__ == "__main__":
    main()
