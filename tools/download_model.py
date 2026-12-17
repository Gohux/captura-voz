from __future__ import annotations

import shutil
import sys
import urllib.request
import zipfile
from pathlib import Path

MODEL_NAME = "vosk-model-small-es-0.42"
MODEL_URL = f"https://alphacephei.com/vosk/models/{MODEL_NAME}.zip"


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    models_dir = root / "models"
    target = models_dir / MODEL_NAME
    zip_path = models_dir / f"{MODEL_NAME}.zip"

    models_dir.mkdir(parents=True, exist_ok=True)
    if target.is_dir() and (target / "conf").is_dir():
        print(f"El modelo ya existe en: {target}")
        return 0

    print(f"Descargando {MODEL_NAME} (~40 MB) desde {MODEL_URL}...")

    def _progress(blocks: int, block_size: int, total: int) -> None:
        if total <= 0:
            return
        pct = min(100.0, (blocks * block_size * 100.0) / total)
        print(f"\rProgreso: {pct:5.1f}%", end="", flush=True)

    urllib.request.urlretrieve(MODEL_URL, zip_path, reporthook=_progress)
    print("\nDescomprimiendo modelo...")
    with zipfile.ZipFile(zip_path, "r") as zf:
        zf.extractall(models_dir)
    zip_path.unlink(missing_ok=True)

    if not (target / "conf").is_dir():
        shutil.rmtree(target, ignore_errors=True)
        print("Error: el archivo descargado no contiene un modelo válido.", file=sys.stderr)
        return 1

    print(f"Modelo listo en: {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
