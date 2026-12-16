"""Build live UV0 frames for skinned triangle meshes. Only seam membership is static."""
from __future__ import annotations

from typing import TypeAlias

import bpy
import numpy as np
from numpy.typing import NDArray

from character_node_graph import math_node, node

ISLAND: str = 'ef_uv_island'
TANGENT: str = 'ef_corner_tangent'
# Signed UV winding stays in [-1, 1]. Offset mirrored objects to keep the two ranges disjoint.
MIRROR_OFFSET: float = 4.
SECTION: str = 'Live tangent frame'
Node: TypeAlias = bpy.types.Node
Socket: TypeAlias = bpy.types.NodeSocket
Tree: TypeAlias = bpy.types.NodeTree


def _islands(mesh: bpy.types.Mesh) -> NDArray[np.int32]:
    """Split mirrored and discontinuous corner fans using Blender's reference basis."""
    count: int = len(mesh.loops)
    vertex: NDArray[np.int32] = np.empty(count, dtype=np.int32)
    mesh.loops.foreach_get('vertex_index', vertex)
    sign: NDArray[np.float32] = np.empty(count, dtype=np.float32)
    tangent: NDArray[np.float32] = np.empty((count, 3), dtype=np.float32)
    mesh.calc_tangents(uvmap='UV0')
    try:
        mesh.loops.foreach_get('bitangent_sign', sign)
        mesh.loops.foreach_get('tangent', tangent.ravel())
    finally:
        mesh.free_tangents()
    key: NDArray[np.int32] = vertex * 2 + (sign > 0)
    reference: NDArray[np.float32] = np.empty((2 * len(mesh.vertices), 3), dtype=np.float32)
    reference[key] = tangent
    split: NDArray[np.bool_] = np.any(reference[key] != tangent, axis=1)
    if split.any():
        _, extra = np.unique(np.column_stack((key[split], tangent[split])), axis=0, return_inverse=True)
        key[split] = len(reference) + extra.ravel()
    # Isolated zero-area UV fans default to +X. A collapsed geometric fan can instead be zero.
    uv: NDArray[np.float32] = np.empty((count // 3, 3, 2), dtype=np.float32)
    mesh.uv_layers['UV0'].uv.foreach_get('vector', uv.ravel())
    du, dv = (uv[:, 1:] - uv[:, :1]).transpose(1, 0, 2)
    area: NDArray[np.float32] = du[:, 0] * dv[:, 1] - du[:, 1] * dv[:, 0]
    valid: NDArray[np.bool_] = np.zeros(int(key.max()) + 1, dtype=np.bool_)
    valid[key[np.repeat(area != 0, 3)]] = True
    result: NDArray[np.int32] = np.where(sign > 0, key + 1, -key - 1).astype(np.int32)
    result[~valid[key] & np.all(tangent == (1., 0., 0.), axis=1)] = 0
    return result


def store_islands(mesh: bpy.types.Mesh) -> None:
    if ISLAND in mesh.attributes or TANGENT in mesh.attributes:
        raise ValueError(f'UV frame attribute already present on {mesh.name}')
    groups: NDArray[np.int32] = _islands(mesh)
    mesh.attributes.new(ISLAND, 'INT', 'CORNER').data.foreach_set('value', groups)


def field(tree: Tree, name: str, data_type: str) -> Node:
    result: Node = node(tree, 'GeometryNodeInputNamedAttribute', name, SECTION)
    result.data_type = data_type
    result.inputs['Name'].default_value = name
    return result


def vector(tree: Tree, op: str, first: Socket, second: Socket | float | None) -> Socket:
    result: Node = node(tree, 'ShaderNodeVectorMath', '', SECTION)
    result.operation = op
    tree.links.new(first, result.inputs[0])
    if isinstance(second, Socket):
        tree.links.new(second, result.inputs['Scale'] if op == 'SCALE' else result.inputs[1])
    elif second is not None:
        result.inputs['Scale'].default_value = second
    return result.outputs['Value' if op == 'DOT_PRODUCT' else 'Vector']


def xyz(tree: Tree, source: Socket) -> tuple[Socket, Socket, Socket]:
    split: Node = node(tree, 'ShaderNodeSeparateXYZ', 'Components', SECTION)
    tree.links.new(source, split.inputs[0])
    return split.outputs[0], split.outputs[1], split.outputs[2]


def _edge(tree: Tree, source: Socket, index: Socket) -> Socket:
    lookup: Node = node(tree, 'GeometryNodeFieldAtIndex', 'Adjacent corner', SECTION)
    lookup.data_type = 'FLOAT_VECTOR'
    lookup.domain = 'CORNER'
    tree.links.new(source, lookup.inputs['Value'])
    tree.links.new(index, lookup.inputs['Index'])
    return vector(tree, 'SUBTRACT', lookup.outputs[0], source)


def _project(tree: Tree, normal: Socket, direction: Socket) -> Socket:
    extent: Socket = vector(tree, 'DOT_PRODUCT', direction, normal)
    offset: Socket = vector(tree, 'SCALE', normal, extent)
    return vector(tree, 'NORMALIZE', vector(tree, 'SUBTRACT', direction, offset), None)


def _weighted_derivative(tree: Tree) -> Socket:
    """Weight the normal-plane UV derivative by each posed corner angle."""
    point: Socket = node(tree, 'GeometryNodeInputPosition', 'Posed position', SECTION).outputs[0]
    normal: Socket = node(tree, 'GeometryNodeInputNormal', 'Split normal', SECTION).outputs[0]
    uv: Socket = field(tree, 'UV0', 'FLOAT_VECTOR').outputs['Attribute']
    edges: list[tuple[Socket, Socket]] = []
    for offset in (1, -1):
        corner: Node = node(tree, 'GeometryNodeOffsetCornerInFace', f'Corner {offset:+d}', SECTION)
        corner.inputs['Offset'].default_value = offset
        edges.append((_edge(tree, point, corner.outputs[0]), _edge(tree, uv, corner.outputs[0])))
    (a, du), (b, dv) = edges
    cosine: Socket = vector(tree, 'DOT_PRODUCT', _project(tree, normal, a), _project(tree, normal, b))
    angle: Socket = math_node(tree, 'ARCCOSINE', cosine, 0., 'Corner angle', SECTION)
    area: Socket = xyz(tree, vector(tree, 'CROSS_PRODUCT', du, dv))[2]
    orientation: Socket = math_node(tree, 'SIGN', area, 0., 'UV winding', SECTION)
    weight: Socket = math_node(tree, 'MULTIPLY', angle, orientation, 'Signed weight', SECTION)
    u: Socket = vector(tree, 'SCALE', a, xyz(tree, dv)[1])
    v: Socket = vector(tree, 'SCALE', b, xyz(tree, du)[1])
    return vector(tree, 'SCALE', _project(tree, normal, vector(tree, 'SUBTRACT', u, v)), weight)


def _pack(tree: Tree, label: str, unit: Socket, sign: Socket) -> Socket:
    pack: Node = node(tree, 'FunctionNodeCombineColor', label, SECTION)
    for value, channel in zip((*xyz(tree, unit), sign), pack.inputs, strict=True):
        tree.links.new(value, channel)
    return pack.outputs[0]


def _render_basis(tree: Tree, direction: Socket, handedness: Socket) -> Socket:
    """EEVEE transforms corners before interpolation. Cycles transforms the mapped normal afterwards."""
    owner: Node = node(tree, 'GeometryNodeSelfObject', 'Receiver', SECTION)
    info: Node = node(tree, 'GeometryNodeObjectInfo', 'Receiver to world', SECTION)
    info.transform_space = 'ORIGINAL'
    tree.links.new(owner.outputs[0], info.inputs['Object'])
    inverse: Node = node(tree, 'FunctionNodeInvertMatrix', 'World to receiver', SECTION)
    transpose: Node = node(tree, 'FunctionNodeTransposeMatrix', 'Normal matrix', SECTION)
    transform: Node = node(tree, 'FunctionNodeTransformDirection', 'World tangent', SECTION)
    parity: Node = node(tree, 'FunctionNodeMatrixDeterminant', 'Object parity', SECTION)
    tree.links.new(info.outputs['Transform'], parity.inputs[0])
    tree.links.new(info.outputs['Transform'], inverse.inputs[0])
    tree.links.new(inverse.outputs[0], transpose.inputs[0])
    tree.links.new(transpose.outputs[0], transform.inputs['Transform'])
    tree.links.new(direction, transform.inputs['Direction'])
    unit: Socket = vector(tree, 'NORMALIZE', transform.outputs[0], None)
    mirror: Socket = math_node(tree, 'SIGN', parity.outputs[0], 0., 'Mirrored transform', SECTION)
    sign: Socket = math_node(tree, 'MULTIPLY', mirror, handedness, 'Bitangent sign', SECTION)
    negative: Socket = math_node(tree, 'LESS_THAN', mirror, 0., 'Reflected object', SECTION)
    offset: Socket = math_node(tree, 'MULTIPLY', negative, MIRROR_OFFSET, 'Mirror tag', SECTION)
    tagged: Socket = math_node(tree, 'ADD', sign, offset, 'World winding', SECTION)
    return _pack(tree, 'World tangent and sign', unit, tagged)


def geometry_tree(name: str) -> Tree:
    tree: Tree = bpy.data.node_groups.new(name, 'GeometryNodeTree')
    for direction in ('INPUT', 'OUTPUT'):
        tree.interface.new_socket(name='Geometry', in_out=direction, socket_type='NodeSocketGeometry')
    return tree


def tangent_basis() -> Tree:
    tree: Tree = geometry_tree('EF Live UV Basis')
    entry: Node = node(tree, 'NodeGroupInput', 'Posed mesh', SECTION)
    output: Node = node(tree, 'NodeGroupOutput', 'Mesh with UV frame', SECTION)
    key: Socket = field(tree, ISLAND, 'INT').outputs[0]
    summed: Node = node(tree, 'GeometryNodeAccumulateField', 'Sum per corner fan', SECTION)
    summed.domain = 'CORNER'
    summed.data_type = 'FLOAT_VECTOR'
    tree.links.new(_weighted_derivative(tree), summed.inputs['Value'])
    tree.links.new(key, summed.inputs['Group ID'])
    select: Node = node(tree, 'GeometryNodeSwitch', 'Isolated UV fan', SECTION)
    select.input_type = 'VECTOR'
    select.inputs['False'].default_value = (1., 0., 0.)
    tree.links.new(math_node(tree, 'ABSOLUTE', key, 0., 'Usable UV fan', SECTION), select.inputs['Switch'])
    tree.links.new(summed.outputs['Total'], select.inputs['True'])
    positive: Socket = math_node(tree, 'GREATER_THAN', key, 0., 'Positive winding', SECTION)
    sign: Socket = math_node(tree, 'SUBTRACT', math_node(tree, 'MULTIPLY', positive, 2., '', SECTION),
                             1., 'UV parity', SECTION)
    store: Node = node(tree, 'GeometryNodeStoreNamedAttribute', TANGENT, SECTION)
    store.domain = 'CORNER'
    store.data_type = 'FLOAT_COLOR'
    store.inputs['Name'].default_value = TANGENT
    tree.links.new(entry.outputs[0], store.inputs['Geometry'])
    tree.links.new(_render_basis(tree, select.outputs[0], sign), store.inputs['Value'])
    tree.links.new(store.outputs[0], output.inputs[0])
    return tree
