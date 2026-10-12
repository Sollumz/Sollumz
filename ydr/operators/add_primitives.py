"""Add Drawables and Fragments built from Blender's mesh primitives (Add > Mesh), ready to export.

Each menu entry is a macro: the Blender primitive operator, so its options stay in the redo panel, followed by a setup
operator that turns the new mesh into a Drawable or Fragment hierarchy.
"""

from dataclasses import dataclass, field
from math import radians

import bmesh
import bpy
from bpy.props import (
    BoolProperty,
    EnumProperty,
    FloatProperty,
)
from bpy.types import (
    Context,
    Object,
    Operator,
    Menu,
    Material,
    Mesh,
    Macro,
    ShaderNodeTexImage,
)
from mathutils import Euler, Matrix, Quaternion, Vector

from ...sollumz_properties import SollumType
from ...tools.blenderhelper import (
    add_armature_modifier,
    add_child_of_bone_constraint,
    create_blender_object,
    create_empty_object,
)
from ...tools.boundhelper import apply_flag_preset
from ...tools.drawablehelper import convert_obj_to_drawable, convert_obj_to_model
from ...tools.meshhelper import (
    create_box,
    create_cylinder,
    create_sphere,
    mesh_add_missing_color_attrs,
    mesh_add_missing_uv_maps,
    mesh_rename_color_attrs_by_order,
    mesh_rename_uv_maps_by_order,
)
from ...ybn.collision_materials import create_collision_material_from_index
from ..gta5.shader_materials import create_shader


@dataclass(slots=True, frozen=True)
class _MeshPrimitive:
    key: str
    label: str
    icon: str
    operator: str
    defaults: dict = field(default_factory=dict)
    """Option values that differ from the Blender operator defaults."""
    rig: str = "NONE"
    bound: str = "BOX"
    """Collision shape around the mesh, see `_create_bound`."""


MESH_PRIMITIVES = (
    _MeshPrimitive("plane", "Plane", "MESH_PLANE", "MESH_OT_primitive_plane_add"),
    _MeshPrimitive("cube", "Cube", "MESH_CUBE", "MESH_OT_primitive_cube_add"),
    _MeshPrimitive("circle", "Circle", "MESH_CIRCLE", "MESH_OT_primitive_circle_add", {"fill_type": "TRIFAN"}),
    _MeshPrimitive("uv_sphere", "UV Sphere", "MESH_UVSPHERE", "MESH_OT_primitive_uv_sphere_add", bound="SPHERE"),
    _MeshPrimitive("ico_sphere", "Ico Sphere", "MESH_ICOSPHERE", "MESH_OT_primitive_ico_sphere_add", bound="SPHERE"),
    _MeshPrimitive("cylinder", "Cylinder", "MESH_CYLINDER", "MESH_OT_primitive_cylinder_add", bound="CYLINDER"),
    _MeshPrimitive("cone", "Cone", "MESH_CONE", "MESH_OT_primitive_cone_add"),
    _MeshPrimitive("torus", "Torus", "MESH_TORUS", "MESH_OT_primitive_torus_add"),
    _MeshPrimitive("grid", "Grid", "MESH_GRID", "MESH_OT_primitive_grid_add"),
    _MeshPrimitive("monkey", "Monkey", "MESH_MONKEY", "MESH_OT_primitive_monkey_add", rig="MONKEY"),
)


def _create_default_shader() -> Material:
    mat = create_shader("default.sps")
    node = mat.node_tree.nodes.get("DiffuseSampler")
    if isinstance(node, ShaderNodeTexImage):
        image = bpy.data.images.new("uv_grid", 512, 512)
        image.generated_type = "UV_GRID"
        node.image = image
        node.texture_properties.embedded = True
    return mat


def _setup_model_mesh(mesh: Mesh):
    mesh.materials.clear()
    mesh.materials.append(_create_default_shader())
    mesh_rename_uv_maps_by_order(mesh)
    mesh_rename_color_attrs_by_order(mesh)
    mesh_add_missing_uv_maps(mesh)
    mesh_add_missing_color_attrs(mesh)


@dataclass(slots=True)
class _RigPart:
    bone: str
    head: Vector
    """Bone head, in mesh-local space."""
    faces: set[int]
    """Indices of the faces of the mesh in this part."""
    box: Matrix | None = None
    """Box collision of the part relative to the bone head, with the box size as scale. `None` for the box around the
    part mesh."""


def _rig_parts(mesh: Mesh, rig: str) -> list[_RigPart]:
    """Split `mesh` into the parts of `rig`. The first part is always the root bone."""
    ROOT_BONE_NAME = "root"

    all_faces = set(range(len(mesh.polygons)))
    if rig == "MONKEY":
        # Default Suzanne (size 2): half its width, where its ears start, and the box around the left ear, relative to
        # its bone. The right ear is the mirror image
        MONKEY_HALF_WIDTH = 1.3671875
        MONKEY_EAR_MIN_X = 0.8
        MONKEY_EAR_BOX_CENTER = Vector((0.1775, 0.0834, 0.075))
        MONKEY_EAR_BOX_SIZE = Vector((0.623, 0.227, 0.625))
        MONKEY_EAR_BOX_ROTATION = (radians(-0.2), radians(4.3), radians(31.7))

        # Scale of the mesh relative to the default Suzanne
        co = [v.co for v in mesh.vertices]
        scale = max(abs(c.x) for c in co) / MONKEY_HALF_WIDTH
        ear_min_x = MONKEY_EAR_MIN_X * scale

        parts = [_RigPart(ROOT_BONE_NAME, Vector(), set())]
        for bone, sign in (("ear_l", 1.0), ("ear_r", -1.0)):
            faces = {p.index for p in mesh.polygons if all(sign * co[v].x > ear_min_x for v in p.vertices)}
            ear_verts = {v for f in faces for v in mesh.polygons[f].vertices}
            head_verts = {v for p in mesh.polygons if p.index not in faces for v in p.vertices}
            # Bone at the center of where the ear joins the head
            joint = (ear_verts & head_verts) or ear_verts
            head = sum((co[v] for v in joint), Vector()) / len(joint)

            rx, ry, rz = MONKEY_EAR_BOX_ROTATION
            cx, cy, cz = MONKEY_EAR_BOX_CENTER
            box = Matrix.LocRotScale(
                Vector((sign * cx, cy, cz)) * scale,
                Euler((rx, sign * ry, sign * rz)),
                MONKEY_EAR_BOX_SIZE * scale,
            )
            parts.append(_RigPart(bone, head, faces, box))

        in_ears = {f for part in parts[1:] for f in part.faces}
        parts[0].faces = all_faces - in_ears
        return parts
    else:
        return [_RigPart(ROOT_BONE_NAME, Vector(), all_faces)]


def _create_bound(
    context: Context,
    obj: Object,
    name: str,
    shape: str = "BOX",
    box: Matrix | None = None,
    apply_flags: bool = True,
) -> Object:
    """Create a bound shape around the mesh of `obj` based on its bounding box or `box`."""
    if box is None:
        corners = [Vector(c) for c in obj.bound_box]
        lo = Vector(map(min, *corners))
        hi = Vector(map(max, *corners))
        center, rotation, size = (lo + hi) * 0.5, Quaternion(), hi - lo
    else:
        center, rotation, size = box.decompose()

    match shape:
        case "BOX":
            bound_obj = create_blender_object(SollumType.BOUND_BOX, name=name)
            # Flat meshes still need some thickness
            create_box(bound_obj.data, 1, Matrix.Diagonal(Vector(max(v, 0.01) for v in size).to_4d()))
        case "SPHERE":
            bound_obj = create_blender_object(SollumType.BOUND_SPHERE, name=name)
            create_sphere(bound_obj.data, radius=max(size) * 0.5)
        case "CYLINDER":
            bound_obj = create_blender_object(SollumType.BOUND_CYLINDER, name=name)
            create_cylinder(bound_obj.data, radius=max(size.x, size.y) * 0.5, length=size.z, axis="Y")
            # Bound cylinders are along Y, the Blender cylinder along Z
            rotation = Euler((radians(90.0), 0.0, 0.0))
        case _:
            assert False, f"Unsupported bound shape '{shape}'"

    bound_obj.matrix_local = Matrix.LocRotScale(center, rotation, None)
    bound_obj.data.materials.append(
        create_collision_material_from_index(context.window_manager.sz_collision_material_index)
    )
    if apply_flags:
        apply_flag_preset(bound_obj, context.scene.sz_default_flag_preset_name)
    return bound_obj


def _create_hull_bound(context: Context, obj: Object, name: str) -> Object:
    """Create a Bound Geometry with the convex hull of the mesh of `obj`. Used for the monkey head."""
    bm = bmesh.new()
    for v in obj.data.vertices:
        bm.verts.new(v.co)
    hull = bmesh.ops.convex_hull(bm, input=bm.verts)
    hull_verts = {elem for elem in hull["geom"] if isinstance(elem, bmesh.types.BMVert)}
    bmesh.ops.delete(bm, geom=[v for v in bm.verts if v not in hull_verts], context="VERTS")
    bmesh.ops.triangulate(bm, faces=bm.faces)

    bound_obj = create_blender_object(SollumType.BOUND_GEOMETRY, name=name)
    bm.to_mesh(bound_obj.data)
    bm.free()
    bound_obj.data.materials.append(
        create_collision_material_from_index(context.window_manager.sz_collision_material_index)
    )
    return bound_obj


def _create_armature(
    context: Context, name: str, sollum_type: SollumType, model_obj: Object, parts: list[_RigPart]
) -> Object:
    """Create an armature object with a bone per part, in place of `model_obj`."""
    BONE_LENGTH = 0.05

    armature = bpy.data.armatures.new(f"{name}.skel")
    armature_obj = create_blender_object(sollum_type, name=name, object_data=armature)
    armature_obj.parent = model_obj.parent
    armature_obj.matrix_world = model_obj.matrix_world

    context.view_layer.objects.active = armature_obj
    bpy.ops.object.mode_set(mode="EDIT")
    root = None
    for part in parts:
        bone = armature.edit_bones.new(part.bone)
        bone.head = part.head
        bone.tail = part.head + Vector((0.0, BONE_LENGTH, 0.0))
        bone.parent = root
        root = root or bone
    bpy.ops.object.mode_set(mode="OBJECT")
    return armature_obj


def _skin_to_parts(model_obj: Object, armature_obj: Object, parts: list[_RigPart]):
    """Skin each vertex of `model_obj` fully to the bone of its part."""
    mesh = model_obj.data
    vertex_bone = [parts[0].bone] * len(mesh.vertices)
    for part in parts[1:]:
        for f in part.faces:
            for v in mesh.polygons[f].vertices:
                vertex_bone[v] = part.bone

    for part in parts:
        group = model_obj.vertex_groups.new(name=part.bone)
        group.add([i for i, bone in enumerate(vertex_bone) if bone == part.bone], 1.0, "REPLACE")
    add_armature_modifier(model_obj, armature_obj)


def _split_parts(model_obj: Object, parts: list[_RigPart]) -> list[Object]:
    """Split ``model_obj`` into an object per part, with the mesh relative to the part bone head. The first part
    stays in ``model_obj``."""
    objs = [model_obj]
    for _ in parts[1:]:
        obj = model_obj.copy()
        obj.data = model_obj.data.copy()
        for collection in model_obj.users_collection:
            collection.objects.link(obj)
        objs.append(obj)

    for obj, part in zip(objs, parts):
        bm = bmesh.new()
        bm.from_mesh(obj.data)
        bm.faces.ensure_lookup_table()
        bmesh.ops.delete(bm, geom=[f for f in bm.faces if f.index not in part.faces], context="FACES")
        bmesh.ops.translate(bm, vec=-part.head, verts=bm.verts)
        bm.to_mesh(obj.data)
        bm.free()
    return objs


def _parent_model(model_obj: Object, parent_obj: Object):
    """Make ``model_obj`` a Drawable Model of ``parent_obj``, at its origin."""
    convert_obj_to_model(model_obj)
    model_obj.parent = parent_obj
    model_obj.matrix_local = Matrix.Identity(4)


def _select_only(context: Context, obj: Object):
    for other in context.selected_objects:
        other.select_set(False)
    obj.select_set(True)
    context.view_layer.objects.active = obj


class _SetupFromMeshMixin:
    bl_options = {"REGISTER", "UNDO", "INTERNAL"}

    rig: EnumProperty(
        name="Rig",
        items=(
            ("NONE", "None", "A single root bone"),
            ("MONKEY", "Monkey", "A root bone and a bone for each ear"),
        ),
        default="NONE",
        options={"HIDDEN"},
    )
    bound: EnumProperty(
        name="Collision Shape",
        items=(
            ("BOX", "Box", "A box around the mesh"),
            ("SPHERE", "Sphere", "A sphere around the mesh"),
            ("CYLINDER", "Cylinder", "A cylinder around the mesh, along Z"),
        ),
        default="BOX",
        options={"HIDDEN"},
    )

    @classmethod
    def poll(cls, context):
        # Not checking the active object here: a macro polls all its operators before running the first one, which
        # creates the mesh
        return context.mode == "OBJECT"

    def get_new_mesh_object(self, context) -> Object | None:
        obj = context.active_object
        if obj is None or obj.type != "MESH" or obj.sollum_type != SollumType.NONE:
            self.report({"WARNING"}, "The active object must be a plain mesh")
            return None
        # Asset names should be lowercase
        obj.name = obj.name.lower()
        obj.data.name = obj.data.name.lower()
        return obj


class SOLLUMZ_OT_setup_drawable_from_mesh(_SetupFromMeshMixin, Operator):
    """Turn the active mesh into a Drawable, ready to export"""

    bl_idname = "sollumz.setup_drawable_from_mesh"
    bl_label = "Drawable"

    armature: BoolProperty(
        name="With Armature",
        description=("Create the Drawable as an armature with a root bone, instead of an empty."),
        default=False,
    )
    add_collision: BoolProperty(
        name="With Collision",
        description="Add an embedded Bound Composite with a box, sphere or cylinder around the mesh",
        default=False,
    )

    def execute(self, context):
        model_obj = self.get_new_mesh_object(context)
        if model_obj is None:
            return {"CANCELLED"}

        _setup_model_mesh(model_obj.data)
        if self.armature:
            parts = _rig_parts(model_obj.data, self.rig)
            name = model_obj.name
            # Rename first so the Drawable gets the name without a numeric suffix
            model_obj.name = f"{name}.model"
            drawable_obj = _create_armature(context, name, SollumType.DRAWABLE, model_obj, parts)
            _parent_model(model_obj, drawable_obj)
            if len(parts) > 1:
                _skin_to_parts(model_obj, drawable_obj, parts)
        else:
            drawable_obj = convert_obj_to_drawable(model_obj)

        if self.add_collision:
            composite_obj = create_empty_object(SollumType.BOUND_COMPOSITE, name=f"{drawable_obj.name}.col")
            composite_obj.parent = drawable_obj
            bound_obj = _create_bound(context, model_obj, f"{drawable_obj.name}.col.{self.bound.lower()}", self.bound)
            bound_obj.parent = composite_obj

        _select_only(context, drawable_obj)
        return {"FINISHED"}


class SOLLUMZ_OT_setup_fragment_from_mesh(_SetupFromMeshMixin, Operator):
    """Turn the active mesh into a Fragment with physics bones and collisions, ready to export"""

    bl_idname = "sollumz.setup_fragment_from_mesh"
    bl_label = "Fragment"

    mass: FloatProperty(
        name="Mass",
        description="Mass of the fragment.",
        default=10.0,
        min=0.0,
    )

    def execute(self, context):
        model_obj = self.get_new_mesh_object(context)
        if model_obj is None:
            return {"CANCELLED"}

        name = model_obj.name
        _setup_model_mesh(model_obj.data)
        parts = _rig_parts(model_obj.data, self.rig)

        # Rename first so the Fragment gets the name without a numeric suffix
        model_obj.name = f"{name}.model"
        frag_obj = _create_armature(context, name, SollumType.FRAGMENT, model_obj, parts)

        drawable_obj = create_empty_object(SollumType.DRAWABLE, name=f"{name}.mesh")
        drawable_obj.parent = frag_obj
        composite_obj = create_empty_object(SollumType.BOUND_COMPOSITE, name=f"{name}.col")
        composite_obj.parent = frag_obj

        # Each part is a rigid model and a physics child on its own physics bone. Bones other than the root are
        # separate physics groups, which break off the root
        for i, (part, part_obj) in enumerate(zip(parts, _split_parts(model_obj, parts))):
            frag_obj.data.bones[part.bone].sollumz_use_physics = True

            if i > 0:
                part_obj.name = f"{name}.{part.bone}.model"
            _parent_model(part_obj, drawable_obj)
            add_child_of_bone_constraint(part_obj, frag_obj, part.bone)

            if i == 0 and self.rig == "MONKEY":
                # A box is a poor fit for the round head
                bound_obj = _create_hull_bound(context, part_obj, f"{part.bone}.col")
            else:
                shape = "BOX" if part.box is not None else self.bound
                bound_obj = _create_bound(context, part_obj, f"{part.bone}.col", shape, part.box, apply_flags=False)
            bound_obj.parent = composite_obj
            bound_obj.child_properties.mass = self.mass if i == 0 else self.mass * 0.1
            add_child_of_bone_constraint(bound_obj, frag_obj, part.bone)

        _select_only(context, frag_obj)
        return {"FINISHED"}


def _new_macro(kind: str, primitive: _MeshPrimitive) -> type[Macro]:
    return type(
        f"SOLLUMZ_OT_primitive_add_{kind}_{primitive.key}",
        (Macro,),
        {
            "bl_idname": f"sollumz.primitive_add_{kind}_{primitive.key}",
            "bl_label": f"Add {kind.title()} {primitive.label}",
            "bl_description": f"Add a {kind.title()} with a {primitive.label} mesh, ready to export",
            "bl_options": {"REGISTER", "UNDO"},
        },
    )


SETUP_OPERATORS = {
    "drawable": SOLLUMZ_OT_setup_drawable_from_mesh,
    "fragment": SOLLUMZ_OT_setup_fragment_from_mesh,
}

MACROS = {
    (kind, primitive.key): _new_macro(kind, primitive) for kind in SETUP_OPERATORS for primitive in MESH_PRIMITIVES
}
# Store the macros as module attributes, so auto_load finds and registers them
globals().update({macro.__name__: macro for macro in MACROS.values()})


class _AddPrimitiveMenuMixin:
    kind: str

    def draw(self, _context):
        layout = self.layout
        layout.operator_context = "INVOKE_REGION_WIN"
        for primitive in MESH_PRIMITIVES:
            layout.operator(MACROS[(self.kind, primitive.key)].bl_idname, text=primitive.label, icon=primitive.icon)


class SOLLUMZ_MT_primitive_add_drawable(_AddPrimitiveMenuMixin, Menu):
    bl_idname = "SOLLUMZ_MT_primitive_add_drawable"
    bl_label = "Drawable"
    kind = "drawable"

    def draw(self, context):
        super().draw(context)
        layout = self.layout
        layout.separator()
        props = layout.operator("sollumz.createdrawabledict", text="Drawable Dictionary", icon="TEXT")
        props.parent_to_selected = False


class SOLLUMZ_MT_primitive_add_fragment(_AddPrimitiveMenuMixin, Menu):
    bl_idname = "SOLLUMZ_MT_primitive_add_fragment"
    bl_label = "Fragment"
    kind = "fragment"


def register():
    # The macros are registered by auto_load, their operators can only be defined after that
    for (kind, key), macro_cls in MACROS.items():
        primitive = next(p for p in MESH_PRIMITIVES if p.key == key)
        primitive_op = macro_cls.define(primitive.operator)
        for prop, value in primitive.defaults.items():
            setattr(primitive_op.properties, prop, value)
        setup_op = macro_cls.define(SETUP_OPERATORS[kind].__name__)
        setup_op.properties.rig = primitive.rig
        setup_op.properties.bound = primitive.bound
