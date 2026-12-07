"""Create a SHA-256 integrity manifest and optional code checkpoint archive."""
import hashlib
import json
import os
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TRACKED_PATHS = [
    "app/db.py",
    "app/main.py",
    "schema.sql",
    "train_models.py",
    "seed_demo_fleet.py",
    "verify_all_endpoints.py",
    "requirements.txt",
    "frontend/customer.html",
    "frontend/customer.js",
    "frontend/dashboard.html",
    "frontend/dashboard.js",
    "frontend/index.html",
    "frontend/vendor/chart.umd.min.js",
    "models/model_metrics.json",
    "models/bergen_hourly_profile.json",
    "models/baseline_weekday_hour.json",
]


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def main():
    manifest = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "files": {},
    }
    for rel in TRACKED_PATHS:
        full = os.path.join(BASE_DIR, rel.replace("/", os.sep))
        if os.path.exists(full):
            manifest["files"][rel] = {
                "size_bytes": os.path.getsize(full),
                "sha256": sha256_file(full),
            }
    out_path = os.path.join(BASE_DIR, "integrity_manifest.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)
    print(f"Wrote SHA-256 manifest for {len(manifest['files'])} files -> {out_path}")


if __name__ == "__main__":
    main()
