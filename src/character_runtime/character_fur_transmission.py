"""Bind shell occlusion and transmission to the retained coverage layer."""
from __future__ import annotations

import json
import math
from typing import TYPE_CHECKING, Mapping, cast

import bpy

from character_node_graph import math_node, node

if TYPE_CHECKING:
    from rebuild_character_materials import MaterialSource


SECTION = 'Approx Fur Transmission'
FUR_AO_BLEND = 'Wet Fur shell occlusion'
FUR_LIGHTING = 'endfield_plain_fur_lighting'


def supports_fur_lighting(tree: bpy.types.ShaderNodeTree, keywords: frozenset[str]) -> bool:
    """Match the plain normal-mapped ForwardLit families, excluding dye and VFX passes."""
    required: frozenset[str] = frozenset(('_CHARACTER_FUR', '_NORMALMAP', '_DIFF_RAMP_ON'))
    if not required <= keywords or 'source_fur_transmission' not in tree:
        return False
    features: frozenset[str] = keywords - required - {'_ALPHABLEND_ON', '_OUTLINE_MASK'}
    if '_ALPHATEST_ON' in features:
        if '_ALPHABLEND_ON' not in keywords or features != {'_ALPHATEST_ON', '_SPEC_RAMP_ON'}:
            return False
    elif not features or features - {'_METALLICSPECGLOSSMAP', '_SPEC_RAMP_ON'}:
        return False
    values: dict[str, float] = json.loads(tree['source_floats'])
    return values.get('_AlphaPremultiply') == 0.0 and '_FurAO' in values


def _fur_mix(tree: bpy.types.ShaderNodeTree, label: str) -> bpy.types.Node:
    mix: bpy.types.Node = node(tree, 'ShaderNodeMix', label, SECTION)
    mix.data_type = 'FLOAT'
    mix.clamp_factor = False
    return mix


def fur_occlusion(tree: bpy.types.ShaderNodeTree, packed: bpy.types.NodeSocket | float) -> bpy.types.NodeSocket:
    """Apply the tangent Z and shell depth term before multiplying packed AO."""
    layer_id: str = json.loads(tree['source_fur_transmission'])['layer_node']
    layer: bpy.types.NodeSocket = tree.nodes[layer_id].outputs['X']
    values: dict[str, float] = json.loads(tree['source_floats'])
    root: float = values['_FurAO']
    if not isinstance(root, (int, float)) or isinstance(root, bool) or not math.isfinite(root):
        raise ValueError(f'Invalid _FurAO: {tree.name}/{root!r}')
    has_bump: bool = any(n.type == 'TEX_IMAGE' and n.get('source_slot') == '_BumpMap' for n in tree.nodes)
    if has_bump:
        z, = (n.outputs[0] for n in tree.nodes if n.label == 'Reconstruct positive Z')
        twice: bpy.types.NodeSocket = math_node(tree, 'MULTIPLY', z, 2., 'Fur normal depth', SECTION)
        twice.node.use_clamp = True
        squared: bpy.types.NodeSocket = math_node(tree, 'MULTIPLY', twice, twice, 'Fur normal depth squared', SECTION)
        base: bpy.types.NodeSocket | float = math_node(tree, 'MULTIPLY', root, squared, 'Root occlusion', SECTION)
    else:
        # The null normal map is a flat tangent normal with Z = 1.
        base = root
    depth: bpy.types.Node = _fur_mix(tree, 'Fur root to tip occlusion')
    tree.links.new(layer, depth.inputs['Factor'])
    if isinstance(base, bpy.types.NodeSocket):
        tree.links.new(base, depth.inputs['A'])
    else:
        depth.inputs['A'].default_value = base
    depth.inputs['B'].default_value = 1.
    dry: bpy.types.NodeSocket = depth.outputs['Result']
    lifted: bpy.types.NodeSocket = math_node(tree, 'MAXIMUM', dry, .88, 'Wet Fur AO minimum', SECTION)
    wet: bpy.types.Node = _fur_mix(tree, FUR_AO_BLEND)
    wet.inputs['Factor'].default_value = 0.
    tree.links.new(dry, wet.inputs['A'])
    tree.links.new(lifted, wet.inputs['B'])
    tree[FUR_LIGHTING] = True
    return math_node(tree, 'MULTIPLY', packed, wet.outputs['Result'], 'Fur shell times packed AO', SECTION)


def _upstream(socket: bpy.types.NodeSocket) -> set[bpy.types.Node]:
    pending = [link.from_node for link in socket.links]
    seen: set[bpy.types.Node] = set()
    while pending:
        current = pending.pop()
        if current not in seen:
            seen.add(current)
            pending.extend(link.from_node for item in current.inputs for link in item.links)
    return seen


def fur_transmission_input(tree: bpy.types.ShaderNodeTree) -> bpy.types.NodeSocket | None:
    """Return the dry TT input of a source shell. Physical Curves use a separate BSDF."""
    if 'source_fur_transmission' not in tree:
        return None
    record: object = json.loads(tree['source_fur_transmission'])
    if not isinstance(record, dict) or not isinstance(record.get('intensity_node'), str):
        raise ValueError(f'Expected a wettable Fur transmission record: {tree.name}')
    mix: bpy.types.Node = tree.nodes[record['intensity_node']]
    if mix.type != 'MIX' or mix.data_type != 'FLOAT':
        raise ValueError(f'Expected a scalar Fur transmission blend: {tree.name}/{mix.name}')
    return mix.inputs['A']


def _consumers(tree: bpy.types.ShaderNodeTree, record: Mapping[str, object]) -> tuple[bpy.types.NodeSocket, ...]:
    rows = record.get('consumers')
    if not isinstance(rows, list) or not rows:
        raise ValueError('Fur transmission requires its recorded original NdotL consumers')
    result: list[bpy.types.NodeSocket] = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get('node'), str) or type(row.get('input')) is not int:
            raise TypeError('Fur transmission consumer must contain a node name and input index')
        result.append(tree.nodes[row['node']].inputs[row['input']])
    return tuple(result)


def restore_fur_ndotl(tree: bpy.types.ShaderNodeTree, record: Mapping[str, object]) -> None:
    """Reconnect the preserved baseline for a controlled comparison."""
    original = tree.nodes[str(record['original_node'])].outputs['Value']
    for socket in _consumers(tree, record):
        tree.links.new(original, socket)


def connect_fur_transmission(tree: bpy.types.ShaderNodeTree, record: Mapping[str, object]) -> None:
    """Reconnect the independently retained Fur transmission result."""
    modified = tree.nodes[str(record['modified_node'])].outputs[0]
    for socket in _consumers(tree, record):
        tree.links.new(modified, socket)


def attach_fur_transmission(tree: bpy.types.ShaderNodeTree, source: MaterialSource) -> dict[str, object]:
    """Reuse active coverage samples and retain the complete ordinary shading graph."""
    if source.shader != 'HGRP/CharacterNPR' or '_CHARACTER_FUR' not in source.keywords:
        return {'status': 'not_selected'}
    values: dict[str, float] = {}
    for key in ('_FurTTIntensity', '_FurNoise'):
        value = source.floats[key]
        if source.shader_property_types.get(key) not in (2, 3) or not math.isfinite(value) or value < 0.0:
            raise ValueError(f'Invalid source Fur transmission parameter: material={source.identity}, {key}={value}')
        values[key] = value
    if not 0.0 <= values['_FurTTIntensity'] <= 1.0:
        raise ValueError(f'Unsupported source Fur transmission intensity: material={source.identity}, values={values}')
    output, = (item for item in tree.nodes if item.type == 'GROUP_OUTPUT' and item.is_active_output)
    coverage = _upstream(output.inputs['Coverage'])
    sample, = (item for item in coverage if item.type == 'TEX_IMAGE' and item.get('source_coverage_slot') == '_FurMap')
    red, = (item for item in coverage if item.type == 'SEPARATE_COLOR'
            and len(item.inputs[0].links) == 1 and item.inputs[0].links[0].from_node == sample)
    layer, = (item for item in coverage if item.type == 'SEPXYZ' and len(item.inputs[0].links) == 1
              and item.inputs[0].links[0].from_node.type == 'UVMAP'
              and item.inputs[0].links[0].from_node.uv_map == 'UV1')
    binding, = (item for item in source.textures if item.name == '_FurMap')
    if tuple(json.loads(sample['source_identity'])) != binding.identity:
        raise ValueError(f'Active Fur coverage sample differs from source transmission binding: {source.identity}')
    if 'source_fur_transmission' in tree:
        record = cast(dict[str, object], json.loads(tree['source_fur_transmission']))
        if record['parameters'] != values or record['source_identity'] != list(source.identity):
            raise ValueError(f'Existing Fur transmission differs from source: {source.identity}')
        for key, replacement, component in (('red_node', red, 'Red'), ('layer_node', layer, 'X')):
            previous = tree.nodes[str(record[key])]
            if previous != replacement:
                for link in tuple(previous.outputs[component].links):
                    if link.to_node.get('endfield_layout_section') == SECTION:
                        tree.links.new(replacement.outputs[component], link.to_socket)
                record[key] = replacement.name
        record['fur_sample_node'] = sample.name
        record['fur_sample_sha256'] = sample['source_sha256']
        tree['source_fur_transmission'] = json.dumps(record, sort_keys=True)
        verify_fur_transmission(tree, record)
        return record
    original, = (item for item in tree.nodes if item.type == 'VECT_MATH'
                 and item.operation == 'DOT_PRODUCT' and item.label == 'Artist N dot L')
    if original not in _upstream(output.inputs['Shader']) or len(original.inputs[1].links) != 1:
        raise ValueError(f'Fur transmission requires the active complete host NPR lighting: {tree.name}')
    direction: bpy.types.Node = original.inputs[1].links[0].from_node
    lighting: bpy.types.Node = direction.inputs[0].links[0].from_node
    destinations = tuple(link.to_socket for link in original.outputs['Value'].links)
    if not destinations:
        raise ValueError(f'Fur transmission cannot find ordinary NdotL consumers: {tree.name}')
    facing: bpy.types.NodeSocket = lighting.outputs['Backlight Facing']
    # smoothstep(0, 0.7, 1 - red), with reversed output endpoints.
    smooth: bpy.types.Node = node(tree, 'ShaderNodeMapRange', 'Smooth Fur inverse', SECTION)
    smooth.interpolation_type = 'SMOOTHSTEP'
    smooth.clamp = True
    smooth.inputs['From Min'].default_value = 0.3
    smooth.inputs['From Max'].default_value = 1.0
    smooth.inputs['To Min'].default_value = 1.0
    smooth.inputs['To Max'].default_value = 0.0
    tree.links.new(red.outputs['Red'], smooth.inputs['Value'])
    weight: bpy.types.NodeSocket = math_node(tree, 'MULTIPLY', facing, values['_FurNoise'], 'Source Fur noise weight', SECTION)
    factor: bpy.types.NodeSocket = math_node(tree, 'MULTIPLY', weight, smooth.outputs['Result'], 'Camera-facing Fur transmission', SECTION)
    mix: bpy.types.Node = _fur_mix(tree, 'Source Fur transmission intensity')
    mix.inputs['A'].default_value = values['_FurTTIntensity']
    mix.inputs['B'].default_value = 1.15
    tree.links.new(factor, mix.inputs['Factor'])
    transmission: bpy.types.NodeSocket = mix.outputs['Result']
    modified = math_node(tree, 'ADD', original.outputs['Value'], math_node(tree, 'MULTIPLY', transmission, layer.outputs['X'], 'Source layer-scaled transmission', SECTION), 'Transmitted Fur NdotL', SECTION)
    modified = math_node(tree, 'MINIMUM', math_node(tree, 'MAXIMUM', modified, -1.0, 'Fur NdotL lower clamp', SECTION), 1.0, 'Fur NdotL upper clamp', SECTION)
    record: dict[str, object] = {
        'format': 'EndfieldFurTransmission/1', 'status': 'source_inputs_host_lighting_approximation',
        'source_identity': list(source.identity), 'keyword': '_CHARACTER_FUR', 'parameters': values,
        'original_node': original.name, 'modified_node': modified.node.name,
        'consumers': [{'node': item.node.name, 'input': list(item.node.inputs).index(item)} for item in destinations],
        'fur_sample_node': sample.name, 'fur_sample_sha256': sample['source_sha256'],
        'red_node': red.name, 'layer_node': layer.name, 'lighting_node': lighting.name, 'intensity_node': mix.name,
        'native_shader_semantics_verified': False,
        'scope': 'Generated Fur transmission arithmetic on the active coverage FurMap red sample and UV1.x. Host horizontal XY camera/light facing substitutes unbound game globals. Original NdotL, complete ramp, BRDF, source colors, coverage and emission remain retained.',
    }
    tree['source_fur_transmission'] = json.dumps(record, sort_keys=True)
    connect_fur_transmission(tree, record)
    verify_fur_transmission(tree, record)
    return record


def verify_fur_transmission(tree: bpy.types.ShaderNodeTree, record: Mapping[str, object]) -> None:
    """Check real connections, including the coverage sample and original normal path."""
    if json.loads(tree['source_fur_transmission']) != dict(record):
        raise AssertionError(f'Fur transmission source record changed: {tree.name}')
    original = tree.nodes[str(record['original_node'])]
    modified = tree.nodes[str(record['modified_node'])]
    sample = tree.nodes[str(record['fur_sample_node'])]
    red = tree.nodes[str(record['red_node'])]
    layer = tree.nodes[str(record['layer_node'])]
    output, = (item for item in tree.nodes if item.type == 'GROUP_OUTPUT' and item.is_active_output)
    shader = _upstream(output.inputs['Shader'])
    coverage = _upstream(output.inputs['Coverage'])
    if (original not in shader or modified not in shader or sample not in shader or layer not in shader
            or sample not in coverage or layer not in coverage
            or sample.get('source_coverage_slot') != '_FurMap' or sample['source_sha256'] != record['fur_sample_sha256']
            or len(red.inputs[0].links) != 1 or red.inputs[0].links[0].from_node != sample
            or layer.inputs[0].links[0].from_node.uv_map != 'UV1'
            or any(len(item.links) != 1 or item.links[0].from_node != modified for item in _consumers(tree, record))):
        raise AssertionError(f'Fur transmission is disconnected from its active source coverage or ordinary NPR ramp: {tree.name}')
