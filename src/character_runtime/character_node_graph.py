"""Shared external Blender node-tree operations for character research graphs."""
from __future__ import annotations

import bpy


# Blender's CAMERA vector +Z points into the scene. HGRP inverse-view +Z points out.
INVERSE_VIEW_Z: tuple[float, float, float] = (0.0, 0.0, -1.0)


def node(tree: bpy.types.NodeTree, kind: str, label: str, section: str) -> bpy.types.Node:
    result = tree.nodes.new(kind)
    result.label = label
    sections = {
        "Packed Tangent Normal - Source Channels": "Source Tangent Normal",
        "Overlay Multiply - APPROXIMATION": "Approx Overlay Multiply",
        "Shared Engine Surface - APPROXIMATION": "Approx Engine Surface",
        "Extra Pass Controls - APPROXIMATION": "Approx Extra Pass Controls",
        "Overlay Composition - APPROXIMATION": "Approx Overlay Composition",
        "Approximate Environment Controls": "Approx Environment Controls",
    }
    result["endfield_layout_section"] = sections.get(section, section)
    return result


def math_node(tree: bpy.types.NodeTree, operation: str, left: bpy.types.NodeSocket | float, right: bpy.types.NodeSocket | float, label: str, section: str) -> bpy.types.NodeSocket:
    result = node(tree, "ShaderNodeMath", label, section)
    result.operation = operation
    for index, value in enumerate((left, right)):
        if isinstance(value, (float, int)):
            result.inputs[index].default_value = value
        else:
            tree.links.new(value, result.inputs[index])
    return result.outputs[0]


def color_mix(tree: bpy.types.NodeTree, mode: str, factor: bpy.types.NodeSocket | float, first: bpy.types.NodeSocket | tuple[float, float, float, float], second: bpy.types.NodeSocket | tuple[float, float, float, float], label: str, section: str) -> bpy.types.NodeSocket:
    result = node(tree, "ShaderNodeMixRGB", label, section)
    result.blend_type = mode
    for index, value in enumerate((factor, first, second)):
        if isinstance(value, bpy.types.NodeSocket):
            tree.links.new(value, result.inputs[index])
        else:
            result.inputs[index].default_value = value
    return result.outputs[0]


def input_socket(tree: bpy.types.NodeTree, name: str, kind: str, value: float | tuple[float, float, float, float], description: str) -> None:
    socket = tree.interface.new_socket(name=name, in_out="INPUT", socket_type=kind)
    socket.default_value = value
    socket.description = description


def orient_backfaces(
    tree: bpy.types.NodeTree,
    normal: bpy.types.NodeSocket,
    flip: float,
) -> bpy.types.NodeSocket:
    """Undo the host's automatic backface inversion only where HGRP preserves the front normal."""
    if flip == 0.0:
        return normal
    if not 0.0 <= flip <= 1.0:
        raise ValueError(f"Invalid backface normal factor: group={tree.name}, value={flip}")
    section: str = "Source Tangent Normal"
    geometry: bpy.types.Node = node(tree, "ShaderNodeNewGeometry", "Source face orientation", section)
    sign: bpy.types.Node = node(tree, "ShaderNodeMath", "Host to source backface sign", section)
    sign.operation = "MULTIPLY_ADD"
    tree.links.new(geometry.outputs["Backfacing"], sign.inputs[0])
    sign.inputs[1].default_value = -2.0 * flip
    sign.inputs[2].default_value = 1.0
    result: bpy.types.Node = node(tree, "ShaderNodeVectorMath", "Source two-sided normal", section)
    result.operation = "SCALE"
    tree.links.new(normal, result.inputs[0])
    tree.links.new(sign.outputs[0], result.inputs["Scale"])
    return result.outputs[0]


def packed_tangent_rgb(
    tree: bpy.types.NodeTree,
    red: bpy.types.NodeSocket,
    green: bpy.types.NodeSocket,
    strength: bpy.types.NodeSocket | float,
    section: str,
) -> bpy.types.NodeSocket:
    """Recover Z from the unscaled pair, then apply strength to XY only."""
    pair = node(tree, "ShaderNodeCombineXYZ", "Packed normal XY", section)
    tree.links.new(red, pair.inputs["X"])
    tree.links.new(green, pair.inputs["Y"])
    signed = node(tree, "ShaderNodeVectorMath", "Decode signed tangent XY", section)
    signed.operation = "MULTIPLY_ADD"
    tree.links.new(pair.outputs[0], signed.inputs[0])
    signed.inputs[1].default_value = (2.0, 2.0, 0.0)
    signed.inputs[2].default_value = (-1.0, -1.0, 0.0)
    length_sq = node(tree, "ShaderNodeVectorMath", "Unscaled XY length squared", section)
    length_sq.operation = "DOT_PRODUCT"
    tree.links.new(signed.outputs[0], length_sq.inputs[0])
    tree.links.new(signed.outputs[0], length_sq.inputs[1])
    remaining = math_node(tree, "SUBTRACT", 1.0, length_sq.outputs["Value"], "Clamp normal Z squared", section)
    remaining.node.use_clamp = True
    z = math_node(tree, "SQRT", remaining, 0.0, "Reconstruct positive Z", section)
    vertical = node(tree, "ShaderNodeCombineXYZ", "Unscaled normal Z", section)
    tree.links.new(z, vertical.inputs["Z"])
    normal = node(tree, "ShaderNodeVectorMath", "Scale tangent XY after Z recovery", section)
    normal.operation = "MULTIPLY_ADD"
    tree.links.new(signed.outputs[0], normal.inputs[0])
    if isinstance(strength, bpy.types.NodeSocket):
        tree.links.new(strength, normal.inputs[1])
    else:
        normal.inputs[1].default_value = (strength,) * 3
    tree.links.new(vertical.outputs[0], normal.inputs[2])
    encoded = node(tree, "ShaderNodeVectorMath", "Encoded reconstructed tangent normal", section)
    encoded.operation = "MULTIPLY_ADD"
    tree.links.new(normal.outputs[0], encoded.inputs[0])
    encoded.inputs[1].default_value = (0.5,) * 3
    encoded.inputs[2].default_value = (0.5,) * 3
    return encoded.outputs[0]


