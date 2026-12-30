from types import SimpleNamespace

import bpy
import pytest
import numpy as np
from numpy.testing import assert_array_equal, assert_allclose
from ..ydr.cloth_diagnostics import cloth_enter_export_context
from ..ydr.gta5.shader_materials import create_shader
from ..ydr.vertex_buffer_builder import (
    VBBuilderDomain,
    VertexBufferBuilder,
    dedupe_and_get_indices,
    try_get_bone_by_vgroup,
)
from szio.gta5 import STANDARD_VERTEX_ATTR_DTYPES
from .shared import log_capture


def test_dedupe_repeated():
    struct_dtype = [STANDARD_VERTEX_ATTR_DTYPES["Position"], STANDARD_VERTEX_ATTR_DTYPES["Normal"]]
    input_vertex_arr = np.empty(3, dtype=struct_dtype)
    input_vertex_arr["Position"] = [
        [1, 0.5, 0.25],
        [1, 0.5, 0.25],
        [1, 0.5, 0.25],
    ]
    input_vertex_arr["Normal"] = [
        [1, 0, 0],
        [1, 0, 0],
        [1, 0, 0],
    ]

    vertex_arr, ind_arr = dedupe_and_get_indices(input_vertex_arr)

    assert len(vertex_arr) == 1
    assert len(ind_arr) == 3
    assert_array_equal(vertex_arr[ind_arr], input_vertex_arr)


def test_dedupe_different_and_repeated():
    struct_dtype = [STANDARD_VERTEX_ATTR_DTYPES["Position"], STANDARD_VERTEX_ATTR_DTYPES["Normal"]]
    input_vertex_arr = np.empty(6, dtype=struct_dtype)
    input_vertex_arr["Position"] = [
        [1, 0, 2.5],
        [0, 1, 0],
        [0, 0, 1],
        [1, 0, 2.25],
        [1, 0, 2.5],  # repeated
        [0, 0, 1],   # repeated
    ]
    input_vertex_arr["Normal"] = [
        [1, 0, 0],
        [0, 1, 0],
        [0, 0, 1],
        [1, 0, 0],
        [1, 0, 0],
        [0, 0, 1],
    ]

    vertex_arr, ind_arr = dedupe_and_get_indices(input_vertex_arr)

    assert len(vertex_arr) == 4
    assert len(ind_arr) == 6
    assert_array_equal(vertex_arr[ind_arr], input_vertex_arr)


def test_dedupe_same_integer_different_decimals():
    struct_dtype = [STANDARD_VERTEX_ATTR_DTYPES["Position"]]
    input_vertex_arr = np.empty(3, dtype=struct_dtype)
    input_vertex_arr["Position"] = [
        [1.0, 0, 2.5],
        [1.5, 0, 2.25],
        [1.75, 0, 2.0],
    ]

    vertex_arr, ind_arr = dedupe_and_get_indices(input_vertex_arr)

    assert len(vertex_arr) == 3
    assert len(ind_arr) == 3
    assert_array_equal(vertex_arr[ind_arr], input_vertex_arr)


def test_dedupe_repeated_but_with_rounding_errors():
    # From a real case, Blender calculated these normals and Sollumz wasn't deduplicating them on export
    # Technically different, but the difference is just rounding errors.
    # It was breaking cloth mesh export.
    struct_dtype = [STANDARD_VERTEX_ATTR_DTYPES["Normal"]]
    input_vertex_arr = np.empty(9, dtype=struct_dtype)
    input_vertex_arr["Normal"] = [
        [-1.0, -0.000000087422769468048500129953, -0.000000043711327890605389256962],
        [-1.0, -0.000000087422769468048500129953, -0.000000043711526842571402085014],
        [-1.0, -0.000000087422776573475857730955, -0.000000043711427366588395670988],
        [-1.0, -0.000000087422776573475857730955, -0.000000043711526842571402085014],
        [-1.0, -0.000000087422790784330572932959, -0.000000043711327890605389256962],
        [-1.0, -0.000000087422790784330572932959, -0.000000043711427366588395670988],

        [1.0, 0.0, 0.0],
        [0.9999999, 0.0, 0.0],
        [1.0, 0.0, -0.0000001],
    ]

    vertex_arr, ind_arr = dedupe_and_get_indices(input_vertex_arr)

    assert len(vertex_arr) == 2
    assert len(ind_arr) == 9
    assert_allclose(vertex_arr[ind_arr]["Normal"], input_vertex_arr["Normal"], atol=1e-6)


@pytest.fixture()
def armature_object(context):
    armature = bpy.data.armatures.new("cloth_test_skel")
    obj = bpy.data.objects.new("cloth_test_skel", armature)
    context.collection.objects.link(obj)
    prev_active_obj = context.view_layer.objects.active
    context.view_layer.objects.active = obj
    bpy.ops.object.mode_set(mode="EDIT")
    for i, name in enumerate(("ROOT", "SPINE")):
        bone = armature.edit_bones.new(name)
        bone.head = (0.0, 0.0, i)
        bone.tail = (0.0, 0.0, i + 1.0)
    bpy.ops.object.mode_set(mode="OBJECT")
    context.view_layer.objects.active = prev_active_obj

    yield obj

    bpy.data.armatures.remove(armature)


def _build_vertex_buffer(obj, armature_obj, char_cloth=None):
    return VertexBufferBuilder(
        obj.data,
        try_get_bone_by_vgroup(obj, armature_obj),
        VBBuilderDomain.VERTEX,
        list(obj.data.materials),
        char_cloth,
    ).build()


def test_cloth_vertex_group_ignored_without_character_cloth(plane_object, armature_object):
    plane_object.vertex_groups.new(name="SPINE").add([0, 1, 2, 3], 1.0, "REPLACE")
    expected = _build_vertex_buffer(plane_object, armature_object)

    # Leftover vertex group, the vertices must keep their bone weights
    plane_object.vertex_groups.new(name="CLOTH").add([0, 1], 1.0, "REPLACE")
    with log_capture() as logs:
        vertex_arr = _build_vertex_buffer(plane_object, armature_object)

    logs.assert_no_errors()
    logs.assert_warning(match="2 vertices weighted to CLOTH vertex group .* will be ignored")
    assert_array_equal(vertex_arr["BlendWeights"], expected["BlendWeights"])
    assert_array_equal(vertex_arr["BlendIndices"], expected["BlendIndices"])


def test_cloth_binding_error_names_cloth_vertex_group(plane_object, armature_object):
    plane_object.data.materials.append(create_shader("ped_cloth.sps"))
    plane_object.vertex_groups.new(name="SPINE").add([0, 1, 2, 3], 1.0, "REPLACE")
    plane_object.vertex_groups.new(name="CLOTH").add([0, 1, 2], 1.0, "REPLACE")
    # Cloth mesh too far away from the plane to bind any of the vertices
    char_cloth = SimpleNamespace(
        controller=SimpleNamespace(
            vertices=[(-1.0, -1.0, 5.0), (1.0, -1.0, 5.0), (1.0, 1.0, 5.0), (-1.0, 1.0, 5.0)],
            indices=[0, 1, 2, 0, 2, 3],
        )
    )

    with (
        log_capture() as logs,
        cloth_enter_export_context(armature_object) as cloth_context,
        cloth_context.enter_drawable_context(armature_object) as diagnostics,
    ):
        diagnostics.cloth_obj_name = "my_cloth"
        _build_vertex_buffer(plane_object, armature_object, char_cloth)

    assert len(diagnostics.mesh_binding_errors) == 3
    assert len(logs.errors) == 1
    assert f"Failed to bind 3 vertices from mesh '{plane_object.data.name}' to cloth mesh 'my_cloth'" in logs.errors[0]
    assert "CLOTH vertex group" in logs.errors[0]
