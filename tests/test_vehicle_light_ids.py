import bmesh
import bpy
import numpy as np
import pytest

from ..sollumz_properties import LODLevel, SollumType, VehicleLightID
from ..tools.blenderhelper import add_child_of_bone_constraint, create_blender_object, create_empty_object
from ..yft.operators.light_ids import vehicle_light_id_from_bone_name
from ..ydr.gta5.shader_materials import VEHICLE_PREVIEW_NODE_LIGHT_EMISSIVE_TOGGLE, create_shader


@pytest.mark.parametrize(
    "bone_name, expected_id",
    (
        ("headlight_l", 1),
        ("taillight_r", 4),
        ("brakelight_m", 11),
        ("extralight_4", 17),
        ("extra_5", 18),
        ("extra_9", 18),
        ("HEADLIGHT_R", 2),
        ("chassis", 0),
        ("extra_1", 0),
        (None, 0),
    ),
)
def test_vehicle_light_id_from_bone_name(bone_name, expected_id):
    assert vehicle_light_id_from_bone_name(bone_name) == expected_id
    # Also selectable in the manual tools and previewed in new materials
    assert VehicleLightID(str(expected_id))
    mat = create_shader("vehicle_lightsemissive.sps")
    assert VEHICLE_PREVIEW_NODE_LIGHT_EMISSIVE_TOGGLE[expected_id] in mat.node_tree.nodes


@pytest.fixture()
def empty_scene(context):
    bpy.ops.wm.read_homefile()
    for obj in list(bpy.data.objects):
        bpy.data.objects.remove(obj)
    return context.scene


def _add_fragment(context, bone_names: list[str]) -> tuple[bpy.types.Object, bpy.types.Object]:
    """Fragment (armature) with the given bones, the first one is the root, and a Drawable under it."""
    frag_obj = create_blender_object(SollumType.FRAGMENT, object_data=bpy.data.armatures.new("skel"))
    context.view_layer.objects.active = frag_obj
    bpy.ops.object.mode_set(mode="EDIT")
    root = None
    for name in bone_names:
        bone = frag_obj.data.edit_bones.new(name)
        bone.tail = (0.0, 0.1, 0.0)
        bone.parent = root
        root = root or bone
    bpy.ops.object.mode_set(mode="OBJECT")

    drawable_obj = create_empty_object(SollumType.DRAWABLE)
    drawable_obj.parent = frag_obj
    return frag_obj, drawable_obj


def _add_model(drawable_obj: bpy.types.Object, shaders: list[str]) -> bpy.types.Object:
    """Drawable Model with one separate quad per shader, quad ``i`` uses material ``i``."""
    mesh = bpy.data.meshes.new("model")
    verts = [(x + i * 2, y, 0.0) for i in range(len(shaders)) for x, y in ((0, 0), (1, 0), (1, 1), (0, 1))]
    faces = [tuple(range(i * 4, i * 4 + 4)) for i in range(len(shaders))]
    mesh.from_pydata(verts, [], faces)
    for shader in shaders:
        mesh.materials.append(create_shader(shader))
    mesh.polygons.foreach_set("material_index", np.arange(len(shaders), dtype=np.int32))

    obj = create_blender_object(SollumType.DRAWABLE_MODEL, object_data=mesh)
    obj.parent = drawable_obj
    return obj


def _add_colour0(mesh: bpy.types.Mesh, alpha: int, name: str = "Color 1"):
    attr = mesh.attributes.new(name, "BYTE_COLOR", "CORNER")
    colors = np.ones((len(attr.data), 4), dtype=np.float32)
    colors[:, 3] = alpha / 255
    attr.data.foreach_set("color_srgb", colors.ravel())


def _face_alphas(mesh: bpy.types.Mesh, name: str = "Color 1") -> list[int]:
    """Alpha byte of each quad (all its corners must agree)."""
    attr = mesh.attributes[name]
    colors = np.empty((len(attr.data), 4), dtype=np.float32)
    attr.data.foreach_get("color_srgb", colors.ravel())
    alphas = np.round(colors[:, 3] * 255).astype(np.int32).reshape(-1, 4)
    assert (alphas == alphas[:, :1]).all()
    return alphas[:, 0].tolist()


def _select_only(context, *objs):
    bpy.ops.object.select_all(action="DESELECT")
    for obj in objs:
        obj.select_set(True)
    context.view_layer.objects.active = objs[0]


def test_ops_light_ids_from_bones_skinned(context, empty_scene):
    frag_obj, drawable_obj = _add_fragment(context, ["chassis", "headlight_l", "extra_6", "door_dside_f"])
    obj = _add_model(drawable_obj, [
        "vehicle_lightsemissive.sps",
        "vehicle_dash_emissive.sps",
        "vehicle_lightsemissive.sps",
        "vehicle_lightsemissive.sps",
        "vehicle_paint1.sps",
    ])
    _add_colour0(obj.data, 200)
    groups = {name: obj.vertex_groups.new(name=name) for name in ("headlight_l", "extra_6", "door_dside_f", "unknown")}
    groups["headlight_l"].add([0, 1, 2, 3], 1.0, "REPLACE")
    # Highest weight wins
    groups["extra_6"].add([4, 5, 6, 7], 0.7, "REPLACE")
    groups["headlight_l"].add([4, 5, 6, 7], 0.3, "REPLACE")
    groups["door_dside_f"].add([8, 9, 10, 11], 1.0, "REPLACE")
    # Not a bone, exported weighted to the root bone
    groups["unknown"].add([12, 13, 14, 15], 1.0, "REPLACE")
    # Not a light shader, left unchanged
    groups["headlight_l"].add([16, 17, 18, 19], 1.0, "REPLACE")

    # A lower LOD with other vertex groups. Their names are stored in the mesh, so only obj.vertex_groups of the
    # active LOD lists them
    lods = obj.sz_lods
    lods.get_lod(LODLevel.HIGH).mesh = obj.data
    low_mesh = obj.data.copy()
    lods.get_lod(LODLevel.LOW).mesh = low_mesh
    lods.active_lod_level = LODLevel.LOW
    obj.vertex_groups.clear()
    obj.vertex_groups.new(name="extra_6").add(list(range(len(low_mesh.vertices))), 1.0, "REPLACE")
    lods.active_lod_level = LODLevel.HIGH

    _select_only(context, frag_obj)
    assert bpy.ops.sollumz.light_ids_from_bones() == {"FINISHED"}

    assert _face_alphas(lods.get_lod(LODLevel.HIGH).mesh) == [1, 18, 200, 200, 200]
    assert _face_alphas(low_mesh) == [18, 18, 18, 18, 200]
    assert lods.active_lod_level == LODLevel.HIGH


def test_ops_light_ids_from_bones_keep_unmatched(context, empty_scene):
    _, drawable_obj = _add_fragment(context, ["chassis", "taillight_r"])
    light_obj = _add_model(drawable_obj, ["vehicle_lightsemissive.sps", "vehicle_paint1.sps"])
    light_obj.vertex_groups.new(name="taillight_r").add(list(range(8)), 1.0, "REPLACE")
    chassis_obj = _add_model(drawable_obj, ["vehicle_lightsemissive.sps"])
    chassis_obj.vertex_groups.new(name="chassis").add(list(range(4)), 1.0, "REPLACE")
    _add_colour0(chassis_obj.data, 15)

    _select_only(context, light_obj, chassis_obj)
    assert bpy.ops.sollumz.light_ids_from_bones(keep_unmatched=True) == {"FINISHED"}

    # Created with the default white for the faces not using a light shader
    assert _face_alphas(light_obj.data) == [4, 255]
    assert _face_alphas(chassis_obj.data) == [15]

    assert bpy.ops.sollumz.light_ids_from_bones(keep_unmatched=False) == {"FINISHED"}
    assert _face_alphas(light_obj.data) == [4, 255]
    assert _face_alphas(chassis_obj.data) == [0]


def test_ops_light_ids_from_bones_skips_not_skinned(context, empty_scene):
    frag_obj, drawable_obj = _add_fragment(context, ["chassis", "taillight_r"])
    # Like the vehicle mod parts, rigid with light IDs set by hand
    mod_obj = _add_model(drawable_obj, ["vehicle_lightsemissive.sps"])
    _add_colour0(mod_obj.data, 15)
    # Not skinned either, even if attached to a light bone
    child_of_obj = _add_model(drawable_obj, ["vehicle_lightsemissive.sps"])
    add_child_of_bone_constraint(child_of_obj, frag_obj, "taillight_r")

    _select_only(context, frag_obj)
    assert bpy.ops.sollumz.light_ids_from_bones() == {"CANCELLED"}
    assert _face_alphas(mod_obj.data) == [15]
    assert "Color 1" not in child_of_obj.data.attributes

    # The skinned models are still processed
    skinned_obj = _add_model(drawable_obj, ["vehicle_lightsemissive.sps"])
    skinned_obj.vertex_groups.new(name="taillight_r").add(list(range(4)), 1.0, "REPLACE")
    assert bpy.ops.sollumz.light_ids_from_bones() == {"FINISHED"}
    assert _face_alphas(skinned_obj.data) == [4]
    assert _face_alphas(mod_obj.data) == [15]
    assert "Color 1" not in child_of_obj.data.attributes


def test_ops_set_and_select_light_id_use_colour0(context, empty_scene):
    _, drawable_obj = _add_fragment(context, ["chassis"])
    obj = _add_model(drawable_obj, ["vehicle_lightsemissive.sps", "vehicle_lightsemissive.sps"])
    # A different colour attribute first, the light ID is still Color 1
    _add_colour0(obj.data, 50, name="Other")
    _add_colour0(obj.data, 0)

    _select_only(context, obj)
    bpy.ops.object.mode_set(mode="EDIT")
    context.scene.tool_settings.mesh_select_mode = (False, False, True)
    # Select only the second quad
    bm = bmesh.from_edit_mesh(obj.data)
    for face in bm.faces:
        face.select_set(face.index == 1)
    bmesh.update_edit_mesh(obj.data)
    context.scene.set_vehicle_light_id = "9"
    assert bpy.ops.sollumz.setlightid() == {"FINISHED"}
    assert context.scene.selected_vehicle_light_id == 9

    bpy.ops.mesh.select_all(action="DESELECT")
    context.scene.select_vehicle_light_id = "9"
    assert bpy.ops.sollumz.selectlightid() == {"FINISHED"}
    bpy.ops.object.mode_set(mode="OBJECT")

    assert _face_alphas(obj.data) == [0, 9]
    assert _face_alphas(obj.data, name="Other") == [50, 50]
    assert [p.select for p in obj.data.polygons] == [False, True]
