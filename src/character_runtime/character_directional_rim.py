"""Directional rim response for the unprobed ForwardLit branch."""
from __future__ import annotations

from collections.abc import Callable

import bpy

from attach_character_weather_surface import linked_source
from character_node_graph import color_mix, math_node, node
from character_npr_nodes import luminance
from patch_character_hgrp import by_label

Tree = bpy.types.ShaderNodeTree
Socket = bpy.types.NodeSocket
Node = bpy.types.Node
SECTION = 'Directional Backlight'
LABEL = 'Source directional rim'


def _falloff(tree: Tree, source: Socket, low: float, high: float, label: str) -> Socket:
    curve: Node = node(tree, 'ShaderNodeMapRange', label, SECTION)
    curve.interpolation_type = 'SMOOTHSTEP'
    curve.clamp = True
    curve.inputs['From Min'].default_value = low
    curve.inputs['From Max'].default_value = high
    curve.inputs['To Min'].default_value = 1.
    curve.inputs['To Max'].default_value = 0.
    tree.links.new(source, curve.inputs['Value'])
    return curve.outputs['Result']


def build_directional_rim() -> Tree:
    """The absent environment probe supplies a white color and zero directional weight."""
    tree: Tree = bpy.data.node_groups.new('EF Dark Surface Backlight', 'ShaderNodeTree')
    for name in ('Normal', 'Horizontal Sun'):
        tree.interface.new_socket(name=name, in_out='INPUT', socket_type='NodeSocketVector')
    for name in ('Diffuse', 'Light Color'):
        tree.interface.new_socket(name=name, in_out='INPUT', socket_type='NodeSocketColor')
    for name in ('Light Intensity', 'Cast Shadow', 'Visibility', 'Backlight Facing', 'Backlight Complement'):
        tree.interface.new_socket(name=name, in_out='INPUT', socket_type='NodeSocketFloat')
    tree.interface.new_socket(name='Rim', in_out='OUTPUT', socket_type='NodeSocketColor')
    source: Node = node(tree, 'NodeGroupInput', 'Directional rim inputs', SECTION)
    output: Node = node(tree, 'NodeGroupOutput', 'Directional rim contribution', SECTION)
    geometry: Node = node(tree, 'ShaderNodeNewGeometry', 'View toward camera', SECTION)
    cast: Socket = source.outputs['Cast Shadow']

    def dot(direction: Socket, label: str) -> Socket:
        product: Node = node(tree, 'ShaderNodeVectorMath', label, SECTION)
        product.operation = 'DOT_PRODUCT'
        tree.links.new(source.outputs['Normal'], product.inputs[0])
        tree.links.new(direction, product.inputs[1])
        return product.outputs['Value']

    light: Socket = dot(source.outputs['Horizontal Sun'], 'Projected light dot N')
    view: Socket = dot(geometry.outputs['Incoming'], 'View dot N')
    grazing: Socket = _falloff(tree, math_node(tree, 'ABSOLUTE', view, 0., 'Two-sided edge angle', SECTION),
                               .2, .4, 'Grazing falloff')
    dark: Socket = _falloff(tree, luminance(tree, source.outputs['Diffuse'], 'Rim diffuse luminance'),
                            .04, .1, 'Dark material falloff')
    # Saturate after interpolating the directional response with the zero probe.
    slope: Socket = math_node(tree, 'MULTIPLY', light, -.5, 'Half negative light dot', SECTION)
    slope = math_node(tree, 'ADD', 1., slope, 'Directional slope', SECTION)
    lit: Socket = math_node(tree, 'MULTIPLY', light, slope, 'Curved light dot', SECTION)
    lit = math_node(tree, 'ADD', .5, lit, 'Directional response', SECTION)
    weight: Socket = math_node(tree, 'MULTIPLY', cast, lit, 'Shadowed directional response', SECTION)
    weight.node.use_clamp = True

    def gate(value: Socket, label: str) -> Socket:
        offset: Socket = math_node(tree, 'SUBTRACT', value, 1., label + ' offset', SECTION)
        mix: Socket = math_node(tree, 'MULTIPLY_ADD', offset, cast, label, SECTION)
        mix.node.inputs[2].default_value = 1.
        return mix

    facing: Socket = gate(source.outputs['Backlight Facing'], 'Backlit camera gate')
    material: Socket = gate(dark, 'Cast-weighted dark falloff')
    for factor, label in ((facing, 'facing'), (source.outputs['Backlight Complement'], 'backlight weight'),
                          (grazing, 'edge'), (source.outputs['Visibility'], 'visibility'), (material, 'darkness')):
        weight = math_node(tree, 'MULTIPLY', weight, factor, 'Rim times ' + label, SECTION)
    radiance: Socket = color_mix(tree, 'MULTIPLY', 1., source.outputs['Light Color'], source.outputs['Light Intensity'],
                                 'Rim light radiance', SECTION)
    tint: Socket = color_mix(tree, 'MIX', cast, (1., 1., 1., 1.), radiance, 'Unprobed rim color', SECTION)
    floor: Node = node(tree, 'ShaderNodeVectorMath', 'Diffuse rim floor', SECTION)
    floor.operation = 'MAXIMUM'
    floor.inputs[1].default_value = (.15, .15, .15)
    tree.links.new(source.outputs['Diffuse'], floor.inputs[0])
    rim: Socket = color_mix(tree, 'MULTIPLY', 1., tint, floor.outputs[0], 'Tinted directional rim', SECTION)
    tree.links.new(color_mix(tree, 'MULTIPLY', 1., rim, weight, 'Visible directional rim', SECTION), output.inputs['Rim'])
    return tree


def _attach(tree: Tree, kernel: Tree) -> None:
    chroma: Socket = by_label(tree, 'Source main light chroma').outputs[0]
    targets: tuple[Socket, ...] = tuple(link.to_socket for link in chroma.links)
    if len(targets) != 1:
        raise ValueError(f'Expected one main light consumer: {tree.name}, count={len(targets)}')
    target: Socket = targets[0]
    artist: Node = by_label(tree, 'Artist global state - not game constants')
    instance: Node = node(tree, 'ShaderNodeGroup', LABEL, SECTION)
    instance.node_tree = kernel
    if tree['source_shader'] == 'HGRP/CharacterNPR_Eye':
        state: Node = by_label(tree, 'Shared HGRP constructor and preview state')
        normal: Socket = linked_source(by_label(tree, 'Source Eye ramp normal dot projected light').inputs[0])
        diffuse: Socket = by_label(tree, 'Source Eye diffuse color').outputs[0]
        cast: Socket = by_label(tree, 'Explicit eye shadow weight upper').outputs[0]
        instance.inputs['Visibility'].default_value = 1.
    else:
        state = by_label(tree, 'Explicit HGRP state and preview inputs')
        normal = linked_source(by_label(tree, 'Preview normal dot camera facing').inputs[0])
        diffuse = by_label(tree, 'Source diffuse albedo coefficient').outputs[0]
        cast = linked_source(by_label(tree, 'Verified local HGRP diffuse equations').inputs['Cast Shadow'])
        visibility: Socket = by_label(tree, 'Atlas and source occlusion minimum').outputs[0]
        tree.links.new(visibility, instance.inputs['Visibility'])
    for name, value in (('Normal', normal), ('Diffuse', diffuse), ('Cast Shadow', cast)):
        tree.links.new(value, instance.inputs[name])
    for name in ('Backlight Facing', 'Backlight Complement', 'Horizontal Sun'):
        tree.links.new(artist.outputs[name], instance.inputs[name])
    for name in ('Light Color', 'Light Intensity'):
        tree.links.new(state.outputs[name], instance.inputs[name])
    result: Socket = color_mix(tree, 'ADD', 1., chroma, instance.outputs['Rim'], 'Main light plus directional rim', SECTION)
    tree.links.new(result, target)
    tree['directional_rim'] = 'ForwardLit direct term with no directional probe, host light and visibility.'


def attach_directional_rims(layout: Callable[[bpy.types.NodeTree], None]) -> tuple[str, ...]:
    """Target only full-response families with a verified primary color stage."""
    bridges: tuple[str, ...] = ('standard_additional_lights_connected', 'additional_hair_lights_connected',
                                'eye_additional_lights_connected')
    targets: tuple[Tree, ...] = tuple(t for t in bpy.data.node_groups if any(t.get(key) for key in bridges))
    if not targets:
        return ()
    kernel: Tree = build_directional_rim()
    layout(kernel)
    for tree in targets:
        _attach(tree, kernel)
        layout(tree)
    return tuple(tree.name for tree in targets)
