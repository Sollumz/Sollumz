from mathutils import Quaternion, Vector


def is_z_only_rotation(rotation: Quaternion) -> bool:
    """Whether the rotation is only around the Z axis, i.e. it does not tilt the up vector."""
    # The vector part of the quaternion is parallel to the rotation axis, so X and Y are zero when rotating only
    # around Z. The tolerance is a tilt of ~0.01 degrees, to ignore floating-point noise from decomposed matrices.
    return abs(rotation.x) <= 1e-4 and abs(rotation.y) <= 1e-4


def distance_point_to_line(start: Vector, end: Vector, point: Vector) -> float:
    L = (end - start).length
    if L == 0.0:
        return (point - start).length
    A = (point - start).cross(point - end).length
    return A / L
