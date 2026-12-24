import os
import shutil
import sys
import textwrap
import traceback
from enum import Enum, auto
from pathlib import Path
from typing import NamedTuple

import bpy
from bpy.props import (
    BoolVectorProperty,
)
from bpy.types import (
    AddonPreferences,
    Operator,
    Panel,
    UILayout,
)

from . import installer


class Dependency(NamedTuple):
    name: str
    ui_label: str
    required: bool
    license_url: str
    description: str
    safe_to_reload: bool
    version: str
    url: str
    """Address of the wheels. `{version}`, `{tags}` and `{python}`, are replaced."""
    wheels: dict[str, str]
    """SHA-256 of each wheel by its tags: `{python}-{abi}-{platform}`."""

    @property
    def tags(self) -> str | None:
        """Tags of the wheel for this Python and platform, if there is one."""
        return next(filter(is_wheel_compatible, self.wheels), None)

    @property
    def supported(self) -> bool:
        return self.tags is not None


def is_wheel_compatible(tags: str) -> bool:
    """Whether a wheel is for this Python and platform."""
    import sysconfig

    python, _, wheel_platform = tags.split("-")
    if python not in {"py3", f"cp{sys.version_info[0]}{sys.version_info[1]}"}:
        return False
    if wheel_platform == "any":
        return True

    system = {"win32": "win", "linux": "manylinux", "darwin": "macosx"}.get(sys.platform)
    architecture = sysconfig.get_platform().rpartition("-")[2]  # e.g. win-amd64, linux-x86_64, macosx-11.0-arm64
    return system is not None and wheel_platform.startswith(system) and wheel_platform.endswith(f"_{architecture}")


DEPENDENCIES = (
    Dependency(
        "szio",
        "szio",
        True,
        "",
        "Core functionality for import/export of asset files.",
        True,
        "1.4.0",
        "https://files.pythonhosted.org/packages/{python}/s/szio/szio-{version}-{tags}.whl",
        {"py3-none-any": "eb5f1d3a20aa344a724acef1f01823cf63e35c47e96c1eb4a72d648d51ab32b7"},
    ),
    Dependency(
        "pymateria",
        "PyMateria",
        False,
        "https://static.cfx.re/PyMateria-License-Agreement.pdf",
        "Allows direct binary assets import/export and automatic vehicle shattermap generation using the Materia library.",
        False,
        "0.2.1",
        "https://static.cfx.re/whl/pymateria-{version}-{tags}.whl",
        {
            "cp310-cp310-win_amd64": "9a05cc0ef9201fa23d976b76c1f0574b8638538f3454369350c40c554fa27451",
            "cp311-cp311-win_amd64": "ea04a825be9c947d99f99ae25e1a5f0d24838b83d8e22a791807418cbf150598",
            "cp312-cp312-win_amd64": "a6ebb55923356ec8cf413d013741eff41fe91f44427650efc1da96a84583d2a2",
            "cp313-cp313-win_amd64": "c3dcc4e6c83b6bdcc930e5594b6da7753dd9a1e87573e8db472e363de5a2d5a6",
            "cp314-cp314-win_amd64": "e74b91d150125644db53c414a7740c0e4ed74fa811ff1c45a492a08368075798",
        },
    ),
)

DEPENDENCIES_REQUIRED = tuple(d for d in DEPENDENCIES if d.required)
DEPENDENCIES_OPTIONAL = tuple(d for d in DEPENDENCIES if not d.required)


class DependencyState(Enum):
    UNINSTALLED = auto()
    INSTALLED = auto()
    INSTALLED_OUTDATED = auto()


def get_module_version(name: str) -> str | None:
    import importlib.metadata

    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


def check_module(name: str, version: str) -> DependencyState:
    import importlib.util

    if importlib.util.find_spec(name) is not None:
        if get_module_version(name) != version:
            return DependencyState.INSTALLED_OUTDATED
        return DependencyState.INSTALLED

    return DependencyState.UNINSTALLED


def dependencies_available_state() -> dict[str, DependencyState]:
    return {
        dep.name: check_module(dep.name, dep.version) if dep.supported else DependencyState.UNINSTALLED
        for dep in DEPENDENCIES
    }


def site_packages_path() -> Path:
    from ..known_paths import data_directory_path

    ver_major, ver_minor = sys.version_info[:2]
    return Path(data_directory_path()) / "lib" / f"python{ver_major}.{ver_minor}" / "site-packages"


def download_path() -> Path:
    from ..known_paths import data_directory_path

    return Path(data_directory_path()) / "download"


def offline_index_path() -> Path:
    return Path(__file__).parent.parent / "offline_index"


def has_online_access() -> bool:
    return bpy.app.version < (4, 2, 0) or bpy.app.online_access


_needs_restart = False


def has_required_dependencies() -> bool:
    return (
        not _needs_restart
        and IS_SZIO_AVAILABLE
        and all(s != DependencyState.INSTALLED_OUTDATED for s in dependencies_available_state().values())
    )


def dependency_wheel(dep: Dependency, offline_index: Path | None) -> installer.Wheel:
    url = dep.url.format(version=dep.version, tags=dep.tags, python=dep.tags.partition("-")[0])
    wheel = installer.Wheel(dep.name, dep.ui_label, url, dep.wheels[dep.tags])
    if offline_index:
        wheel = wheel._replace(url=(offline_index / wheel.filename).as_uri())
    return wheel


def filter_dependencies_to_install(
    dependencies: tuple[Dependency, ...],
    optional_dependencies_to_install: set[str],
) -> list[Dependency]:
    return [d for d in dependencies if d.supported and (d.required or d.name in optional_dependencies_to_install)]


class DependenciesInstallation:
    """Installs the dependencies, in two steps: the download, that runs in the background, and `finish()`.

    Nothing that is already installed changes until `finish()`.
    """

    def __init__(self, optional_dependencies_to_install: set[str]):
        from ..meta import sollumz_version

        offline_index = offline_index_path()
        dependencies = filter_dependencies_to_install(DEPENDENCIES, optional_dependencies_to_install)
        self._wheels = [dependency_wheel(d, offline_index if offline_index.is_dir() else None) for d in dependencies]
        self.download = installer.Download(
            self._wheels,
            download_path(),
            f"Sollumz/{sollumz_version()}",
        )

    def finish(self):
        """Call when the download is done. Raises an exception if it failed or the dependencies cannot be installed."""
        if self.download.error:
            raise installer.InstallError(self.download.error)

        wheels = {w.name: self.download.directory / w.filename for w in self._wheels}
        installer.install(
            site_packages_path(),
            wheels,
            uninstall=tuple(d.name for d in DEPENDENCIES if d.name not in wheels),
        )
        shutil.rmtree(self.download.directory, ignore_errors=True)


def build_error_report(log: str) -> str:
    import platform

    from ..meta import sollumz_version

    report = "\n".join(
        (
            f"Sollumz {sollumz_version()}, Blender {bpy.app.version_string}, Python {platform.python_version()}",
            f"{platform.platform()}, {platform.machine()}",
            f"Installing to: {site_packages_path()}",
            "",
            log,
        )
    )
    # Paths usually contain the name of the user.
    home = str(Path.home())
    for path in (home.replace("\\", "\\\\"), home, home.replace("\\", "/")):
        report = report.replace(path, "~")
    return report


def mount_dependencies():
    def _add_site_packages():
        site_packages = site_packages_path()
        if site_packages.is_dir():
            site_packages = str(site_packages)
            if site_packages not in sys.path:
                sys.path.append(site_packages)

    _add_site_packages()
    state = dependencies_available_state()

    if os.getenv("CI"):
        # On CI, force install the dependencies
        any_missing_dependencies = any(s != DependencyState.INSTALLED for s in state.values())
        if any_missing_dependencies:
            unmount_dependencies()
            installation = DependenciesInstallation({"pymateria"})
            installation.download.wait()
            installation.finish()
            _add_site_packages()
            state = dependencies_available_state()

    global IS_SZIO_AVAILABLE, IS_SZIO_NATIVE_AVAILABLE, PYMATERIA_REQUIRED_MSG
    IS_SZIO_AVAILABLE = state.get("szio", DependencyState.UNINSTALLED) == DependencyState.INSTALLED
    IS_SZIO_NATIVE_AVAILABLE = (
        IS_SZIO_AVAILABLE and state.get("pymateria", DependencyState.UNINSTALLED) == DependencyState.INSTALLED
    )
    PYMATERIA_REQUIRED_MSG = (
        ""
        if IS_SZIO_NATIVE_AVAILABLE
        else PYMATERIA_UNAVAILABLE_MSG
        if IS_SZIO_NATIVE_SUPPORTED
        else PYMATERIA_UNSUPPORTED_MSG
    )

    if not has_required_dependencies():

        def _ask_to_install_dependencies():
            bpy.ops.sollumz.install_dependencies("INVOKE_DEFAULT")

        bpy.app.timers.register(_ask_to_install_dependencies, first_interval=0.5, persistent=True)


def reload_dependencies():
    module_names = list(sys.modules.keys())
    for dep in DEPENDENCIES:
        if not dep.safe_to_reload:
            continue

        dep_module_prefix = f"{dep.name}."
        for name in module_names:
            if name == dep.name or name.startswith(dep_module_prefix):
                del sys.modules[name]


def unmount_dependencies():
    site_packages = str(site_packages_path())
    if site_packages in sys.path:
        sys.path.remove(site_packages)

    reload_dependencies()


IS_SZIO_AVAILABLE = False
IS_SZIO_NATIVE_AVAILABLE = False
IS_SZIO_NATIVE_SUPPORTED = DEPENDENCIES_OPTIONAL[0].supported  # pymateria

PYMATERIA_UNAVAILABLE_MSG = "Binary resource formats require PyMateria which is not available."
PYMATERIA_UNSUPPORTED_MSG = "Binary resource formats require PyMateria which is not supported on this platform."
PYMATERIA_REQUIRED_MSG = ""

OFFLINE_MSG = (
    'Internet access is required to download the missing dependencies but it is currently disabled in "System" '
    'preferences. Clicking "Install" will override this preference and proceed with the installation.'
)


_minimal_classes = []

_installation: DependenciesInstallation | None = None
_installation_options: set[str] = set()
_error = ""
_error_report = ""


def _start_installation(optional_dependencies_to_install: set[str]):
    global _installation, _installation_options, _error
    if _installation:
        return

    _error = ""
    _installation_options = optional_dependencies_to_install
    try:
        _installation = DependenciesInstallation(optional_dependencies_to_install)
    except Exception as e:
        _fail_installation(e)
        return

    bpy.app.timers.register(_update_installation, persistent=True)
    _redraw_installation()


def _update_installation() -> float | None:
    """Timer that follows the download, then installs what was downloaded."""
    global _installation, _needs_restart
    if not _installation:
        return None

    log = ""
    try:
        if not _installation.download.update():
            _redraw_installation()
            return 0.1

        log = _installation.download.log()
        state = dependencies_available_state()
        should_restart = any(
            (not dep.safe_to_reload and state[dep.name] == DependencyState.INSTALLED_OUTDATED)
            for dep in DEPENDENCIES_OPTIONAL
        )
        _installation.finish()
    except Exception as e:
        _installation = None
        _fail_installation(e, log)
        return None

    _installation = None
    _needs_restart = should_restart
    _redraw_installation()
    if _needs_restart:
        print("Successfully installed dependencies. Please, restart Blender.")
    else:
        print("Successfully installed dependencies. Reloading add-ons...")
        bpy.ops.script.reload()
    return None


def _fail_installation(error: Exception, log: str = ""):
    global _error, _error_report
    if isinstance(error, installer.InstallError):
        _error = str(error)
    else:
        _error = f"Could not install the dependencies: {error}"
        log += "\n" + "".join(traceback.format_exception(error))
    _error_report = build_error_report(f"{_error}\n\n{log}")
    print(_error_report)
    _redraw_installation()
    bpy.ops.sollumz.install_dependencies_failed("INVOKE_DEFAULT")


def _cancel_installation():
    global _installation
    if _installation:
        _installation.download.cancel()
        _installation = None
        _redraw_installation()


def _redraw_installation():
    for window in bpy.context.window_manager.windows:
        # The panel may be hidden, so the progress is in the status bar too.
        window.workspace.status_text_set(_draw_installation_status_bar if _installation else None)
        for area in window.screen.areas:
            if area.type in {"VIEW_3D", "PREFERENCES"}:
                area.tag_redraw()


def _draw_installation_status_bar(header, context):
    row = header.layout.row()
    row.label(text="Sollumz")
    subrow = row.row()
    subrow.ui_units_x = 12
    _draw_installation_progress(subrow)


def _draw_installation_progress(layout: UILayout):
    if not _installation:
        return
    download = _installation.download
    row = layout.row(align=True)
    row.progress(factor=download.factor, text=f"Downloading {download.label}" if download.label else "Starting")
    row.operator("sollumz.install_dependencies_cancel", text="", icon="X")


def register_minimal():
    """When missing required dependencies, only this will be registered instead of the whole add-on."""

    if has_required_dependencies():
        return

    # Defines these classes here as in regular usage these won't be used at all, more hidden this way.
    class SOLLUMZ_OT_install_dependencies(Operator):
        bl_idname = "sollumz.install_dependencies"
        bl_label = "Sollumz: Install Dependencies?"
        bl_description = "Install dependencies"

        optional_dependencies: BoolVectorProperty(
            size=len(DEPENDENCIES_OPTIONAL), default=(True,) * len(DEPENDENCIES_OPTIONAL)
        )

        def execute(self, context):
            optional_dependencies_to_install = {
                DEPENDENCIES_OPTIONAL[i].name for i, enabled in enumerate(self.optional_dependencies) if enabled
            }
            _start_installation(optional_dependencies_to_install)
            return {"FINISHED"}

        def invoke(self, context: bpy.types.Context, event):
            if bpy.app.version >= (4, 1, 0):
                return context.window_manager.invoke_props_dialog(
                    self,
                    width=450,
                    title="Sollumz: Install Dependencies?",
                    confirm_text="Install",
                )
            else:
                return context.window_manager.invoke_props_dialog(self, width=450)

        def draw(self, context):
            layout = self.layout
            main_col = layout.column()

            _draw_wrapped_text(
                context,
                main_col,
                "These dependencies are needed for Sollumz to work correctly.",
                width=550,
                width_percent=1.0,
                dim=False,
            )

            state = dependencies_available_state()

            def _is_outdated(dep: Dependency) -> bool:
                return state.get(dep.name, DependencyState.UNINSTALLED) == DependencyState.INSTALLED_OUTDATED

            col = main_col.column()
            col.label(text="Required:")
            for dep in DEPENDENCIES_REQUIRED:
                label = f"{dep.ui_label}  {dep.version}"
                if _is_outdated(dep) and (installed_version := get_module_version(dep.name)):
                    label += f"  (installed {installed_version})"

                col.label(text=label, icon="DOT")
                _draw_wrapped_text(
                    context,
                    col,
                    dep.description,
                    width=400,
                    width_percent=1.0,
                    dim=False,
                    icon="BLANK1",
                    char_pixels=6,
                )

            col = main_col.column()
            col.label(text="Optional:")
            for i, dep in enumerate(DEPENDENCIES_OPTIONAL):
                label = f"   {dep.ui_label}  {dep.version}"
                if _is_outdated(dep) and (installed_version := get_module_version(dep.name)):
                    label += f"  (installed {installed_version})"

                row = col.row()
                row.alignment = "LEFT"
                subrow = row.row()
                subrow.alignment = "LEFT"
                subrow.enabled = dep.supported
                subrow.prop(self, "optional_dependencies", index=i, text=label)
                subrow = row.row()
                subrow.alignment = "LEFT"
                subrow.emboss = "PULLDOWN_MENU"
                subrow.operator("wm.url_open", text="License", icon="URL").url = dep.license_url

                if not dep.supported:
                    _draw_wrapped_text(
                        context,
                        col,
                        f"{dep.ui_label} is not supported on this platform.",
                        width=400,
                        width_percent=1.0,
                        dim=False,
                        icon="ERROR",
                        char_pixels=6,
                    )

                _draw_wrapped_text(
                    context,
                    col,
                    dep.description,
                    width=400,
                    width_percent=1.0,
                    dim=False,
                    icon="BLANK1",
                    char_pixels=6,
                )

            if not has_online_access():
                main_col.separator()
                main_col.separator()
                main_col.separator()
                _draw_wrapped_text(
                    context, main_col, OFFLINE_MSG, width=450, width_percent=1.0, dim=False, icon="ERROR", char_pixels=6
                )

    class SOLLUMZ_OT_install_dependencies_cancel(Operator):
        bl_idname = "sollumz.install_dependencies_cancel"
        bl_label = "Cancel"
        bl_description = "Stop downloading the dependencies"

        def execute(self, context):
            _cancel_installation()
            return {"FINISHED"}

    class SOLLUMZ_OT_install_dependencies_failed(Operator):
        bl_idname = "sollumz.install_dependencies_failed"
        bl_label = "Sollumz: Failed to Install Dependencies"
        bl_description = "Try to install the dependencies again"

        def execute(self, context):
            _start_installation(_installation_options)
            return {"FINISHED"}

        def invoke(self, context, event):
            if bpy.app.version >= (4, 1, 0):
                return context.window_manager.invoke_props_dialog(
                    self, width=450, title=self.bl_label, confirm_text="Try Again"
                )
            else:
                return context.window_manager.invoke_props_dialog(self, width=450)

        def draw(self, context):
            col = self.layout.column()
            _draw_wrapped_text(context, col, _error, width=450, width_percent=1.0, dim=False, icon="ERROR")
            col.separator()
            _draw_wrapped_text(
                context,
                col,
                "If this keeps happening, copy the report and include it when asking for help.",
                width=450,
                width_percent=1.0,
                dim=False,
            )
            col.separator()
            col.operator(SOLLUMZ_OT_install_dependencies_copy_report.bl_idname, icon="COPYDOWN")

    class SOLLUMZ_OT_install_dependencies_copy_report(Operator):
        bl_idname = "sollumz.install_dependencies_copy_report"
        bl_label = "Copy Report"
        bl_description = "Copy the details of the error to the clipboard"

        def execute(self, context):
            context.window_manager.clipboard = _error_report
            self.report({"INFO"}, "Report copied to the clipboard.")
            return {"FINISHED"}

    class SOLLUMZ_PT_deps_minimal(Panel):
        bl_label = "Missing Dependencies"
        bl_idname = "SOLLUMZ_PT_deps_minimal"
        bl_category = "Sollumz Tools"
        bl_space_type = "VIEW_3D"
        bl_region_type = "UI"
        bl_options = set()
        bl_order = 0

        def draw_header(self, context):
            self.layout.label(text="", icon="ERROR")

        def draw(self, context):
            layout = self.layout
            if _needs_restart:
                layout.label(text="Dependencies upgraded. Restart Blender.")
            elif _installation:
                _draw_installation_progress(layout)
            else:
                layout.operator(SOLLUMZ_OT_install_dependencies.bl_idname, text="Install Dependencies")
                if _error:
                    layout.operator(SOLLUMZ_OT_install_dependencies_copy_report.bl_idname, icon="COPYDOWN")

    class SollumzDepsMinimalAddonPreferences(AddonPreferences):
        bl_idname = __package__.rpartition(".")[0]

        def draw(self, context):
            layout = self.layout

            # Based on CenterAlignMixIn from Blender's scripts/startup/bl_ui/space_userpref.py
            width = context.region.width
            ui_scale = context.preferences.system.ui_scale
            # No horizontal margin if region is rather small.
            is_wide = width > (550 * ui_scale)

            layout.use_property_split = True
            layout.use_property_decorate = False  # No animation.

            row = layout.row()
            if is_wide:
                row.label()  # Needed so col below is centered.

            col = row.column()
            col.ui_units_x = 95

            self._draw_install_dependencies(context, layout)

            if is_wide:
                row.label()  # Needed so col above is centered.

        def _draw_install_dependencies(self, context, layout: UILayout):
            row = layout.row()
            if _needs_restart:
                row.label(text="Dependencies upgraded. Restart Blender.")
            elif _installation:
                _draw_installation_progress(row)
            else:
                row.label(text="Missing dependencies", icon="ERROR")
                row.operator(SOLLUMZ_OT_install_dependencies.bl_idname, text="Install")

    def _draw_wrapped_text(
        context,
        layout: UILayout,
        text: str,
        width_percent: float = 0.99,
        dim: bool = True,
        width: int | None = None,
        icon: str | None = None,
        char_pixels: int = 7,
    ):
        chars = int((width or context.region.width) * width_percent / char_pixels)
        col = layout.column()
        col.active = False if dim else True
        col.scale_y = 0.65
        has_icon = bool(icon)
        icon = icon or "NONE"
        for text_line in text.splitlines():
            first_indent = len(text_line) - len(text_line.lstrip(" "))
            wrapper = textwrap.TextWrapper(width=chars, subsequent_indent=" " * first_indent)
            for wrapped_text_line in wrapper.wrap(text=text_line):
                col.label(text=wrapped_text_line, icon=icon)
                if has_icon:
                    icon = "BLANK1"

    _minimal_classes.extend(
        [
            SollumzDepsMinimalAddonPreferences,
            SOLLUMZ_OT_install_dependencies,
            SOLLUMZ_OT_install_dependencies_cancel,
            SOLLUMZ_OT_install_dependencies_failed,
            SOLLUMZ_OT_install_dependencies_copy_report,
            SOLLUMZ_PT_deps_minimal,
        ]
    )

    for cls in _minimal_classes:
        bpy.utils.register_class(cls)


def unregister_minimal():
    _cancel_installation()
    for cls in reversed(_minimal_classes):
        bpy.utils.unregister_class(cls)
