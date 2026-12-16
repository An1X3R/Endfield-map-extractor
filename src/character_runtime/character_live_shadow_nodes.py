"""Build reusable live Sun-ray shadow attributes for a receiver mesh."""
from __future__ import annotations

from math import isfinite
from typing import TypeAlias

import bpy
from mathutils import Vector

from character_shadow_alpha_nodes import share_alpha_topology


MAIN_SHADOW_ATTRIBUTE = "ef_hgrp_shadow_r"
CHARACTER_SHADOW_ATTRIBUTE = "ef_hgrp_shadow_g"
RAY_INDEX: str = "ef_hgrp_ray_index"
CASTER_TARGET = "EF Shared Ray Target"
PROXY_GEOMETRY = "EF Shadow Geometry Only"
STATIC_TOPOLOGY: str = "EF Static Topology"
Socket: TypeAlias = bpy.types.NodeSocket
Quadrant: TypeAlias = tuple[int, int]
QUADRANTS: tuple[Quadrant, ...] = ((0, 0), (0, 1), (1, 0), (1, 1))


def _finite_number(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a numeric value, got {type(value).__name__}")
    result = float(value)
    if not isfinite(result):
        raise ValueError(f"{name} must be finite, got {result}")
    return result


def _registered_collection(collection: bpy.types.Collection, name: str) -> None:
    if not isinstance(collection, bpy.types.Collection):
        raise TypeError(f"{name} must be an existing bpy.types.Collection")
    registered = bpy.data.collections.get(collection.name)
    if registered is None or registered.as_pointer() != collection.as_pointer():
        raise ValueError(f"{name} is not registered in bpy.data.collections")


def _socket_value(
    tree: bpy.types.NodeTree,
    destination: bpy.types.NodeSocket,
    value: bpy.types.NodeSocket | float,
) -> None:
    if isinstance(value, bpy.types.NodeSocket):
        tree.links.new(value, destination)
    else:
        destination.default_value = value


def _node(
    tree: bpy.types.NodeTree,
    identifier: str,
    label: str,
    x: float,
    y: float,
) -> bpy.types.Node:
    if len(label) > 63:
        raise ValueError(f"Node label exceeds Blender's 63-character limit: {label}")
    result = tree.nodes.new(identifier)
    result.label = label
    result.location = (x, y)
    return result


def _vector_math(
    tree: bpy.types.NodeTree,
    operation: str,
    first: bpy.types.NodeSocket,
    second: bpy.types.NodeSocket | float | None,
    label: str,
    x: float,
    y: float,
) -> bpy.types.NodeSocket:
    result = _node(tree, "ShaderNodeVectorMath", label, x, y)
    result.operation = operation

    if operation == "SCALE":
        if second is None:
            raise ValueError("SCALE requires both a vector and a scalar input")
        _socket_value(tree, result.inputs["Vector"], first)
        _socket_value(tree, result.inputs["Scale"], second)
    elif operation == "ADD":
        if second is None:
            raise ValueError("ADD requires two vector inputs")
        _socket_value(tree, result.inputs[0], first)
        _socket_value(tree, result.inputs[1], second)
    elif operation == "NORMALIZE":
        if second is not None:
            raise ValueError("NORMALIZE accepts exactly one vector input")
        _socket_value(tree, result.inputs[0], first)
    else:
        raise ValueError(f"Unsupported vector math operation: {operation}")
    return result.outputs["Vector"]


def _sun_frame(tree: bpy.types.NodeTree, direction: bpy.types.NodeSocket,
               x: float, y: float) -> tuple[bpy.types.NodeSocket, bpy.types.NodeSocket]:
    """Align the character BVH and parallel rays with Z. Final renders stay in world space."""
    axes: bpy.types.Node = _node(tree, "FunctionNodeAxesToRotation", "Sun Z and world up", x, y)
    axes.primary_axis = "Z"
    axes.secondary_axis = "Y"
    axes.inputs["Secondary Axis"].default_value = (0., 0., 1.)
    tree.links.new(direction, axes.inputs["Primary Axis"])
    inverse: bpy.types.Node = _node(tree, "FunctionNodeInvertRotation", "World to Sun", x + 220., y)
    tree.links.new(axes.outputs[0], inverse.inputs[0])
    viewport: bpy.types.Node = _node(tree, "GeometryNodeIsViewport", "Interactive evaluation", x + 220., y + 160.)
    switch: bpy.types.Node = _node(tree, "GeometryNodeSwitch", "Viewport ray frame", x + 450., y + 100.)
    switch.input_type = "ROTATION"
    tree.links.new(viewport.outputs[0], switch.inputs["Switch"])
    tree.links.new(inverse.outputs[0], switch.inputs["True"])
    return switch.outputs[0], viewport.outputs[0]


def _sun_axis(tree: bpy.types.NodeTree, light: bpy.types.Object,
              x: float, y: float) -> bpy.types.NodeSocket:
    sun: bpy.types.Node = _node(tree, "GeometryNodeObjectInfo", "Sun world transform", x, y)
    sun.transform_space = "ORIGINAL"
    sun.inputs["Object"].default_value = light
    axis: bpy.types.Node = _node(tree, "FunctionNodeTransformDirection", "World Sun axis", x + 260., y)
    axis.inputs["Direction"].default_value = (0., 0., 1.)
    tree.links.new(sun.outputs["Transform"], axis.inputs["Transform"])
    return _vector_math(tree, "NORMALIZE", axis.outputs["Direction"], None, "Unit Sun direction", x + 520., y)


def _caster_target(
    source: bpy.types.Collection, owner: bpy.types.Collection, label: str,
    sun: bpy.types.Object | None,
) -> bpy.types.Object:
    """Realize each collection once. Environment targets remain independent of the Sun."""
    tree = bpy.data.node_groups.new(label, "GeometryNodeTree")
    tree.interface.new_socket(name="Geometry", in_out="OUTPUT", socket_type="NodeSocketGeometry")
    info = _node(tree, "GeometryNodeCollectionInfo", "World-space casters", -480.0, 0.0)
    info.transform_space = "ORIGINAL"
    info.inputs["Collection"].default_value = source
    realize = _node(tree, "GeometryNodeRealizeInstances", "Combine shadow triangles", -220.0, 0.0)
    realize.inputs["Realize All"].default_value = True
    output = _node(tree, "NodeGroupOutput", "Shared ray target", 40.0, 0.0)
    tree.links.new(info.outputs["Instances"], realize.inputs["Geometry"])
    geometry: bpy.types.NodeSocket = realize.outputs["Geometry"]
    if sun is not None:
        direction: bpy.types.NodeSocket = _sun_axis(tree, sun, -1360., -370.)
        frame, _ = _sun_frame(tree, direction, -640., -420.)
        transform: bpy.types.Node = _node(tree, "GeometryNodeTransform", "Sun-aligned triangles", 60., 0.)
        tree.links.new(geometry, transform.inputs["Geometry"])
        tree.links.new(frame, transform.inputs["Rotation"])
        geometry = transform.outputs[0]
        output.location.x = 350.
    tree.links.new(geometry, output.inputs["Geometry"])
    return _register_target(tree, owner)


def _register_target(tree: bpy.types.GeometryNodeTree, owner: bpy.types.Collection) -> bpy.types.Object:
    target: bpy.types.Object = bpy.data.objects.new(tree.name, bpy.data.meshes.new(tree.name))
    owner.objects.link(target)
    target.hide_render = True
    target.hide_select = True
    target.hide_set(True)
    tree["shadow_stage"] = CASTER_TARGET
    target.modifiers.new(CASTER_TARGET, "NODES").node_group = tree
    return target


def _geometry(tree: bpy.types.NodeTree, obj: bpy.types.Object) -> Socket:
    info: bpy.types.Node = _node(tree, "GeometryNodeObjectInfo", obj.name, 0., 0.)
    info.transform_space = "ORIGINAL"
    info.inputs["Object"].default_value = obj
    return info.outputs["Geometry"]


def _centroid(target: bpy.types.Object, owner: bpy.types.Collection) -> bpy.types.Object:
    """Share one split point. Bounds are sensitive to long, sparse accessories."""
    tree: bpy.types.GeometryNodeTree = bpy.data.node_groups.new("EF Sun partition center", "GeometryNodeTree")
    tree.interface.new_socket(name="Geometry", in_out="OUTPUT", socket_type="NodeSocketGeometry")
    center: bpy.types.Node = _node(tree, "GeometryNodeAttributeStatistic", "Posed caster centroid", 0., 0.)
    center.data_type = "FLOAT_VECTOR"
    center.domain = "POINT"
    tree.links.new(_geometry(tree, target), center.inputs["Geometry"])
    position: Socket = _node(tree, "GeometryNodeInputPosition", "Caster position", 0., 0.).outputs[0]
    tree.links.new(position, center.inputs["Attribute"])
    point: bpy.types.Node = _node(tree, "GeometryNodeMeshLine", "Shared center", 0., 0.)
    point.inputs["Count"].default_value = 1
    tree.links.new(center.outputs["Mean"], point.inputs["Start Location"])
    tree.links.new(point.outputs[0], _node(tree, "NodeGroupOutput", "Split point", 0., 0.).inputs[0])
    return _register_target(tree, owner)


def _logic(tree: bpy.types.NodeTree, operation: str, label: str, *values: Socket) -> Socket:
    gate: bpy.types.Node = _node(tree, "FunctionNodeBooleanMath", label, 0., 0.)
    gate.operation = operation
    for index, value in enumerate(values):
        tree.links.new(value, gate.inputs[index])
    return gate.outputs[0]


def _positive_axes(tree: bpy.types.NodeTree, center: bpy.types.Object, position: Socket) -> tuple[Socket, Socket]:
    """Use identical comparisons for casters and rays. Final renders select only the first target."""
    pivot: bpy.types.Node = _node(tree, "GeometryNodeSampleIndex", "Shared split point", 0., 0.)
    pivot.data_type = "FLOAT_VECTOR"
    pivot.domain = "POINT"
    pivot.inputs["Index"].default_value = 0
    tree.links.new(_geometry(tree, center), pivot.inputs["Geometry"])
    tree.links.new(_node(tree, "GeometryNodeInputPosition", "Center position", 0., 0.).outputs[0],
                   pivot.inputs["Value"])
    point: bpy.types.Node = _node(tree, "ShaderNodeSeparateXYZ", "Sun plane", 0., 0.)
    origin: bpy.types.Node = _node(tree, "ShaderNodeSeparateXYZ", "Partition center", 0., 0.)
    tree.links.new(position, point.inputs[0])
    tree.links.new(pivot.outputs[0], origin.inputs[0])
    viewport: Socket = _node(tree, "GeometryNodeIsViewport", "Interactive partition", 0., 0.).outputs[0]
    axes: list[Socket] = []
    for axis in ("X", "Y"):
        compare: bpy.types.Node = _node(tree, "FunctionNodeCompare", "Positive " + axis, 0., 0.)
        compare.data_type = "FLOAT"
        compare.operation = "GREATER_THAN"
        tree.links.new(point.outputs[axis], compare.inputs["A"])
        tree.links.new(origin.outputs[axis], compare.inputs["B"])
        axes.append(_logic(tree, "AND", "Viewport " + axis, viewport, compare.outputs[0]))
    return axes[0], axes[1]


def _partial_targets(target: bpy.types.Object, center: bpy.types.Object,
                     owner: bpy.types.Collection) -> tuple[bpy.types.Object, ...]:
    """Keep crossing faces in every touched region. Only discard faces wholly outside a half-plane."""
    tree: bpy.types.GeometryNodeTree = bpy.data.node_groups.new("EF Sun quadrant", "GeometryNodeTree")
    tree.interface.new_socket(name="Geometry", in_out="OUTPUT", socket_type="NodeSocketGeometry")
    params: bpy.types.Node = _node(tree, "NodeGroupInput", "Region", 0., 0.)
    point: Socket = _node(tree, "GeometryNodeInputPosition", "Caster vertex", 0., 0.).outputs[0]
    outside: list[Socket] = []
    ids: list[str] = []
    for axis, positive in zip(("X", "Y"), _positive_axes(tree, center, point), strict=True):
        port: bpy.types.NodeTreeInterfaceSocket = tree.interface.new_socket(
            name=axis, in_out="INPUT", socket_type="NodeSocketBool")
        ids.append(port.identifier)
        opposite: Socket = _logic(tree, "XOR", "Outside " + axis, positive, params.outputs[axis])
        vertices: bpy.types.Node = _node(tree, "GeometryNodeFieldOnDomain", "Test all vertices " + axis, 0., 0.)
        vertices.data_type = "BOOLEAN"
        vertices.domain = "POINT"
        tree.links.new(opposite, vertices.inputs["Value"])
        outside.append(vertices.outputs[0])
    trim: bpy.types.Node = _node(tree, "GeometryNodeDeleteGeometry", "Wholly outside faces", 0., 0.)
    trim.domain = "FACE"
    trim.mode = "ONLY_FACE"
    tree.links.new(_geometry(tree, target), trim.inputs["Geometry"])
    tree.links.new(_logic(tree, "OR", "Outside region", *outside), trim.inputs["Selection"])
    tree.links.new(trim.outputs[0], _node(tree, "NodeGroupOutput", "Local triangles", 0., 0.).inputs[0])
    targets: list[bpy.types.Object] = []
    for quadrant in QUADRANTS:
        part: bpy.types.Object = _register_target(tree, owner)
        for identifier, side in zip(ids, quadrant, strict=True):
            part.modifiers[CASTER_TARGET][identifier] = bool(side)
        targets.append(part)
    return tuple(targets)


def compact_shadow_proxies(casters: bpy.types.Collection) -> None:
    """Discard weights, UVs and custom data only after proxy skinning and alpha tests."""
    proxies = tuple(obj for obj in casters.objects if "hgrp_caster_source_identity" in obj)
    if not proxies:
        return
    tree = bpy.data.node_groups.new(PROXY_GEOMETRY, "GeometryNodeTree")
    tree.interface.new_socket(name="Geometry", in_out="INPUT", socket_type="NodeSocketGeometry")
    tree.interface.new_socket(name="Geometry", in_out="OUTPUT", socket_type="NodeSocketGeometry")
    source = _node(tree, "NodeGroupInput", "Evaluated shadow proxy", -450.0, 0.0)
    trim = _node(tree, "GeometryNodeRemoveAttribute", "Keep only shadow geometry", -220.0, 0.0)
    trim.pattern_mode = "WILDCARD"
    trim.inputs["Name"].default_value = "*"
    output = _node(tree, "NodeGroupOutput", "Geometry for raycasts", 40.0, 0.0)
    tree.links.new(source.outputs["Geometry"], trim.inputs["Geometry"])
    tree.links.new(trim.outputs["Geometry"], output.inputs["Geometry"])
    tree["shadow_stage"] = PROXY_GEOMETRY
    for obj in proxies:
        obj.modifiers.new(PROXY_GEOMETRY, "NODES").node_group = tree


def _deform_proxy() -> bpy.types.GeometryNodeTree:
    """Copy posed coordinates onto the shared, attribute-free triangle layout."""
    tree: bpy.types.GeometryNodeTree = bpy.data.node_groups.new("EF Posed Shadow Proxy", "GeometryNodeTree")
    tree.interface.new_socket(name="Geometry", in_out="INPUT", socket_type="NodeSocketGeometry")
    tree.interface.new_socket(name="Topology", in_out="INPUT", socket_type="NodeSocketObject")
    tree.interface.new_socket(name="Geometry", in_out="OUTPUT", socket_type="NodeSocketGeometry")
    tree["shadow_stage"] = PROXY_GEOMETRY
    source: bpy.types.Node = _node(tree, "NodeGroupInput", "Skinned proxy", -700., 260.)
    info: bpy.types.Node = _node(tree, "GeometryNodeObjectInfo", "Clean mesh", -460., 400.)
    info.transform_space = "ORIGINAL"
    tree.links.new(source.outputs["Topology"], info.inputs["Object"])
    points: bpy.types.Node = _node(tree, "GeometryNodeInputPosition", "Posed point", -460., 0.)
    index: bpy.types.Node = _node(tree, "GeometryNodeInputIndex", "Unchanged point order", -460., -140.)
    sample: bpy.types.Node = _node(tree, "GeometryNodeSampleIndex", "Read skinned position", -190., 80.)
    sample.data_type = "FLOAT_VECTOR"
    sample.domain = "POINT"
    tree.links.new(source.outputs["Geometry"], sample.inputs["Geometry"])
    tree.links.new(points.outputs[0], sample.inputs["Value"])
    tree.links.new(index.outputs[0], sample.inputs["Index"])
    move: bpy.types.Node = _node(tree, "GeometryNodeSetPosition", "Follow pose", 70., 300.)
    tree.links.new(info.outputs["Geometry"], move.inputs["Geometry"])
    tree.links.new(sample.outputs[0], move.inputs["Position"])
    output: bpy.types.Node = _node(tree, "NodeGroupOutput", "Shadow geometry", 320., 300.)
    tree.links.new(move.outputs[0], output.inputs[0])
    return tree


def _share_proxy_topology(casters: bpy.types.Collection, targets: bpy.types.Collection) -> None:
    # Only armature deformation preserves the point order needed for indexed copying.
    # Alpha-tested proxies own their changing topology and keep the original trim pass.
    proxies: tuple[bpy.types.Object, ...] = tuple(
        obj for obj in casters.objects
        if "hgrp_caster_source_identity" in obj and PROXY_GEOMETRY in obj.modifiers
        and all(mod.type == "ARMATURE" or mod.name == PROXY_GEOMETRY for mod in obj.modifiers)
    )
    if not proxies:
        return
    kernel: bpy.types.GeometryNodeTree = _deform_proxy()
    slot: str = kernel.interface.items_tree["Topology"].identifier
    layouts: dict[bpy.types.Mesh, bpy.types.Object] = {}
    for obj in proxies:
        proxy: bpy.types.NodesModifier = obj.modifiers[PROXY_GEOMETRY]
        if obj.data not in layouts:
            holder: bpy.types.Object = bpy.data.objects.new("EF Topology " + obj.name, obj.data)
            targets.objects.link(holder)
            holder.hide_render = True
            holder.hide_select = True
            holder.hide_set(True)
            holder.modifiers.new(STATIC_TOPOLOGY, "NODES").node_group = proxy.node_group
            layouts[obj.data] = holder
        proxy.node_group = kernel
        proxy[slot] = layouts[obj.data]


def _point_sample(
    tree: bpy.types.NodeTree, value: bpy.types.NodeSocket, index: bpy.types.NodeSocket,
    data_type: str, label: str, x: float, y: float,
) -> bpy.types.NodeSocket:
    lookup: bpy.types.Node = _node(tree, "GeometryNodeFieldAtIndex", label, x, y)
    lookup.data_type = data_type
    lookup.domain = "POINT"
    tree.links.new(value, lookup.inputs["Value"])
    tree.links.new(index, lookup.inputs["Index"])
    return lookup.outputs[0]


def _match(
    tree: bpy.types.NodeTree, left: bpy.types.NodeSocket, right: bpy.types.NodeSocket,
    data_type: str, label: str, x: float, y: float,
) -> bpy.types.NodeSocket:
    same: bpy.types.Node = _node(tree, "FunctionNodeCompare", label, x, y)
    same.data_type = data_type
    same.operation = "EQUAL"
    if data_type == "VECTOR":
        same.inputs["Epsilon"].default_value = 0.0
    tree.links.new(left, same.inputs["A"])
    tree.links.new(right, same.inputs["B"])
    return same.outputs[0]


def _share_seam_rays(
    tree: bpy.types.NodeTree, position: Socket, axes: tuple[Socket, Socket], casts: tuple[Socket, ...],
) -> bpy.types.NodeSocket:
    """Share only rays with identical origins after deformation. Never weld receiver geometry."""
    hint: bpy.types.Node = _node(tree, "GeometryNodeInputNamedAttribute", "Rest seam index", -1500., -1100.)
    hint.data_type = "INT"
    hint.inputs["Name"].default_value = RAY_INDEX
    index: bpy.types.Node = _node(tree, "GeometryNodeInputIndex", "Current point", -460., -1560.)
    other: bpy.types.NodeSocket = hint.outputs["Attribute"]
    peer: bpy.types.NodeSocket = _point_sample(tree, position, other, "FLOAT_VECTOR", "Peer position", -1230., -1010.)
    root: bpy.types.NodeSocket = _point_sample(tree, other, other, "INT", "Peer index", -1230., -1300.)
    # Vertex edits can renumber a hint. Only use self-referencing peers to prevent chains.
    valid: bpy.types.Node = _node(tree, "FunctionNodeBooleanMath", "Coincident and direct", -710., -1120.)
    valid.operation = "AND"
    tree.links.new(_match(tree, position, peer, "VECTOR", "Same posed point", -960., -970.), valid.inputs[0])
    tree.links.new(_match(tree, other, root, "INT", "Direct peer", -960., -1300.), valid.inputs[1])
    owner: bpy.types.Node = _node(tree, "GeometryNodeSwitch", "Ray owner", -220., -1130.)
    owner.input_type = "INT"
    tree.links.new(valid.outputs[0], owner.inputs["Switch"])
    tree.links.new(index.outputs[0], owner.inputs["False"])
    tree.links.new(other, owner.inputs["True"])
    active: bpy.types.NodeSocket = _match(tree, index.outputs[0], owner.outputs[0], "INT", "Cast once", 310., -1150.)
    x, y = axes
    horizontal: tuple[Socket, Socket] = (_logic(tree, "NOT", "Left half", x), x)
    vertical: tuple[Socket, Socket] = (_logic(tree, "NOT", "Lower half", y), y)
    for (i, j), result in zip(QUADRANTS, casts, strict=True):
        quadrant: Socket = _logic(tree, "AND", f"Region {i}/{j}", horizontal[i], vertical[j])
        selected: Socket = _logic(tree, "AND", "Cast in region", active, quadrant)
        tree.links.new(selected, result.node.inputs["Selection"])
    shadow: bpy.types.Node = _node(tree, "GeometryNodeInputNamedAttribute", "Cast result", 790., -1140.)
    shadow.data_type = "FLOAT"
    shadow.inputs["Name"].default_value = CHARACTER_SHADOW_ATTRIBUTE
    sample: bpy.types.NodeSocket = _point_sample(
        tree, shadow.outputs["Attribute"], owner.outputs[0], "FLOAT", "Shared visibility", 1050., -1150.)
    store: bpy.types.Node = _node(tree, "GeometryNodeStoreNamedAttribute", "Copy to seam points", 1310., -620.)
    store.domain = "POINT"
    store.data_type = "FLOAT"
    store.inputs["Name"].default_value = CHARACTER_SHADOW_ATTRIBUTE
    tree.links.new(casts[-1], store.inputs["Geometry"])
    tree.links.new(sample, store.inputs["Value"])
    return store.outputs[0]


def _shadow_branch(
    tree: bpy.types.NodeTree,
    target: bpy.types.Object,
    attribute_name: str,
    input_geometry: bpy.types.NodeSocket,
    source_position: bpy.types.NodeSocket,
    ray_direction: bpy.types.NodeSocket,
    ray_length: float,
    y: float,
) -> bpy.types.NodeSocket:
    info = _node(tree, "GeometryNodeObjectInfo", target.name, 20.0, y)
    info.transform_space = "ORIGINAL"
    info.inputs["Object"].default_value = target

    raycast = _node(tree, "GeometryNodeRaycast", "Cast toward current Sun", 280.0, y)
    raycast.data_type = "FLOAT"
    raycast.inputs["Ray Length"].default_value = ray_length
    tree.links.new(info.outputs["Geometry"], raycast.inputs["Target Geometry"])
    tree.links.new(source_position, raycast.inputs["Source Position"])
    tree.links.new(ray_direction, raycast.inputs["Ray Direction"])

    unoccluded = _node(tree, "GeometryNodeSwitch", "1 minus Is Hit", 540.0, y)
    unoccluded.input_type = "FLOAT"
    unoccluded.inputs["False"].default_value = 1.0
    unoccluded.inputs["True"].default_value = 0.0
    tree.links.new(raycast.outputs["Is Hit"], unoccluded.inputs["Switch"])

    store = _node(tree, "GeometryNodeStoreNamedAttribute", f"Store {attribute_name}", 800.0, y)
    store.data_type = "FLOAT"
    store.domain = "POINT"
    store.inputs["Name"].default_value = attribute_name
    tree.links.new(input_geometry, store.inputs["Geometry"])
    tree.links.new(unoccluded.outputs["Output"], store.inputs["Value"])
    return store.outputs["Geometry"]


def build_sun_shadow_nodes(
    name: str,
    light: bpy.types.Object,
    main_caster_collection: bpy.types.Collection,
    character_caster_collection: bpy.types.Collection,
    bias_meters: float,
    ray_length_meters: float,
    subdivision_level: int,
) -> bpy.types.NodeTree:
    """Cast world-space Sun rays against shared, live environment and character meshes."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("name must be a non-empty string")
    if len(name) > 63:
        raise ValueError("name must not exceed Blender's 63-character node-tree limit")
    if not isinstance(light, bpy.types.Object):
        raise TypeError("light must be a Blender object containing a Sun light")
    registered_light = bpy.data.objects.get(light.name)
    if registered_light is None or registered_light.as_pointer() != light.as_pointer():
        raise ValueError("light is not registered in bpy.data.objects")
    if not isinstance(light.data, bpy.types.Light) or light.data.type != "SUN":
        raise ValueError(f"{light.name} must use a Sun light datablock")
    _registered_collection(main_caster_collection, "main_caster_collection")
    _registered_collection(character_caster_collection, "character_caster_collection")

    bias = _finite_number(bias_meters, "bias_meters")
    ray_length = _finite_number(ray_length_meters, "ray_length_meters")
    if bias < 0.0:
        raise ValueError(f"bias_meters must be non-negative, got {bias}")
    if ray_length <= 0.0:
        raise ValueError(f"ray_length_meters must be positive, got {ray_length}")
    if isinstance(subdivision_level, bool) or not isinstance(subdivision_level, int):
        raise ValueError("subdivision_level must be an integer from 0 through 2")
    if subdivision_level < 0 or subdivision_level > 2:
        raise ValueError(f"subdivision_level must be from 0 through 2, got {subdivision_level}")
    world_sun_axis = light.matrix_world.to_3x3() @ Vector((0.0, 0.0, 1.0))
    if not all(isfinite(component) for component in world_sun_axis) or world_sun_axis.length <= 1e-12:
        raise ValueError(f"{light.name} has a zero or invalid world +Z axis")

    tree = bpy.data.node_groups.new(name, "GeometryNodeTree")
    tree.interface.new_socket(name="Geometry", in_out="INPUT", socket_type="NodeSocketGeometry")
    tree.interface.new_socket(name="Geometry", in_out="OUTPUT", socket_type="NodeSocketGeometry")

    group_input = _node(tree, "NodeGroupInput", "Receiver geometry", -1500.0, 460.0)
    group_output = _node(tree, "NodeGroupOutput", "Receiver with shadow fields", 1580.0, 210.0)

    subdivide = _node(tree, "GeometryNodeSubdivideMesh", "Optional receiver subdivision", -1240.0, 460.0)
    subdivide.inputs["Level"].default_value = subdivision_level
    tree.links.new(group_input.outputs["Geometry"], subdivide.inputs["Mesh"])

    targets = bpy.data.collections.new("EF Shared Shadow Geometry")
    bpy.context.scene.collection.children.link(targets)
    for caster in character_caster_collection.objects:
        if "hgrp_caster_source_identity" in caster:
            share_alpha_topology(caster, targets)
    _share_proxy_topology(character_caster_collection, targets)
    main_target = _caster_target(main_caster_collection, targets, "EF Environment Ray Target", None)
    character_target = _caster_target(character_caster_collection, targets, "EF Character Ray Target", light)
    direction: bpy.types.NodeSocket = _sun_axis(tree, light, -1500., -240.)
    offset = _vector_math(tree, "SCALE", direction, bias, "World bias along ray", -720.0, -240.0)

    receiver = _node(tree, "GeometryNodeSelfObject", "Current receiver", -1500.0, 130.0)
    transform = _node(tree, "GeometryNodeObjectInfo", "Receiver world transform", -1240.0, 130.0)
    transform.transform_space = "ORIGINAL"
    tree.links.new(receiver.outputs["Self Object"], transform.inputs["Object"])
    position = _node(tree, "GeometryNodeInputPosition", "Receiver position", -980.0, 260.0)
    point = _node(tree, "FunctionNodeTransformPoint", "World receiver position", -720.0, 130.0)
    tree.links.new(position.outputs["Position"], point.inputs["Vector"])
    tree.links.new(transform.outputs["Transform"], point.inputs["Transform"])
    origin = _vector_math(tree, "ADD", point.outputs[0], offset, "Biased world position", -460.0, 130.0)

    main_output = _shadow_branch(tree, main_target, MAIN_SHADOW_ATTRIBUTE, subdivide.outputs["Mesh"],
                                 origin, direction, ray_length, -140.0)
    frame, viewport = _sun_frame(tree, direction, -1290., -770.)
    turn: bpy.types.Node = _node(tree, "FunctionNodeRotateVector", "Sun-frame origin", -540., -540.)
    tree.links.new(origin, turn.inputs["Vector"])
    tree.links.new(frame, turn.inputs["Rotation"])
    rays: bpy.types.Node = _node(tree, "GeometryNodeSwitch", "Unit ray in active frame", -300., -650.)
    rays.input_type = "VECTOR"
    tree.links.new(viewport, rays.inputs["Switch"])
    tree.links.new(direction, rays.inputs["False"])
    rays.inputs["True"].default_value = (0., 0., 1.)
    center: bpy.types.Object = _centroid(character_target, targets)
    axes: tuple[Socket, Socket] = _positive_axes(tree, center, turn.outputs[0])
    casts: list[Socket] = []
    current: Socket = main_output
    for target in _partial_targets(character_target, center, targets):
        current = _shadow_branch(tree, target, CHARACTER_SHADOW_ATTRIBUTE, current,
                                 turn.outputs[0], rays.outputs[0], ray_length, -650.)
        casts.append(current)
    combined: Socket = _share_seam_rays(tree, position.outputs["Position"], axes, tuple(casts))
    tree.links.new(combined, group_output.inputs["Geometry"])

    tree["shadow_attributes"] = f"{MAIN_SHADOW_ATTRIBUTE},{CHARACTER_SHADOW_ATTRIBUTE}"
    tree["distance_space"] = "World bias and range, orthonormal Sun frame for viewport character rays"
    tree["bias_meters"] = bias
    tree["ray_length_meters"] = ray_length
    tree["sun_object"] = light.name
    tree["main_caster_collection"] = main_caster_collection.name
    tree["character_caster_collection"] = character_caster_collection.name
    tree["shadow_sampling"] = "Hard Sun rays shared at exactly coincident posed points; no PCF"
    tree["subdivision_level"] = subdivision_level
    return tree
