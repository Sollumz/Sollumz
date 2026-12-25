# Source: https://github.com/patmo141/object_bounding_box

# Copyright (C) 2015  Patrick Moore  patrick.moore.bu@gmail.com

# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.

# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.

from functools import cache
from typing import Iterable
import bpy
import bmesh
import math
import time
from mathutils import Vector, Matrix
import numpy as np


def bbox_orient(bme_verts, mx):
    """
    takes a lsit of BMverts ora  list of vectors
    """
    if hasattr(bme_verts[0], "co"):
        verts = [mx @ v.co for v in bme_verts]
    else:
        verts = [mx @ v for v in bme_verts]

    xs = [v[0] for v in verts]
    ys = [v[1] for v in verts]
    zs = [v[2] for v in verts]

    return (min(xs), max(xs), min(ys), max(ys), min(zs), max(zs))


def bbox_vol(box: tuple[float, float, float, float, float, float]) -> float:

    V = max(box[1] - box[0], 0.0001) * max(box[3] - box[2], 0.0001) * max(box[5] - box[4], 0.0001)

    return V


def box_coords(box):
    """
    returns vertices in same configuration as default cube in blender
    easy to asign v.co of a cube primitive
    """
    coords = [Vector((box[0], box[2], box[4])),
              Vector((box[0], box[2], box[5])),
              Vector((box[0], box[3], box[4])),
              Vector((box[0], box[3], box[5])),
              Vector((box[1], box[2], box[4])),
              Vector((box[1], box[2], box[5])),
              Vector((box[1], box[3], box[4])),
              Vector((box[1], box[3], box[5])),
              ]

    return coords


def get_obb_extents(obb):
    np_obb = np.array(obb, dtype=Vector)
    return Vector(np_obb.min(axis=0)), Vector(np_obb.max(axis=0))

@cache
def generate_vectors_structured(num_samples: int):
    """Generates vectors around the sphere, at regular intervals."""
    # Uses the Fibonnaci lattice to generate evenly distributed points on a sphere
    # https://arxiv.org/pdf/0912.4540.pdf
    # https://extremelearning.com.au/how-to-evenly-distribute-points-on-a-sphere-more-effectively-than-the-canonical-fibonacci-lattice/
    golden_ratio = (1 + 5 ** 0.5) / 2.0
    i = np.arange(0, num_samples)
    theta = np.arccos(1 - (2 * (i + 0.5)) / num_samples)
    phi = 2 * np.pi * i / golden_ratio

    vectors = np.empty((num_samples, 3))
    vectors[:, 0] = np.sin(theta) * np.cos(phi)
    vectors[:, 1] = np.cos(theta)
    vectors[:, 2] = np.sin(theta) * np.sin(phi)
    return [Vector(vector[:]).freeze() for vector in vectors]


def rotation_matrices(axis: Vector, angles: list[float]) -> np.ndarray:
    """Batched equivalent of ``Matrix.Rotation(angle, 3, axis)``. Returns an array of shape (len(angles), 3, 3)."""
    x, y, z = axis
    cross = np.array([[0, -z, y], [z, 0, -x], [-y, x, 0]])
    sin = np.sin(angles)[:, np.newaxis, np.newaxis]
    cos = np.cos(angles)[:, np.newaxis, np.newaxis]
    # Rodrigues' rotation formula
    return np.eye(3) + sin * cross + (1 - cos) * (cross @ cross)


def get_obb(verts: Iterable[Vector], num_samples: int, angle_step: int) -> tuple[list[Vector], Matrix]:
    world_mx = Matrix.Identity(4)
    scale = world_mx.to_scale()
    trans = world_mx.to_translation()

    tr_mx = Matrix.Identity(4)
    sc_mx = Matrix.Identity(4)

    tr_mx[0][3], tr_mx[1][3], tr_mx[2][3] = trans[0], trans[1], trans[2]
    sc_mx[0][0], sc_mx[1][1], sc_mx[2][2] = scale[0], scale[1], scale[2]
    r_mx = world_mx.to_quaternion().to_matrix().to_4x4()

    bme = bmesh.new()

    for vert in verts:
        bme.verts.new(vert)

    convex_hull = bmesh.ops.convex_hull(
        bme, input=bme.verts, use_existing_faces=True, )
    total_hull = convex_hull["geom"]

    hull_verts = [item.co.copy() for item in total_hull if hasattr(item, "co")]

    bme.free()

    min_mx = Matrix.Identity(4)
    min_box = bbox_orient(hull_verts, min_mx)
    min_V = bbox_vol(min_box)
    # Iterate through all degrees to obtain a more predictable result

    axes = generate_vectors_structured(num_samples)

    angles = [math.pi * n / 360 for n in range(0, 720, angle_step)]
    min_axis_angle = None
    hull_coords = np.array(hull_verts, dtype=np.float64).T

    # Test all angles of an axis at once
    for axis in axes:
        rotations = rotation_matrices(axis, angles)
        rotated = (rotations.reshape(-1, 3) @ hull_coords).reshape(len(angles), 3, -1)
        sizes = np.maximum(rotated.max(axis=2) - rotated.min(axis=2), 0.0001)
        volumes = sizes.prod(axis=1)

        best = int(volumes.argmin())
        if volumes[best] < min_V:
            min_V = volumes[best]
            min_axis_angle = axis, angles[best]

    if min_axis_angle is not None:
        axis, angle = min_axis_angle
        min_mx = Matrix.Rotation(angle, 4, axis)
        min_box = bbox_orient(hull_verts, min_mx)

    fmx = tr_mx @ r_mx @ min_mx.inverted_safe() @ sc_mx

    box_verts = box_coords(min_box)

    return box_verts, fmx
