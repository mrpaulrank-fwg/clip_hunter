"""
Asks for your keys (hidden while you type) and saves them in backend/.env.
Enter = keep the current value. Keys are never printed back, so screenshots stay safe.

Run:  python3 viral_tools/backend/set_keys.py
"""

import getpass
import os
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENV = HERE / ".env"
EXAMPLE = HERE / ".env.example"

# name, question, hidden while typing?
FIELDS = [
    ("YOUTUBE_API_KEY", "YouTube Data API key", True),
    ("LLM_API_KEY", "AI API key (OpenRouter or any OpenAI-compatible provider)", True),
    ("LLM_MODEL", "AI model id (copy one that your provider lists today)", False),
    ("LLM_BASE_URL", "AI base URL", False),
    ("APIFY_TOKEN", "Apify token for TikTok (optional, paid; Enter to skip)", True),
    ("TIKTOK_COOKIES", "TikTok cookies for Playwright For You fallback", True),
]


def value_of(lines, name):
    for line in lines:
        if line.startswith(name + "="):
            return line.split("=", 1)[1].strip()
    return ""


def set_value(lines, name, value):
    for index, line in enumerate(lines):
        if line.startswith(name + "="):
            lines[index] = f"{name}={value}"
            return
    lines.append(f"{name}={value}")


def main():
    source = ENV if ENV.exists() else EXAMPLE
    lines = source.read_text(encoding="utf-8").splitlines()
    print("Press Enter to keep the current value. Typed keys stay hidden.\n")
    try:
        for name, question, hidden in FIELDS:
            current = value_of(lines, name)
            if os.environ.get(name):
                state = "set in Codespaces secrets (wins over .env)"
            elif current:
                state = "already set" if hidden else current
            else:
                state = "empty"
            prompt = f"{question} [{state}]: "
            answer = (getpass.getpass(prompt) if hidden else input(prompt)).strip().strip("\"'")
            if answer:
                set_value(lines, name, answer)
    except (KeyboardInterrupt, EOFError):
        print("\nCancelled. Nothing was saved.")
        raise SystemExit(1)

    ENV.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(ENV, 0o600)
    print("\nSaved to backend/.env")
    for name, _, _ in FIELDS:
        have = value_of(lines, name) or os.environ.get(name)
        print(("  ✅ " if have else "  ➖ ") + name)
    print("\nNext: bash viral_tools/run.sh")


if __name__ == "__main__":
    main()
