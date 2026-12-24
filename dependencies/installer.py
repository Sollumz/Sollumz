"""Downloads and installs the wheels of the dependencies, without pip.

The dependencies are pinned and need no resolving, so all there is to do is download, check and unzip.

The downloads run in a separate process, to not freeze Blender. That process runs this file as a script, so
nothing here can import `bpy` or other Sollumz modules.
"""

import hashlib
import http.client
import json
import os
import shutil
import ssl
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Callable, NamedTuple

TIMEOUT_SECONDS = 15
MAX_ATTEMPTS = 3


class Wheel(NamedTuple):
    name: str
    label: str
    url: str
    sha256: str

    @property
    def filename(self) -> str:
        return self.url.rpartition("/")[2]


class InstallError(Exception):
    """The message is meant for the user."""


def _request(url: str, user_agent: str, context: ssl.SSLContext, on_progress: Callable[[float], None]) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": user_agent})
    with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS, context=context) as response:
        size = int(response.headers.get("Content-Length") or 0)
        data = bytearray()
        while chunk := response.read(64 * 1024):
            data += chunk
            if size:
                on_progress(min(len(data) / size, 1.0))
        return bytes(data)


def download(wheel: Wheel, user_agent: str, on_progress: Callable[[float], None] = lambda _: None) -> bytes:
    """Download a wheel and check its hash. Raises ``InstallError`` if it cannot be done."""
    use_certifi = False
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            if use_certifi:
                import certifi

                context = ssl.create_default_context(cafile=certifi.where())
            else:
                context = ssl.create_default_context()

            data = _request(wheel.url, user_agent, context, on_progress)
            if hashlib.sha256(data).hexdigest() == wheel.sha256:
                return data

            reason = f"received a different file than expected ({len(data)} bytes)"
            print(f"{reason}, starts with {data[:100]!r}")
        except (OSError, http.client.HTTPException, ImportError) as e:
            traceback.print_exc()
            reason = str(getattr(e, "reason", None) or e or type(e).__name__)
            if isinstance(e, urllib.error.HTTPError):
                reason = f"the server answered with error {e.code} ({e.reason})"
                if e.code < 500:
                    break
            elif isinstance(e, ssl.SSLError) or isinstance(getattr(e, "reason", None), ssl.SSLError):
                # Try the certificates that come with Blender instead
                use_certifi = True

        if attempt < MAX_ATTEMPTS:
            time.sleep(attempt)

    raise InstallError(f"Could not download {wheel.label}: {reason}")


def _download_process_main(args: dict):
    def _emit(**status):
        print(json.dumps(status), flush=True)

    print(f"Proxies: {', '.join(urllib.request.getproxies()) or 'none'}")
    try:
        wheels = [Wheel(*w) for w in args["wheels"]]
        for i, wheel in enumerate(wheels):
            print(f"Downloading {wheel.url}")
            last_percent = -1

            def _on_progress(factor: float):
                nonlocal last_percent
                percent = int(factor * 100)
                if percent != last_percent:
                    last_percent = percent
                    _emit(label=wheel.label, factor=(i + factor) / len(wheels))

            _on_progress(0.0)
            data = download(wheel, args["user_agent"], _on_progress)
            Path(args["directory"], wheel.filename).write_bytes(data)
    except InstallError as e:
        _emit(error=str(e))
        sys.exit(1)
    except Exception as e:
        traceback.print_exc()
        _emit(error=f"Could not download the dependencies: {e}")
        sys.exit(1)


class Download:
    """Downloads wheels to a directory, which is cleared first, in another process."""

    def __init__(self, wheels: list[Wheel], directory: Path, user_agent: str):
        self.directory = directory
        self.label = ""
        self.factor = 0.0
        self.error = ""
        shutil.rmtree(directory, ignore_errors=True)
        directory.mkdir(parents=True, exist_ok=True)
        args = {"wheels": wheels, "directory": str(directory), "user_agent": user_agent}
        with self.log_path.open("wb") as log:
            self._process = subprocess.Popen(
                [sys.executable, "-I", "-X", "utf8", __file__, json.dumps(args)],
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )

    @property
    def log_path(self) -> Path:
        return self.directory / "download.log"

    def update(self) -> bool:
        """Read the progress. Returns whether the process has ended, in which case ``error`` says if it failed."""
        exit_code = self._process.poll()
        for line in self.log_path.read_text("utf-8", errors="replace").splitlines():
            if not line.startswith("{"):
                continue
            try:
                status = json.loads(line)
            except ValueError:  # not completely written yet
                continue
            self.label = status.get("label", self.label)
            self.factor = status.get("factor", self.factor)
            self.error = status.get("error", self.error)

        if exit_code and not self.error:
            self.error = f"The download stopped unexpectedly (exit code {exit_code})"
        return exit_code is not None

    def wait(self):
        self._process.wait()
        self.update()

    def cancel(self):
        self._process.kill()
        self._process.wait()

    def log(self) -> str:
        """Everything the process printed, except for the progress."""
        lines = self.log_path.read_text("utf-8", errors="replace").splitlines()
        return "\n".join(line for line in lines if not line.startswith('{"label"'))


def install(site_packages: Path, wheels: dict[str, Path], uninstall: tuple[str, ...] = ()):
    """Install the wheel of each package, replacing the version that is there, and remove the packages in ``uninstall``.

    Other packages are not touched. If anything fails, the previous versions are put back.
    """
    for name, wheel in wheels.items():
        with zipfile.ZipFile(wheel) as z:
            for top in {entry.partition("/")[0] for entry in z.namelist()}:
                if top != name and not (top.startswith(f"{name}-") and top.endswith(".dist-info")):
                    raise InstallError(f"Unexpected '{top}' in {wheel.name}")

    # Previous versions are moved away instead of deleted because their .pyd files may still be in use, which prevents
    # deleting them but not moving them. They are deleted here the next time.
    old = site_packages.with_name("site-packages.old")
    shutil.rmtree(old, ignore_errors=True)
    old = old / str(time.time_ns())
    old.mkdir(parents=True)
    site_packages.mkdir(parents=True, exist_ok=True)

    def _paths(name: str) -> list[Path]:
        return [p for p in (site_packages / name, *site_packages.glob(f"{name}-*.dist-info")) if os.path.lexists(p)]

    moved = []
    unzipping = False
    try:
        for name in (*wheels, *uninstall):
            for path in _paths(name):
                os.replace(path, old / path.name)
                moved.append(path)
        unzipping = True
        for wheel in wheels.values():
            with zipfile.ZipFile(wheel) as z:
                z.extractall(site_packages)
    except Exception:
        if unzipping:
            for name in wheels:
                for path in _paths(name):
                    shutil.rmtree(path, ignore_errors=True)
        for path in moved:
            os.replace(old / path.name, path)
        raise


if __name__ == "__main__":
    _download_process_main(json.loads(sys.argv[1]))
