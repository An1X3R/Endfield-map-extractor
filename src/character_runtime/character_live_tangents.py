"""Evaluate UV frames alongside full preview rays without touching inactive or shared source graphs."""
from __future__ import annotations

from collections.abc import Callable

import bpy

from attach_character_live_shadows import SHADOW_MODIFIER
from character_fill_fields import MODIFIER, verified_fill_modifier
from character_live_shadow_nodes import CHARACTER_SHADOW_ATTRIBUTE, MAIN_SHADOW_ATTRIBUTE, STATIC_TOPOLOGY
from character_live_uniforms import COLOR, _attribute, bind_render_space
from character_material_authoring import active_shader_nodes
from character_node_graph import node, math_node
from character_shader_uniforms import _trees
from character_shadow_alpha_nodes import COVERAGE
from character_tangent_fields import (
    MIRROR_OFFSET, SECTION, TANGENT, Node, Socket, Tree, field, geometry_tree, store_islands,
    tangent_basis, vector, xyz,
)


def _parallel_shadow(kernel: Tree, basis: Tree) -> Tree:
    """The two branches only write attributes. Match unmodified points by index."""
    tree: Tree = geometry_tree('EF Preview Rays and UV')
    for key, value in kernel.items():
        tree[key] = value
    entry: Node = node(tree, 'NodeGroupInput', 'Skinned mesh', SECTION)
    rays: Node = node(tree, 'GeometryNodeGroup', 'Shadow visibility', SECTION)
    rays.node_tree = kernel
    uv: Node = node(tree, 'GeometryNodeGroup', 'Posed UV basis', SECTION)
    uv.node_tree = basis
    tree.links.new(entry.outputs[0], rays.inputs[0])
    tree.links.new(entry.outputs[0], uv.inputs[0])
    index: Node = node(tree, 'GeometryNodeInputIndex', 'Original point order', SECTION)
    geometry: Socket = uv.outputs[0]
    for name in (MAIN_SHADOW_ATTRIBUTE, CHARACTER_SHADOW_ATTRIBUTE):
        sample: Node = node(tree, 'GeometryNodeSampleIndex', 'Read ' + name, SECTION)
        sample.domain = 'POINT'
        sample.data_type = 'FLOAT'
        tree.links.new(rays.outputs[0], sample.inputs['Geometry'])
        tree.links.new(index.outputs[0], sample.inputs['Index'])
        tree.links.new(field(tree, name, 'FLOAT').outputs[0], sample.inputs['Value'])
        store: Node = node(tree, 'GeometryNodeStoreNamedAttribute', 'Apply ' + name, SECTION)
        store.domain = 'POINT'
        store.data_type = 'FLOAT'
        store.inputs['Name'].default_value = name
        tree.links.new(geometry, store.inputs['Geometry'])
        tree.links.new(sample.outputs[0], store.inputs['Value'])
        geometry = store.outputs['Geometry']
    tree.links.new(geometry, node(tree, 'NodeGroupOutput', 'Lit mesh', SECTION).inputs[0])
    return tree


def _preview_fill(kernel: Tree, basis: Tree) -> Tree:
    """The viewport switch skips the ray modifier. Keep the same UV frame in either mode."""
    tree: Tree = geometry_tree('EF Fill and UV')
    tree['endfield_fill_fields'] = True
    source: Socket = node(tree, 'NodeGroupInput', 'Receiver', SECTION).outputs[0]
    present: Node = node(tree, 'GeometryNodeSampleIndex', 'Has live tangent', SECTION)
    present.data_type = 'BOOLEAN'
    present.domain = 'CORNER'
    present.inputs['Index'].default_value = 0
    tree.links.new(source, present.inputs['Geometry'])
    tree.links.new(field(tree, TANGENT, 'FLOAT_COLOR').outputs['Exists'], present.inputs['Value'])
    uv: Node = node(tree, 'GeometryNodeGroup', 'UV without rays', SECTION)
    uv.node_tree = basis
    tree.links.new(source, uv.inputs[0])
    select: Node = node(tree, 'GeometryNodeSwitch', 'Reuse existing UV frame', SECTION)
    select.input_type = 'GEOMETRY'
    tree.links.new(present.outputs[0], select.inputs['Switch'])
    tree.links.new(source, select.inputs['True'])
    tree.links.new(uv.outputs[0], select.inputs['False'])
    fill: Node = node(tree, 'GeometryNodeGroup', 'Live lights', SECTION)
    fill.node_tree = kernel
    tree.links.new(select.outputs[0], fill.inputs[0])
    tree.links.new(fill.outputs[0], node(tree, 'NodeGroupOutput', 'Lit mesh', SECTION).inputs[0])
    return tree


def _normal_space(tree: Tree, value: Socket, source: str, destination: str) -> Socket:
    transform: Node = node(tree, 'ShaderNodeVectorTransform', 'Normal to ' + destination, SECTION)
    transform.vector_type = 'NORMAL'
    transform.convert_from = source
    transform.convert_to = destination
    tree.links.new(value, transform.inputs[0])
    return transform.outputs[0]


def _select_basis(tree: Tree, local: Socket, world_result: Socket, object_result: Socket) -> Socket:
    select: Node = node(tree, 'ShaderNodeMix', 'Interpolation space', SECTION)
    select.data_type = 'VECTOR'
    select.factor_mode = 'UNIFORM'
    tree.links.new(local, select.inputs[0])
    tree.links.new(world_result, select.inputs[4])
    tree.links.new(object_result, select.inputs[5])
    return select.outputs[1]


def _mapped_normal(tree: Tree, attribute: Node, local: Socket) -> Socket:
    """Apply tangent-space strength and double-sided orientation after interpolation."""
    strength: bpy.types.NodeTreeInterfaceSocket = tree.interface.new_socket(
        name='Strength', in_out='INPUT', socket_type='NodeSocketFloat')
    strength.min_value = 0.
    strength.default_value = 1.
    tree.interface.new_socket(name='Color', in_out='INPUT', socket_type='NodeSocketColor')
    entry: Node = node(tree, 'NodeGroupInput', 'Tangent normal', SECTION)
    geom: Node = node(tree, 'ShaderNodeNewGeometry', 'Surface', SECTION)
    surface: Socket = geom.outputs['Normal']
    normal: Socket = _select_basis(tree, local, surface, _normal_space(tree, surface, 'WORLD', 'OBJECT'))
    world: Socket = attribute.outputs['Vector']
    length: Node = node(tree, 'ShaderNodeVectorMath', 'Interpolated length', SECTION)
    length.operation = 'LENGTH'
    tree.links.new(world, length.inputs[0])
    axis: Socket = _normal_space(tree, world, 'WORLD', 'OBJECT')
    direction: Socket = _select_basis(tree, local, world, vector(tree, 'SCALE', axis, length.outputs['Value']))
    back: Socket = math_node(tree, 'MULTIPLY', geom.outputs['Backfacing'], 2., '', SECTION)
    facing: Socket = math_node(tree, 'SUBTRACT', 1., back, 'Facing sign', SECTION)
    tangent: Socket = vector(tree, 'SCALE', direction, facing)
    cross: Socket = vector(tree, 'CROSS_PRODUCT', normal, direction)
    alpha: Socket = attribute.outputs['Alpha']
    negative: Socket = math_node(tree, 'GREATER_THAN', alpha, MIRROR_OFFSET / 2., 'Mirrored', SECTION)
    offset: Socket = math_node(tree, 'MULTIPLY', negative, MIRROR_OFFSET, 'Mirror tag', SECTION)
    winding: Socket = math_node(tree, 'SUBTRACT', alpha, offset, 'World winding', SECTION)
    flip: Socket = math_node(tree, 'MULTIPLY', negative, local, 'Local mirror', SECTION)
    factor: Socket = math_node(tree, 'SUBTRACT', 1., math_node(tree, 'MULTIPLY', flip, 2., '', SECTION),
                               'Local parity', SECTION)
    sign: Socket = math_node(tree, 'MULTIPLY', winding, factor, 'UV winding', SECTION)
    bitangent: Socket = vector(tree, 'SCALE', cross, sign)
    signed: Node = node(tree, 'ShaderNodeVectorMath', 'Signed texture normal', SECTION)
    signed.operation = 'MULTIPLY_ADD'
    tree.links.new(entry.outputs['Color'], signed.inputs[0])
    signed.inputs[1].default_value = (2., 2., 2.)
    signed.inputs[2].default_value = (-1., -1., -1.)
    x, y, z = xyz(tree, signed.outputs[0])
    weight: Socket = entry.outputs['Strength']
    limit: Socket = math_node(tree, 'ADD', weight, 0., 'Clamp Z strength', SECTION)
    limit.node.use_clamp = True
    depth: Socket = math_node(tree, 'SUBTRACT', z, 1., '', SECTION)
    z_scale: Socket = math_node(tree, 'ADD', math_node(tree, 'MULTIPLY', depth, limit, '', SECTION),
                                1., 'Normal weight', SECTION)
    u: Socket = vector(tree, 'SCALE', tangent, math_node(tree, 'MULTIPLY', x, weight, '', SECTION))
    v: Socket = vector(tree, 'SCALE', bitangent, math_node(tree, 'MULTIPLY', y, weight, '', SECTION))
    w: Socket = vector(tree, 'SCALE', normal, z_scale)
    result: Socket = vector(tree, 'NORMALIZE', vector(tree, 'ADD', vector(tree, 'ADD', u, v), w), None)
    return _select_basis(tree, local, result, _normal_space(tree, result, 'OBJECT', 'WORLD'))


def _mapped_tangent(tree: Tree, attribute: Node, local: Socket) -> Socket:
    direction: Socket = vector(tree, 'NORMALIZE', attribute.outputs['Vector'], None)
    surface: Socket = node(tree, 'ShaderNodeNewGeometry', 'Surface', SECTION).outputs['Normal']
    binormal: Socket = vector(tree, 'CROSS_PRODUCT', surface, direction)
    projected: Socket = vector(tree, 'CROSS_PRODUCT', binormal, surface)
    return _select_basis(tree, local, direction, vector(tree, 'NORMALIZE', projected, None))


def _shader(kind: str) -> Tree:
    name: str = 'Normal' if kind == 'NORMAL_MAP' else 'Tangent'
    tree: Tree = bpy.data.node_groups.new('EF UV0 ' + name, 'ShaderNodeTree')
    attribute: Node = node(tree, 'ShaderNodeAttribute', 'Interpolated UV basis', SECTION)
    attribute.attribute_type = 'GEOMETRY'
    attribute.attribute_name = TANGENT
    engine: Socket = _attribute(tree, COLOR).outputs['Alpha']
    local: Socket = math_node(tree, 'GREATER_THAN', engine, 0., 'Object-space interpolation', SECTION)
    direction: Socket = (_mapped_normal(tree, attribute, local) if kind == 'NORMAL_MAP'
                         else _mapped_tangent(tree, attribute, local))
    tree.interface.new_socket(name=name, in_out='OUTPUT', socket_type='NodeSocketVector')
    tree.links.new(direction, node(tree, 'NodeGroupOutput', name, SECTION).inputs[0])
    return tree


def _replace(original: Node, kernel: Tree) -> None:
    tree: Tree = original.id_data
    group: Node = node(tree, 'ShaderNodeGroup', original.label, original.get('endfield_layout_section', SECTION))
    group.node_tree = kernel
    group.parent = original.parent
    group.location = original.location
    group.width = original.width
    group.hide = original.hide
    group.select = original.select
    for source in original.inputs:
        target: Socket = group.inputs[source.name]
        target.default_value = source.default_value
        for link in tuple(source.links):
            tree.links.new(link.from_socket, target)
    for link in tuple(original.outputs[0].links):
        tree.links.new(group.outputs[0], link.to_socket)
    name: str = original.name
    tree.nodes.remove(original)
    group.name = name


def _consumers(material: bpy.types.Material) -> frozenset[Node]:
    candidates: tuple[Node, ...] = tuple(
        item for tree in _trees(material) if 'source_special_vfx' not in tree for item in tree.nodes
        if ((item.type == 'NORMAL_MAP' and item.space == 'TANGENT')
            or (item.type == 'TANGENT' and item.direction_type == 'UV_MAP'))
        and item.uv_map == 'UV0' and not item.mute)
    if not candidates:
        return frozenset()
    active: frozenset[tuple[int, int]] = active_shader_nodes(material)
    return frozenset(item for item in candidates if (item.id_data.as_pointer(), item.as_pointer()) in active)


def _eligible(owner: bpy.types.Object) -> bool:
    receiver: bpy.types.Modifier | None = owner.modifiers.get(SHADOW_MODIFIER)
    fill: bpy.types.NodesModifier | None = verified_fill_modifier(owner)
    return (fill is not None and COLOR in owner and (receiver is None or (
            receiver.node_group.get('subdivision_level') == 0
            and owner.modifiers.find(SHADOW_MODIFIER) < owner.modifiers.find(MODIFIER)))
            and owner.type == 'MESH' and 'UV0' in owner.data.uv_layers and len(owner.data.loops) > 0
            and len(owner.data.loops) == 3 * len(owner.data.polygons)
            and all(mod.type == 'ARMATURE' or mod in (receiver, fill) for mod in owner.modifiers))


def _bindings(scene: bpy.types.Scene) -> dict[bpy.types.Object, frozenset[Node]]:
    """Preserve native nodes whenever another user cannot provide the same corner data."""
    cache: dict[bpy.types.Material, frozenset[Node]] = {}
    owners: dict[bpy.types.Object, frozenset[Node]] = {}
    active: set[Node] = set()
    restricted: set[Node] = set()
    for owner in scene.objects:
        if (owner.type not in {'MESH', 'CURVES'} or 'hgrp_caster_source_identity' in owner
                or COVERAGE in owner.modifiers or STATIC_TOPOLOGY in owner.modifiers):
            continue
        consumers: set[Node] = set()
        for slot in owner.material_slots:
            material: bpy.types.Material | None = slot.material
            if material is None or not material.use_nodes:
                continue
            if material not in cache:
                cache[material] = _consumers(material)
            consumers.update(cache[material])
        if consumers and _eligible(owner):
            owners[owner] = frozenset(consumers)
            if SHADOW_MODIFIER in owner.modifiers:
                active.update(consumers)
        else:
            restricted.update(consumers)
    # A hidden source can share an active material with its expanded fur shell.
    active.difference_update(restricted)
    return {owner: items & active for owner, items in owners.items() if not items.isdisjoint(active)}


def install_live_tangents(scene: bpy.types.Scene, layout: Callable[[Tree], None]) -> int:
    owners: dict[bpy.types.Object, frozenset[Node]] = _bindings(scene)
    if not owners:
        return 0
    basis: Tree = tangent_basis()
    layout(basis)
    for mesh in {owner.data for owner in owners}:
        store_islands(mesh)
    wrappers: dict[Tree, Tree] = {}
    for owner in owners:
        bind_render_space(owner)
        for name, wrap in ((SHADOW_MODIFIER, _parallel_shadow), (MODIFIER, _preview_fill)):
            if name not in owner.modifiers:
                continue
            modifier: bpy.types.NodesModifier = owner.modifiers[name]
            kernel: Tree = modifier.node_group
            if kernel not in wrappers:
                wrappers[kernel] = wrap(kernel, basis)
                layout(wrappers[kernel])
            modifier.node_group = wrappers[kernel]
    shaders: dict[str, Tree] = {}
    for item in {item for items in owners.values() for item in items}:
        kind: str = item.type
        if kind not in shaders:
            shaders[kind] = _shader(kind)
            layout(shaders[kind])
        _replace(item, shaders[kind])
    return len(owners)
