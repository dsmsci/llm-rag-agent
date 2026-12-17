"""Generate local credentials once. Never print secrets or source .env in a shell."""

import argparse
import os
import re
import secrets
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERSIONS = ("baseline", "candidate")


def read(path: Path) -> dict[str, str]:
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            key, sep, value = line.partition("=")
            if not sep or not key.isidentifier() or key in values:
                raise SystemExit(f"Invalid or duplicate variable in {path.name}")
            values[key] = value.strip()
    return values


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", choices=VERSIONS)
    args = parser.parse_args()
    path = ROOT / ".env"
    defaults = read(ROOT / ".env.example")
    existing = read(path) if path.is_file() else {}
    values = {**defaults, **existing}
    config = args.config or values["CONFIG"]
    if config not in VERSIONS:
        raise SystemExit("Invalid CONFIG in .env")
    values["CONFIG"] = config
    port = values["API_PORT"]
    if not port.isdecimal() or not 1 <= int(port) <= 65535:
        raise SystemExit("Invalid API_PORT in .env")
    used = set()
    for key, default in defaults.items():
        if default:
            continue
        value = values[key] or secrets.token_urlsafe(32)
        if not re.fullmatch(r"[a-zA-Z0-9_-]{20,128}", value) or value in used:
            raise SystemExit(f"Use a unique URL-safe secret for {key} (20–128 characters)")
        used.add(value)
        values[key] = value
    if existing != values:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=ROOT, prefix=".env.", delete=False
        ) as file:
            for key, value in values.items():
                file.write(f"{key}={value}\n")
        os.replace(file.name, path)
    path.chmod(0o600)
    (ROOT / "results").mkdir(exist_ok=True)
    print(f"Config {config}, API 127.0.0.1:{values['API_PORT']}")


if __name__ == "__main__":
    main()
