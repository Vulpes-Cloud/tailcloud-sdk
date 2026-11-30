"""Готовит воспроизводимый runtime-архив SDK без импорта или запуска его модулей."""

import argparse
import gzip
import hashlib
import io
import json
import re
import tarfile
from collections.abc import Sequence
from pathlib import Path

REPOSITORY = "https://github.com/Vulpes-Cloud/tailcloud-sdk"


def parse_version(value: str) -> str:
    """Проверяет номер стабильного runtime-выпуска в формате major.minor.patch.

    Args:
        value: Версия из аргумента --version, например 0.1.2.
    """
    if not re.fullmatch(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", value):
        raise argparse.ArgumentTypeError("Укажите версию в формате 0.1.2 без префикса v.")
    return value


def read_runtime_files(root: Path) -> dict[str, bytes]:
    """Читает исходники двух пакетов, маркер типов и лицензию, нормализуя окончания строк.

    Args:
        root: Корень репозитория SDK, содержащий src и LICENSE.
    """
    sources = {}
    for package in ("tailcloud_sdk", "tailcloudSDK"):
        directory = root / "src" / package
        if not (directory / "__init__.py").is_file():
            raise ValueError(f"Не найден пакет {package} в {directory}.")
        for source in directory.glob("*.py"):
            sources[f"{package}/{source.name}"] = source
    sources["tailcloud_sdk/py.typed"] = root / "src" / "tailcloud_sdk" / "py.typed"
    sources["TAILCLOUD-SDK-LICENSE"] = root / "LICENSE"
    return {
        name: source.read_bytes().replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        for name, source in sorted(sources.items())
    }


def package_runtime(root: Path, version: str, output: Path) -> tuple[Path, Path, Path]:
    """Создаёт tar.gz, его SHA-256 и манифест выпуска с хешами всех файлов.

    Args:
        root: Корень репозитория, из которого читается runtime SDK.
        version: Проверенный номер runtime-выпуска без префикса v.
        output: Каталог для архива, контрольной суммы и sdk-release.json.
    """
    files = read_runtime_files(root)
    output.mkdir(parents=True, exist_ok=True)
    filename = f"tailcloud-sdk-runtime-v{version}.tar.gz"
    archive = output / filename
    with (
        archive.open("wb") as raw,
        gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as compressed,
        tarfile.open(fileobj=compressed, mode="w", format=tarfile.USTAR_FORMAT) as bundle,
    ):
        for name, content in files.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(content)
            entry.mode = 0o644
            entry.mtime = 0
            entry.uid = entry.gid = 0
            entry.uname = entry.gname = ""
            bundle.addfile(entry, io.BytesIO(content))

    sha256 = hashlib.sha256(archive.read_bytes()).hexdigest()
    checksum = output / f"{filename}.sha256"
    checksum.write_text(f"{sha256}  {filename}\n", encoding="utf-8", newline="\n")
    manifest = output / "sdk-release.json"
    manifest.write_text(
        json.dumps(
            {
                "version": version,
                "url": f"{REPOSITORY}/releases/download/runtime-v{version}/{filename}",
                "sha256": sha256,
                "files": {
                    name: hashlib.sha256(content).hexdigest() for name, content in files.items()
                },
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return archive, checksum, manifest


def main(argv: Sequence[str] | None = None) -> int:
    """Разбирает параметры команды и записывает runtime-артефакты.

    Args:
        argv: Аргументы без имени скрипта; при None используется командная строка процесса.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True, type=parse_version, help="Версия, например 0.1.2")
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("dist/runtime"),
        help="Каталог результатов; по умолчанию dist/runtime относительно текущей папки",
    )
    args = parser.parse_args(argv)
    root = Path(__file__).resolve().parents[1]
    try:
        artifacts = package_runtime(root, args.version, args.output)
    except (OSError, ValueError) as error:
        parser.exit(1, f"Не удалось упаковать runtime SDK: {error}\n")
    for artifact in artifacts:
        print(artifact)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
