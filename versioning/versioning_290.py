"""Handle changes between 2.9.0 and 2.10.0."""

from bpy.types import (
    BlendData,
    Text,
)


def update_map_data_group_uuids(text: Text):
    # Auto-partitioned leaves were created without their group UUID, which left their parent not editable
    for group in text.sz_maps.groups:
        for map_data in group.maps:
            if not map_data.map_group_uuid:
                map_data.map_group_uuid = group.uuid


def do_versions(data_version: int, data: BlendData):
    if data_version < 12:
        for text in data.texts:
            update_map_data_group_uuids(text)
