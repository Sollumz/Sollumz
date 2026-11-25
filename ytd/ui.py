import bpy
from bpy.types import (
    Menu,
    Panel,
    UILayout,
    UIList,
    Image,
    ShaderNodeTexImage,
)

from ..shared.multiselection import MultiSelectUIListMixin, multiselect_ui_draw_list
from ..shared.texture_compressor.properties import auto_compressor_preset_text
from ..sollumz_ui import NoVisibilityToggle
from .operators import (
    selection as txd_select_ops,
)
from .operators import (
    gtxd as gtxd_ops,
)
from .operators import (
    txd as txd_ops,
)
from .properties import get_selected_gtxd
from .utils import (
    get_selected_txd,
    get_selected_txd_source,
    get_selected_txd_source_image,
    get_selected_txd_texture,
)
from .properties import get_texture_name


class SOLLUMZ_PT_texture_settings(Panel):
    bl_idname = "SOLLUMZ_PT_texture_settings"
    bl_label = "Texture Settings"
    bl_space_type = "PROPERTIES"
    bl_region_type = "HEADER"
    bl_ui_units_x = 14

    def draw(self, context):
        image = getattr(context, "sz_texture_image", None)
        if image is None:
            return

        parameter_node = getattr(context, "sz_texture_parameter_node", None)
        parameter_name = parameter_node.name if parameter_node is not None else None
        draw_texture_settings(self.layout, context, image, parameter_name, show_texture_name=True)


def draw_texture_settings(
    layout: UILayout, context, image: Image, parameter_name: str | None = None, show_texture_name: bool = False
):
    tex_name = get_texture_name(image)
    w, h = image.size
    res_label = f"{w} × {h}"
    if image.sz_is_hd:
        levels = image.sz_hd_downscale_levels
        lo_w, lo_h = max(1, w >> levels), max(1, h >> levels)
        res_label += f"  →  {lo_w} × {lo_h}"

    layout.use_property_split = True
    layout.use_property_decorate = False
    row = layout.row(align=True)
    if show_texture_name:
        subrow = row.row(align=True)
        subrow.alignment = "LEFT"
        subrow.label(text=tex_name)
    subrow = row.row(align=True)
    subrow.alignment = "RIGHT"
    subrow.label(text=res_label)
    col = layout.column(align=False, heading="HD")
    row = col.row(align=True)
    sub = row.row(align=True)
    sub.prop(image, "sz_is_hd", text="")
    sub = sub.row(align=True)
    sub.active = image.sz_is_hd
    sub.prop(image, "sz_hd_downscale_levels", text="Downscale")
    if bpy.app.version >= (4, 1, 0):
        placeholder = auto_compressor_preset_text(context, image, tex_name, parameter_name)
        layout.prop(image, "sz_compressor_preset", placeholder=placeholder)
    else:
        layout.prop(image, "sz_compressor_preset")


def draw_texture_settings_popover_button(
    layout: UILayout, image: Image, parameter_node: ShaderNodeTexImage | None = None
):
    row = layout.row(align=True)
    subrow = row.row(align=True)
    subrow.scale_x = 0.65
    subrow.alignment = "RIGHT"
    subrow.prop(image, "sz_is_hd", toggle=True, text="HD")
    row.context_pointer_set("sz_texture_image", image)
    if parameter_node is not None:
        row.context_pointer_set("sz_texture_parameter_node", parameter_node)
    row.popover(SOLLUMZ_PT_texture_settings.bl_idname, text="", icon="DOWNARROW_HLT")


class SOLLUMZ_UL_txd_list(MultiSelectUIListMixin, UIList):
    bl_idname = "SOLLUMZ_UL_txd_list"
    multiselect_operator = txd_select_ops.SOLLUMZ_OT_txd_select_one.bl_idname
    default_item_icon = "TEXTURE"

    def draw_item_extra(self, context, layout: UILayout, data, item, icon, active_data, active_propname, index):
        if any(t.image and t.image.sz_is_hd for t in item.textures):
            row = layout.row(align=True)
            row.alignment = "RIGHT"
            row.active = False
            row.label(text="HD")


class SOLLUMZ_UL_txd_texture_list(MultiSelectUIListMixin, UIList):
    bl_idname = "SOLLUMZ_UL_txd_texture_list"
    multiselect_operator = txd_select_ops.SOLLUMZ_OT_txd_texture_select_one.bl_idname
    default_item_icon = "IMAGE_DATA"
    name_prop = "name"
    name_editable = False

    # TODO(multiselect): need better way to customize draw_item contents without copying all the boilerplate
    def draw_item(self, context, layout: UILayout, data, item, icon, active_data, active_propname, index):
        from ..shared.multiselection import MultiSelectCollection, MultiSelectFilterOptions

        multiselect_collection_name = active_propname[:-21]  # remove '_active_index_for_ui_' suffix

        filter_opts = MultiSelectFilterOptions(
            self.filter_name,
            self.use_filter_sort_reverse,
            self.use_filter_sort_alpha,
            self.use_filter_invert,
        )
        self_cls = type(self)
        if f"{multiselect_collection_name}_{self.list_id}" not in self_cls.last_filter_options:
            self_cls.last_filter_options[f"{multiselect_collection_name}_{self.list_id}"] = filter_opts

        collection: MultiSelectCollection = getattr(data, multiselect_collection_name)
        icon = self.get_item_icon(item)
        match icon:
            case str():
                icon_str, icon_value = icon, 0
            case int():
                icon_str, icon_value = "NONE", icon
            case _:
                raise ValueError(f"Invalid item icon. Only str or int supported, got '{icon}'")

        selection_indices = collection.selection_indices
        is_selected = len(selection_indices) > 1 and any(i.index == index for i in selection_indices)
        is_active = index == collection.active_index
        layout.active = len(selection_indices) <= 1 or is_selected

        if is_active:
            layout.label(text="", icon=icon_str, icon_value=icon_value)
        else:
            row = layout.row(align=True)
            row.alignment = "LEFT"
            op = row.operator(
                self.multiselect_operator,
                text="",
                icon=icon_str,
                icon_value=icon_value,
                emboss=is_selected or is_active,
            )
            op.index = index
            filter_opts.apply_to_operator(op)

        self.draw_item_extra(context, layout, data, item, icon, active_data, active_propname, index)

    def draw_item_extra(self, context, layout: UILayout, data, item, icon, active_data, active_propname, index):
        row = layout.row(align=True)
        row.template_ID(item, "image", open="image.open")
        if image := item.image:
            subrow = row.row(align=True)
            subrow.alignment = "RIGHT"
            draw_texture_settings_popover_button(subrow, image)

    def get_item_icon(self, item) -> str | int:
        return UILayout.icon(item.image) if item.image is not None else "ERROR"


class SOLLUMZ_UL_txd_source_list(MultiSelectUIListMixin, UIList):
    bl_idname = "SOLLUMZ_UL_txd_source_list"
    multiselect_operator = txd_select_ops.SOLLUMZ_OT_txd_source_select_one.bl_idname
    default_item_icon = "IMAGE_DATA"

    def draw_item(self, context, layout: UILayout, data, item, icon, active_data, active_propname, index):
        from ..shared.multiselection import MultiSelectCollection, MultiSelectFilterOptions

        multiselect_collection_name = active_propname[:-21]  # remove '_active_index_for_ui_' suffix

        filter_opts = MultiSelectFilterOptions(
            self.filter_name,
            self.use_filter_sort_reverse,
            self.use_filter_sort_alpha,
            self.use_filter_invert,
        )
        self_cls = type(self)
        if f"{multiselect_collection_name}_{self.list_id}" not in self_cls.last_filter_options:
            self_cls.last_filter_options[f"{multiselect_collection_name}_{self.list_id}"] = filter_opts

        collection: MultiSelectCollection = getattr(data, multiselect_collection_name)
        # The source_type dropdown already shows the icon
        # icon = self.get_item_icon(item)
        # match icon:
        #     case str():
        #         icon_str, icon_value = icon, 0
        #     case int():
        #         icon_str, icon_value = "NONE", icon
        #     case _:
        #         raise ValueError(f"Invalid item icon. Only str or int supported, got '{icon}'")

        selection_indices = collection.selection_indices
        is_selected = len(selection_indices) > 1 and any(i.index == index for i in selection_indices)
        # is_active = index == collection.active_index
        layout.active = len(selection_indices) <= 1 or is_selected

        # Don't really have space for the multiselect operator...
        # row = layout.row(align=True)
        # row.alignment = "LEFT"
        # row.scale_x = 0.75
        # if is_active:
        #     row.label(text="")
        # else:
        #     op = row.operator(
        #         self.multiselect_operator,
        #         text="",
        #         emboss=is_selected or is_active,
        #     )
        #     op.index = index
        #     filter_opts.apply_to_operator(op)

        self.draw_item_extra(context, layout, data, item, icon, active_data, active_propname, index)

    def draw_item_extra(self, context, layout: UILayout, data, item, icon, active_data, active_propname, index):
        row = layout.row(align=True)
        row.prop(item, "source_type", text="", icon_only=True)
        match item.source_type:
            case "OBJECT":
                row.prop(item, "object_name", text="")
                row.prop(item, "object_include_children", text="", icon="OUTLINER")
            case "COLLECTION":
                row.prop(item, "collection_name", text="")
                row.prop(item, "collection_include_children", text="", icon="OUTLINER")


class SOLLUMZ_UL_txd_source_image_list(MultiSelectUIListMixin, UIList):
    bl_idname = "SOLLUMZ_UL_txd_source_image_list"
    multiselect_operator = txd_select_ops.SOLLUMZ_OT_txd_source_image_select_one.bl_idname
    default_item_icon = "IMAGE_DATA"

    def draw_item(self, context, layout: UILayout, data, item, icon, active_data, active_propname, index):
        from ..shared.multiselection import MultiSelectCollection, MultiSelectFilterOptions

        multiselect_collection_name = active_propname[:-21]  # remove '_active_index_for_ui_' suffix

        filter_opts = MultiSelectFilterOptions(
            self.filter_name,
            self.use_filter_sort_reverse,
            self.use_filter_sort_alpha,
            self.use_filter_invert,
        )
        self_cls = type(self)
        if f"{multiselect_collection_name}_{self.list_id}" not in self_cls.last_filter_options:
            self_cls.last_filter_options[f"{multiselect_collection_name}_{self.list_id}"] = filter_opts

        collection: MultiSelectCollection = getattr(data, multiselect_collection_name)
        icon = self.get_item_icon(item)
        match icon:
            case str():
                icon_str, icon_value = icon, 0
            case int():
                icon_str, icon_value = "NONE", icon
            case _:
                raise ValueError(f"Invalid item icon. Only str or int supported, got '{icon}'")

        selection_indices = collection.selection_indices
        is_selected = len(selection_indices) > 1 and any(i.index == index for i in selection_indices)
        is_active = index == collection.active_index
        layout.active = len(selection_indices) <= 1 or is_selected

        if is_active:
            layout.label(text="", icon=icon_str, icon_value=icon_value)
        else:
            row = layout.row(align=True)
            row.alignment = "LEFT"
            op = row.operator(
                self.multiselect_operator,
                text="",
                icon=icon_str,
                icon_value=icon_value,
                emboss=is_selected or is_active,
            )
            op.index = index
            filter_opts.apply_to_operator(op)

        self.draw_item_extra(context, layout, data, item, icon, active_data, active_propname, index)

    def draw_item_extra(self, context, layout: UILayout, data, item, icon, active_data, active_propname, index):
        layout.prop(item, "use", text="")
        layout.label(text=item.image.name)

    def get_item_icon(self, item) -> str | int:
        return UILayout.icon(item.image) if item.image is not None else "ERROR"


class SOLLUMZ_MT_txd_list_context_menu(Menu):
    bl_label = "Texture Dictionaries Specials"
    bl_idname = "SOLLUMZ_MT_txd_list_context_menu"

    def draw(self, _context):
        layout = self.layout
        op0 = layout.operator(txd_select_ops.SOLLUMZ_OT_txd_select_all.bl_idname, text="Select All")
        op1 = layout.operator(txd_select_ops.SOLLUMZ_OT_txd_select_invert.bl_idname, text="Invert")
        if filter_opts := SOLLUMZ_UL_txd_list.last_filter_options.get("texture_dictionaries_tool_panel", None):
            filter_opts.apply_to_operator(op0)
            filter_opts.apply_to_operator(op1)


class SOLLUMZ_MT_txd_texture_list_context_menu(Menu):
    bl_label = "Textures Specials"
    bl_idname = "SOLLUMZ_MT_txd_texture_list_context_menu"

    def draw(self, _context):
        layout = self.layout

        layout.operator(txd_ops.SOLLUMZ_OT_txd_add_textures_from_dds.bl_idname)
        layout.separator()
        op0 = layout.operator(txd_select_ops.SOLLUMZ_OT_txd_texture_select_all.bl_idname, text="Select All")
        op1 = layout.operator(txd_select_ops.SOLLUMZ_OT_txd_texture_select_invert.bl_idname, text="Invert")
        if filter_opts := SOLLUMZ_UL_txd_texture_list.last_filter_options.get("textures_tool_panel", None):
            filter_opts.apply_to_operator(op0)
            filter_opts.apply_to_operator(op1)


class SOLLUMZ_MT_txd_source_list_context_menu(Menu):
    bl_label = "Texture Sources Specials"
    bl_idname = "SOLLUMZ_MT_txd_source_list_context_menu"

    def draw(self, _context):
        layout = self.layout
        op0 = layout.operator(txd_select_ops.SOLLUMZ_OT_txd_source_select_all.bl_idname, text="Select All")
        op1 = layout.operator(txd_select_ops.SOLLUMZ_OT_txd_source_select_invert.bl_idname, text="Invert")
        if filter_opts := SOLLUMZ_UL_txd_source_list.last_filter_options.get("sources_tool_panel", None):
            filter_opts.apply_to_operator(op0)
            filter_opts.apply_to_operator(op1)


class SOLLUMZ_MT_txd_source_image_list_context_menu(Menu):
    bl_label = "Texture Source Images Specials"
    bl_idname = "SOLLUMZ_MT_txd_source_image_list_context_menu"

    def draw(self, _context):
        layout = self.layout

        layout.operator(txd_ops.SOLLUMZ_OT_txd_source_use_all_images.bl_idname, text="Use All").use = True
        layout.operator(txd_ops.SOLLUMZ_OT_txd_source_use_all_images.bl_idname, text="Use None").use = False
        layout.separator()
        op0 = layout.operator(txd_select_ops.SOLLUMZ_OT_txd_source_image_select_all.bl_idname, text="Select All")
        op1 = layout.operator(txd_select_ops.SOLLUMZ_OT_txd_source_image_select_invert.bl_idname, text="Invert")
        if filter_opts := SOLLUMZ_UL_txd_source_image_list.last_filter_options.get("images_tool_panel", None):
            filter_opts.apply_to_operator(op0)
            filter_opts.apply_to_operator(op1)


class SOLLUMZ_PT_txd_tool_panel(Panel):
    bl_label = "Texture Dictionaries"
    bl_idname = "SOLLUMZ_PT_txd_tool_panel"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_options = {"DEFAULT_CLOSED"}
    bl_category = "Sollumz Tools"
    bl_order = 7

    def draw_header(self, context):
        self.layout.label(text="", icon="TEXTURE")

    def draw(self, context): ...


class TxdToolChildPanel(NoVisibilityToggle):
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_parent_id = SOLLUMZ_PT_txd_tool_panel.bl_idname
    bl_category = SOLLUMZ_PT_txd_tool_panel.bl_category


class SOLLUMZ_PT_txd_list_panel(TxdToolChildPanel, Panel):
    bl_label = "Texture Dictionaries"
    bl_idname = "SOLLUMZ_PT_txd_list_panel"
    bl_options = {"HIDE_HEADER"}
    bl_order = 0

    def draw(self, context):
        list_col, _ = multiselect_ui_draw_list(
            self.layout,
            context.scene.sz_txds.texture_dictionaries,
            txd_ops.SOLLUMZ_OT_txd_create.bl_idname,
            txd_ops.SOLLUMZ_OT_txd_delete.bl_idname,
            SOLLUMZ_UL_txd_list,
            SOLLUMZ_MT_txd_list_context_menu,
            "tool_panel",
        )

        row = list_col.row()
        row.operator(txd_ops.SOLLUMZ_OT_import_ytd.bl_idname, icon="IMPORT")
        row.operator(txd_ops.SOLLUMZ_OT_export_ytd.bl_idname, icon="EXPORT")

        list_col.operator(txd_ops.SOLLUMZ_OT_txd_find_missing.bl_idname, icon="VIEWZOOM")


class SOLLUMZ_PT_txd_textures_panel(TxdToolChildPanel, Panel):
    bl_label = "Textures"
    bl_idname = "SOLLUMZ_PT_txd_textures_panel"
    bl_order = 1

    @classmethod
    def poll(cls, context):
        return get_selected_txd(context) is not None

    def draw(self, context):
        layout = self.layout
        txd = get_selected_txd(context)

        multiselect_ui_draw_list(
            layout,
            txd.textures,
            txd_ops.SOLLUMZ_OT_txd_create_texture.bl_idname,
            txd_ops.SOLLUMZ_OT_txd_delete_texture.bl_idname,
            SOLLUMZ_UL_txd_texture_list,
            SOLLUMZ_MT_txd_texture_list_context_menu,
            "tool_panel",
        )

        tex = get_selected_txd_texture(context)
        if tex is None:
            return

        box = layout.box()
        if tex.image is not None:
            tex_icon = UILayout.icon(tex.image)
            box.template_icon(tex_icon, scale=10.0)
        box.template_ID(tex, "image", open="image.open")

        img = tex.image
        if img is None:
            return

        is_packed = bool(img.packed_files)
        row = box.row(align=True)
        row.context_pointer_set("edit_image", img)
        if is_packed:
            row.operator("image.unpack", text="", icon="PACKAGE")
        else:
            row.operator("image.pack", text="", icon="UGLYPACKAGE")

        subrow = row.row(align=True)
        subrow.enabled = not is_packed
        subrow.prop(img, "filepath", text="")
        subrow.operator("image.reload", text="", icon="FILE_REFRESH")

        draw_texture_settings(box, context, img)


class SOLLUMZ_UL_gtxds_list(UIList):
    bl_idname = "SOLLUMZ_UL_gtxds_list"
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        layout.prop(item, "name", text="", emboss=False, icon="FILE_FOLDER")

class SOLLUMZ_UL_gtxd_list(UIList):
    bl_idname = "SOLLUMZ_UL_gtxd_list"

    duplicate_indices: set[int] = set()
    incomplete_indices: set[int] = set()

    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        is_duplicate = index in self.duplicate_indices
        is_orphan = item.ui_is_orphan and bool(item.parent.strip())
        row = layout.row(align=True)
        if item.ui_tree_depth:
            row.separator(factor=item.ui_tree_depth)
        row.prop(item, "ui_label", text="", emboss=False, icon="TEXTURE")
        if is_duplicate:
            warning = "Duplicate name"
        elif is_orphan:
            warning = "Invalid parent"
        elif index in self.incomplete_indices:
            warning = "No relationship"
        else:
            warning = ""

        row.alert = bool(warning)
        if warning:
            sub = row.row(align=True)
            sub.alignment = "RIGHT"
            sub.label(text=warning, icon="ERROR")

    def filter_items(self, context, data, propname):
        return [], [node.ui_tree_sort_id for node in getattr(data, propname)]


class SOLLUMZ_PT_gtxd_panel(TxdToolChildPanel, Panel):
    bl_label = "GTXD"
    bl_idname = "SOLLUMZ_PT_gtxd_panel"
    bl_options = {"DEFAULT_CLOSED"}
    bl_order = 3

    def draw(self, context):
        layout = self.layout
        scene = context.scene
        gtxd = get_selected_gtxd(context)

        if gtxd is None:
            SOLLUMZ_UL_gtxd_list.duplicate_indices = set()
            SOLLUMZ_UL_gtxd_list.incomplete_indices = set()
        else:
            SOLLUMZ_UL_gtxd_list.duplicate_indices = gtxd_ops.find_duplicate_nodes(gtxd.nodes)
            SOLLUMZ_UL_gtxd_list.incomplete_indices = gtxd_ops.find_incomplete_nodes(gtxd.nodes)

        row = layout.row()
        row.template_list(SOLLUMZ_UL_gtxds_list.bl_idname, "", scene, "sz_gtxds",
                          scene, "sz_gtxd_index", rows=3)
        col = row.column(align=True)
        col.operator(gtxd_ops.SOLLUMZ_OT_gtxd_create.bl_idname, text="", icon="ADD")
        col.operator(gtxd_ops.SOLLUMZ_OT_gtxd_delete.bl_idname, text="", icon="REMOVE")

        if gtxd is not None:
            row = layout.row()
            row.template_list(SOLLUMZ_UL_gtxd_list.bl_idname, "", gtxd, "nodes",
                              gtxd, "node_index", rows=6)
            col = row.column(align=True)
            col.operator(gtxd_ops.SOLLUMZ_OT_gtxd_node_create.bl_idname, text="", icon="ADD")
            col.operator(gtxd_ops.SOLLUMZ_OT_gtxd_node_delete.bl_idname, text="", icon="REMOVE")

        if gtxd is not None and 0 <= gtxd.node_index < len(gtxd.nodes):
            node = gtxd.nodes[gtxd.node_index]
            col = layout.column()
            col.use_property_split = True
            col.use_property_decorate = False
            col.prop(node, "name", text="Name", icon="TEXTURE")
            col.prop(node, "parent", text="Parent", icon="CON_CHILDOF")

        row = layout.row(align=True)
        row.operator(gtxd_ops.SOLLUMZ_OT_gtxd_import.bl_idname, text="Import", icon="IMPORT")
        row.operator(gtxd_ops.SOLLUMZ_OT_gtxd_export.bl_idname, text="Export Meta").file_extension = ".meta"
        row.operator(gtxd_ops.SOLLUMZ_OT_gtxd_export.bl_idname, text="Export XML").file_extension = ".ymt.rbf.xml"


class SOLLUMZ_PT_txd_sources_panel(TxdToolChildPanel, Panel):
    bl_label = "Sources"
    bl_idname = "SOLLUMZ_PT_txd_sources_panel"
    bl_options = {"DEFAULT_CLOSED"}
    bl_order = 2

    @classmethod
    def poll(cls, context):
        return get_selected_txd(context) is not None

    def draw_header(self, context):
        self.layout.operator(txd_ops.SOLLUMZ_OT_txd_refresh_sources.bl_idname, icon="FILE_REFRESH", text="")

    def draw(self, context):
        layout = self.layout
        txd = get_selected_txd(context)

        multiselect_ui_draw_list(
            layout.column(),
            txd.sources,
            txd_ops.SOLLUMZ_OT_txd_create_source.bl_idname,
            txd_ops.SOLLUMZ_OT_txd_delete_source.bl_idname,
            SOLLUMZ_UL_txd_source_list,
            SOLLUMZ_MT_txd_source_list_context_menu,
            "tool_panel",
        )

        src = get_selected_txd_source(context)
        if src is None:
            return

        layout.label(text="Images")
        multiselect_ui_draw_list(
            layout.column(),
            src.images,
            "",
            "",
            SOLLUMZ_UL_txd_source_image_list,
            SOLLUMZ_MT_txd_source_image_list_context_menu,
            "tool_panel",
        )

        img = get_selected_txd_source_image(context)
        if img is None:
            return

        box = layout.box()
        if img.image is not None:
            img_icon = UILayout.icon(img.image)
            box.template_icon(img_icon, scale=10.0)

            w, h = img.image.size
            row = box.row(align=True)
            row.alignment = "RIGHT"
            row.label(text=f"{w} × {h}")
