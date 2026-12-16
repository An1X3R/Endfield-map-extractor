"""ForwardLit Standard direct-light layers. Environment probes remain host-controlled."""
from __future__ import annotations

import json
import math

import bpy

from character_node_graph import color_mix, math_node, node, orient_backfaces
from character_weather_nodes import combine_vector, vector_math
from patch_character_hgrp import by_label

Tree = bpy.types.ShaderNodeTree
Socket = bpy.types.NodeSocket
Node = bpy.types.Node
Scalar = Socket | float
SECTION = 'Standard Direct Layers'
FRAME: tuple[str, ...] = ('Anisotropy Tangent', 'Anisotropy Bitangent', 'Anisotropy Aspect')
COAT: tuple[str, ...] = ('Coat Normal', 'Coat Mask', 'Coat Alpha', 'Coat F0')


def number(values: dict[str, object], name: str) -> float:
    value: object = values[name]
    if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value):
        raise ValueError(f'Standard source scalar must be finite: {name}={value}')
    return float(value)


def _rgb(source: Tree, key: str) -> tuple[float, float, float, float]:
    colors: object = json.loads(source['source_colors'])
    if not isinstance(colors, dict):
        raise TypeError(f'Expected a source color table on {source.name}')
    color: object = colors[key]
    if not isinstance(color, list) or len(color) != 4 or not all(
        isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in color
    ):
        raise ValueError(f'Expected finite RGBA on {source.name}: {key}={color}')
    return float(color[0]), float(color[1]), float(color[2]), float(color[3])


def _mul(tree: Tree, a: Scalar, b: Scalar, label: str) -> Socket:
    return math_node(tree, 'MULTIPLY', a, b, label, SECTION)


def _dot(tree: Tree, a: Socket, b: Socket, label: str) -> Socket:
    return vector_math(tree, 'DOT_PRODUCT', a, b, label).outputs['Value']


def _scaled(tree: Tree, vector: Socket, scale: Scalar, label: str) -> Socket:
    operation: Node = node(tree, 'ShaderNodeVectorMath', label, SECTION)
    operation.operation = 'SCALE'
    tree.links.new(vector, operation.inputs[0])
    if isinstance(scale, bpy.types.NodeSocket):
        tree.links.new(scale, operation.inputs['Scale'])
    else:
        operation.inputs['Scale'].default_value = scale
    return operation.outputs[0]


def socket_type(value: Socket) -> str:
    return {'VECTOR': 'NodeSocketVector', 'RGBA': 'NodeSocketColor', 'VALUE': 'NodeSocketFloat'}[value.type]


def _publish(tree: Tree, output: Node, name: str, value: Socket) -> None:
    tree.interface.new_socket(name=name, in_out='OUTPUT', socket_type=socket_type(value))
    tree.links.new(value, output.inputs[name])


def _distribution(tree: Tree, normal: Socket, half: Socket, alpha: Socket,
                  tangent: Socket, bitangent: Socket, aspect: Socket) -> Socket:
    """Elliptical distribution, including the source's exact 0/0 branch at unit aspect."""
    tx: Socket = _mul(tree, alpha, math_node(tree, 'ADD', 1., aspect, 'Tangent width', SECTION), 'Alpha T')
    by: Socket = _mul(tree, alpha, math_node(tree, 'SUBTRACT', 1., aspect, 'Bitangent width', SECTION), 'Alpha B')
    area: Socket = _mul(tree, tx, by, 'Anisotropy width product')
    p: Socket = combine_vector(tree, (
        _mul(tree, by, _dot(tree, tangent, half, 'T dot H'), 'Projected tangent'),
        _mul(tree, tx, _dot(tree, bitangent, half, 'B dot H'), 'Projected bitangent'),
        _mul(tree, area, _dot(tree, normal, half, 'N dot H'), 'Projected normal'),
    ), 'Anisotropic projection')
    length2: Socket = _dot(tree, p, p, 'Squared projection')
    numerator: Socket = _mul(tree, _mul(tree, area, area, 'Area squared'), area, 'Area cubed')
    ratio: Socket = math_node(tree, 'DIVIDE', numerator, _mul(tree, length2, length2, 'Projection fourth'),
                              'Elliptical distribution ratio', SECTION)
    # Blender divides zero by zero to zero. COMPARE has an epsilon larger than some valid densities.
    zero: Socket = math_node(tree, 'SIGN', math_node(tree, 'MAXIMUM', area, length2, 'Finite support', SECTION),
                             0., 'Nonzero support', SECTION)
    return math_node(tree, 'ADD', ratio, math_node(tree, 'SUBTRACT', 1., zero, 'Degenerate support', SECTION),
                     'Source anisotropic distribution', SECTION)


def _coat_lobe(tree: Tree, half: Socket, view: Socket, normal: Socket, mask: Socket,
               alpha: Socket, f0: Socket) -> tuple[Socket, Socket]:
    nv: Socket = math_node(tree, 'MAXIMUM', _dot(tree, normal, view, 'Coat N dot V'), 0., 'Coat NV', SECTION)
    nv.node.use_clamp = True
    vh: Socket = math_node(tree, 'SUBTRACT', 1., _dot(tree, view, half, 'Coat V dot H'), 'Coat grazing', SECTION)
    vh.node.use_clamp = True
    schlick: Socket = math_node(tree, 'POWER', vh, 5., 'Coat Schlick weight', SECTION)
    fresnel: Socket = color_mix(tree, 'MIX', schlick, f0, (1., 1., 1., 1.), 'Coat Fresnel', SECTION)
    reflected: Socket = _scaled(tree, fresnel, mask, 'Coat reflectance')
    nh: Socket = _dot(tree, normal, half, 'Coat N dot H')
    a2: Socket = _mul(tree, alpha, alpha, 'Coat alpha squared')
    delta: Socket = math_node(tree, 'SUBTRACT', _mul(tree, nh, a2, 'Coat NH alpha'), nh, 'Coat NH delta', SECTION)
    den: Socket = math_node(tree, 'ADD', _mul(tree, delta, nh, 'Coat denominator delta'), 1., 'Coat denominator', SECTION)
    density: Socket = math_node(tree, 'DIVIDE', a2, _mul(tree, den, den, 'Coat denominator squared'), 'Coat D', SECTION)
    vis: Socket = math_node(tree, 'ADD', _mul(tree, nv, 2., 'Twice coat NV'), alpha, 'Coat visibility term', SECTION)
    visibility: Socket = math_node(tree, 'DIVIDE', .5, math_node(tree, 'ADD', vis, .0001, 'Coat epsilon', SECTION),
                                   'Coat visibility', SECTION)
    result: Socket = _scaled(tree, reflected, _mul(tree, density, visibility, 'Coat DV'), 'Coat lobe')
    return vector_math(tree, 'MINIMUM', result, (20., 20., 20.), 'Bounded clearcoat').outputs[0], reflected


def _frame(tree: Tree, entry: Node, values: dict[str, object]) -> tuple[Socket, Socket]:
    normal: Socket = entry.outputs['Normal']
    if number(values, '_AnisotropyUseGeometryTangent') > .5:
        tangent: Node = node(tree, 'ShaderNodeTangent', 'Source UV0 tangent', SECTION)
        tangent.direction_type = 'UV_MAP'
        tangent.uv_map = 'UV0'
        axis: Socket = tangent.outputs[0]
    else:
        geometry: Node = node(tree, 'ShaderNodeNewGeometry', 'Source vertex normal', SECTION)
        axis = vector_math(tree, 'CROSS_PRODUCT', geometry.outputs['Normal'], entry.outputs['World Up'],
                           'Tangent from world up').outputs[0]
    projected: Socket = _scaled(tree, normal, _dot(tree, axis, normal, 'Normal projection'), 'Normal component')
    flat: Socket = vector_math(tree, 'SUBTRACT', axis, projected, 'Orthogonal tangent').outputs[0]
    t: Socket = vector_math(tree, 'NORMALIZE', flat, (0., 0., 0.), 'Unit tangent').outputs[0]
    # Handedness drops out when both projected components are squared.
    b: Socket = vector_math(tree, 'CROSS_PRODUCT', normal, t, 'Source bitangent').outputs[0]
    return t, b


def anisotropy(source: Tree, tree: Tree, entry: Node, output: Node, ggx: Node,
               values: dict[str, object]) -> tuple[Socket, Socket]:
    """Specialize the private distribution while retaining the shared half vector and visibility."""
    tangent, bitangent = _frame(tree, entry, values)
    green: Socket = entry.outputs['Specular Level']
    aspect: Socket = _mul(tree, green, number(values, '_AnisotropyDirectionMain'), 'Main aspect')
    arithmetic: Tree = ggx.node_tree
    group_in: Node = by_label(arithmetic, 'Source skin vectors and roughness')
    for name, value in zip(FRAME, (tangent, bitangent, aspect), strict=True):
        _publish(tree, output, name, value)
        arithmetic.interface.new_socket(name=name, in_out='INPUT', socket_type=socket_type(value))
        tree.links.new(value, ggx.inputs[name])
    density: Socket = _distribution(
        arithmetic, by_label(arithmetic, 'Normalize skin Normal').outputs[0],
        by_label(arithmetic, 'Normalize skin half vector').outputs[0],
        by_label(arithmetic, 'Skin roughness source minimum').outputs[0],
        *(group_in.outputs[name] for name in FRAME))
    arithmetic.links.new(density, by_label(arithmetic, 'Skin distribution times visibility').inputs[0])
    arithmetic.links.new(density, by_label(arithmetic, 'Current Skin GGX output').inputs['Raw Distribution'])
    arithmetic['source_scope'] = 'Standard anisotropic distribution with shared H and Kelemen visibility.'
    intensity: float = number(values, '_AnisotropyIntensityMultiplier')
    level: Socket = math_node(tree, 'ADD', 1., _mul(tree, green, intensity - 1., 'Anisotropic gain'),
                              'Anisotropic dielectric level', SECTION)
    shift: Socket = _scaled(tree, entry.outputs['View'], number(values, '_AnisotropyOffsetAdditional'), 'Lobe offset')
    shifted: Socket = vector_math(tree, 'ADD', ggx.outputs['Half'], shift, 'Shifted half vector').outputs[0]
    half: Socket = vector_math(tree, 'NORMALIZE', shifted, (0., 0., 0.), 'Secondary half vector').outputs[0]
    second: Socket = _distribution(tree, entry.outputs['Normal'], half, ggx.outputs['Alpha'], tangent, bitangent,
                                   _mul(tree, green, number(values, '_AnisotropyDirectionAdditional'), 'Secondary aspect'))
    strength: Socket = _mul(tree, green, math_node(tree, 'MINIMUM', 20., second, 'Secondary limit', SECTION),
                            'Secondary strength')
    tint: Socket = color_mix(tree, 'MULTIPLY', 1., strength, _rgb(source, '_AnisotropyColorAdditional'),
                             'Secondary lobe tint', SECTION)
    return level, tint


def _mask(source: Tree, tree: Tree, entry: Node, group: Node) -> Socket:
    masks: tuple[Node, ...] = tuple(n for n in source.nodes if n.type == 'TEX_IMAGE' and n.label.startswith('_ClearCoatMask |'))
    tree.interface.new_socket(name='Coat Coverage', in_out='INPUT', socket_type='NodeSocketFloat')
    if len(masks) == 1 and masks[0].image is not None:
        split: Node = node(source, 'ShaderNodeSeparateColor', 'Clearcoat mask red', SECTION)
        source.links.new(masks[0].outputs['Color'], split.inputs[0])
        source.links.new(split.outputs['Red'], group.inputs['Coat Coverage'])
    else:
        defaults: object = json.loads(source['source_null_texture_defaults'])
        if not isinstance(defaults, dict):
            raise TypeError(f'Expected a source texture default table on {source.name}')
        coat: object = defaults.get('_ClearCoatMask')
        if masks or not isinstance(coat, dict) or coat.get('default') != 'white':
            raise ValueError(f'Expected one clearcoat mask or a verified white shader default: {source.name}')
        group.inputs['Coat Coverage'].default_value = 1.
    coverage: Socket = entry.outputs['Coat Coverage']
    active: Socket = math_node(tree, 'GREATER_THAN', coverage, .001, 'Clearcoat threshold', SECTION)
    return _mul(tree, coverage, active, 'Active coat fraction')


def clearcoat(source: Tree, group: Node, entry: Node, output: Node, ggx: Node, values: dict[str, object],
              ramp: bpy.types.Image | None, base: Socket) -> Socket:
    """The ramp modulates the coat alone. Diffuse and base specular lose different amounts of light."""
    tree: Tree = group.node_tree
    mask: Socket = _mask(source, tree, entry, group)
    mode: float = number(values, '_ClearCoatNormalMode')
    normal: Socket = entry.outputs['Normal']
    if mode != 1.:
        geometry: Node = node(tree, 'ShaderNodeNewGeometry', 'Coat geometric normal', SECTION)
        flip: float = number(values, '_BackFaceNormalFlip') if number(values, '_Cull') in (0., 1.) else 0.
        original: Socket = orient_backfaces(tree, geometry.outputs['Normal'], flip)
        normal = color_mix(tree, 'MIX', mode, original, normal, 'Coat normal mode', SECTION)
    metallic: float = number(values, '_ClearCoatMetallic')
    tint: tuple[float, float, float, float] = _rgb(source, '_ClearCoatColor')
    alpha: Node = node(tree, 'ShaderNodeValue', 'Clearcoat roughness squared', SECTION)
    alpha.outputs[0].default_value = max((1. - number(values, '_ClearCoatSmoothness')) ** 2, .0078125)
    color: Node = node(tree, 'ShaderNodeRGB', 'Source coat color', SECTION)
    color.outputs[0].default_value = tint
    f0: Socket = _scaled(tree, color.outputs[0], .04 + .96 * metallic, 'Coat base F0')
    if ramp is not None:
        nv: Socket = math_node(tree, 'MAXIMUM', _dot(tree, normal, entry.outputs['View'], 'Coat view dot'), 0.,
                               'Ramp view angle', SECTION)
        nv.node.use_clamp = True
        uv: Socket = combine_vector(tree, (_mul(tree, nv, nv, 'Coat ramp U'), .5, 0.), 'Coat ramp UV')
        image: Node = node(tree, 'ShaderNodeTexImage', 'Source coat SpecRamp', SECTION)
        image.image = ramp
        image.extension = 'EXTEND'
        image.interpolation = 'Linear'
        tree.links.new(uv, image.inputs[0])
        f0 = vector_math(tree, 'MULTIPLY', f0, image.outputs['Color'], 'Mapped coat F0').outputs[0]
    for name, value in zip(COAT, (normal, mask, alpha.outputs[0], f0), strict=True):
        _publish(tree, output, name, value)
    lobe, reflected = _coat_lobe(tree, ggx.outputs['Half'], entry.outputs['View'], normal, mask, alpha.outputs[0], f0)
    white: tuple[float, float, float, float] = (1., 1., 1., 1.)
    transmitted: Socket = color_mix(tree, 'SUBTRACT', 1., white, reflected, 'Light under coat', SECTION)
    _publish(tree, output, 'Coat Diffuse', color_mix(tree, 'MIX', mask, white, transmitted, 'Diffuse transmission', SECTION))
    both: Socket = vector_math(tree, 'MULTIPLY', transmitted, transmitted, 'Two-way transmission').outputs[0]
    substrate: Socket = vector_math(tree, 'MULTIPLY', base, both, 'Base through coat').outputs[0]
    return vector_math(tree, 'ADD', substrate, lobe, 'Layered clearcoat response').outputs[0]


def light_channels(main: Node) -> tuple[str, ...]:
    return tuple(name for name in FRAME + COAT if name in main.outputs)


def layered_punctual(ordinary: Tree, main: Node) -> Tree:
    """Reuse point and spot attenuation. The secondary shifted lobe belongs to the main light alone."""
    tree: Tree = ordinary.copy()
    tree.name = 'EF Standard layered punctual'
    entry: Node = by_label(tree, 'Explicit additional-light inputs')
    for name in light_channels(main):
        tree.interface.new_socket(name=name, in_out='INPUT', socket_type=socket_type(main.outputs[name]))
    half: Socket = by_label(tree, 'Normalize punctual half vector').outputs[0]
    if FRAME[0] in entry.outputs:
        distribution: Socket = _distribution(
            tree, by_label(tree, 'Normalize punctual specular normal').outputs[0], half,
            by_label(tree, 'Punctual alpha minimum').outputs[0], *(entry.outputs[name] for name in FRAME))
        tree.links.new(distribution, by_label(tree, 'Punctual DV').inputs[0])
    if COAT[0] in entry.outputs:
        view: Socket = by_label(tree, 'Normalize local-light view').outputs[0]
        lobe, _ = _coat_lobe(tree, half, view, *(entry.outputs[name] for name in COAT))
        weight: Socket = by_label(tree, 'Source per-light specular weight').outputs[0]
        ordinary_spec: Socket = by_label(tree, 'Punctual source specular').outputs[0]
        coated: Socket = vector_math(tree, 'ADD', ordinary_spec, _scaled(tree, lobe, weight, 'Weighted local coat'),
                                     'Local base plus coat').outputs[0]
        tree.links.new(coated, by_label(tree, 'Source plain diffuse plus specular').inputs[2])
    return tree
