import pytest
import bpy
import itertools
import random
from .test_fixtures import BLENDER_LANGUAGES, SOLLUMZ_SHADERS, SOLLUMZ_COLLISION_MATERIALS
from szio.gta5.shader import ShaderManager
from ..ydr.gta5.shader_materials import create_shader, _specular_params
from ..ydr.operators.materials import MaterialConversionError, MaterialConverter
from ..ybn.collision_materials import create_collision_material_from_index
from ..ynv.ynvimport import get_material as ynv_get_material
from ..ymap_next.ymapimport import _get_occluder_material
from ..sollumz_properties import MaterialType, SollumType
from ..tools.blenderhelper import find_bsdf_and_material_output, material_from_image


@pytest.fixture(scope="class", params=BLENDER_LANGUAGES)
def use_every_language(request):
    for mat in bpy.data.materials:
        bpy.data.materials.remove(mat)

    bpy.context.preferences.view.language = request.param
    # need to read it after changing otherwise Blender crashes (Windows fatal exception: access violation) wtf??
    _ = bpy.context.preferences.view.language
    return request.param


class TestAllLanguages:
    @pytest.mark.parametrize("shader", SOLLUMZ_SHADERS)
    def test_create_shader(self, shader, use_every_language):
        mat = create_shader(shader)
        assert mat is not None

    @pytest.mark.parametrize("material_index", list(range(len(SOLLUMZ_COLLISION_MATERIALS))))
    def test_create_collision_material(self, material_index, use_every_language):
        mat = create_collision_material_from_index(material_index)
        assert mat is not None

    def test_create_navmesh_material(self, use_every_language):
        mat = ynv_get_material("0 204 0 255 161 107", {})
        assert mat is not None

    def test_create_occluder_material(self, use_every_language):
        mat = _get_occluder_material()
        assert mat is not None

    def test_material_from_image(self, use_every_language):
        img = bpy.data.images.new("Test", 16, 16)
        mat = material_from_image(img)
        assert mat is not None

    def test_find_bsdf_and_material_output(self, use_every_language):
        mat = bpy.data.materials.new("Test")
        if bpy.app.version < (5, 0, 0):
            mat.use_nodes = True
        bsdf, mo = find_bsdf_and_material_output(mat)
        assert bsdf is not None
        assert mo is not None


def static_sample(population, k, seed=0):
    """Random sample from a specific ``seed``."""
    random.seed(seed)
    return random.sample(list(population), k)


@pytest.mark.parametrize("src_shader,dst_shader",
                         # HACK: random sample because it takes too long to test all combinations
                         static_sample(itertools.product(SOLLUMZ_SHADERS, SOLLUMZ_SHADERS), 100, seed=12345))
def test_convert_shader_to_shader(src_shader, dst_shader, plane_object):
    src_mat = create_shader(src_shader)
    plane_object.data.materials.append(src_mat)
    mat = MaterialConverter(plane_object, src_mat).convert(dst_shader)
    assert mat is not None
    assert src_mat != mat
    assert plane_object.data.materials[0] == mat


def _material_linked_to_node(name, input_name, node_type):
    """Creates a non-Sollumz material with a node connected to an input of its Principled BSDF."""
    mat = bpy.data.materials.new(name)
    if bpy.app.version < (5, 0, 0):
        mat.use_nodes = True
    bsdf, _ = find_bsdf_and_material_output(mat)
    if node_type is not None:
        node = mat.node_tree.nodes.new(node_type)
        mat.node_tree.links.new(node.outputs[0], bsdf.inputs[input_name])
    return mat


def _select_only(obj):
    bpy.ops.object.mode_set(mode="OBJECT")
    bpy.ops.object.select_all(action="DESELECT")
    obj.select_set(True)


@pytest.mark.parametrize("operator", ["convertallmaterialstoselected", "autoconvertmaterials"])
def test_ops_convert_all_materials_skips_unsupported_materials(operator, plane_object):
    unsupported_mat = _material_linked_to_node("unsupported", "Base Color", "ShaderNodeTexNoise")
    supported_mat = _material_linked_to_node("supported", "Base Color", "ShaderNodeTexImage")
    plane_object.data.materials.append(unsupported_mat)
    plane_object.data.materials.append(None)  # empty slot
    plane_object.data.materials.append(supported_mat)
    num_materials = len(bpy.data.materials)
    _select_only(plane_object)

    assert getattr(bpy.ops.sollumz, operator)() == {"FINISHED"}

    # The unsupported material does not stop the conversion of the others
    materials = plane_object.data.materials
    assert materials[0] == unsupported_mat
    assert materials[1] is None
    assert materials[2] != supported_mat
    assert materials[2].sollum_type == MaterialType.SHADER
    # ...and it does not leave an unused shader material behind
    assert len(bpy.data.materials) == num_materials + 1


@pytest.mark.parametrize("input_name,node_type", [
    ("Base Color", "ShaderNodeTexNoise"),
    ("Specular IOR Level", "ShaderNodeValue"),
    ("Normal", "ShaderNodeBump"),
])
def test_auto_convert_unsupported_material(input_name, node_type, plane_object):
    mat = _material_linked_to_node("unsupported", input_name, node_type)
    plane_object.data.materials.append(mat)

    with pytest.raises(MaterialConversionError, match=mat.node_tree.nodes[-1].name):
        MaterialConverter(plane_object, mat).auto_convert()

    assert plane_object.data.materials[0] == mat


@pytest.mark.parametrize("input_name,node_type", [
    ("Base Color", None),
    ("Specular IOR Level", "ShaderNodeValue"),
    ("Normal", "ShaderNodeBump"),
])
def test_convert_material_without_image_textures(input_name, node_type, plane_object):
    src_mat = _material_linked_to_node("no_images", input_name, node_type)
    plane_object.data.materials.append(src_mat)

    mat = MaterialConverter(plane_object, src_mat).convert("normal_spec.sps")

    assert plane_object.data.materials[0] == mat
    for sampler in ("DiffuseSampler", "SpecSampler", "BumpSampler"):
        assert mat.node_tree.nodes[sampler].image is None


@pytest.mark.parametrize("shader", ["ped_palette.sps", "weapon_normal_spec_cutout_palette.sps"])
def test_diff_palette_tints_diffuse(shader):
    # The palette must multiply the diffuse, not replace it.
    mat = create_shader(shader)
    bsdf, _ = find_bsdf_and_material_output(mat)
    tint = bsdf.inputs["Base Color"].links[0].from_node
    assert tint.blend_type == "MULTIPLY"
    assert tint.inputs["Color1"].links[0].from_node.name == "DiffuseSampler"
    assert tint.inputs["Color2"].links[0].from_node.name == "TextureSamplerDiffPal"

    # ...and the index range gate must floor, not round, the alpha
    assert any(n.type == "MATH" and n.operation == "FLOOR" for n in mat.node_tree.nodes)


def test_shaders_with_a_spec_map_always_get_specular():
    missing = [
        s.base_name for s in ShaderManager.shaders()
        if s.has_parameter("SpecSampler") and _specular_params(s) is None
    ]

    assert not missing, f"Shaders with a spec map but no specular values, add them to VEHICLE_SPECULAR_CONSTANTS: {missing}"


def test_ops_create_shader_material_leaves_texture_nodes_empty(plane_object):
    bpy.ops.object.mode_set(mode="OBJECT")
    bpy.ops.object.select_all(action="DESELECT")
    plane_object.select_set(True)
    images_before = set(bpy.data.images)

    bpy.ops.sollumz.createshadermaterial(shader_index=SOLLUMZ_SHADERS.index("normal_spec.sps"))

    # No placeholder images, they would be exported as textures named after them
    nodes = plane_object.active_material.node_tree.nodes
    texture_nodes = [n for n in nodes if isinstance(n, bpy.types.ShaderNodeTexImage)]
    assert texture_nodes
    assert all(n.image is None and n.sollumz_texture_name == "" for n in texture_nodes)
    assert set(bpy.data.images) == images_before


def test_ops_update_tint_shader_correctly_syncs_attribute_names(plane_object):
    bpy.ops.object.mode_set(mode="OBJECT")
    bpy.ops.object.select_all(action='DESELECT')
    plane_object.select_set(True)

    shader_idx = SOLLUMZ_SHADERS.index("default_tnt.sps")
    bpy.ops.sollumz.createshadermaterial(shader_index=shader_idx)

    # Check the initial state after creating the tint shader
    mesh = plane_object.data
    mat = plane_object.active_material
    tint_attr_node = next(
        (n for n in mat.node_tree.nodes
         if isinstance(n, bpy.types.ShaderNodeAttribute) and n.attribute_name.startswith("TintColor")),
        None
    )
    tint_palette_img_node = mat.node_tree.nodes['TintPaletteSampler']
    assert len(plane_object.modifiers) == 1
    tint_mod = plane_object.modifiers[0]
    tint_output_id = tint_mod.node_group.interface.items_tree.get("Tint Color", None)
    assert tint_output_id
    if bpy.app.version >= (5, 2, 0):
        tint_attr_name = getattr(tint_mod.properties.outputs, tint_output_id.identifier).attribute_name
    else:
        tint_attr_name = tint_mod[tint_output_id.identifier + "_attribute_name"]

    assert tint_attr_name == tint_attr_node.attribute_name
    assert tint_attr_name in mesh.attributes

    # Change palette image
    new_img = bpy.data.images.new("MyNewPaletteImage", 64, 64)
    tint_palette_img_node.image = new_img

    # Update tint shader after changing the palette image
    bpy.ops.sollumz.update_tinted_shader_graph()

    old_tint_attr_name = tint_attr_name
    # Operator creates new modifiers, get the tint modifier again
    assert len(plane_object.modifiers) == 1
    tint_mod = plane_object.modifiers[0]
    if bpy.app.version >= (5, 2, 0):
        tint_attr_name = getattr(tint_mod.properties.outputs, tint_output_id.identifier).attribute_name
    else:
        tint_attr_name = tint_mod[tint_output_id.identifier + "_attribute_name"]

    # Check that attribute name updated correctly, in mesh attributes and nodes
    assert tint_attr_name != old_tint_attr_name
    assert tint_attr_name in mesh.attributes
    assert old_tint_attr_name not in mesh.attributes
    assert tint_attr_name == tint_attr_node.attribute_name

    bpy.data.images.remove(new_img)


@pytest.mark.parametrize("alpha", (0.0, 0.25, 1.0))
def test_create_collision_material_uses_alpha_preference(alpha):
    from ..sollumz_preferences import get_addon_preferences
    prefs = get_addon_preferences()
    prev_alpha = prefs.collision_material_alpha
    try:
        prefs.collision_material_alpha = alpha
        mat = create_collision_material_from_index(1)
    finally:
        prefs.collision_material_alpha = prev_alpha

    assert mat.diffuse_color[3] == pytest.approx(alpha)

    nodes = mat.node_tree.nodes
    has_transparent = any(isinstance(n, bpy.types.ShaderNodeBsdfTransparent) for n in nodes)
    mix = next((n for n in nodes if isinstance(n, bpy.types.ShaderNodeMixShader)), None)
    if alpha < 1.0:
        assert has_transparent
        assert mix is not None
        assert mix.inputs["Fac"].default_value == pytest.approx(alpha)
        if bpy.app.version < (4, 2, 0):
            assert mat.blend_method == "BLEND"
        else:
            assert mat.surface_render_method == "BLENDED"
    else:
        assert not has_transparent
        assert mix is None
