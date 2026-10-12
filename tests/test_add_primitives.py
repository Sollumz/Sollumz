import sys
import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path

import bpy
import pytest

from .. import known_paths
from .. import sollumz_preferences as prefs_mod
from ..dependencies import IS_SZIO_NATIVE_AVAILABLE
from ..shared.presets import store
from ..shared.texture_compressor import BACKENDS
from ..sollumz_properties import SollumType
from ..ydr.operators.add_primitives import MESH_PRIMITIVES
from .shared import assert_logs_no_warnings_or_errors, make_bc1_dds


@pytest.fixture(autouse=True)
def fake_texture_compressor(tmp_path, monkeypatch):
    """Enables the texture compressor with a fake NVTT backend that writes a valid DDS, so the
    embedded UV grid image of new primitives is converted on export without nvtt_export.exe.
    Preferences and presets are isolated, and restored afterwards."""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    store.clear_all_caches()
    monkeypatch.setattr(known_paths, "config_directory_path", lambda: str(config_dir))
    monkeypatch.setattr(prefs_mod, "prefs_file_path", lambda: str(tmp_path / "sollumz_prefs.ini"))

    dds = make_bc1_dds(512, 512, 1)
    jobs = []

    def _run(_executable, batch):
        for job in batch:
            jobs.append(job)
            job.output.write_bytes(dds)

    monkeypatch.setitem(BACKENDS, "NVTT", replace(BACKENDS["NVTT"], run=_run))

    prefs = prefs_mod.get_addon_preferences()
    snapshot = prefs_mod._get_bpy_struct_as_dict(prefs)
    try:
        prefs.texture_compressor.compressor = "NVTT"
        prefs.texture_compressor.nvtt_executable_path = sys.executable  # any existing file
        yield jobs
    finally:
        prefs_mod._update_bpy_struct_from_dict(prefs, snapshot, eval_strings=True)
        store.clear_all_caches()


def _add_primitive(kind: str, key: str, **setup_options) -> bpy.types.Object:
    bpy.ops.wm.read_homefile(use_empty=True)
    add_op = getattr(bpy.ops.sollumz, f"primitive_add_{kind}_{key}")
    setup_op_name = f"SOLLUMZ_OT_setup_{kind}_from_mesh"
    assert add_op(**{setup_op_name: setup_options}) == {"FINISHED"}
    return bpy.context.active_object


def _export(obj: bpy.types.Object, directory: Path) -> Path:
    """Exports `obj` and returns the path of the gen8 CWXML file."""
    from .test_import_export import DEFAULT_EXPORT_SETTINGS

    bpy.ops.object.select_all(action="DESELECT")
    obj.select_set(True)

    target_formats = {"CWXML", "NATIVE"} if IS_SZIO_NATIVE_AVAILABLE else {"CWXML"}
    result = bpy.ops.sollumz.export_assets(
        directory=str(directory.absolute()),
        direct_export=True,
        use_custom_settings=True,
        **DEFAULT_EXPORT_SETTINGS | {"target_formats": target_formats},
    )
    assert result == {"FINISHED"}

    ext = ".yft" if obj.sollum_type == SollumType.FRAGMENT else ".ydr"
    for gen in ("gen8", "gen9"):
        assert (directory / gen / f"{obj.name}{ext}.xml").is_file()
        if IS_SZIO_NATIVE_AVAILABLE:
            assert (directory / gen / f"{obj.name}{ext}").is_file()
    return directory / "gen8" / f"{obj.name}{ext}.xml"


@pytest.mark.parametrize("collision", (False, True))
@pytest.mark.parametrize("armature", (False, True))
@pytest.mark.parametrize("key", [p.key for p in MESH_PRIMITIVES])
@assert_logs_no_warnings_or_errors
def test_add_drawable_primitive_exports(key: str, armature: bool, collision: bool, tmp_path: Path):
    drawable_obj = _add_primitive("drawable", key, armature=armature, add_collision=collision)
    assert drawable_obj.sollum_type == SollumType.DRAWABLE
    assert drawable_obj.name == drawable_obj.name.lower()

    model_objs = [o for o in drawable_obj.children_recursive if o.sollum_type == SollumType.DRAWABLE_MODEL]
    assert model_objs
    for model_obj in model_objs:
        mat = model_obj.data.materials[0]
        image_node = mat.node_tree.nodes["DiffuseSampler"]
        assert image_node.image is not None
        assert image_node.texture_properties.embedded

    root = ET.parse(_export(drawable_obj, tmp_path)).getroot()

    models = root.find("DrawableModelsHigh")
    assert models is not None and len(models) == 1
    geometries = models[0].find("Geometries")
    assert len(geometries) > 0
    assert all(g.find("IndexBuffer/Data").text.strip() for g in geometries)

    skeleton = root.find("Skeleton")
    if armature:
        expected_bones = ["root", "ear_l", "ear_r"] if key == "monkey" else ["root"]
        assert [b.find("Name").text for b in skeleton.find("Bones")] == expected_bones
    else:
        assert skeleton is None

    bounds = root.find("Bounds")
    if collision:
        assert bounds.get("type") == "Composite"
        expected_bound = {"uv_sphere": "Sphere", "ico_sphere": "Sphere", "cylinder": "Cylinder"}.get(key, "Box")
        assert [c.get("type") for c in bounds.find("Children")] == [expected_bound]
    else:
        assert bounds is None


@pytest.mark.parametrize("key", [p.key for p in MESH_PRIMITIVES])
@assert_logs_no_warnings_or_errors
def test_add_fragment_primitive_exports(key: str, tmp_path: Path):
    frag_obj = _add_primitive("fragment", key)
    assert frag_obj.sollum_type == SollumType.FRAGMENT
    assert frag_obj.name == frag_obj.name.lower()

    model_objs = [o for o in frag_obj.children_recursive if o.sollum_type == SollumType.DRAWABLE_MODEL]
    assert model_objs
    for model_obj in model_objs:
        mat = model_obj.data.materials[0]
        image_node = mat.node_tree.nodes["DiffuseSampler"]
        assert image_node.image is not None
        assert image_node.texture_properties.embedded

    root = ET.parse(_export(frag_obj, tmp_path)).getroot()

    lod = root.find("Physics").find("LOD1")
    num_parts = 3 if key == "monkey" else 1
    assert len(lod.find("Groups")) == num_parts
    assert len(lod.find("Children")) == num_parts
    assert all(float(c.find("PristineMass").get("value")) > 0.0 for c in lod.find("Children"))
    assert len(lod.find("Archetype").find("Bounds").find("Children")) == num_parts

    drawable = root.find("Drawable")
    assert len(drawable.find("DrawableModelsHigh")) == num_parts
    assert [b.find("Name").text for b in drawable.find("Skeleton").find("Bones")][0] == "root"
