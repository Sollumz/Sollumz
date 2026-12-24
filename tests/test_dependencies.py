import hashlib
import io
import os
import ssl
import sys
import sysconfig
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from .. import dependencies as deps_module
from ..dependencies import (
    DEPENDENCIES,
    DEPENDENCIES_OPTIONAL,
    DependenciesInstallation,
    Dependency,
    build_error_report,
    dependency_wheel,
    filter_dependencies_to_install,
    installer,
)
from ..dependencies.installer import Download, InstallError, Wheel, download, install


real_sleep = time.sleep


def make_wheel(name: str, version: str, extra: dict[str, str] = {}) -> bytes:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as z:
        z.writestr(f"{name}/__init__.py", f"version = '{version}'\n")
        z.writestr(f"{name}-{version}.dist-info/METADATA", f"Name: {name}\nVersion: {version}\n")
        for path, contents in extra.items():
            z.writestr(path, contents)
    return data.getvalue()


@pytest.fixture()
def server():
    """Local web server. ``responses`` has the (status, body) to answer to each request, the last one repeats."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            server.requests.append(self)
            status, body = server.responses[min(len(server.requests), len(server.responses)) - 1]
            real_sleep(server.delay)
            try:
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body[: server.cut_at])
            except OSError:
                pass  # the client gave up

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.requests = []
    server.responses = []
    server.delay = 0.0
    server.cut_at = None
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
    thread.start()
    yield server
    server.shutdown()
    thread.join()
    server.server_close()


@pytest.fixture(autouse=True)
def no_waiting_between_attempts(monkeypatch):
    monkeypatch.setattr(installer.time, "sleep", lambda _: None)


def wheel_at(server, data: bytes, name: str = "a", version: str = "1.0") -> Wheel:
    url = f"http://127.0.0.1:{server.server_port}/{name}-{version}-py3-none-any.whl"
    return Wheel(name, name.upper(), url, hashlib.sha256(data).hexdigest())


def test_download(server):
    data = make_wheel("a", "1.0", {"a/big.bin": "x" * 1_000_000})
    server.responses = [(200, data)]
    progress = []

    assert download(wheel_at(server, data), "Sollumz/1.2.3", progress.append) == data

    assert server.requests[0].headers["User-Agent"] == "Sollumz/1.2.3"
    assert progress == sorted(progress)
    assert progress[-1] == 1.0


def test_download_tries_again_when_the_server_fails(server):
    data = make_wheel("a", "1.0")
    server.responses = [(503, b""), (200, data)]

    assert download(wheel_at(server, data), "") == data


def test_download_does_not_try_again_when_the_file_does_not_exist(server):
    server.responses = [(404, b"")]

    with pytest.raises(InstallError, match="Could not download A: .*404"):
        download(wheel_at(server, b""), "")
    assert len(server.requests) == 1


def test_download_rejects_a_different_file(server):
    server.responses = [(200, b"<html>Log in to the WiFi</html>")]

    with pytest.raises(InstallError, match="different file than expected"):
        download(wheel_at(server, make_wheel("a", "1.0")), "")


def test_download_rejects_an_incomplete_file(server):
    data = make_wheel("a", "1.0")
    server.responses = [(200, data)]
    server.cut_at = len(data) // 2

    with pytest.raises(InstallError):
        download(wheel_at(server, data), "")
    assert len(server.requests) == installer.MAX_ATTEMPTS


def test_download_times_out(server, monkeypatch):
    monkeypatch.setattr(installer, "TIMEOUT_SECONDS", 0.1)
    monkeypatch.setattr(installer, "MAX_ATTEMPTS", 1)
    server.responses = [(200, b"")]
    blocked = threading.Event()
    server.RequestHandlerClass.do_GET = lambda self: blocked.wait(1.0)

    with pytest.raises(InstallError, match="timed out"):
        download(wheel_at(server, b""), "")
    blocked.set()


def test_download_uses_the_certificates_of_blender_when_those_of_the_system_fail(server, monkeypatch):
    data = make_wheel("a", "1.0")
    server.responses = [(200, data)]
    create_context = ssl.create_default_context
    cafiles = []

    def _create_context(cafile=None):
        cafiles.append(cafile)
        if cafile is None:
            raise ssl.SSLError("nested asn1 error")
        return create_context(cafile=cafile)

    monkeypatch.setattr(installer.ssl, "create_default_context", _create_context)

    assert download(wheel_at(server, data), "") == data
    assert len(cafiles) == 2
    assert Path(cafiles[1]).is_file()


def wait_for(download: Download):
    download.wait()
    assert download.update()


def test_download_process(server, tmp_path, monkeypatch):
    # An environment that Python cannot start in, unless it is ignored.
    monkeypatch.setenv("PYTHONHOME", str(tmp_path / "nonsense"))
    data = make_wheel("a", "1.0")
    server.responses = [(200, data)]
    wheel = wheel_at(server, data)
    directory = tmp_path / "dówn load"
    directory.mkdir()
    (directory / "leftover").touch()

    process = Download([wheel], directory, "Sollumz")
    wait_for(process)

    assert process.error == ""
    assert process.label == "A"
    assert process.factor == 1.0
    assert (directory / wheel.filename).read_bytes() == data
    assert not (directory / "leftover").exists()


def test_download_process_reports_errors(server, tmp_path):
    server.responses = [(404, b"")]

    process = Download([wheel_at(server, b"")], tmp_path, "")
    wait_for(process)

    assert "404" in process.error
    assert "Traceback" in process.log()
    assert "factor" not in process.log()


def test_download_process_that_does_not_start_reports_an_error(tmp_path, monkeypatch):
    monkeypatch.setattr(installer, "__file__", str(tmp_path / "missing.py"))

    process = Download([], tmp_path / "download", "")
    wait_for(process)

    assert "stopped unexpectedly" in process.error
    assert "missing.py" in process.log()


def test_download_process_can_be_cancelled(server, tmp_path):
    server.responses = [(200, b"")]
    server.delay = 1.0

    process = Download([wheel_at(server, b"")], tmp_path, "")
    process.cancel()

    assert process.update()


def write_wheels(directory: Path, *wheels: tuple[str, str]) -> dict[str, Path]:
    paths = {}
    for name, version in wheels:
        paths[name] = directory / f"{name}-{version}.whl"
        paths[name].write_bytes(make_wheel(name, version))
    return paths


def installed(site_packages: Path) -> set[str]:
    return {p.name for p in site_packages.iterdir()}


def test_install_replaces_only_the_given_packages(tmp_path):
    site_packages = tmp_path / "lib" / "site-packages"
    install(site_packages, write_wheels(tmp_path, ("a", "1.0"), ("b", "1.0"), ("other", "1.0")))
    (site_packages / "a" / "removed_in_2.py").touch()

    install(site_packages, write_wheels(tmp_path, ("a", "2.0")), uninstall=("b", "not_installed"))

    assert installed(site_packages) == {"a", "a-2.0.dist-info", "other", "other-1.0.dist-info"}
    assert installed(site_packages / "a") == {"__init__.py"}
    assert "2.0" in (site_packages / "a" / "__init__.py").read_text()


def test_install_puts_the_previous_version_back_when_it_fails(tmp_path, monkeypatch):
    site_packages = tmp_path / "site-packages"
    install(site_packages, write_wheels(tmp_path, ("a", "1.0"), ("b", "1.0")))

    extractall = zipfile.ZipFile.extractall

    def _extractall(self, path):
        extractall(self, path)
        if "b-2.0" in self.filename:
            raise OSError("No space left on device")

    monkeypatch.setattr(zipfile.ZipFile, "extractall", _extractall)
    with pytest.raises(OSError, match="No space left"):
        install(site_packages, write_wheels(tmp_path, ("a", "2.0"), ("b", "2.0")))

    assert installed(site_packages) == {"a", "a-1.0.dist-info", "b", "b-1.0.dist-info"}
    assert "1.0" in (site_packages / "a" / "__init__.py").read_text()


def test_install_keeps_everything_when_a_package_cannot_be_moved(tmp_path, monkeypatch):
    site_packages = tmp_path / "site-packages"
    install(site_packages, write_wheels(tmp_path, ("a", "1.0"), ("b", "1.0")))

    replace = os.replace

    def _replace(src, dst):
        if Path(src).name == "b":
            raise PermissionError("in use")
        replace(src, dst)

    monkeypatch.setattr(installer.os, "replace", _replace)
    with pytest.raises(PermissionError):
        install(site_packages, write_wheels(tmp_path, ("a", "2.0"), ("b", "2.0")))

    assert installed(site_packages) == {"a", "a-1.0.dist-info", "b", "b-1.0.dist-info"}


def test_install_rejects_wheels_that_need_more_than_unzipping(tmp_path):
    wheel = tmp_path / "a-1.0.whl"
    wheel.write_bytes(make_wheel("a", "1.0", {"a-1.0.data/scripts/a.exe": ""}))

    with pytest.raises(InstallError, match=r"a-1\.0\.data"):
        install(tmp_path / "site-packages", {"a": wheel})


@pytest.mark.skipif(sys.platform == "win32", reason="creating links needs permissions on Windows")
def test_install_does_not_follow_links(tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "work.py").touch()
    site_packages = tmp_path / "site-packages"
    site_packages.mkdir()
    (site_packages / "a").symlink_to(checkout)

    # Twice, because the previous version is deleted the next time.
    install(site_packages, write_wheels(tmp_path, ("a", "1.0")))
    install(site_packages, write_wheels(tmp_path, ("a", "2.0")))

    assert installed(checkout) == {"work.py"}
    assert not (site_packages / "a").is_symlink()


def test_dependencies_are_defined_correctly():
    for dep in DEPENDENCIES:
        for tags, sha256 in dep.wheels.items():
            assert len(tags.split("-")) == 3
            assert len(sha256) == 64
        if dep.supported:
            assert dependency_wheel(dep, None).filename == f"{dep.name}-{dep.version}-{dep.tags}.whl"
    assert all(dep.supported for dep in DEPENDENCIES if dep.required)
    assert DEPENDENCIES_OPTIONAL[0].name == "pymateria"


def make_dependency(name: str, wheels: dict[str, str], required: bool = True) -> Dependency:
    url = "https://example.invalid/{python}/{name}-{version}-{tags}.whl".replace("{name}", name)
    return Dependency(name, name.upper(), required, "", "", True, "1.0", url, wheels)


@pytest.mark.parametrize(
    "system, platform, python, expected",
    (
        ("win32", "win-amd64", (3, 11), "cp311-cp311-win_amd64"),
        ("win32", "win-amd64", (3, 13), "cp313-cp313-win_amd64"),
        ("win32", "win-arm64", (3, 13), None),
        ("linux", "linux-x86_64", (3, 13), "cp313-cp313-manylinux_2_27_x86_64.manylinux_2_28_x86_64"),
        ("linux", "linux-aarch64", (3, 13), None),
        ("darwin", "macosx-11.0-arm64", (3, 13), "cp313-cp313-macosx_11_0_arm64"),
        ("darwin", "macosx-11.0-x86_64", (3, 13), None),
        ("win32", "win-amd64", (3, 12), None),
    ),
)
def test_the_wheel_for_the_platform_and_python_is_chosen(monkeypatch, system, platform, python, expected):
    all_tags = (
        "cp311-cp311-win_amd64",
        "cp313-cp313-win_amd64",
        "cp313-cp313-manylinux_2_27_x86_64.manylinux_2_28_x86_64",
        "cp313-cp313-macosx_11_0_arm64",
    )
    dep = make_dependency("a", {tags: f"hash of {tags}" for tags in all_tags})
    monkeypatch.setattr(sys, "platform", system)
    monkeypatch.setattr(sys, "version_info", python)
    monkeypatch.setattr(sysconfig, "get_platform", lambda: platform)

    assert dep.tags == expected
    assert dep.supported == (expected is not None)
    if expected:
        wheel = dependency_wheel(dep, None)
        assert wheel.url == f"https://example.invalid/{expected.partition('-')[0]}/a-1.0-{expected}.whl"
        assert wheel.sha256 == f"hash of {expected}"


def test_only_supported_and_chosen_dependencies_are_installed():
    here, elsewhere = {"py3-none-any": ""}, {"cp39-cp39-win_amd64": ""}
    deps = (
        make_dependency("a", here),
        make_dependency("b", here, required=False),
        make_dependency("c", here, required=False),
        make_dependency("d", elsewhere, required=False),
    )

    assert [d.name for d in filter_dependencies_to_install(deps, {"b", "d"})] == ["a", "b"]


def test_installation_from_the_offline_index(tmp_path, monkeypatch):
    offline_index = tmp_path / "offline index"
    offline_index.mkdir()
    data = make_wheel("a", "1.0")
    (offline_index / "a-1.0-py3-none-any.whl").write_bytes(data)
    dep = make_dependency("a", {"py3-none-any": hashlib.sha256(data).hexdigest()})
    monkeypatch.setattr(deps_module, "DEPENDENCIES", (dep,))
    monkeypatch.setattr(deps_module, "offline_index_path", lambda: offline_index)
    monkeypatch.setattr(deps_module, "site_packages_path", lambda: tmp_path / "site-packages")
    monkeypatch.setattr(deps_module, "download_path", lambda: tmp_path / "download")

    installation = DependenciesInstallation(set())
    wait_for(installation.download)
    installation.finish()

    assert installed(tmp_path / "site-packages") == {"a", "a-1.0.dist-info"}
    assert not (tmp_path / "download").exists()


def test_error_report_does_not_include_the_home_directory():
    home = str(Path.home())

    report = build_error_report(f"File {home}{os.sep}file.py\nCannot open {str(Path.home() / 'file.py')!r}")

    assert home not in report
    assert repr(home)[1:-1] not in report
    assert "Blender" in report
