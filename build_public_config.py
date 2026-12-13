"""Copy the public Supabase settings into the build folder. Never copies the OpenAI key."""

import json
from pathlib import Path

root = Path(__file__).resolve().parent
values: dict[str, str] = {}
for line in (root / ".env").read_text(encoding="utf-8").splitlines():
    stripped = line.strip()
    if not stripped or stripped.startswith("#") or "=" not in stripped:
        continue
    key, value = stripped.split("=", 1)
    values[key.strip()] = value.strip().strip('"').strip("'")

needed = ("SUPABASE_URL", "SUPABASE_ANON_KEY")
missing = [key for key in needed if not values.get(key)]
if missing:
    raise SystemExit("missing " + ", ".join(missing))

out = root / "build"
out.mkdir(exist_ok=True)
(out / "public_config.json").write_text(
    json.dumps({key: values[key] for key in needed}),
    encoding="utf-8",
)
print("wrote public config")
