"""Supply the existing HGRP point and spot adapters without recompiling surface shaders."""
from __future__ import annotations

import bpy

from character_node_graph import node


MODIFIER: str = 'EF Fill Light Inputs'
SECTION: str = 'Live fill lights'
Source = tuple[bpy.types.NodeSocket, int]


def verified_fill_modifier(owner: bpy.types.Object) -> bpy.types.NodesModifier | None:
    """Identify the attribute-only light modifier added after geometry capture."""
    modifier: bpy.types.Modifier | None = owner.modifiers.get(MODIFIER)
    if modifier is None:
        return None
    if (not isinstance(modifier, bpy.types.NodesModifier) or modifier.node_group is None
            or not modifier.node_group.get('endfield_fill_fields')):
        raise AssertionError(f'Invalid fill light modifier: {owner.name}/{MODIFIER}')
    return modifier


def source_modifiers_without_lighting(owner: bpy.types.Object) -> tuple[bpy.types.Modifier, ...]:
    """Exclude only the two verified attribute writers added after shell expansion."""
    fill: bpy.types.NodesModifier | None = verified_fill_modifier(owner)
    receiver: bpy.types.Modifier | None = owner.modifiers.get('EF Live HGRP Shadow Fields')
    if receiver is not None and (
        not isinstance(receiver, bpy.types.NodesModifier) or receiver.node_group is None
        or receiver.node_group.get('shadow_attributes') != 'ef_hgrp_shadow_r,ef_hgrp_shadow_g'
    ):
        raise AssertionError(f'Invalid shadow receiver on source geometry: {owner.name}')
    return tuple(modifier for modifier in owner.modifiers if modifier != fill and modifier != receiver)


def _control(tree: bpy.types.NodeTree, label: str) -> bpy.types.NodeSocket:
    output, = (item for item in tree.nodes if item.type == 'GROUP_OUTPUT' and item.is_active_output)
    link, = output.inputs[label].links
    return link.from_socket


def _transfer(source: Source, destination: bpy.types.NodeSocket) -> None:
    """Accept only the direct, scalar RNA links created by the additional light adapter."""
    socket, index = source
    path: str = socket.path_from_id('default_value')
    curve: bpy.types.FCurve | None = socket.id_data.animation_data.drivers.find(path, index=index)
    if curve is None or curve.mute or len(curve.driver.variables) != 1:
        raise ValueError(f'Missing fill light channel: {socket.id_data.name}/{path}[{index}]')
    original: bpy.types.DriverVariable = curve.driver.variables[0]
    if (original.type != 'SINGLE_PROP' or curve.driver.type != 'SCRIPTED'
            or curve.driver.expression != original.name or original.targets[0].id is None):
        raise ValueError(f'Expected a direct fill light channel: {socket.id_data.name}/{path}[{index}]')
    driver: bpy.types.Driver = destination.driver_add('default_value').driver
    driver.type = 'AVERAGE'
    sample: bpy.types.DriverVariable = driver.variables.new()
    sample.type = 'SINGLE_PROP'
    sample.targets[0].id_type = original.targets[0].id_type
    sample.targets[0].id = original.targets[0].id
    sample.targets[0].data_path = original.targets[0].data_path
    if socket.node.type == 'RGB':
        socket.driver_remove('default_value', index)
    else:
        socket.driver_remove('default_value')


def _store(geometry: bpy.types.NodeSocket, key: str, values: tuple[Source, ...], column: int) -> bpy.types.NodeSocket:
    """Use linear float fields. Locations, ranges and energies can exceed the unit interval."""
    tree: bpy.types.NodeTree = geometry.id_data
    x: float = column * 240.0
    pack: bpy.types.Node = node(tree, 'FunctionNodeCombineColor', key, SECTION)
    pack.location = (x, -350.0)
    for channel, value in zip(pack.inputs, values, strict=True):
        _transfer(value, channel)
    store: bpy.types.Node = node(tree, 'GeometryNodeStoreNamedAttribute', key, SECTION)
    store.location = (x, 0.0)
    store.domain = 'POINT'
    store.data_type = 'FLOAT_COLOR'
    store.inputs['Name'].default_value = key
    tree.links.new(geometry, store.inputs['Geometry'])
    tree.links.new(pack.outputs[0], store.inputs['Value'])
    return store.outputs['Geometry']


def _sample(tree: bpy.types.NodeTree, key: str) -> bpy.types.Node:
    field: bpy.types.Node = node(tree, 'ShaderNodeAttribute', key, SECTION)
    field.attribute_type = 'GEOMETRY'
    field.attribute_name = key
    return field


def _replace(socket: bpy.types.NodeSocket, field: bpy.types.NodeSocket) -> None:
    tree: bpy.types.NodeTree = socket.id_data
    for link in tuple(socket.links):
        tree.links.new(field, link.to_socket)
    tree.nodes.remove(socket.node)


def _adapter_fields(
    geometry: bpy.types.NodeSocket, adapter: bpy.types.NodeTree, column: int,
) -> bpy.types.NodeSocket:
    pairs: tuple[tuple[str, str], ...] = (('Position', 'Energy'), ('Toward Axis', 'Visibility'), ('Color', 'Range'))
    for index, (vector, scalar) in enumerate(pairs, column):
        key: str = f'ef_fill_{adapter["light_type"].lower()}_{scalar.lower()}'
        xyz: bpy.types.NodeSocket = _control(adapter, vector)
        weight: bpy.types.NodeSocket = _control(adapter, scalar)
        rgb: tuple[Source, ...] = (tuple((xyz, i) for i in range(3)) if xyz.node.type == 'RGB'
                                  else tuple((channel, 0) for channel in xyz.node.inputs))
        geometry = _store(geometry, key, (*rgb, (weight, 0)), index)
        field: bpy.types.Node = _sample(adapter, key)
        _replace(xyz, field.outputs['Color' if vector == 'Color' else 'Vector'])
        _replace(weight, field.outputs['Alpha'])
    return geometry


def build_fill_fields(point: bpy.types.NodeTree, spot: bpy.types.NodeTree) -> bpy.types.GeometryNodeTree:
    """Share one geometry program across receivers, leaving their object attribute budget intact."""
    tree: bpy.types.GeometryNodeTree = bpy.data.node_groups.new(MODIFIER, 'GeometryNodeTree')
    tree['endfield_fill_fields'] = True
    tree.interface.new_socket(name='Geometry', in_out='INPUT', socket_type='NodeSocketGeometry')
    tree.interface.new_socket(name='Geometry', in_out='OUTPUT', socket_type='NodeSocketGeometry')
    entry: bpy.types.Node = node(tree, 'NodeGroupInput', 'Receiver', SECTION)
    entry.location = (-240.0, 0.0)
    output: bpy.types.Node = node(tree, 'NodeGroupOutput', 'Receiver and fill light fields', SECTION)
    output.location = (1680.0, 0.0)
    geometry: bpy.types.NodeSocket = _adapter_fields(entry.outputs[0], point, 0)
    geometry = _adapter_fields(geometry, spot, 3)
    params: str = 'ef_fill_scales_and_spot'
    controls: tuple[bpy.types.NodeSocket, ...] = (
        _control(point, 'Energy Scale'), _control(spot, 'Energy Scale'),
        _control(spot, 'Spot Size'), _control(spot, 'Spot Blend'))
    geometry = _store(geometry, params, tuple((value, 0) for value in controls), 6)
    tree.links.new(geometry, output.inputs[0])
    for i, adapter in enumerate((point, spot)):
        sample: bpy.types.Node = _sample(adapter, params)
        separate: bpy.types.Node = node(adapter, 'ShaderNodeSeparateXYZ', 'Scale and spot size', SECTION)
        adapter.links.new(sample.outputs['Vector'], separate.inputs[0])
        _replace(controls[i], separate.outputs[i])
        if adapter == spot:
            _replace(controls[2], separate.outputs[2])
            _replace(controls[3], sample.outputs['Alpha'])
    return tree


def attach_fill_fields(owner: bpy.types.Object, tree: bpy.types.GeometryNodeTree) -> None:
    """Keep the geometry stable. Light visibility is already applied in the shader."""
    # A hide_render driver on show_viewport forces every receiver to rebuild on selection.
    modifier: bpy.types.NodesModifier = owner.modifiers.new(MODIFIER, 'NODES')
    modifier.node_group = tree
