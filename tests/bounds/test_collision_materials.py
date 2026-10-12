import bpy
import pytest

from ...sollumz_properties import MaterialType
from ...ybn.collision_materials import collisionmats, create_collision_material_from_index

OLD_INDEX = 1  # CONCRETE
NEW_INDEX = 49  # HAY


def _diffuse_color(mat: bpy.types.Material) -> tuple[float, float, float]:
    node = next(n for n in mat.node_tree.nodes if isinstance(n, bpy.types.ShaderNodeBsdfDiffuse))
    return tuple(node.inputs["Color"].default_value[:3])


def _new_mesh_with_material(mat: bpy.types.Material) -> bpy.types.Object:
    mesh = bpy.data.meshes.new("collision_mesh")
    mesh.materials.append(mat)
    obj = bpy.data.objects.new("collision_obj", mesh)
    bpy.context.collection.objects.link(obj)
    return obj


def test_change_collision_material_in_place_keeps_properties():
    mat = create_collision_material_from_index(OLD_INDEX)
    props = mat.collision_properties
    props.procedural_id = 3
    props.room_id = 5
    props.ped_density = 2
    props.material_color_index = 7
    mat.collision_flags.stairs = True
    mat.collision_flags.no_decal = True
    obj = _new_mesh_with_material(mat)
    num_materials = len(bpy.data.materials)

    result = create_collision_material_from_index(NEW_INDEX, in_place_material=mat)

    assert result == mat
    assert len(bpy.data.materials) == num_materials
    assert obj.data.materials[0] == mat
    assert mat.sollum_type == MaterialType.COLLISION
    assert props.collision_index == NEW_INDEX
    assert (props.procedural_id, props.room_id, props.ped_density, props.material_color_index) == (3, 5, 2, 7)
    assert mat.collision_flags.stairs and mat.collision_flags.no_decal

    expected = tuple(c / 255 for c in collisionmats[NEW_INDEX].color)
    assert tuple(mat.diffuse_color[:3]) == pytest.approx(expected)
    assert _diffuse_color(mat) == pytest.approx(expected)


def test_change_collision_material_renames_default_name():
    mat = create_collision_material_from_index(OLD_INDEX)
    mat.name = f"{collisionmats[OLD_INDEX].name}.004"
    create_collision_material_from_index(NEW_INDEX, in_place_material=mat)
    assert mat.name.split(".")[0] == collisionmats[NEW_INDEX].name


def test_change_collision_material_keeps_custom_name():
    mat = create_collision_material_from_index(OLD_INDEX)
    mat.name = "my_floor"
    create_collision_material_from_index(NEW_INDEX, in_place_material=mat)
    assert mat.name == "my_floor"


def test_change_collision_material_operator():
    mat = create_collision_material_from_index(OLD_INDEX)
    obj = _new_mesh_with_material(mat)
    bpy.context.view_layer.objects.active = obj

    assert bpy.ops.sollumz.change_collision_material(material_index=NEW_INDEX) == {"FINISHED"}
    assert obj.active_material == mat
    assert mat.collision_properties.collision_index == NEW_INDEX


def test_change_collision_material_operator_polls_collision_material_only():
    mesh = bpy.data.meshes.new("shader_mesh")
    mesh.materials.append(bpy.data.materials.new("not_collision"))
    obj = bpy.data.objects.new("shader_obj", mesh)
    bpy.context.collection.objects.link(obj)
    bpy.context.view_layer.objects.active = obj

    assert not bpy.ops.sollumz.change_collision_material.poll()
