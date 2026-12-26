import bmesh
import bpy
from bpy.props import (
    BoolProperty,
    BoolVectorProperty,
    EnumProperty,
    FloatProperty,
    FloatVectorProperty,
    IntProperty,
    IntVectorProperty,
    PointerProperty,
    StringProperty,
)
from bpy.types import (
    Operator,
    PropertyGroup,
    Scene,
)

from ...lods import LODLevels
from ...shared.shader_nodes import SzShaderNodeParameter
from ...sollumz_helper import find_sollumz_parent
from ...sollumz_properties import SOLLUMZ_UI_NAMES, LODLevel, MaterialType, SollumType
from ...tools.blenderhelper import lod_level_enum_flag_prop_factory
from ...tools.meshhelper import (
    get_mesh_tri_count,
    get_uv_map_name,
    mesh_add_missing_color_attrs,
    mesh_rename_color_attrs_by_order,
)
from ..gta5.shader_materials import create_shader
from ..render_bucket import RenderBucket

ALPHA_RENDER_BUCKETS = {RenderBucket.ALPHA, RenderBucket.DECAL, RenderBucket.CUTOUT, RenderBucket.DISPLACEMENT_ALPHA}


def is_alpha_material(mat) -> bool:
    return (
        mat is not None
        and mat.sollum_type == MaterialType.SHADER
        and RenderBucket[mat.shader_properties.renderbucket] in ALPHA_RENDER_BUCKETS
    )


class MaterialMergeSettingsMixin:
    texture_size: EnumProperty(
        name="Texture Size",
        description="Resolution of the baked texture",
        items=[
            ("256", "256", "256x256 pixels"),
            ("512", "512", "512x512 pixels"),
            ("1024", "1024", "1024x1024 pixels"),
            ("2048", "2048", "2048x2048 pixels"),
            ("4096", "4096", "4096x4096 pixels"),
            ("8192", "8192", "8192x8192 pixels"),
        ],
        default="1024",
    )

    bake_type: EnumProperty(
        name="Bake Type",
        description="Type of texture to bake",
        items=[
            ("DIFFUSE", "Diffuse", "Diffuse color only"),
            ("NORMAL", "Normal", "Normal map, along with the diffuse color"),
        ],
        default="DIFFUSE",
    )

    uv_margin: FloatProperty(
        name="UV Margin",
        description="Margin between UV islands to reduce bleed from adjacent islands",
        default=0.0,
        min=0.0,
        max=0.1,
        precision=3,
    )

    samples: IntProperty(
        name="Samples", description="Number of render samples for baking", default=128, min=1, max=2048
    )

    ignore_alpha: BoolProperty(
        name="Ignore Alpha",
        description="Remove geometry that uses a Sollumz shader with alpha from the baked mesh",
        default=False,
    )

    create_new_mesh: BoolProperty(
        name="Create New Mesh",
        description=(
            "Bake into a copy of the object, leaving the selected object untouched. The copy has no modifiers or "
            "TintColor attributes"
        ),
        default=False,
    )


class MaterialMergeSettings(MaterialMergeSettingsMixin, PropertyGroup):
    @classmethod
    def register(cls):
        Scene.sz_material_merge_settings = PointerProperty(type=MaterialMergeSettings)

    @classmethod
    def unregister(cls):
        del Scene.sz_material_merge_settings


class SOLLUMZ_OT_material_merge_bake(MaterialMergeSettingsMixin, Operator):
    """Bake all materials from selected object into a single material with unified texture"""

    bl_idname = "sollumz.material_merge_bake"
    bl_label = "Bake Materials"
    bl_options = {"REGISTER", "UNDO"}

    UV_LAYER_NAME = "MaterialMerge_UV"
    """Temporary name of the baked UV map, until the bake succeeds."""
    ORIGINAL_UV_LAYER_NAME = "UVMap 0 (Original)"

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.type == "MESH" and len(obj.data.materials) > 0

    def execute(self, context):
        obj = context.active_object
        original_obj = obj
        scene = context.scene

        for prop in MaterialMergeSettingsMixin.__annotations__.keys():
            if not self.properties.is_property_set(prop):
                setattr(self, prop, getattr(scene.sz_material_merge_settings, prop))

        original_engine = scene.render.engine
        original_samples = scene.cycles.samples if hasattr(scene, "cycles") else 128
        bake = scene.render.bake
        original_bake_settings = {
            prop: getattr(bake, prop)
            for prop in ("margin", "use_clear", "use_pass_direct", "use_pass_indirect", "use_pass_color", "normal_g")
        }

        try:
            scene.render.engine = "CYCLES"
            scene.cycles.samples = self.samples
            tex_size = int(self.texture_size)

            # Edits made in edit mode are not in obj.data until leaving it
            if (self.create_new_mesh and obj.mode != "OBJECT") or (self.ignore_alpha and obj.mode == "EDIT"):
                bpy.ops.object.mode_set(mode="OBJECT")

            if self.create_new_mesh:
                obj = self.duplicate_object(context, obj)

            alpha_faces = self.find_alpha_faces(obj) if self.ignore_alpha else []
            if alpha_faces and len(alpha_faces) == len(obj.data.polygons):
                raise RuntimeError("All faces use alpha materials, nothing left to bake with Ignore Alpha enabled")

            uv_layers = obj.data.uv_layers
            if len(uv_layers) >= 8:
                raise RuntimeError("Mesh already has 8 UV maps, remove one to make room for the baked UV map")

            original_active_uv = next((uv.name for uv in uv_layers if uv.active), None)
            original_render_uv = next((uv.name for uv in uv_layers if uv.active_render), None)

            # The current materials may still use the image and UV map of a previous bake, so bake to new ones and only
            # replace the old ones once the bake succeeds
            bake_types = ("DIFFUSE", "NORMAL") if self.bake_type == "NORMAL" else (self.bake_type,)
            bake_images = {}
            bake_uv_name = None
            bake_nodes = []
            parameter_links = []
            value_nodes = []
            try:
                for bake_type in bake_types:
                    image = bpy.data.images.new(
                        name=self.get_bake_name(obj.name, bake_type), width=tex_size, height=tex_size, alpha=True
                    )
                    bake_images[bake_type] = image
                    image.colorspace_settings.name = "sRGB" if bake_type != "NORMAL" else "Non-Color"

                # Blender bakes to the active UV map, while materials sample the render UV map by default
                bake_uv_name = uv_layers.new(name=self.UV_LAYER_NAME).name
                self.set_active_uv_layers(obj, bake_uv_name, original_render_uv)
                self.smart_unwrap_object(context, obj, self.uv_margin, alpha_faces)
                self.move_uvs_off_texture(obj.data, bake_uv_name, alpha_faces)

                self.setup_bake_nodes(obj, bake_nodes)
                self.replace_parameter_nodes(bake_nodes, parameter_links, value_nodes)
                baked_count = sum(not (self.ignore_alpha and is_alpha_material(mat)) for mat, _, _ in bake_nodes)

                bake.margin = int(self.uv_margin * tex_size)
                bake.use_clear = True

                # Only used by diffuse bakes
                bake.use_pass_direct = False
                bake.use_pass_indirect = False
                bake.use_pass_color = True
                # Only used by normal bakes. The game normal maps have the green channel inverted compared to Blender
                bake.normal_g = "NEG_Y"

                for bake_type, image in bake_images.items():
                    for _, _, img_node in bake_nodes:
                        img_node.image = image

                    bpy.ops.object.bake(type=bake_type)
            except Exception:
                for image in bake_images.values():
                    bpy.data.images.remove(image)
                if bake_uv_name is not None:
                    obj.data.uv_layers.remove(obj.data.uv_layers[bake_uv_name])
                    self.set_active_uv_layers(obj, original_active_uv, original_render_uv)
                raise
            finally:
                # Must run before create_merged_material, which may delete a previously baked material
                self.restore_parameter_nodes(parameter_links, value_nodes)
                self.restore_original_nodes(bake_nodes)

            self.replace_previous_bake(obj, bake_images, bake_uv_name)
            merged_mat = self.create_merged_material(obj.name, bake_images)

            if alpha_faces:
                self.delete_faces(obj.data, alpha_faces)

            if self.create_new_mesh:
                # Only after baking, the original materials need them to show the tint colors
                obj.modifiers.clear()
                self.remove_tint_colors(obj.data)

            obj.data.materials.clear()
            obj.data.materials.append(merged_mat)
            mesh_rename_color_attrs_by_order(obj.data)
            mesh_add_missing_color_attrs(obj.data)

            self.report({"INFO"}, f"Successfully baked {baked_count} materials into '{merged_mat.name}'")

        except Exception as e:
            if obj != original_obj:
                self.remove_duplicate_object(context, obj, original_obj)
            self.report({"ERROR"}, f"Baking failed: {str(e)}")
            return {"CANCELLED"}

        finally:
            scene.render.engine = original_engine
            if hasattr(scene, "cycles"):
                scene.cycles.samples = original_samples
            for prop, value in original_bake_settings.items():
                setattr(bake, prop, value)

        return {"FINISHED"}

    def duplicate_object(self, context, obj):
        new_obj = obj.copy()
        new_obj.data = obj.data.copy()
        new_obj.name = f"{obj.name}_Baked"
        new_obj.data.name = new_obj.name
        for collection in obj.users_collection:
            collection.objects.link(new_obj)

        # The other LOD levels would still point to the meshes of the original object
        lods: LODLevels = new_obj.sz_lods
        for lod_level in LODLevel:
            if lod_level != lods.active_lod_level:
                lods.get_lod(lod_level).mesh = None

        obj.select_set(False)
        new_obj.select_set(True)
        context.view_layer.objects.active = new_obj
        return new_obj

    def remove_duplicate_object(self, context, new_obj, original_obj):
        if new_obj.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")

        mesh = new_obj.data
        bpy.data.objects.remove(new_obj)
        bpy.data.meshes.remove(mesh)

        original_obj.select_set(True)
        context.view_layer.objects.active = original_obj

    def find_alpha_faces(self, obj) -> list[int]:
        alpha_slots = [is_alpha_material(slot.material) for slot in obj.material_slots]
        last_slot = len(alpha_slots) - 1
        # Like Blender, out of range material indices use the last slot
        return [p.index for p in obj.data.polygons if alpha_slots[max(0, min(p.material_index, last_slot))]]

    def move_uvs_off_texture(self, mesh, uv_name, face_indices):
        uvs = mesh.uv_layers[uv_name].uv
        for face_index in face_indices:
            for loop_index in mesh.polygons[face_index].loop_indices:
                uvs[loop_index].vector = (-1.0, -1.0)

    def delete_faces(self, mesh, face_indices):
        custom_normals = None
        if mesh.has_custom_normals:
            deleted = set(face_indices)
            custom_normals = [
                mesh.corner_normals[loop_index].vector.copy()
                for p in mesh.polygons
                if p.index not in deleted
                for loop_index in p.loop_indices
            ]

        bm = bmesh.new()
        try:
            bm.from_mesh(mesh)
            bm.faces.ensure_lookup_table()
            bmesh.ops.delete(bm, geom=[bm.faces[i] for i in face_indices], context="FACES")
            bm.to_mesh(mesh)
        finally:
            bm.free()

        if custom_normals is not None:
            mesh.normals_split_custom_set(custom_normals)

        mesh.update()

    def remove_tint_colors(self, mesh):
        for name in [attr.name for attr in mesh.color_attributes if attr.name.startswith("TintColor")]:
            mesh.color_attributes.remove(mesh.color_attributes[name])

    def set_active_uv_layers(self, obj, active_name, render_name):
        uv_layers = obj.data.uv_layers
        if active_name is not None:
            uv_layers[active_name].active = True
        if render_name is not None:
            uv_layers[render_name].active_render = True

    def get_bake_name(self, obj_name, bake_type) -> str:
        return f"{obj_name}_BakedMaterial_{bake_type}"

    def replace_previous_bake(self, obj, bake_images, bake_uv_name):
        """Remove the images and UV map of a previous bake, if any, and give their names to the new ones."""
        for bake_type, image in bake_images.items():
            image_name = self.get_bake_name(obj.name, bake_type)
            # With a new mesh, an image with this name belongs to an earlier result, keep it
            old_image = None if self.create_new_mesh else bpy.data.images.get(image_name)
            if old_image is not None and old_image != image:
                bpy.data.images.remove(old_image)
                image.name = image_name

        uv_layers = obj.data.uv_layers
        if bake_uv_name != self.UV_LAYER_NAME:
            uv_layers.remove(uv_layers[self.UV_LAYER_NAME])

        # The merged shader samples the first UV map
        shader_uv_name = get_uv_map_name(0)
        if shader_uv_name in uv_layers:
            if self.create_new_mesh or self.ORIGINAL_UV_LAYER_NAME in uv_layers:
                # Still available in the original object, or it is from a previous bake
                uv_layers.remove(uv_layers[shader_uv_name])
            else:
                uv_layers[shader_uv_name].name = self.ORIGINAL_UV_LAYER_NAME

        uv_layers[bake_uv_name].name = shader_uv_name
        self.set_active_uv_layers(obj, shader_uv_name, shader_uv_name)

    def smart_unwrap_object(self, context, obj, margin, skip_faces):
        original_mode = obj.mode

        if obj.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")

        bpy.ops.object.select_all(action="DESELECT")
        obj.select_set(True)
        context.view_layer.objects.active = obj

        bpy.ops.object.mode_set(mode="EDIT")

        tool_settings = context.tool_settings
        original_select_mode = tuple(tool_settings.mesh_select_mode)
        try:
            if skip_faces:
                # Face mode, so deselecting a face leaves neighbours sharing its vertices selected
                tool_settings.mesh_select_mode = (False, False, True)

            bpy.ops.mesh.select_all(action="SELECT")

            if skip_faces:
                bm = bmesh.from_edit_mesh(obj.data)
                bm.faces.ensure_lookup_table()
                for face_index in skip_faces:
                    bm.faces[face_index].select_set(False)
                bmesh.update_edit_mesh(obj.data)

            bpy.ops.uv.smart_project(
                angle_limit=1.15192,  # ~66 degrees
                island_margin=margin,
                area_weight=0.0,
                correct_aspect=True,
                scale_to_bounds=True,
            )
        finally:
            tool_settings.mesh_select_mode = original_select_mode

        bpy.ops.object.mode_set(mode=original_mode if original_mode != "EDIT" else "OBJECT")

    def setup_bake_nodes(self, obj, bake_nodes):
        """Add the bake target node to each material, recording (material, active node, added node) in bake_nodes."""
        # A material can fill several slots but must only get one temporary node
        materials = dict.fromkeys(slot.material for slot in obj.material_slots if slot.material is not None)

        for mat in materials:
            if bpy.app.version < (5, 0, 0) and not mat.use_nodes:
                continue

            tree = mat.node_tree
            original_active = tree.nodes.active

            img_node = tree.nodes.new(type="ShaderNodeTexImage")
            bake_nodes.append((mat, original_active, img_node))
            img_node.location = (0, 0)
            img_node.select = True
            tree.nodes.active = img_node

    def restore_original_nodes(self, bake_nodes):
        for mat, original_active, added_node in bake_nodes:
            tree = mat.node_tree
            tree.nodes.remove(added_node)

            if original_active is not None:
                tree.nodes.active = original_active

    def replace_parameter_nodes(self, bake_nodes, parameter_links, value_nodes):
        """Feed the shader parameters from built-in value nodes, because Cycles ignores links from custom nodes.

        Records the replaced links as (tree, from socket, to socket) in parameter_links, and the added nodes as
        (tree, node) in value_nodes.
        """
        for mat, _, _ in bake_nodes:
            tree = mat.node_tree
            links = [
                (tree, link.from_socket, link.to_socket)
                for link in tree.links
                if isinstance(link.from_node, SzShaderNodeParameter) and not link.is_muted
            ]
            for tree, from_socket, to_socket in links:
                value_node = tree.nodes.new("ShaderNodeValue")
                value_nodes.append((tree, value_node))
                value_node.outputs[0].default_value = from_socket.default_value
                parameter_links.append((tree, from_socket, to_socket))
                tree.links.new(value_node.outputs[0], to_socket)

    def restore_parameter_nodes(self, parameter_links, value_nodes):
        for tree, value_node in value_nodes:
            tree.nodes.remove(value_node)

        for tree, from_socket, to_socket in parameter_links:
            tree.links.new(from_socket, to_socket)

    def create_merged_material(self, obj_name, bake_images):
        mat_name = self.get_bake_name(obj_name, self.bake_type)

        if not self.create_new_mesh and mat_name in bpy.data.materials:
            bpy.data.materials.remove(bpy.data.materials[mat_name])

        # default.sps has no normal map
        mat = create_shader("normal.sps" if "NORMAL" in bake_images else "default.sps")
        mat.name = mat_name

        sampler_names = {"DIFFUSE": "DiffuseSampler", "NORMAL": "BumpSampler"}
        for bake_type, image in bake_images.items():
            img_node = mat.node_tree.nodes[sampler_names[bake_type]]
            img_node.image = image
            img_node.texture_properties.embedded = True

        return mat


class AutoLODSettingsMixin:
    """Settings for the auto LOD generation tool."""

    ref_mesh_name: StringProperty(
        name="Reference Mesh",
        description="The mesh to copy and decimate for each LOD level. Usually the highest quality LOD",
    )

    levels: lod_level_enum_flag_prop_factory()

    decimate_method: EnumProperty(
        name="Method",
        description="Decimation method to use",
        items=[
            ("COLLAPSE", "Collapse", "Edge collapse decimation - best general-purpose method"),
            ("UNSUBDIV", "Un-Subdivide", "Reverse subdivision - best for meshes created via subdivision"),
            ("DISSOLVE", "Planar", "Planar decimation - dissolves geometry on flat surfaces"),
        ],
        default="COLLAPSE",
    )

    decimate_step: FloatProperty(
        name="Decimate Step",
        description="Uniform decimation step applied for each LOD level",
        min=0.0,
        max=0.99,
        default=0.6,
    )

    decimate_from_original: BoolProperty(
        name="Decimate from Original",
        description="Always decimate from the reference mesh instead of cascading from the previous LOD",
        default=False,
    )

    use_per_lod_ratios: BoolProperty(
        name="Per-LOD Ratios",
        description="Use individual settings for each LOD level instead of a uniform step",
        default=False,
    )

    per_lod_ratio: FloatVectorProperty(
        size=len(LODLevel),
        name="Ratio",
        description="Decimation ratio for this LOD level (1.0 = no reduction, 0.0 = maximum reduction)",
        min=0.01,
        max=1.0,
        default=(0.90, 0.70, 0.50, 0.30, 0.15),
    )

    per_lod_use_target_tri_count: BoolVectorProperty(
        size=len(LODLevel),
        name="Use Target Tri Count",
        description="Use a target triangle count instead of a ratio",
        default=(False,) * len(LODLevel),
    )

    per_lod_target_tri_count: IntVectorProperty(
        size=len(LODLevel),
        name="Target Tris",
        description="Target number of triangles for this LOD level",
        min=4,
        default=(1000,) * len(LODLevel),
    )

    planar_angle_limit: FloatProperty(
        name="Angle Limit",
        description="Maximum angle between face normals for planar decimation",
        min=0.0,
        max=3.14159,
        default=0.087266,
        subtype="ANGLE",
    )

    unsubdiv_iterations: IntProperty(
        name="Iterations", description="Number of un-subdivide iterations", min=1, max=10, default=2
    )

    auto_set_distances: BoolProperty(
        name="Auto-Set LOD Distances",
        description="Automatically calculate and set LOD distances on the parent Drawable based on mesh size",
        default=False,
    )

    auto_merge_materials: BoolProperty(
        name="Merge Materials",
        description="Automatically bake and merge all materials into a single material for each generated LOD, using the Material Merge settings",
        default=False,
    )

    def get_per_lod_ratio_settings(self, lod_level) -> tuple[float, int, bool]:
        """Get the per-LOD ratio settings for a given LODLevel.
        Returns a tuple of (ratio, target_tri_count, use_target_tri_count).
        """
        match lod_level:
            case LODLevel.VERYHIGH:
                lod_level_index = 0
            case LODLevel.HIGH:
                lod_level_index = 1
            case LODLevel.MEDIUM:
                lod_level_index = 2
            case LODLevel.LOW:
                lod_level_index = 3
            case LODLevel.VERYLOW:
                lod_level_index = 4

        return (
            self.per_lod_ratio[lod_level_index],
            self.per_lod_target_tri_count[lod_level_index],
            self.per_lod_use_target_tri_count[lod_level_index],
        )

    def draw_settings(self, context, layout):
        layout.use_property_split = True
        layout.use_property_decorate = False

        col = layout.column()
        col.use_property_split = False
        col.prop(self, "levels")
        layout.separator(factor=0.25)
        self._draw_ref_mesh_prop(context, layout)
        layout.separator(factor=0.25)

        row = layout.row()
        row.prop(self, "decimate_method", expand=True)

        layout.prop(self, "decimate_from_original")

        if self.decimate_method == "DISSOLVE":
            layout.prop(self, "planar_angle_limit")
        elif self.decimate_method == "UNSUBDIV":
            layout.prop(self, "unsubdiv_iterations")
        elif self.decimate_method == "COLLAPSE":
            col = layout.column(align=True)
            col.prop(self, "use_per_lod_ratios")
            if self.use_per_lod_ratios:
                for lod_level_index, lod_level in enumerate(LODLevel):
                    if lod_level.value not in self.levels:
                        continue

                    row = col.row(align=True)
                    if self.per_lod_use_target_tri_count[lod_level_index]:
                        row.prop(
                            self, "per_lod_target_tri_count", index=lod_level_index, text=SOLLUMZ_UI_NAMES[lod_level]
                        )
                    else:
                        row.prop(
                            self, "per_lod_ratio", index=lod_level_index, text=SOLLUMZ_UI_NAMES[lod_level], slider=True
                        )
                    row.prop(
                        self,
                        "per_lod_use_target_tri_count",
                        index=lod_level_index,
                        text="",
                        icon="MESH_DATA",
                        toggle=True,
                    )
            else:
                col.prop(self, "decimate_step")

        layout.separator(factor=0.3)
        col = layout.column(align=True)
        col.prop(self, "auto_set_distances")
        col.prop(self, "auto_merge_materials")

    def _draw_ref_mesh_prop(self, context, layout):
        layout.prop(self, "ref_mesh_name", text="Reference Mesh", icon="MESH_DATA")


class AutoLODSettings(AutoLODSettingsMixin, PropertyGroup):
    """Settings for the auto LOD generation tool."""

    def _on_ref_mesh_update(self, context):
        self.ref_mesh_name = self.ref_mesh.name

    ref_mesh: PointerProperty(
        type=bpy.types.Mesh,
        name="Reference Mesh",
        description="The mesh to copy and decimate for each LOD level. Usually the highest quality LOD",
        update=_on_ref_mesh_update,
    )

    def _draw_ref_mesh_prop(self, context, layout):
        layout.prop(self, "ref_mesh", text="Reference Mesh")

    @classmethod
    def register(cls):
        Scene.sz_auto_lod_settings = PointerProperty(type=AutoLODSettings)

    @classmethod
    def unregister(cls):
        del Scene.sz_auto_lod_settings


class SOLLUMZ_OT_auto_lod(AutoLODSettingsMixin, Operator):
    bl_idname = "sollumz.auto_lod"
    bl_label = "Generate LODs"
    bl_options = {"REGISTER", "UNDO"}
    bl_description = (
        "Generate drawable model LODs via decimation. Supports multiple methods, per-LOD ratios, "
        "and automatic LOD distance calculation"
    )

    @classmethod
    def poll(cls, context):
        return context.active_object is not None and context.active_object.sollum_type == SollumType.DRAWABLE_MODEL

    def draw(self, context):
        self.draw_settings(context, self.layout)

    def execute(self, context):
        aobj = context.active_object
        scene = context.scene

        for prop in AutoLODSettingsMixin.__annotations__.keys():
            if not self.properties.is_property_set(prop):
                setattr(self, prop, getattr(scene.sz_auto_lod_settings, prop))

        if not self.ref_mesh_name:
            self.report(
                {"INFO"}, "No reference mesh specified! You must specify a mesh to use as the highest LOD level!"
            )
            return {"CANCELLED"}

        ref_mesh = bpy.data.meshes.get(self.ref_mesh_name, None)
        if ref_mesh is None:
            self.report({"INFO"}, f"Reference mesh '{self.ref_mesh_name}' does not exist!")
            return {"CANCELLED"}

        lods = self._get_selected_lods_sorted()

        if not lods:
            self.report({"INFO"}, "No LOD levels selected!")
            return {"CANCELLED"}

        obj_lods: LODLevels = aobj.sz_lods

        previous_mode = aobj.mode
        previous_lod_level = obj_lods.active_lod_level
        last_mesh = ref_mesh

        for i, lod_level in enumerate(lods):
            bpy.ops.object.mode_set(mode="OBJECT")

            source_mesh = ref_mesh if self.decimate_from_original else last_mesh
            mesh = source_mesh.copy()
            mesh.name = self._get_lod_mesh_name(aobj.name, lod_level)

            obj_lods.get_lod(lod_level).mesh = mesh
            obj_lods.active_lod_level = lod_level

            self._apply_decimation(context, aobj, lod_level, i, source_mesh)

            last_mesh = mesh

        bpy.ops.object.mode_set(mode="OBJECT")

        if self.auto_merge_materials:
            for lod_level in lods:
                obj_lods.active_lod_level = lod_level
                self._merge_materials(context, aobj, lod_level)

        obj_lods.active_lod_level = previous_lod_level
        bpy.ops.object.mode_set(mode=previous_mode)

        if self.auto_set_distances:
            self._set_auto_distances(aobj, ref_mesh, lods)

        self._report_stats(aobj, lods, obj_lods)

        return {"FINISHED"}

    def _merge_materials(self, context, obj, lod_level: LODLevel):
        """Run material merge bake on the current LOD mesh."""
        if obj.data is None or len(obj.data.materials) <= 1:
            return

        # The LOD mesh must be baked in place, whatever the Material Merge panel settings are
        result = bpy.ops.sollumz.material_merge_bake(bake_type="DIFFUSE", create_new_mesh=False, ignore_alpha=False)
        if result == {"CANCELLED"}:
            self.report({"WARNING"}, f"Material merge failed for {SOLLUMZ_UI_NAMES[lod_level]}")
            return

        # Rename the baked image and material to be unique per LOD level,
        # otherwise the next LOD's bake will delete them (same name).
        lod_suffix = SOLLUMZ_UI_NAMES[lod_level].lower().replace(" ", "_")

        old_image_name = f"{obj.name}_BakedMaterial_DIFFUSE"
        if old_image_name in bpy.data.images:
            bpy.data.images[old_image_name].name = f"{obj.name}_{lod_suffix}_BakedMaterial_DIFFUSE"

        old_mat_name = f"{obj.name}_BakedMaterial_DIFFUSE"
        if old_mat_name in bpy.data.materials:
            bpy.data.materials[old_mat_name].name = f"{obj.name}_{lod_suffix}_MergedMaterial_DIFFUSE"

    def _apply_decimation(self, context, obj, lod_level: LODLevel, index: int, source_mesh):
        """Apply decimation to the active LOD mesh using the modifier API."""
        method = self.decimate_method

        mod = obj.modifiers.new(name="AutoLOD_Decimate", type="DECIMATE")

        if method == "COLLAPSE":
            ratio = self._get_effective_ratio(lod_level, index, source_mesh)
            mod.decimate_type = "COLLAPSE"
            mod.ratio = ratio
            mod.use_collapse_triangulate = True

        elif method == "UNSUBDIV":
            mod.decimate_type = "UNSUBDIV"
            mod.iterations = self.unsubdiv_iterations

        elif method == "DISSOLVE":
            mod.decimate_type = "DISSOLVE"
            mod.angle_limit = self.planar_angle_limit

        try:
            bpy.ops.object.modifier_apply(modifier=mod.name)
        except RuntimeError as e:
            self.report({"WARNING"}, f"Modifier apply failed for {SOLLUMZ_UI_NAMES[lod_level]}: {e}")
            if mod.name in obj.modifiers:
                obj.modifiers.remove(mod)

    def _get_effective_ratio(self, lod_level: LODLevel, index: int, source_mesh) -> float:
        """Calculate the decimation ratio for a given LOD level."""
        if self.use_per_lod_ratios:
            ratio, target_tri_count, use_target_tri_count = self.get_per_lod_ratio_settings(lod_level)
            if use_target_tri_count:
                source_tri_count = get_mesh_tri_count(source_mesh)
                if source_tri_count > 0:
                    return max(0.01, min(1.0, target_tri_count / source_tri_count))
                return 1.0
            else:
                return ratio
        else:
            step = self.decimate_step
            if self.decimate_from_original:
                return max(0.01, 1.0 - step * (index + 1))
            else:
                return 1.0 - step

    def _set_auto_distances(self, obj, ref_mesh, lods: tuple[LODLevel]):
        """Calculate and set LOD distances on the parent Drawable."""
        drawable = find_sollumz_parent(obj, SollumType.DRAWABLE)
        if drawable is None:
            return

        verts = ref_mesh.vertices
        if len(verts) == 0:
            return

        import mathutils

        center = mathutils.Vector((0, 0, 0))
        for v in verts:
            center += v.co
        center /= len(verts)

        radius = max((v.co - center).length for v in verts)
        if radius < 0.01:
            radius = 1.0

        props = drawable.drawable_properties
        dist_map = {
            LODLevel.HIGH: min(9998, round(radius * 10)),
            LODLevel.MEDIUM: min(9998, round(radius * 25)),
            LODLevel.LOW: min(9998, round(radius * 50)),
            LODLevel.VERYLOW: min(9998, round(radius * 100)),
        }

        attr_map = {
            LODLevel.HIGH: "lod_dist_high",
            LODLevel.MEDIUM: "lod_dist_med",
            LODLevel.LOW: "lod_dist_low",
            LODLevel.VERYLOW: "lod_dist_vlow",
        }

        for lod_level in lods:
            attr = attr_map.get(lod_level)
            if attr:
                setattr(props, attr, float(dist_map[lod_level]))

    def _report_stats(self, obj, lods: tuple[LODLevel], obj_lods: LODLevels):
        """Report triangle/vertex counts for each generated LOD."""
        stats = []
        for lod_level in lods:
            mesh = obj_lods.get_lod(lod_level).mesh
            if mesh is not None:
                tri_count = get_mesh_tri_count(mesh)
                stats.append(f"{SOLLUMZ_UI_NAMES[lod_level]}: {tri_count} tris, {len(mesh.vertices)} verts")

        if stats:
            self.report({"INFO"}, "LODs generated - " + " | ".join(stats))

    def _get_lod_mesh_name(self, obj_name: str, lod_level: LODLevel):
        return f"{obj_name}.{SOLLUMZ_UI_NAMES[lod_level].lower()}"

    def _get_selected_lods_sorted(self) -> tuple[LODLevel]:
        return tuple(lod for lod in LODLevel if lod in self.levels)
