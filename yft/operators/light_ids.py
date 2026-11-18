from collections.abc import Iterable
from dataclasses import dataclass
from typing import Optional

import bpy
import numpy as np
from bpy.types import (
    Material,
    Object,
)
from bpy.props import BoolProperty
from numpy.typing import NDArray

from ...sollumz_properties import LODLevel, MaterialType, SollumType
from ...tools.meshhelper import get_color_attr_name, mesh_corner_materials, mesh_corner_verts
from ...lods import operates_on_lod_level

VEHICLE_LIGHT_BONES = (
    "headlight_l",
    "headlight_r",
    "taillight_l",
    "taillight_r",
    "indicator_lf",
    "indicator_rf",
    "indicator_lr",
    "indicator_rr",
    "brakelight_l",
    "brakelight_r",
    "brakelight_m",
    "reversinglight_l",
    "reversinglight_r",
    "extralight_1",
    "extralight_2",
    "extralight_3",
    "extralight_4",
    "extra_5",
    "extra_6",
    "extra_9",
)

VEHICLE_LIGHT_ID_SHADERS = {"vehicle_lightsemissive.sps", "vehicle_dash_emissive.sps"}

_LIGHT_ID_BY_BONE = {name: min(i, 17) + 1 for i, name in enumerate(VEHICLE_LIGHT_BONES)}


def vehicle_light_id_from_bone_name(bone_name: Optional[str]) -> int:
    """Light ID the game expects for vertices attached to the given bone, 0 if it is not a light bone."""
    return _LIGHT_ID_BY_BONE.get((bone_name or "").lower(), 0)


def is_vehicle_light_id_material(material: Optional[Material]) -> bool:
    """Whether the shader of `material` reads the light ID from Colour0.A."""
    return (
        material is not None
        and material.sollum_type == MaterialType.SHADER
        and material.shader_properties.filename.lower() in VEHICLE_LIGHT_ID_SHADERS
    )


def find_armature(obj: Object) -> Optional[Object]:
    """The armature object `obj` is parented under (the Fragment or Drawable), if any."""
    parent = obj.parent
    while parent is not None:
        if parent.type == "ARMATURE":
            return parent
        parent = parent.parent
    return None


def is_skinned(obj: Object, armature_obj: Optional[Object]) -> bool:
    """Whether the current mesh of `obj` is exported as a skinned model."""
    return bool(armature_obj is not None and armature_obj.data.bones and obj.vertex_groups)


def mesh_vertex_light_ids(obj: Object, armature_obj: Object) -> NDArray[np.int32]:
    """Light ID of each vertex of the current mesh of `obj`, which must be skinned, from the bone it is attached to.

    Vertex group names are stored in the mesh and `obj.vertex_groups` lists those of `obj.data`, so to get the IDs
    of another LOD it has to be the active LOD.
    """
    mesh = obj.data
    num_verts = len(mesh.vertices)
    bones = armature_obj.data.bones
    root_bone_name = bones[0].name

    # Vertex groups that are not bones are exported weighted to the root bone, cloth is never a light
    group_light_ids = []
    for group in obj.vertex_groups:
        group_light_ids.append(vehicle_light_id_from_bone_name(group.name if group.name in bones else root_bone_name))

    root_light_id = vehicle_light_id_from_bone_name(root_bone_name)
    light_ids = np.full(num_verts, root_light_id, dtype=np.int32)
    for vert in mesh.vertices:
        best_weight = -1.0
        best_group = -1
        for ge in vert.groups:
            if ge.weight > best_weight and ge.group < len(group_light_ids):
                best_weight = ge.weight
                best_group = ge.group
        if best_group != -1:
            light_ids[vert.index] = group_light_ids[best_group]

    return light_ids


@dataclass(slots=True)
class LightIdsResult:
    num_corners: int = 0
    """Face corners using a light ID shader, in skinned meshes."""
    num_light_bone_corners: int = 0
    """Face corners using a light ID shader and attached to a light bone."""
    not_skinned: bool = False
    """A mesh using a light ID shader isn't skinned, nothing was written to it."""
    unsupported_color_attr: bool = False
    """`Color 1` exists but isn't a face corner byte colour, nothing was written."""


def write_mesh_light_ids_from_bones(
    obj: Object, armature_obj: Optional[Object], keep_unmatched: bool = False
) -> LightIdsResult:
    """Writes the light IDs from bones into the alpha of `Color 1` of the current mesh of `obj`, only on faces using
    the vehicle light shaders. Meshes that are not skinned are left unchanged.

    With `keep_unmatched`, vertices not attached to a light bone keep their current light ID instead of getting 0.
    """
    result = LightIdsResult()
    mesh = obj.data

    is_light_slot = [is_vehicle_light_id_material(m) for m in mesh.materials]
    if not any(is_light_slot):
        return result

    is_light_slot.append(False)  # out-of-range material indices
    corner_materials = np.minimum(mesh_corner_materials(mesh), len(is_light_slot) - 1)
    light_corners = np.array(is_light_slot, dtype=bool)[corner_materials]
    num_corners = int(light_corners.sum())
    if num_corners == 0:
        return result

    if not is_skinned(obj, armature_obj):
        result.not_skinned = True
        return result

    result.num_corners = num_corners
    corner_ids = mesh_vertex_light_ids(obj, armature_obj)[mesh_corner_verts(mesh)]
    on_light_bone = corner_ids > 0
    result.num_light_bone_corners = int((light_corners & on_light_bone).sum())

    write_mask = light_corners & on_light_bone if keep_unmatched else light_corners
    if not write_mask.any():
        return result

    name = get_color_attr_name(0)
    attr = mesh.attributes.get(name, None)
    if attr is None:
        attr = mesh.attributes.new(name, "BYTE_COLOR", "CORNER")
        colors = np.ones((len(attr.data), 4), dtype=np.float32)
        if mesh.attributes.active_color_name not in mesh.color_attributes:
            mesh.attributes.active_color_name = name
        if mesh.attributes.default_color_name not in mesh.color_attributes:
            mesh.attributes.default_color_name = name
    elif attr.domain != "CORNER" or attr.data_type != "BYTE_COLOR":
        result.unsupported_color_attr = True
        return result
    else:
        colors = np.empty((len(attr.data), 4), dtype=np.float32)
        attr.data.foreach_get("color_srgb", colors.ravel())

    colors[write_mask, 3] = corner_ids[write_mask] / 255
    attr.data.foreach_set("color_srgb", colors.ravel())
    mesh.update()
    return result


def get_light_id_candidate_objects(objs: Iterable[Object]) -> list[Object]:
    """Drawable model meshes in `objs` or under them (e.g. when the Fragment is selected), without duplicates."""
    candidates = {}
    for obj in objs:
        for o in (obj, *obj.children_recursive):
            if o.type == "MESH" and o.sollum_type == SollumType.DRAWABLE_MODEL:
                candidates[o.name] = o
    return list(candidates.values())


@operates_on_lod_level
def _write_lod_light_ids_from_bones(
    obj: Object, lod_level: LODLevel, armature_obj: Optional[Object], keep_unmatched: bool
) -> LightIdsResult:
    return write_mesh_light_ids_from_bones(obj, armature_obj, keep_unmatched)


def write_object_light_ids_from_bones(obj: Object, keep_unmatched: bool = False) -> LightIdsResult:
    """Writes the light IDs from bones on every LOD mesh of `obj`. Returns the totals of all LODs."""
    armature_obj = find_armature(obj)
    lods = obj.sz_lods
    lod_levels = [lod_level for lod_level in LODLevel if lods.get_lod(lod_level).mesh is not None]
    if not lod_levels:
        return write_mesh_light_ids_from_bones(obj, armature_obj, keep_unmatched)

    total = LightIdsResult()
    for lod_level in lod_levels:
        r = _write_lod_light_ids_from_bones(obj, lod_level, armature_obj, keep_unmatched)
        total.num_corners += r.num_corners
        total.num_light_bone_corners += r.num_light_bone_corners
        total.not_skinned |= r.not_skinned
        total.unsupported_color_attr |= r.unsupported_color_attr
    return total


class SOLLUMZ_OT_light_ids_from_bones(bpy.types.Operator):
    bl_idname = "sollumz.light_ids_from_bones"
    bl_label = "Light IDs from Bones"
    bl_options = {"REGISTER", "UNDO"}
    bl_description = (
        "Set the vehicle light ID of the 'vehicle_lightsemissive' and 'vehicle_dash_emissive' faces of the selected "
        "objects from the bone each vertex is attached to, like the vanilla vehicles.\n\n"
        "Meshes that are not skinned, like vehicle mod parts, are skipped. Set their light IDs manually instead"
    )

    keep_unmatched: BoolProperty(
        name="Keep Other IDs",
        description=(
            "Leave the light ID of vertices not attached to a light bone unchanged instead of setting it to 0 "
            "(Always On)"
        ),
        default=True,
    )

    @classmethod
    def poll(cls, context):
        if context.mode != "OBJECT":
            cls.poll_message_set("Must be in Object Mode")
            return False

        if not context.selected_objects:
            cls.poll_message_set("No objects selected")
            return False

        return True

    def execute(self, context):
        objs = get_light_id_candidate_objects(context.selected_objects)

        num_objs = 0
        num_corners = 0
        num_light_bone_corners = 0
        objs_not_skinned = []
        objs_without_light_bones = []
        for obj in objs:
            result = write_object_light_ids_from_bones(obj, self.keep_unmatched)
            if result.unsupported_color_attr:
                self.report(
                    {"WARNING"},
                    f"'{obj.name}' has a '{get_color_attr_name(0)}' attribute that is not 'Face Corner > Byte Color'! "
                    "Skipping...",
                )
                continue

            if result.not_skinned:
                objs_not_skinned.append(obj.name)

            if result.num_corners == 0:
                continue

            num_objs += 1
            num_corners += result.num_corners
            num_light_bone_corners += result.num_light_bone_corners
            if result.num_light_bone_corners == 0:
                objs_without_light_bones.append(obj.name)

        if objs_not_skinned:
            self.report(
                {"WARNING"},
                f"{len(objs_not_skinned)} object(s) have meshes that are not skinned (no vertex groups or skeleton), "
                f"their light IDs were left unchanged: {', '.join(objs_not_skinned)}",
            )

        if num_objs == 0:
            if not objs_not_skinned:
                self.report(
                    {"WARNING"},
                    "No 'vehicle_lightsemissive' or 'vehicle_dash_emissive' faces found in the selected objects",
                )
            return {"CANCELLED"}

        if objs_without_light_bones:
            outcome = "were left unchanged" if self.keep_unmatched else "were set to 0 (Always On)"
            self.report(
                {"WARNING"},
                f"{len(objs_without_light_bones)} object(s) have no vertices attached to a light bone, their light IDs "
                f"{outcome}: {', '.join(objs_without_light_bones)}",
            )

        self.report(
            {"INFO"},
            f"Light IDs set on {num_objs} object(s), {num_light_bone_corners} of {num_corners} face corners are on "
            "light bones",
        )
        return {"FINISHED"}
