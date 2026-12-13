"""Собрать основной пакет и два внешних плагина в wheel без доступа к сети."""

import argparse
from email.parser import BytesParser
from hashlib import sha256
import json
from pathlib import Path
import platform
import subprocess
import sys
import tomllib
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[1]
PROJECTS = (Path("."), Path("plugins/declaration"), Path("plugins/failing"))


def file_hash(path: Path) -> str:
    """Вход: файл. Выход: SHA-256 его байтов, чтение блоками по 64 КиБ."""
    digest = sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(65536), b""):
            digest.update(block)
    return digest.hexdigest()


def wheel_identity(path: Path) -> tuple[str, str]:
    """Вход: wheel. Выход: имя дистрибутива и версия из его METADATA."""
    with ZipFile(path) as archive:
        metadata = [name for name in archive.namelist() if name.endswith(".dist-info/METADATA")]
        if len(metadata) != 1:
            raise ValueError(f"Ожидался один METADATA в {path.name}")
        value = BytesParser().parsebytes(archive.read(metadata[0]))
    return value["Name"], value["Version"]


def build_release(output_dir: Path) -> dict:
    """Вход: каталог wheel. Выход: манифест сборки и три wheel в каталоге.

    pip использует уже установленный setuptools; зависимости и сеть отключены.
    Существующие файлы других версий не удаляются и не входят в новый манифест.
    """
    output_dir = output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    wheels, sources = [], {}
    for relative in PROJECTS:
        project = ROOT / relative
        settings = tomllib.loads((project / "pyproject.toml").read_text(encoding="utf-8"))
        identity = (settings["project"]["name"], settings["project"]["version"])
        command = [sys.executable, "-m", "pip", "wheel", str(project),
                   "--no-deps", "--no-build-isolation", "--no-index", "--wheel-dir", str(output_dir)]
        completed = subprocess.run(command, cwd=ROOT, capture_output=True, text=True,
                                   encoding="utf-8", errors="replace", timeout=180)
        if completed.returncode:
            raise RuntimeError(f"Не удалось собрать {identity[0]}:\n{completed.stdout}\n{completed.stderr}")
        matches = [path for path in output_dir.glob("*.whl") if wheel_identity(path) == identity]
        if len(matches) != 1:
            raise RuntimeError(f"Ожидался один wheel {identity}, найдено {len(matches)}")
        wheel = matches[0]
        wheels.append({"file": wheel.name, "distribution": identity[0], "version": identity[1],
                       "sha256": file_hash(wheel)})
        inputs = [project / "pyproject.toml", project / "README.md", *(project / "src").rglob("*.py")]
        for path in sorted(inputs):
            sources[path.relative_to(ROOT).as_posix()] = file_hash(path)
    result = {"schema_version": 1, "release_tag": "release-1.0",
              "environment": {"python": sys.version, "platform": platform.platform()},
              "build_policy": "pip wheel --no-deps --no-build-isolation --no-index",
              "wheels": wheels, "source_files_sha256": sources}
    (output_dir / "release_manifest.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8",
    )
    return result


def main() -> None:
    """Вход: --output (по умолчанию dist). Выход: JSON манифеста в stdout."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "dist")
    args = parser.parse_args()
    print(json.dumps(build_release(args.output), ensure_ascii=True, allow_nan=False))


if __name__ == "__main__":
    main()
