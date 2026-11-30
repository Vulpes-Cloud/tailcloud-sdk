"""Local Linux package and systemd helpers; no SSH connection is implied."""

import re
import shutil
import subprocess
import time
from typing import Literal

from .errors import ExecutionError
from .runner import CommandResult, Runner

PackageBackend = Literal["apt-get", "dnf", "yum", "apk"]
_BACKENDS = ("apt-get", "dnf", "yum", "apk")


def _apt_error(stderr: str, code: int) -> str:
    # APT output can contain repository credentials or proxy URLs. Report only
    # known categories; callers can inspect ExecutionError.result locally.
    text = stderr.lower()
    if "could not get lock" in text or "unable to acquire the dpkg frontend lock" in text:
        return "APT занят другим процессом."
    if "temporary failure resolving" in text or "could not resolve" in text:
        return "DNS не смог определить адрес репозитория или прокси."
    if any(term in text for term in ("network is unreachable", "could not connect", "connection failed",
                                      "connection timed out", "failed to connect", "no route to host")):
        return "Сервер не смог подключиться к репозиторию или прокси."
    if any(term in text for term in ("not signed", "signatures couldn't be verified", "no_pubkey", "certificate verification failed")):
        return "APT не смог проверить подлинность репозитория."
    if "does not have a release file" in text:
        return "В репозитории отсутствует файл Release для этой версии ОС."
    if "unable to locate package" in text or "has no installation candidate" in text:
        return "В индексах настроенных репозиториев нет доступной версии пакета."
    if "no space left on device" in text:
        return "В гостевой системе закончилось место на диске."
    return f"APT завершился с кодом {code}."


class PackageManager:
    """Install, upgrade, and remove named packages using the server's repositories.

    The caller supplies privileges. Repository indexes are refreshed only by an
    explicit refresh() call. No operation upgrades or removes unnamed packages.
    """

    def __init__(self, runner: Runner, backend: PackageBackend | None = None):
        if backend is None:
            backend = next((name for name in _BACKENDS if shutil.which(name)), None)
        if backend not in _BACKENDS:
            raise ValueError("A supported package manager is required: apt-get, dnf, yum, apk")
        self.runner = runner
        self.backend = backend

    def _run(self, operation: str, packages: tuple[str, ...] = ()) -> CommandResult:
        if self.backend == "apt-get" and operation in ("update", "install"):
            return self._apt(operation, packages)
        args = [self.backend]
        if self.backend != "apk":
            args.append("-y")
        args.extend([operation, *packages])
        env = {"DEBIAN_FRONTEND": "noninteractive"} if self.backend == "apt-get" else None
        return self.runner.run(args, env=env)

    def _apt(self, operation: str, packages: tuple[str, ...]) -> CommandResult:
        args = ["apt-get", "-y", "-o", "Acquire::Retries=2", "-o", "Acquire::http::Timeout=15",
                "-o", "Acquire::https::Timeout=15", "-o", "DPkg::Lock::Timeout=90"]
        if operation == "update":
            args.extend(["-o", "APT::Update::Error-Mode=any"])
        args.extend([operation, *packages])
        deadline = time.monotonic() + self.runner.timeout
        lock_deadline = min(deadline, time.monotonic() + 90)
        while True:
            try:
                result = self.runner.run(args, check=False, timeout=max(0.01, deadline - time.monotonic()),
                                         env={"LC_ALL": "C", "DEBIAN_FRONTEND": "noninteractive"})
            except ExecutionError as exc:
                if isinstance(exc.__cause__, subprocess.TimeoutExpired):
                    raise ExecutionError("Истекло время ожидания APT.") from exc
                raise ExecutionError("Не удалось запустить apt-get в гостевой системе.") from exc
            if result.ok or result.skipped:
                return result
            # DPkg::Lock::Timeout protects the dpkg lock but not APT's lists
            # or archives locks. Retry only a failed lock acquisition.
            lock_busy = any(
                f"could not get lock {path}" in result.stderr.lower()
                for path in ("/var/lib/apt/lists/lock", "/var/cache/apt/archives/lock")
            )
            remaining = lock_deadline - time.monotonic()
            if lock_busy and remaining > 0:
                time.sleep(min(2, remaining))
                if time.monotonic() < lock_deadline:
                    continue
            raise ExecutionError(_apt_error(result.stderr, result.returncode), result=result)

    @staticmethod
    def _validate_packages(packages: tuple[str, ...]) -> None:
        if not packages:
            raise ValueError("Specify at least one package")
        for package in packages:
            if not isinstance(package, str) or not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9+._:-]*", package
            ):
                raise ValueError(
                    "Package names must be literal names, not options, paths, or patterns"
                )

    def refresh(self) -> CommandResult:
        operation = "makecache" if self.backend in ("dnf", "yum") else "update"
        return self._run(operation)

    def install(self, *packages: str) -> CommandResult:
        self._validate_packages(packages)
        return self._run("add" if self.backend == "apk" else "install", packages)

    def upgrade(self, *packages: str) -> CommandResult:
        self._validate_packages(packages)
        if self.backend == "apt-get":
            return self.runner.run(
                [self.backend, "-y", "install", "--only-upgrade", *packages],
                env={"DEBIAN_FRONTEND": "noninteractive"},
            )
        return self._run("upgrade", packages)

    def remove(self, *packages: str) -> CommandResult:
        self._validate_packages(packages)
        return self._run("del" if self.backend == "apk" else "remove", packages)


class SystemdService:
    """Control one explicitly named systemd unit."""

    def __init__(self, runner: Runner, name: str):
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.@:-]*", name):
            raise ValueError("Service name must be a literal systemd unit name")
        self.runner = runner
        self.name = name

    def _run(self, action: str, *options: str, check: bool = True) -> CommandResult:
        return self.runner.run(["systemctl", action, *options, "--", self.name], check=check)

    def start(self) -> CommandResult:
        return self._run("start")

    def stop(self) -> CommandResult:
        return self._run("stop")

    def restart(self) -> CommandResult:
        return self._run("restart")

    def reload(self) -> CommandResult:
        return self._run("reload")

    def enable(self, *, now: bool = False) -> CommandResult:
        return self._run("enable", *(("--now",) if now else ()))

    def disable(self, *, now: bool = False) -> CommandResult:
        return self._run("disable", *(("--now",) if now else ()))

    def status(self) -> CommandResult:
        return self._run("status", "--no-pager", "--full", check=False)

    def is_active(self) -> bool | None:
        """Return None during dry-run; infrastructure failures raise ExecutionError."""
        result = self._run("is-active", check=False)
        if result.skipped:
            return None
        if result.returncode == 0:
            return True
        if result.returncode in (3, 4):
            return False
        raise ExecutionError("Could not query systemd service state", result=result)
