import os
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


def _load_env(path: Path):
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def load_config(path: str | None = None) -> dict:
    _load_env(ROOT / ".env")
    p = Path(path or os.environ.get("TB_CONFIG", ROOT / "config.yaml"))
    cfg = yaml.safe_load(p.read_text())
    for key in ("db_path", "reports_dir"):
        q = Path(cfg[key])
        cfg[key] = str(q if q.is_absolute() else ROOT / q)
    Path(cfg["db_path"]).parent.mkdir(parents=True, exist_ok=True)
    Path(cfg["reports_dir"]).mkdir(parents=True, exist_ok=True)
    return cfg


TF_MS = {"1m": 60_000, "5m": 300_000, "15m": 900_000, "1h": 3_600_000,
         "4h": 14_400_000, "1d": 86_400_000}

# The Lab writes one paper line-up file per market. Everything that reads line-ups uses this list.
AUTO_FILES = ("paper_auto.json", "paper_auto_stocks.json", "paper_auto_stocks_1h.json")


def auto_file_for(symbol: str, timeframe: str = "1d") -> str:
    if "/" in symbol:
        return "paper_auto.json"
    return "paper_auto_stocks_1h.json" if timeframe == "1h" else "paper_auto_stocks.json"
