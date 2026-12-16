"""Supply animated full-material uniforms without invalidating compiled shader trees."""
from __future__ import annotations

import json
import math

import bpy

from character_fill_fields import MODIFIER, attach_fill_fields, build_fill_fields
from character_hgrp_light_adapter import labelled_control, transform_variable, SUN_EXPRESSIONS
from character_live_shadow_nodes import CHARACTER_SHADOW_ATTRIBUTE, MAIN_SHADOW_ATTRIBUTE, STATIC_TOPOLOGY
from character_node_graph import node
from character_shader_uniforms import _trees
from character_shadow_alpha_nodes import COVERAGE
from character_weather_panel import CONTROL_ROWS, WEATHER_CONTROLLER, WEATHER_EQUATIONS, weather_socket


# EEVEE 4.4 exposes eight distinct object attributes. Reserve four for the face matrix.
SUN: str = 'ef_sun_direction_energy'
COLOR: str = 'ef_sun_rgb'
EFFECTS: str = 'ef_weather_xyzw'
STATE: str = 'ef_water_height_override_point_spot'
SECTION: str = 'Live character inputs'


def _attribute(tree: bpy.types.NodeTree, name: str) -> bpy.types.Node:
    attribute: bpy.types.Node = node(tree, 'ShaderNodeAttribute', name, SECTION)
    attribute.attribute_type = 'OBJECT'
    attribute.attribute_name = name
    return attribute


def _channels(tree: bpy.types.NodeTree, key: str) -> tuple[bpy.types.NodeSocket, ...]:
    attribute: bpy.types.Node = _attribute(tree, key)
    components: bpy.types.Node = node(tree, 'ShaderNodeSeparateXYZ', key, SECTION)
    tree.links.new(attribute.outputs['Vector'], components.inputs[0])
    return (*components.outputs, attribute.outputs['Alpha'])


def _replace(source: bpy.types.NodeSocket, value: bpy.types.NodeSocket) -> None:
    tree: bpy.types.NodeTree = source.id_data
    if source.id_data != value.id_data or not source.is_linked:
        raise ValueError(f'Live input is disconnected or belongs to another tree: {tree.name}/{source.node.label}')
    if source.node.type == 'RGB':
        for channel in range(3):
            source.driver_remove('default_value', channel)
    else:
        source.driver_remove('default_value')
    for link in tuple(source.links):
        tree.links.new(value, link.to_socket)
    tree.nodes.remove(source.node)


def _receiver_driver(owner: bpy.types.Object, key: str, channel: int, value: float) -> bpy.types.Driver:
    if not math.isfinite(value):
        raise ValueError(f'Non-finite shader input: {owner.name}/{key}[{channel}]={value}')
    if key not in owner:
        owner[key] = [0.0] * 4
    owner[key][channel] = value
    return owner.driver_add('[' + json.dumps(key) + ']', channel).driver


def _scalar(owner: bpy.types.Object, key: str, channel: int, source: bpy.types.ID, path: str) -> None:
    driver: bpy.types.Driver = _receiver_driver(owner, key, channel, float(source.path_resolve(path)))
    driver.type = 'AVERAGE'
    variable: bpy.types.DriverVariable = driver.variables.new()
    variable.type = 'SINGLE_PROP'
    target: bpy.types.DriverTarget = variable.targets[0]
    target.id_type = source.id_type
    target.id = source
    target.data_path = path


def _sun(owner: bpy.types.Object, light: bpy.types.Object) -> None:
    for column, expression in enumerate(SUN_EXPRESSIONS):
        driver: bpy.types.Driver = _receiver_driver(owner, SUN, column, light.matrix_world[column][2])
        driver.type = 'SCRIPTED'
        driver.expression = expression
        for axis in 'XYZ':
            transform_variable(driver, light, axis)
        _scalar(owner, COLOR, column, light.data, f'color[{column}]')
    _scalar(owner, SUN, 3, light.data, 'energy')


def bind_render_space(owner: bpy.types.Object) -> None:
    """Use the spare sun alpha. A scene dependency on geometry would invalidate it on selection."""
    driver: bpy.types.Driver = _receiver_driver(owner, COLOR, 3, 0.)
    driver.type = 'AVERAGE'
    variable: bpy.types.DriverVariable = driver.variables.new()
    variable.type = 'CONTEXT_PROP'
    target: bpy.types.DriverTarget = variable.targets[0]
    target.context_property = 'ACTIVE_SCENE'
    target.data_path = 'render.engine'


_LAMP_FIELDS: dict[str, str] = {
    f'ef_fill_{lamp}_{channel}': f'ef_lamp_{lamp}_{channel}'
    for lamp in ('point', 'spot') for channel in ('energy', 'range')
}


VISIBILITY: str = 'ef_live_visibility'
_POINT_VISIBILITY: str = 'ef_fill_point_visibility'
_SHADOWS: tuple[str, str] = (MAIN_SHADOW_ATTRIBUTE, CHARACTER_SHADOW_ATTRIBUTE)


def _store_visibility(kernel: bpy.types.NodeTree) -> None:
    """Keep the original scalar fields for editing and batch their GPU upload with point visibility."""
    output, = (n for n in kernel.nodes if n.type == 'GROUP_OUTPUT')
    source, = (n for n in kernel.nodes if n.bl_idname == 'FunctionNodeCombineColor' and n.label == _POINT_VISIBILITY)
    previous: bpy.types.NodeSocket = output.inputs[0].links[0].from_socket
    store: bpy.types.Node = node(kernel, 'GeometryNodeStoreNamedAttribute', VISIBILITY, SECTION)
    store.domain = 'POINT'
    store.data_type = 'FLOAT_COLOR'
    store.inputs['Name'].default_value = VISIBILITY
    store.location = output.location
    output.location.x += 240.
    pack: bpy.types.Node = node(kernel, 'FunctionNodeCombineColor', 'Visibility RG and point', SECTION)
    pack.location = (store.location.x, -360.)
    for index, name in enumerate(_SHADOWS):
        field: bpy.types.Node = node(kernel, 'GeometryNodeInputNamedAttribute', name, SECTION)
        field.data_type = 'FLOAT'
        field.inputs['Name'].default_value = name
        field.location = (store.location.x - 240., -680. - index * 200.)
        kernel.links.new(field.outputs['Attribute'], pack.inputs[index])
    split: bpy.types.Node = node(kernel, 'FunctionNodeSeparateColor', 'Point visibility', SECTION)
    split.location = (store.location.x - 240., -1080.)
    kernel.links.new(source.outputs[0], split.inputs[0])
    kernel.links.new(split.outputs[3], pack.inputs[3])
    kernel.links.new(previous, store.inputs[0])
    kernel.links.new(pack.outputs[0], store.inputs['Value'])
    kernel.links.new(store.outputs[0], output.inputs[0])


def _read_visibility(tree: bpy.types.NodeTree) -> None:
    attrs: dict[str, bpy.types.Node] = {n.attribute_name: n for n in tree.nodes
                                        if n.type == 'ATTRIBUTE' and n.attribute_name in _SHADOWS}
    if not attrs:
        return
    env, actor = (attrs[name] for name in _SHADOWS)
    split: bpy.types.Node = node(tree, 'ShaderNodeSeparateXYZ', 'Environment and character visibility', SECTION)
    split.parent = actor.parent
    split.location = actor.location
    env.attribute_name = VISIBILITY
    env.label = 'Live visibility'
    tree.links.new(env.outputs['Vector'], split.inputs[0])
    for index, attr in enumerate((env, actor)):
        for link in tuple(attr.outputs['Fac'].links):
            tree.links.new(split.outputs[index], link.to_socket)
    tree.nodes.remove(actor)


def _object_adapter(source: bpy.types.NodeTree) -> bpy.types.NodeTree:
    adapter: bpy.types.NodeTree = source.copy()
    adapter.name = 'Object ' + source.name
    adapter['object_light'] = source['bound_light']
    del adapter['bound_light']
    for item in adapter.nodes:
        if item.type == 'ATTRIBUTE' and item.attribute_name in _LAMP_FIELDS:
            item.attribute_type = 'OBJECT'
            item.attribute_name = _LAMP_FIELDS[item.attribute_name]
        elif item.type == 'ATTRIBUTE' and item.attribute_name == _POINT_VISIBILITY:
            # Point lights are isotropic. Only spot and directional lights need an axis.
            for link in tuple(item.outputs['Vector'].links):
                adapter.links.remove(link)
            item.attribute_name = VISIBILITY
    return adapter


def _lamp_channels(owner: bpy.types.Object, kernel: bpy.types.NodeTree) -> None:
    """Reuse the same direct RNA paths as the geometry adapter, including parented lights."""
    for pack in kernel.nodes:
        if pack.bl_idname != 'FunctionNodeCombineColor' or pack.label not in _LAMP_FIELDS:
            continue
        for index, socket in enumerate(pack.inputs):
            path: str = socket.path_from_id('default_value')
            curve: bpy.types.FCurve | None = kernel.animation_data.drivers.find(path)
            if curve is None or curve.driver.type != 'AVERAGE' or len(curve.driver.variables) != 1:
                raise ValueError(f'Invalid light channel on {owner.name}: {kernel.name}/{path}')
            target: bpy.types.DriverTarget = curve.driver.variables[0].targets[0]
            _scalar(owner, _LAMP_FIELDS[pack.label], index, target.id, target.data_path)


def install_light_channels(scene: bpy.types.Scene) -> int:
    """Avoid uploading four constant buffers per vertex when the object has room for them."""
    consumers: dict[bpy.types.Object, set[bpy.types.NodeTree]] = {}
    restricted: set[bpy.types.NodeTree] = set()
    for owner in scene.objects:
        if MODIFIER not in owner.modifiers:
            continue
        trees: set[bpy.types.NodeTree] = {
            tree for slot in owner.material_slots if slot.material for tree in _trees(slot.material)}
        keys: set[str] = {item.attribute_name for tree in trees for item in tree.nodes
                          if item.type == 'ATTRIBUTE' and item.attribute_type == 'OBJECT'}
        if len(keys) + len(_LAMP_FIELDS) > 8:
            restricted.update(trees)
        else:
            consumers[owner] = trees
    # Shared groups must also work on receivers that need four object-space matrix columns.
    adapters: dict[bpy.types.NodeTree, bpy.types.NodeTree] = {}
    updated: set[bpy.types.NodeTree] = set()
    for tree in set().union(*consumers.values()) - restricted:
        for item in tree.nodes:
            if (item.type != 'GROUP' or item.node_tree is None or 'bound_light' not in item.node_tree
                    or item.node_tree.get('light_type') not in {'POINT', 'SPOT'}):
                continue
            source: bpy.types.NodeTree = item.node_tree
            if source not in adapters:
                adapters[source] = _object_adapter(source)
            item.node_tree = adapters[source]
            updated.add(tree)
    owners: tuple[bpy.types.Object, ...] = tuple(
        owner for owner, trees in consumers.items() if not trees.isdisjoint(updated))
    for tree in updated:
        _read_visibility(tree)
    for kernel in {owner.modifiers[MODIFIER].node_group for owner in owners}:
        _store_visibility(kernel)
    for owner in owners:
        _lamp_channels(owner, owner.modifiers[MODIFIER].node_group)
    return len(owners)


def _light_graph() -> set[bpy.types.NodeTree]:
    directions: tuple[bpy.types.Node, ...] = tuple(labelled_control('Light Direction ' + axis, 'VALUE') for axis in 'XYZ')
    intensity: bpy.types.Node = labelled_control('Light Intensity', 'VALUE')
    direct: bpy.types.Node = labelled_control('Direct Intensity', 'VALUE')
    color: bpy.types.Node = labelled_control('Light Color', 'RGB')
    trees: set[bpy.types.NodeTree] = {direct.id_data, intensity.id_data, color.id_data}
    components: tuple[bpy.types.NodeSocket, ...] = _channels(direct.id_data, SUN)
    for source, value in zip((*directions, direct), components, strict=True):
        _replace(source.outputs[0], value)
    _replace(intensity.outputs[0], _attribute(intensity.id_data, SUN).outputs['Alpha'])
    _replace(color.outputs[0], _attribute(color.id_data, COLOR).outputs['Color'])
    return trees


def _fill_adapters(point: bpy.types.Object, spot: bpy.types.Object) -> tuple[bpy.types.NodeTree, ...]:
    """Some models have neither a skin nor a supported additional-light surface."""
    adapters: list[bpy.types.NodeTree] = []
    if all('hgrp_energy_scale' not in lamp for lamp in (point, spot)):
        return ()
    for channel, lamp in enumerate((point, spot), 2):
        matches: tuple[bpy.types.NodeTree, ...] = tuple(
            tree for tree in bpy.data.node_groups if tree.get('bound_light') == lamp.name)
        if len(matches) != 1:
            raise ValueError(f'Expected one character light binding: {lamp.name}, groups={len(matches)}')
        tree: bpy.types.NodeTree = matches[0]
        enabled, = (control.outputs[0] for control in tree.nodes
                    if control.type == 'VALUE' and control.label == 'Enabled')
        invert: bpy.types.Node = node(tree, 'ShaderNodeMath', 'Visible in render', SECTION)
        invert.operation = 'SUBTRACT'
        invert.inputs[0].default_value = 1.0
        tree.links.new(_channels(tree, STATE)[channel], invert.inputs[1])
        _replace(enabled, invert.outputs[0])
        adapters.append(tree)
    return tuple(adapters)


def _weather_ports(
    effects: tuple[bpy.types.NodeSocket, ...], state: tuple[bpy.types.NodeSocket, ...],
) -> dict[str, bpy.types.NodeSocket]:
    return {
        **{'User Effect ' + axis: value for axis, value in zip('XYZW', effects, strict=True)},
        'User Water Height': state[0], 'User Override Weight': state[1]}


def _packed_channels(tree: bpy.types.NodeTree, key: str) -> tuple[bpy.types.NodeSocket, ...]:
    attribute, = (item for item in tree.nodes if item.type == 'ATTRIBUTE' and item.attribute_name == key)
    split, = (link.to_node for link in attribute.outputs['Vector'].links if link.to_node.type == 'SEPXYZ')
    return (*split.outputs, attribute.outputs['Alpha'])


def unpack_weather_copy(source: bpy.types.ShaderNodeTree, tree: bpy.types.ShaderNodeTree) -> None:
    """Restore local controls only on the detached copy used in a compact material."""
    ports: dict[str, bpy.types.NodeSocket] = _weather_ports(
        _packed_channels(tree, EFFECTS), _packed_channels(tree, STATE))
    for name, port in ports.items():
        value: bpy.types.NodeSocket = weather_socket(source, name)
        control: bpy.types.Node = node(tree, 'ShaderNodeValue', name, 'Selected weather controls')
        control.outputs[0].default_value = value.default_value
        control.location = value.node.location
        for link in tuple(port.links):
            tree.links.new(control.outputs[0], link.to_socket)
    for item in tuple(dict.fromkeys(port.node for port in ports.values())):
        tree.nodes.remove(item)
    del tree['ef_weather_packed']


def _weather_graph(equations: bpy.types.ShaderNodeTree) -> bpy.types.ShaderNodeTree:
    controls: bpy.types.ShaderNodeTree = bpy.data.node_groups.new('EF Weather Controls', 'ShaderNodeTree')
    controls[WEATHER_EQUATIONS] = equations
    effects: tuple[bpy.types.NodeSocket, ...] = _channels(equations, EFFECTS)
    state: tuple[bpy.types.NodeSocket, ...] = _channels(equations, STATE)
    ports: dict[str, bpy.types.NodeSocket] = _weather_ports(effects, state)
    for index, (label, _) in enumerate(CONTROL_ROWS):
        original: bpy.types.NodeSocket = weather_socket(equations, label)
        control: bpy.types.Node = node(controls, 'ShaderNodeValue', label, SECTION)
        control.name = label
        control.location = (index % 3 * 250., -(index // 3) * 145.)
        control.width = 205.
        control.outputs[0].default_value = original.default_value
        _replace(original, ports[label])
    equations['ef_weather_packed'] = True
    return controls


def bind_live_inputs(scene: bpy.types.Scene, main: bpy.types.Object, point: bpy.types.Object,
                     spot: bpy.types.Object, equations: bpy.types.ShaderNodeTree) -> frozenset[bpy.types.NodeTree]:
    """Move adapters after source reconstruction and before material packaging."""
    lights: set[bpy.types.NodeTree] = _light_graph()
    adapters: tuple[bpy.types.NodeTree, ...] = _fill_adapters(point, spot)
    fields: bpy.types.GeometryNodeTree | None = build_fill_fields(*adapters) if adapters else None
    controls: bpy.types.ShaderNodeTree = _weather_graph(equations)
    slots: dict[bpy.types.Material, frozenset[bpy.types.NodeTree]] = {}
    for owner in scene.objects:
        if (owner.type not in {'MESH', 'CURVES'} or 'hgrp_caster_source_identity' in owner
                or COVERAGE in owner.modifiers or STATIC_TOPOLOGY in owner.modifiers):
            continue
        groups: set[bpy.types.NodeTree] = set()
        for slot in owner.material_slots:
            material: bpy.types.Material | None = slot.material
            if material is None or not material.use_nodes:
                continue
            if material not in slots:
                slots[material] = frozenset(_trees(material))
                if equations in slots[material]:
                    material[WEATHER_CONTROLLER] = controls
            groups.update(slots[material])
        if not groups.isdisjoint(lights):
            _sun(owner, main)
        if fields is not None and not groups.isdisjoint(adapters):
            attach_fill_fields(owner, fields)
            _scalar(owner, STATE, 2, point, 'hide_render')
            _scalar(owner, STATE, 3, spot, 'hide_render')
        if equations in groups:
            for index, axis in enumerate('XYZW'):
                value: bpy.types.NodeSocket = weather_socket(controls, 'User Effect ' + axis)
                _scalar(owner, EFFECTS, index, controls, value.path_from_id('default_value'))
            for index, label in enumerate(('User Water Height', 'User Override Weight')):
                value = weather_socket(controls, label)
                _scalar(owner, STATE, index, controls, value.path_from_id('default_value'))
    bpy.context.view_layer.update()
    return frozenset((*lights, *adapters, equations))
