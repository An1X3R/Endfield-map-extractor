"""Build alpha-aware shadow proxy geometry node groups."""
from __future__ import annotations

from math import isfinite

import bpy


ALPHA_MODIFIER: str = "EF Source Caster Alpha"
COVERAGE: str = "EF Caster Coverage"
TRIANGLE: str = "ef_caster_triangle"
WEIGHTS: str = "ef_caster_weights"


def _number(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be numeric, got {type(value).__name__}")
    result = float(value)
    if not isfinite(result):
        raise ValueError(f"{name} must be finite, got {result}")
    return result


def _uv_pair(value: tuple[float, float], name: str) -> tuple[float, float]:
    if not isinstance(value, tuple) or len(value) != 2:
        raise ValueError(f"{name} must be a two-number tuple")
    return _number(value[0], f"{name}[0]"), _number(value[1], f"{name}[1]")


def _validate_common(
    name: str,
    packed_image: bpy.types.Image,
    uv_layer: str,
    uv_scale: tuple[float, float],
    uv_offset: tuple[float, float],
    color_alpha: float,
    subdivision_level: int,
) -> tuple[float, float, float, float, float]:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("name must be a non-empty string")
    if len(name) > 63:
        raise ValueError("name must not exceed Blender's 63-character node-tree limit")
    if not isinstance(packed_image, bpy.types.Image):
        raise TypeError("packed_image must be a Blender Image datablock")
    registered = bpy.data.images.get(packed_image.name)
    if registered is None or registered.as_pointer() != packed_image.as_pointer():
        raise ValueError("packed_image is not registered in bpy.data.images")
    if packed_image.packed_file is None:
        raise ValueError(f"Image {packed_image.name!r} must be packed into the blend file")
    if not packed_image.has_data or min(packed_image.size) < 1:
        raise ValueError(f"Image {packed_image.name!r} has no pixel data")
    if not isinstance(uv_layer, str) or not uv_layer.strip():
        raise ValueError("uv_layer must be a non-empty UV attribute name")

    scale_x, scale_y = _uv_pair(uv_scale, "uv_scale")
    offset_x, offset_y = _uv_pair(uv_offset, "uv_offset")
    alpha = _number(color_alpha, "color_alpha")
    if alpha < 0.0 or alpha > 1.0:
        raise ValueError(f"color_alpha must be from 0 through 1, got {alpha}")
    if isinstance(subdivision_level, bool) or not isinstance(subdivision_level, int):
        raise ValueError("subdivision_level must be an integer from 0 through 2")
    if subdivision_level < 0 or subdivision_level > 2:
        raise ValueError(f"subdivision_level must be from 0 through 2, got {subdivision_level}")
    return scale_x, scale_y, offset_x, offset_y, alpha


def _node(
    tree: bpy.types.NodeTree,
    identifier: str,
    label: str,
    x: float,
    y: float,
) -> bpy.types.Node:
    if len(label) > 63:
        raise ValueError(f"Node label exceeds Blender's 63-character limit: {label}")
    node = tree.nodes.new(identifier)
    node.label = label
    node.location = (x, y)
    return node


def _captured_uv(tree: bpy.types.NodeTree, uv_layer: str, y: float) -> bpy.types.NodeSocket:
    """Keep each required UV as an anonymous corner field across proxy subdivision."""
    capture: bpy.types.Node = tree.nodes["Caster UVs"]
    if uv_layer not in capture.capture_items:
        uv: bpy.types.Node = _node(tree, "GeometryNodeInputNamedAttribute", f"Read {uv_layer}", -1750.0, y)
        uv.data_type = "FLOAT_VECTOR"
        uv.inputs["Name"].default_value = uv_layer
        capture.capture_items.new("VECTOR", uv_layer)
        tree.links.new(uv.outputs["Attribute"], capture.inputs[uv_layer])
    return capture.outputs[uv_layer]


def _alpha_graph(
    name: str,
    packed_image: bpy.types.Image,
    uv_layer: str,
    uv_scale: tuple[float, float],
    uv_offset: tuple[float, float],
    color_alpha: float,
    subdivision_level: int,
) -> tuple[bpy.types.NodeTree, bpy.types.NodeSocket, bpy.types.NodeSocket, bpy.types.Node]:
    scale_x, scale_y, offset_x, offset_y, alpha = _validate_common(
        name,
        packed_image,
        uv_layer,
        uv_scale,
        uv_offset,
        color_alpha,
        subdivision_level,
    )

    tree = bpy.data.node_groups.new(name, "GeometryNodeTree")
    tree.interface.new_socket(name="Geometry", in_out="INPUT", socket_type="NodeSocketGeometry")
    tree.interface.new_socket(name="Geometry", in_out="OUTPUT", socket_type="NodeSocketGeometry")
    group_input = _node(tree, "NodeGroupInput", "Proxy mesh input", -1750.0, 420.0)
    group_output = _node(tree, "NodeGroupOutput", "Alpha-filtered proxy", 1100.0, 420.0)

    # Skinning is complete. Do not subdivide hundreds of spent deform groups.
    capture: bpy.types.Node = _node(tree, "GeometryNodeCaptureAttribute", "Caster UVs", -1450.0, 420.0)
    capture.name = "Caster UVs"
    capture.domain = "CORNER"
    capture.capture_items.clear()
    tree.links.new(group_input.outputs["Geometry"], capture.inputs["Geometry"])
    trim: bpy.types.Node = _node(tree, "GeometryNodeRemoveAttribute", "Drop proxy attributes", -1180.0, 420.0)
    trim.pattern_mode = "WILDCARD"
    trim.inputs["Name"].default_value = "*"
    tree.links.new(capture.outputs["Geometry"], trim.inputs["Geometry"])
    subdivide = _node(tree, "GeometryNodeSubdivideMesh", "Subdivide before alpha sampling", -900.0, 420.0)
    subdivide.inputs["Level"].default_value = subdivision_level
    tree.links.new(trim.outputs["Geometry"], subdivide.inputs["Mesh"])

    uv_scale_node = _node(tree, "ShaderNodeVectorMath", "Apply UV scale", -740.0, 40.0)
    uv_scale_node.operation = "MULTIPLY"
    uv_scale_node.inputs[0].default_value = (scale_x, scale_y, 1.0)
    tree.links.new(_captured_uv(tree, uv_layer, 100.0), uv_scale_node.inputs[1])

    uv_offset_node = _node(tree, "ShaderNodeVectorMath", "Apply UV offset", -500.0, 40.0)
    uv_offset_node.operation = "ADD"
    uv_offset_node.inputs[0].default_value = (offset_x, offset_y, 0.0)
    tree.links.new(uv_scale_node.outputs["Vector"], uv_offset_node.inputs[1])

    texture = _node(tree, "GeometryNodeImageTexture", "Sample packed BaseMap alpha", -240.0, 40.0)
    texture.interpolation = "Linear"
    texture.extension = "REPEAT"
    texture.inputs["Image"].default_value = packed_image
    tree.links.new(uv_offset_node.outputs["Vector"], texture.inputs["Vector"])

    alpha_product = _node(tree, "ShaderNodeMath", "BaseMap alpha times BaseColor alpha", 20.0, 40.0)
    alpha_product.operation = "MULTIPLY"
    alpha_product.inputs[1].default_value = alpha
    tree.links.new(texture.outputs["Alpha"], alpha_product.inputs[0])

    tree["alpha_image"] = packed_image.name
    tree["uv_layer"] = uv_layer
    tree["uv_scale"] = [scale_x, scale_y]
    tree["uv_offset"] = [offset_x, offset_y]
    tree["color_alpha"] = alpha
    tree["subdivision_level"] = subdivision_level
    tree["sampling_domain"] = "FACE after subdivision"
    return tree, subdivide.outputs["Mesh"], alpha_product.outputs["Value"], group_output


def alpha_clip(
    name: str,
    packed_image: bpy.types.Image,
    uv_layer: str,
    uv_scale: tuple[float, float],
    uv_offset: tuple[float, float],
    color_alpha: float,
    threshold: float,
    subdivision_level: int,
) -> bpy.types.NodeTree:
    """Delete subdivided proxy faces where sampled alpha is below threshold."""
    clip_threshold = _number(threshold, "threshold")
    if clip_threshold < 0.0 or clip_threshold > 1.0:
        raise ValueError(f"threshold must be from 0 through 1, got {clip_threshold}")

    tree, geometry, alpha, group_output = _alpha_graph(
        name,
        packed_image,
        uv_layer,
        uv_scale,
        uv_offset,
        color_alpha,
        subdivision_level,
    )
    remove_test = _node(tree, "ShaderNodeMath", "Delete where alpha is below threshold", 280.0, 40.0)
    remove_test.operation = "LESS_THAN"
    remove_test.inputs[1].default_value = clip_threshold
    tree.links.new(alpha, remove_test.inputs[0])

    delete = _node(tree, "GeometryNodeDeleteGeometry", "Delete transparent faces", 560.0, 420.0)
    delete.domain = "FACE"
    tree.links.new(geometry, delete.inputs["Geometry"])
    tree.links.new(remove_test.outputs["Value"], delete.inputs["Selection"])
    tree.links.new(delete.outputs["Geometry"], group_output.inputs["Geometry"])

    tree["alpha_mode"] = "clip"
    tree["threshold"] = clip_threshold
    tree["coverage_formula"] = "BaseMap.a * BaseColor.a >= threshold"
    return tree


def multiply_clip_mask(tree: bpy.types.NodeTree, packed_image: bpy.types.Image,
                       uv_layer: str, uv_scale: tuple[float, float],
                       uv_offset: tuple[float, float]) -> None:
    """Multiply the explicit UV1 mask red channel before the existing clip comparison."""
    if tree.get("alpha_mode") != "clip":
        raise ValueError(f"Extra alpha mask requires an existing clip kernel: {tree.name}")
    sx, sy, ox, oy, _ = _validate_common(tree.name, packed_image, uv_layer, uv_scale,
                                        uv_offset, 1.0, tree["subdivision_level"])
    matches = tuple(node for node in tree.nodes if node.label == "Delete where alpha is below threshold")
    if len(matches) != 1 or len(matches[0].inputs[0].links) != 1:
        raise ValueError(f"Existing caster clip alpha consumer is absent or ambiguous: {tree.name}")
    target = matches[0].inputs[0]
    alpha = target.links[0].from_socket
    scale = _node(tree, "ShaderNodeVectorMath", "Extra alpha mask source scale", -760.0, -500.0)
    scale.operation = "MULTIPLY"
    scale.inputs[1].default_value = (sx, sy, 1.0)
    tree.links.new(_captured_uv(tree, uv_layer, -250.0), scale.inputs[0])
    offset = _node(tree, "ShaderNodeVectorMath", "Extra alpha mask source offset", -520.0, -500.0)
    offset.operation = "ADD"
    offset.inputs[1].default_value = (ox, oy, 0.0)
    tree.links.new(scale.outputs[0], offset.inputs[0])
    sample = _node(tree, "GeometryNodeImageTexture", "Sample packed UV1 alpha mask", -280.0, -500.0)
    sample.interpolation = "Linear"
    sample.extension = "REPEAT"
    sample.inputs["Image"].default_value = packed_image
    tree.links.new(offset.outputs[0], sample.inputs["Vector"])
    channels = _node(tree, "ShaderNodeSeparateXYZ", "UV1 Alpha/Root/Depth/ID red", -40.0, -500.0)
    tree.links.new(sample.outputs["Color"], channels.inputs[0])
    product = _node(tree, "ShaderNodeMath", "Source alpha times UV1 mask red", 200.0, -500.0)
    product.operation = "MULTIPLY"
    tree.links.new(alpha, product.inputs[0])
    tree.links.new(channels.outputs["X"], product.inputs[1])
    tree.links.new(product.outputs[0], target)
    tree["extra_alpha_mask_image"] = packed_image.name
    tree["extra_alpha_mask_uv"] = uv_layer
    tree["extra_alpha_mask_scale"] = [sx, sy]
    tree["extra_alpha_mask_offset"] = [ox, oy]
    tree["coverage_formula"] = "BaseMap.a * BaseColor.a * ExtraAlphaMask(UV1).r >= threshold"
    tree["extra_alpha_mask_scope"] = "Source UV1 Alpha/Root/Depth/ID host interpretation; native program equivalence unverified."


def alpha_dither(
    name: str,
    packed_image: bpy.types.Image,
    uv_layer: str,
    uv_scale: tuple[float, float],
    uv_offset: tuple[float, float],
    color_alpha: float,
    seed: int,
    subdivision_level: int,
) -> bpy.types.NodeTree:
    """Delete faces using stable per-face coverage as a screen-door approximation."""
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ValueError(f"seed must be an integer, got {type(seed).__name__}")
    if seed < -2147483648 or seed > 2147483647:
        raise ValueError(f"seed must fit a signed 32-bit integer, got {seed}")

    tree, geometry, alpha, group_output = _alpha_graph(
        name,
        packed_image,
        uv_layer,
        uv_scale,
        uv_offset,
        color_alpha,
        subdivision_level,
    )
    coverage = _node(tree, "ShaderNodeMath", "Square root alpha coverage", 280.0, 40.0)
    coverage.operation = "SQRT"
    tree.links.new(alpha, coverage.inputs[0])

    index = _node(tree, "GeometryNodeInputIndex", "Stable face index", 20.0, -300.0)
    random = _node(tree, "FunctionNodeRandomValue", "Stable face-hash approximation", 280.0, -300.0)
    random.data_type = "FLOAT"
    if any(
        not random.inputs[index].enabled or random.inputs[index].bl_idname != "NodeSocketInt"
        for index in (7, 8)
    ):
        raise RuntimeError("Blender Random Value node has an unexpected ID/Seed socket layout")
    if any(
        not random.inputs[index].enabled or random.inputs[index].bl_idname != "NodeSocketFloat"
        for index in (2, 3)
    ) or not random.outputs[1].enabled or random.outputs[1].bl_idname != "NodeSocketFloat":
        raise RuntimeError("Blender Random Value FLOAT sockets do not match the expected API")
    random.inputs[2].default_value = 0.0
    random.inputs[3].default_value = 1.0
    random.inputs[8].default_value = seed
    tree.links.new(index.outputs["Index"], random.inputs[7])

    remove_test = _node(tree, "ShaderNodeMath", "Delete above alpha coverage", 560.0, 40.0)
    remove_test.operation = "GREATER_THAN"
    tree.links.new(random.outputs[1], remove_test.inputs[0])
    tree.links.new(coverage.outputs["Value"], remove_test.inputs[1])

    delete = _node(tree, "GeometryNodeDeleteGeometry", "Delete dithered faces", 820.0, 420.0)
    delete.domain = "FACE"
    tree.links.new(geometry, delete.inputs["Geometry"])
    tree.links.new(remove_test.outputs["Value"], delete.inputs["Selection"])
    tree.links.new(delete.outputs["Geometry"], group_output.inputs["Geometry"])

    tree["alpha_mode"] = "dither"
    tree["dither_seed"] = seed
    tree["coverage_formula"] = "sqrt(BaseMap.a * BaseColor.a)"
    tree["dither_semantics"] = "Stable per-face hash approximation; not native screen-pixel dithering"
    return tree


def _fold_opaque_faces(tree: bpy.types.GeometryNodeTree) -> None:
    """Keep a parent triangle exactly when none of its opacity samples were rejected."""
    split, = (n for n in tree.nodes if n.bl_idname == "GeometryNodeSubdivideMesh")
    delete, = (n for n in tree.nodes if n.bl_idname == "GeometryNodeDeleteGeometry")
    source: bpy.types.NodeSocket = split.inputs["Mesh"].links[0].from_socket
    tested: bpy.types.NodeSocket = delete.inputs["Geometry"].links[0].from_socket
    removed: bpy.types.NodeSocket = delete.inputs["Selection"].links[0].from_socket
    index: bpy.types.Node = _node(tree, "GeometryNodeInputIndex", "Original face", -1140., 880.)
    parent: bpy.types.Node = _node(tree, "GeometryNodeCaptureAttribute", "Triangle ID", -930., 780.)
    parent.domain = "FACE"
    parent.capture_items.clear()
    parent.capture_items.new("INT", "Parent")
    tree.links.new(source, parent.inputs["Geometry"])
    tree.links.new(index.outputs[0], parent.inputs["Parent"])
    tree.links.new(parent.outputs["Geometry"], split.inputs["Mesh"])

    # Resolve the dither index on the original sample domain, before joining either mesh.
    child: bpy.types.Node = _node(tree, "GeometryNodeCaptureAttribute", "Opacity decisions", 790., 460.)
    child.domain = "FACE"
    child.capture_items.clear()
    child.capture_items.new("BOOLEAN", "Child")
    child.capture_items.new("BOOLEAN", "Rejected")
    child.inputs["Child"].default_value = True
    tree.links.new(tested, child.inputs["Geometry"])
    tree.links.new(removed, child.inputs["Rejected"])
    both: bpy.types.Node = _node(tree, "GeometryNodeJoinGeometry", "Triangles and samples", 1030., 850.)
    tree.links.new(parent.outputs["Geometry"], both.inputs["Geometry"])
    tree.links.new(child.outputs["Geometry"], both.inputs["Geometry"])
    count: bpy.types.Node = _node(tree, "GeometryNodeAccumulateField", "Holes per triangle", 1030., 360.)
    count.domain = "FACE"
    count.data_type = "INT"
    tree.links.new(parent.outputs["Parent"], count.inputs["Group ID"])
    tree.links.new(child.outputs["Rejected"], count.inputs["Value"])
    # A parent with holes needs its surviving children. An intact one needs only itself.
    discard: bpy.types.Node = _node(tree, "FunctionNodeBooleanMath", "Redundant subdivision or parent", 1260., 380.)
    discard.operation = "XOR"
    tree.links.new(count.outputs["Total"], discard.inputs[0])
    tree.links.new(child.outputs["Child"], discard.inputs[1])
    reject: bpy.types.Node = _node(tree, "FunctionNodeBooleanMath", "Discard including holes", 1480., 310.)
    reject.operation = "OR"
    tree.links.new(discard.outputs[0], reject.inputs[0])
    tree.links.new(child.outputs["Rejected"], reject.inputs[1])
    tree.links.new(both.outputs["Geometry"], delete.inputs["Geometry"])
    tree.links.new(reject.outputs[0], delete.inputs["Selection"])
    delete.location = (1700., 760.)


def _triangle_fields(tree: bpy.types.GeometryNodeTree) -> None:
    """Interpolate corner basis vectors with the same subdivision as the opacity UVs."""
    capture: bpy.types.Node = tree.nodes["Caster UVs"]
    index: bpy.types.Node = _node(tree, "GeometryNodeInputIndex", "Source loop", -2840., -680.)
    face: bpy.types.Node = _node(tree, "GeometryNodeFaceOfCorner", "Triangle and local corner", -2640., -680.)
    tree.links.new(index.outputs[0], face.inputs["Corner Index"])
    ids: bpy.types.Node = _node(tree, "ShaderNodeCombineXYZ", "Source point indices", -1870., -680.)
    basis: bpy.types.Node = _node(tree, "ShaderNodeCombineXYZ", "Corner basis", -1870., -1020.)
    for i in range(3):
        y: float = -680. - 260. * i
        corner: bpy.types.Node = _node(tree, "GeometryNodeCornersOfFace", f"Corner {i}", -2400., y)
        tree.links.new(face.outputs["Face Index"], corner.inputs["Face Index"])
        corner.inputs["Sort Index"].default_value = i
        vertex: bpy.types.Node = _node(tree, "GeometryNodeVertexOfCorner", f"Point {i}", -2190., y)
        tree.links.new(corner.outputs["Corner Index"], vertex.inputs["Corner Index"])
        tree.links.new(vertex.outputs["Vertex Index"], ids.inputs[i])
        weight: bpy.types.Node = _node(tree, "ShaderNodeMath", f"Basis {i}", -2190., y - 820.)
        weight.operation = "COMPARE"
        tree.links.new(face.outputs["Index in Face"], weight.inputs[0])
        weight.inputs[1].default_value = i
        weight.inputs[2].default_value = 0.01
        tree.links.new(weight.outputs[0], basis.inputs[i])

    # Any incident triangle gives the same position at an edge. Never average its point IDs.
    first: bpy.types.Node = _node(tree, "GeometryNodeCornersOfVertex", "One surviving corner", 1620., -240.)
    tree.links.new(index.outputs[0], first.inputs["Vertex Index"])
    output, = (n for n in tree.nodes if n.type == "GROUP_OUTPUT" and n.is_active_output)
    geometry: bpy.types.NodeSocket = output.inputs["Geometry"].links[0].from_socket
    for column, (key, vector) in enumerate(((TRIANGLE, ids), (WEIGHTS, basis))):
        capture.capture_items.new("VECTOR", key)
        tree.links.new(vector.outputs[0], capture.inputs[key])
        x: float = 1920. + 240. * column
        select: bpy.types.Node = _node(tree, "GeometryNodeFieldAtIndex", key, x, -40.)
        select.data_type = "FLOAT_VECTOR"
        select.domain = "CORNER"
        tree.links.new(first.outputs["Corner Index"], select.inputs["Index"])
        tree.links.new(capture.outputs[key], select.inputs["Value"])
        store: bpy.types.Node = _node(tree, "GeometryNodeStoreNamedAttribute", key, x, 420.)
        store.domain = "POINT"
        store.data_type = "FLOAT_VECTOR"
        store.inputs["Name"].default_value = key
        tree.links.new(geometry, store.inputs["Geometry"])
        tree.links.new(select.outputs["Value"], store.inputs["Value"])
        geometry = store.outputs[0]
    tree.links.new(geometry, output.inputs["Geometry"])
    output.location = (2420., 420.)


def _components(tree: bpy.types.GeometryNodeTree, key: str, y: float) -> bpy.types.Node:
    field: bpy.types.Node = _node(tree, "GeometryNodeInputNamedAttribute", key, -1150., y)
    field.data_type = "FLOAT_VECTOR"
    field.inputs["Name"].default_value = key
    axes: bpy.types.Node = _node(tree, "ShaderNodeSeparateXYZ", key, -920., y)
    tree.links.new(field.outputs["Attribute"], axes.inputs[0])
    return axes


def _posed_coverage(holder: bpy.types.Object) -> bpy.types.GeometryNodeTree:
    """Move the surviving samples from the current deformed mesh, in proxy space."""
    tree: bpy.types.GeometryNodeTree = bpy.data.node_groups.new("EF Posed Alpha Caster", "GeometryNodeTree")
    for io in ("INPUT", "OUTPUT"):
        tree.interface.new_socket(name="Geometry", in_out=io, socket_type="NodeSocketGeometry")
    source: bpy.types.Node = _node(tree, "NodeGroupInput", "Skinned triangle mesh", -1150., 340.)
    positions: bpy.types.Node = _node(tree, "GeometryNodeInputPosition", "Deformed positions", -1150., 140.)
    ids: bpy.types.Node = _components(tree, TRIANGLE, -80.)
    weights: bpy.types.Node = _components(tree, WEIGHTS, -350.)
    sums: list[bpy.types.NodeSocket] = []
    for i in range(3):
        y: float = 340. - i * 350.
        point: bpy.types.Node = _node(tree, "GeometryNodeSampleIndex", f"Posed point {i}", -640., y)
        point.domain = "POINT"
        point.data_type = "FLOAT_VECTOR"
        tree.links.new(source.outputs["Geometry"], point.inputs["Geometry"])
        tree.links.new(positions.outputs[0], point.inputs["Value"])
        tree.links.new(ids.outputs[i], point.inputs["Index"])
        term: bpy.types.Node = _node(tree, "ShaderNodeVectorMath", f"Weighted point {i}", -390. + i * 200., y)
        term.operation = "MULTIPLY_ADD"
        tree.links.new(point.outputs["Value"], term.inputs[0])
        tree.links.new(weights.outputs[i], term.inputs[1])
        if sums:
            tree.links.new(sums[-1], term.inputs[2])
        else:
            term.inputs[2].default_value = (0., 0., 0.)
        sums.append(term.outputs[0])
    info: bpy.types.Node = _node(tree, "GeometryNodeObjectInfo", "Live opacity coverage", 0., 380.)
    info.transform_space = "ORIGINAL"
    info.inputs["Object"].default_value = holder
    move: bpy.types.Node = _node(tree, "GeometryNodeSetPosition", "Follow posed mesh", 260., 320.)
    tree.links.new(info.outputs["Geometry"], move.inputs["Geometry"])
    tree.links.new(sums[-1], move.inputs["Position"])
    output: bpy.types.Node = _node(tree, "NodeGroupOutput", "Alpha caster", 510., 320.)
    tree.links.new(move.outputs[0], output.inputs[0])
    return tree


def share_alpha_topology(caster: bpy.types.Object, targets: bpy.types.Collection) -> None:
    """Separate UV-only work from skinning on triangle proxies. No baked textures or poses."""
    alpha: bpy.types.Modifier | None = caster.modifiers.get(ALPHA_MODIFIER)
    if alpha is None:
        return
    if not isinstance(alpha, bpy.types.NodesModifier) or alpha.node_group is None:
        raise ValueError(f"Missing caster alpha kernel: {caster.name}/{ALPHA_MODIFIER}")
    mesh: bpy.types.Mesh = caster.data
    coverage: bpy.types.GeometryNodeTree = alpha.node_group
    if not coverage["subdivision_level"] or len(mesh.loops) != 3 * len(mesh.polygons) or len(mesh.vertices) >= 2 ** 24:
        return
    _fold_opaque_faces(coverage)
    _triangle_fields(coverage)
    coverage["shadow_stage"] = COVERAGE
    holder: bpy.types.Object = bpy.data.objects.new("EF Coverage " + caster.name, mesh)
    targets.objects.link(holder)
    holder.hide_render = True
    holder.hide_select = True
    holder.hide_set(True)
    holder.modifiers.new(COVERAGE, "NODES").node_group = coverage
    alpha.node_group = _posed_coverage(holder)
    alpha.node_group["alpha_mode"] = coverage["alpha_mode"]
