"""Preserve static scene affine placement without changing shared mesh data."""
from __future__ import annotations

import math

import bpy
from mathutils import Matrix


def assign_scene_world_matrix(obj: bpy.types.Object, world: Matrix,
                              collection: bpy.types.Collection) -> None:
    """Store shear in the parent inverse while keeping editable TRS channels."""
    if len(world) != 4 or len(world.col) != 4 or any(not math.isfinite(value) for row in world for value in row):
        raise ValueError(f"Scene placement requires a finite 4x4 matrix: object={obj.name}")
    if any(abs(world[3][index] - expected) > 1e-7
           for index, expected in enumerate((0., 0., 0., 1.))):
        raise ValueError(f"Scene placement requires an affine matrix: object={obj.name}")
    if obj.constraints or (obj.parent is not None and obj.parent_type != 'OBJECT'):
        raise ValueError(f"Scene placement requires unconstrained object parenting: object={obj.name}")
    parent_world = Matrix.Identity(4) if obj.parent is None else obj.parent.matrix_world.copy()
    parent_inverse = Matrix.Identity(4) if obj.parent is None else obj.matrix_parent_inverse.copy()
    try:
        local = (parent_world @ parent_inverse).inverted() @ world
    except ValueError as error:
        raise ValueError(f"Scene placement parent space is singular: object={obj.name}") from error
    basis = Matrix.LocRotScale(*local.decompose())
    residual = max(abs(local[row][column] - basis[row][column])
                   for row in range(3) for column in range(3))
    magnitude = max(1., *(abs(local[row][column]) for row in range(3) for column in range(3)))
    if residual <= 1e-6 * magnitude:
        obj.matrix_basis = basis
        return
    obj.matrix_basis = basis
    try:
        basis_inverse = obj.matrix_basis.inverted()
    except ValueError as error:
        raise ValueError(f"Sheared scene placement has singular TRS channels: object={obj.name}") from error
    if obj.parent is None:
        anchor = bpy.data.objects.new(obj.name + ' Affine Space', None)
        collection.objects.link(anchor)
        anchor['endfield_affine_space'] = 'static_source_shear_parent_inverse/1'
        obj.parent = anchor
    # Preserve the old parent space, including its existing inverse binding.
    obj.matrix_parent_inverse = parent_inverse @ local @ basis_inverse
