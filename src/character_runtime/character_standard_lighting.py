"""Standard direct lighting with shared isotropic terms and keyword-selected material layers."""
from __future__ import annotations

from collections.abc import Callable
import json
import math

import bpy

from character_fur_transmission import FUR_LIGHTING
from character_node_graph import node, math_node, color_mix
from character_weather_nodes import scalar_mix, combine_vector
from character_skin_specular import build_skin_ggx
from character_standard_layers import anisotropy, clearcoat, number as _number
from patch_character_hgrp import by_label, source_keywords

Scalar = bpy.types.NodeSocket | float
Vector = bpy.types.NodeSocket | tuple[float, float, float]
SECTION = 'Standard Main GGX'
LABEL = 'Compiled Standard ordinary main-light contribution'


def _main_tree(name: str) -> tuple[bpy.types.ShaderNodeTree, bpy.types.Node, bpy.types.Node, bpy.types.Node]:
    if not name.strip():
        raise ValueError('Standard main-light group name is empty')
    tree = bpy.data.node_groups.new(name, 'ShaderNodeTree')
    vectors = ('Normal', 'View', 'Camera Forward', 'Light Direction', 'World Up')
    colors = ('Specular Albedo', 'Full Diffuse')
    scalars = ('Perceptual Roughness', 'Metallic', 'Specular Level',
               'Cast Shadow', 'Cast Blend', 'Ambient Diffuse Intensity', 'CP13 W')
    for label in (*vectors, *colors, *scalars):
        tree.interface.new_socket(name=label, in_out='INPUT', socket_type=(
            'NodeSocketVector' if label in vectors else 'NodeSocketColor' if label in colors else 'NodeSocketFloat'))
    for label, kind in (('Ordinary Specular', 'NodeSocketColor'), ('Specular Color', 'NodeSocketColor'), ('GGX', 'NodeSocketFloat')):
        tree.interface.new_socket(name=label, in_out='OUTPUT', socket_type=kind)
    entry = node(tree, 'NodeGroupInput', 'Explicit Standard material and lighting', SECTION)
    output = node(tree, 'NodeGroupOutput', 'Ordinary main-light outputs', SECTION)
    arithmetic = build_skin_ggx()
    arithmetic.name = name + ' Shared Verified GGX Arithmetic'
    arithmetic['source_scope'] = 'Same H/D/Kelemen arithmetic proved in Standard blob471 and Silk fragment; not the Skin material binder.'
    for label, source in (('Raw Distribution', 'Skin source distribution'),
                          ('NdotV', 'Skin NdotV saturate'), ('Alpha Squared', 'Skin alpha squared')):
        arithmetic.interface.new_socket(name=label, in_out='OUTPUT', socket_type='NodeSocketFloat')
        arithmetic.links.new(by_label(arithmetic, source).outputs[0], by_label(arithmetic, 'Current Skin GGX output').inputs[label])
    ggx = node(tree, 'ShaderNodeGroup', 'Verified common isotropic arithmetic', SECTION)
    ggx.node_tree = arithmetic
    for destination, source in (('Normal', 'Normal'), ('View', 'View'), ('Camera', 'Camera Forward'),
                                ('Light', 'Light Direction'), ('World Up', 'World Up'),
                                ('Cast Shadow', 'Cast Shadow'), ('Perceptual Roughness', 'Perceptual Roughness')):
        tree.links.new(entry.outputs[source], ggx.inputs[destination])
    return tree, entry, output, ggx


def _source_f0(tree: bpy.types.ShaderNodeTree, entry: bpy.types.Node, level: bpy.types.NodeSocket) -> bpy.types.NodeSocket:
    dielectric = math_node(tree, 'MULTIPLY', .04, level, 'Source dielectric F0', SECTION)
    return color_mix(tree, 'MIX', entry.outputs['Metallic'], dielectric, entry.outputs['Specular Albedo'], 'Source metallic F0', SECTION)


def _main_weight(tree: bpy.types.ShaderNodeTree, entry: bpy.types.Node) -> bpy.types.NodeSocket:
    half_cast = math_node(tree, 'ADD', .5, math_node(tree, 'MULTIPLY', .5, entry.outputs['Cast Blend'], 'Half cast blend', SECTION), 'Source specular cast weight', SECTION)
    weight = math_node(tree, 'MULTIPLY', half_cast, entry.outputs['Ambient Diffuse Intensity'], 'Source ambient specular weight', SECTION)
    return math_node(tree, 'MULTIPLY', weight, entry.outputs['CP13 W'], 'Explicit CP13 W scale', SECTION)


def _write_main(tree: bpy.types.ShaderNodeTree, entry: bpy.types.Node, output: bpy.types.Node,
                ggx: bpy.types.Node, specular_color: bpy.types.NodeSocket, response: bpy.types.NodeSocket,
                weight: bpy.types.NodeSocket) -> None:
    lit = color_mix(tree, 'MULTIPLY', 1., response, entry.outputs['Full Diffuse'], 'Specular times source Full Diffuse', SECTION)
    contribution = color_mix(tree, 'MULTIPLY', 1., lit, weight, 'Compiled Standard ordinary specular', SECTION)
    for socket, label in ((contribution, 'Ordinary Specular'), (specular_color, 'Specular Color'), (ggx.outputs['GGX'], 'GGX')):
        tree.links.new(socket, output.inputs[label])


def _finish_main_term(tree: bpy.types.ShaderNodeTree, entry: bpy.types.Node, output: bpy.types.Node,
    ggx: bpy.types.Node, specular_color: bpy.types.NodeSocket) -> None:
    weight = math_node(tree, 'MULTIPLY', _main_weight(tree, entry), ggx.outputs['GGX'], 'Source ordinary GGX weight', SECTION)
    _write_main(tree, entry, output, ggx, specular_color, specular_color, weight)


def _map_specular(tree: bpy.types.ShaderNodeTree, entry: bpy.types.Node, output: bpy.types.Node,
                  ggx: bpy.types.Node, f0: bpy.types.NodeSocket, spec_ramp: bpy.types.Image) -> bpy.types.NodeSocket:
    # Access initializes a packed image that was not sampled before reopening.
    if spec_ramp.packed_file is None or len(spec_ramp.pixels) == 0:
        raise ValueError('Standard main light requires packed SpecRamp pixels')
    tree.interface.new_socket(name='Iridescent Mode', in_out='INPUT', socket_type='NodeSocketFloat')
    for label in ('Ramp U', 'Ramp V'):
        tree.interface.new_socket(name=label, in_out='OUTPUT', socket_type='NodeSocketFloat')
    inverse_peak = math_node(tree, 'MINIMUM', 65504., math_node(tree, 'DIVIDE', 1.,
        math_node(tree, 'ADD', ggx.outputs['Alpha Squared'], .0001, 'Ramp peak epsilon', SECTION),
        'Inverse source distribution peak', SECTION), 'Half range distribution peak', SECTION)
    coordinate = math_node(tree, 'DIVIDE', ggx.outputs['Raw Distribution'], inverse_peak, 'Normalized distribution coordinate', SECTION)
    nv2 = math_node(tree, 'MULTIPLY', ggx.outputs['NdotV'], ggx.outputs['NdotV'], 'Source NdotV squared', SECTION)
    ramp_u = scalar_mix(tree, entry.outputs['Iridescent Mode'], coordinate, nv2, 'Source SpecRamp U')
    ramp_v = math_node(tree, 'MULTIPLY', entry.outputs['Perceptual Roughness'],
        math_node(tree, 'SUBTRACT', 1., entry.outputs['Metallic'], 'SpecRamp nonmetal fraction', SECTION), 'Source SpecRamp V', SECTION)
    sample = node(tree, 'ShaderNodeTexImage', 'Exact source SpecRamp - mip zero approximation', SECTION)
    sample.image = spec_ramp
    sample.extension = 'EXTEND'
    sample.interpolation = 'Linear'
    tree.links.new(combine_vector(tree, (ramp_u, ramp_v, 0.), 'SpecRamp coordinates'), sample.inputs['Vector'])
    for socket, label in ((ramp_u, 'Ramp U'), (ramp_v, 'Ramp V')):
        tree.links.new(socket, output.inputs[label])
    return color_mix(tree, 'MULTIPLY', 1., f0, sample.outputs['Color'], 'Source F0 times SpecRamp RGB', SECTION)


def build_standard_mapped_main_light(name: str, spec_ramp: bpy.types.Image) -> bpy.types.ShaderNodeTree:
    """Build only isotropic direct specular; preserve source colors and opacity."""
    tree, entry, output, ggx = _main_tree(name)
    mapped = _map_specular(tree, entry, output, ggx, _source_f0(tree, entry, entry.outputs['Specular Level']), spec_ramp)
    _finish_main_term(tree, entry, output, ggx, mapped)
    tree['source_scope'] = 'Current Standard ForwardLit mapped normal/metal-gloss/spec-ramp isotropic main term, including shared ordinary Silk term; no special anisotropy/clearcoat/fur/pantyhose.'
    tree['sampling_boundary'] = 'Blender linear image filtering is shared-engine; explicit SampleLevel(0) is not independently controlled in Blender.'
    return tree


def build_standard_no_spec_ramp_main_light(name: str) -> bpy.types.ShaderNodeTree:
    """Current no-SpecRamp branch uses F0 directly, not a fabricated white map."""
    tree, entry, output, ggx = _main_tree(name)
    _finish_main_term(tree, entry, output, ggx, _source_f0(tree, entry, entry.outputs['Specular Level']))
    tree['source_scope'] = 'Standard without SpecRamp uses scalar or packed F0 directly for main and local GGX.'
    return tree


def _layered_main(source: bpy.types.ShaderNodeTree, group: bpy.types.Node, features: tuple[str, ...],
                  values: dict[str, object], ramp: bpy.types.Image | None) -> None:
    tree, entry, output, ggx = _main_tree('EF Standard Layered Main GGX')
    group.node_tree = tree
    arithmetic: bpy.types.ShaderNodeTree = ggx.node_tree
    result: bpy.types.Node = by_label(arithmetic, 'Current Skin GGX output')
    for name, label, kind in (('Half', 'Normalize skin half vector', 'NodeSocketVector'),
                              ('Alpha', 'Skin roughness source minimum', 'NodeSocketFloat')):
        arithmetic.interface.new_socket(name=name, in_out='OUTPUT', socket_type=kind)
        arithmetic.links.new(by_label(arithmetic, label).outputs[0], result.inputs[name])
    level: bpy.types.NodeSocket = entry.outputs['Specular Level']
    tint: bpy.types.NodeSocket | None = None
    if '_UseAnisotropy' in features:
        level, tint = anisotropy(source, tree, entry, output, ggx, values)
    f0: bpy.types.NodeSocket = _source_f0(tree, entry, level)
    mapped: bpy.types.NodeSocket = f0
    if ramp is not None and '_ClearCoat' not in features:
        mapped = _map_specular(tree, entry, output, ggx, f0, ramp)
    spec: bpy.types.NodeSocket = color_mix(tree, 'MULTIPLY', 1., mapped, ggx.outputs['GGX'], 'Base specular', SECTION)
    if tint is not None:
        secondary: bpy.types.NodeSocket = color_mix(tree, 'MULTIPLY', 1., f0, tint, 'Shifted anisotropic lobe', SECTION)
        spec = color_mix(tree, 'ADD', 1., spec, secondary, 'Main and shifted lobes', SECTION)
    if '_ClearCoat' in features:
        spec = clearcoat(source, group, entry, output, ggx, values, ramp, spec)
    _write_main(tree, entry, output, ggx, mapped, spec, _main_weight(tree, entry))
    tree['source_scope'] = 'Standard ForwardLit direct lobes with host tangents, lighting and implicit texture derivatives.'


def build_standard_scalar_main_light(name: str, spec_ramp: bpy.types.Image) -> bpy.types.ShaderNodeTree:
    """Reuse proven common arithmetic; scalar source channels are bound separately."""
    tree = build_standard_mapped_main_light(name, spec_ramp)
    tree['source_scope'] = 'Current Standard ForwardLit scalar metal/spec/smoothness with mapped normal/spec-ramp; blob469 uses the same H/D/Kelemen/ramp arithmetic as blob471.'
    return tree


def _upstream(item: bpy.types.Node, name: str) -> bpy.types.NodeSocket:
    links = item.inputs[name].links
    if len(links) != 1:
        raise ValueError(f'Standard requires exactly one live input: {item.label}/{name}')
    return links[0].from_socket


def _static_scalar(socket: bpy.types.NodeSocket, seen: frozenset[int]) -> float:
    """Read a current editable constant through group outputs without guessing."""
    item = socket.node
    key = item.as_pointer()
    if key in seen:
        raise ValueError(f'Cyclic Standard response control: {item.name}')
    visited = seen | {key}
    if item.type == 'VALUE':
        return float(socket.default_value)
    if item.type == 'GROUP':
        active = tuple(n for n in item.node_tree.nodes if n.type == 'GROUP_OUTPUT' and n.is_active_output)
        if len(active) == 1:
            return _static_scalar(_upstream(active[0], socket.name), visited)
    raise ValueError(f'Standard response control is not a verified editable constant: {item.name}/{socket.name}')


def attach_standard_main_light(tree: bpy.types.ShaderNodeTree, camera_forward: Vector,
    world_up: Vector, cp13_w: Scalar, layout: Callable[[bpy.types.NodeTree], None]) -> dict[str, object]:
    """Attach the source direct-light variant without changing the shared physical surface."""
    if tree.get('source_shader') != 'HGRP/CharacterNPR' or any(n.label == LABEL for n in tree.nodes):
        raise ValueError(f'Expected an unpatched Standard source material: {tree.name}')
    values = json.loads(tree['source_floats'])
    keywords = set(source_keywords(tree))
    fur: bool = bool(tree.get(FUR_LIGHTING))
    if fur != ('_CHARACTER_FUR' in keywords) or fur != (values.get('_UseCharacterFur', 0.) > .5):
        raise ValueError(f'Fur direct lighting requires matching source and shell occlusion: {tree.name}')
    if '_PANTYHOSE' in keywords or ('_Pantyhose' in values and _number(values, '_Pantyhose') > .5):
        raise ValueError(f'Standard pantyhose GGX not implemented: {tree.name}')
    mapped = _number(values, '_UseMetallicGlossMap') > .5
    ramped = _number(values, '_UseSpecRampMap') > .5
    if mapped != ('_METALLICSPECGLOSSMAP' in keywords):
        raise ValueError('Standard MetallicGlossMap source switch and keyword disagree')
    if ramped != ('_SPEC_RAMP_ON' in keywords):
        raise ValueError('Standard SpecRamp source switch and keyword disagree')
    bump: bool = _number(values, '_UseBumpMap') > .5
    if bump != ('_NORMALMAP' in keywords):
        raise ValueError(f'Standard normal switch and keyword disagree: {tree.name}/{sorted(keywords)}')
    special_features = tuple(field for field in ('_ClearCoat', '_UseAnisotropy') if _number(values, field) > .5)
    for field, keyword in (('_ClearCoat', '_CLEARCOAT'), ('_UseAnisotropy', '_ANISOTROPY_SPECULAR_ON')):
        if (_number(values, field) > .5) != (keyword in keywords):
            raise ValueError(f'Standard special specular source switch and keyword disagree: {field}')
    silk = _number(values, '_SilkStockings') > .5
    if silk and special_features:
        raise ValueError('Combined Silk and special specular variant has no attachment proof')
    if silk != ('_SILK_STOCKINGS' in keywords) or (silk and _number(values, '_SilkStockingsAdvance') > .5):
        raise ValueError('Standard Silk switch/keyword disagree or advanced Silk is not implemented')
    if silk and not mapped:
        raise ValueError('Scalar Silk ordinary specular has no current variant proof')
    if not mapped:
        for field in ('_Specular', '_Metallic', '_Smoothness'):
            _number(values, field)
    ramp_nodes = tuple(n for n in tree.nodes if n.type == 'TEX_IMAGE' and n.label.startswith('_SpecRampMap |'))
    if ramped and (len(ramp_nodes) != 1 or ramp_nodes[0].image is None):
        raise ValueError(f'Standard exact source SpecRamp is missing or ambiguous: {tree.name}')
    surface = by_label(tree, 'CharacterNPR shared Eevee / Cycles surface')
    diffuse = by_label(tree, 'Verified local HGRP diffuse equations')
    blend = by_label(tree, 'Editable native-sampling response / baseline')
    emission = by_label(tree, 'Artist-lit NPR diffuse - shared engines')
    response = _static_scalar(_upstream(blend, 'Fac'), frozenset())
    if not math.isfinite(response) or not 0. <= response <= 1.:
        raise ValueError(f'Standard response weight is outside [0,1]: {response}')
    group = node(tree, 'ShaderNodeGroup', LABEL, SECTION)
    if special_features:
        _layered_main(tree, group, special_features, values, ramp_nodes[0].image if ramped else None)
        layout(by_label(group.node_tree, 'Verified common isotropic arithmetic').node_tree)
    elif ramped:
        factory = build_standard_mapped_main_light if mapped else build_standard_scalar_main_light
        group.node_tree = factory('EF Standard Ordinary Main GGX', ramp_nodes[0].image)
    else:
        group.node_tree = build_standard_no_spec_ramp_main_light('EF Standard Ordinary Main GGX - No SpecRamp')
    if fur:
        group.node_tree['source_scope'] = 'Plain Fur shell direct GGX and ramp with the dry normal, layer AO and transmission.'
    geo = node(tree, 'ShaderNodeNewGeometry', 'Standard source view', SECTION)
    normal: bpy.types.NodeSocket
    if fur:
        normal = _upstream(diffuse, 'Hemisphere Normal')
    elif bump or surface.inputs['Normal'].is_linked:
        normal = _upstream(surface, 'Normal')
    else:
        normal = by_label(tree, 'Normalize evaluated surface normal').outputs[0]
    inputs = {'Normal': normal, 'View': geo.outputs['Incoming'],
              'Specular Albedo': _upstream(surface, 'Base Color'),
              'Perceptual Roughness': _upstream(surface, 'Roughness'), 'Metallic': _upstream(surface, 'Metallic'),
              'Specular Level': by_label(tree, 'R metallic / G specular / B AO / A smoothness').outputs['Green'] if mapped else _upstream(surface, 'Specular IOR Level'),
              'Full Diffuse': diffuse.outputs['Full Diffuse'], 'Cast Shadow': _upstream(diffuse, 'Cast Shadow'),
              'Cast Blend': diffuse.outputs['Cast Blend'], 'Ambient Diffuse Intensity': diffuse.outputs['Ambient Diffuse Intensity'],
              'Light Direction': by_label(tree, 'Normalize artist light direction').outputs[0]}
    for label, socket in inputs.items():
        tree.links.new(socket, group.inputs[label])
    for label, value in (('Camera Forward', camera_forward), ('World Up', world_up), ('CP13 W', cp13_w)):
        if isinstance(value, bpy.types.NodeSocket):
            tree.links.new(value, group.inputs[label])
        else:
            group.inputs[label].default_value = value
    if 'Iridescent Mode' in group.inputs:
        group.inputs['Iridescent Mode'].default_value = _number(values, '_SpecRampIridescentMode')
    added = color_mix(tree, 'ADD', 1., _upstream(emission, 'Color'), group.outputs['Ordinary Specular'],
        'NPR bus plus ordinary Standard GGX', SECTION)
    tree.links.new(added, emission.inputs['Color'])
    fidelity = 'source_layered_direct_terms' if special_features else 'verified_ordinary_isotropic_terms'
    scope = group.node_tree['source_scope']
    group['lighting_fidelity'] = fidelity
    group['unimplemented_specular_features'] = '[]'
    group['source_scope'] = scope
    layout(group.node_tree)
    layout(tree)
    return {'source_identity': tree['source_identity'], 'kernel': group.node_tree.name,
        'material_channels': 'metal-gloss RGBA' if mapped else 'scalar source specular/metallic/smoothness',
        'normal_map_enabled': bump,
        'spec_ramp_enabled': ramped,
        'silk_additive_preserved': silk, 'npr_response_weight': response, 'remaining_physical_response_weight': 1. - response,
        'albedo_opacity_source_controls_unchanged': True,
        'lighting_fidelity': fidelity,
        'direct_specular_features': list(special_features),
        'unimplemented_specular_features': [],
        'scope': scope,
        'limitations': ['outer PBR blend retained; ordinary source term is weighted only on NPR branch',
            'dry surface inputs; rain post-composition/environment BRDF are separate',
            'source Full Diffuse and explicit host camera/up/CP13; not a runtime uniform capture',
            'Blender SpecRamp filtering has no independently selected source mip zero']}
