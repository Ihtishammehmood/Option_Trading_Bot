import os
from pathlib import Path

def load_env_file(path: str = ".env") -> None:
    """Minimal .env loader (KEY=VALUE lines). Real environment variables win. Secrets are never written anywhere."""
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
