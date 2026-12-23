from math import radians

import pytest
from mathutils import Euler, Quaternion

from ..shared.math import is_z_only_rotation


@pytest.mark.parametrize(
    "euler_degrees, expected",
    [
        ((0, 0, 0), True),
        ((0, 0, 90), True),
        ((0, 0, 180), True),
        ((0, 0, -135), True),
        ((180, 180, 0), True),  # same as 180 degrees on Z
        ((1, 0, 0), False),
        ((0, 1, 0), False),
        ((180, 0, 0), False),
        ((90, 0, 90), False),
    ],
)
def test_is_z_only_rotation(euler_degrees: tuple[float, float, float], expected: bool):
    rotation = Euler([radians(d) for d in euler_degrees]).to_quaternion()
    assert is_z_only_rotation(rotation) == expected
    assert is_z_only_rotation(rotation.inverted()) == expected
    assert is_z_only_rotation(-rotation) == expected


def test_is_z_only_rotation_ignores_float_noise():
    assert is_z_only_rotation(Quaternion((1.0, 1e-6, -1e-6, 0.0)))
