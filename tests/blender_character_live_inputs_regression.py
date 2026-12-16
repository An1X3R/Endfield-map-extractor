"""Run in Blender with a full character export loaded and automatic scripts disabled."""
from __future__ import annotations

from array import array
import json
from pathlib import Path
import sys

import bpy
import numpy as np
from mathutils import Vector
from numpy.typing import NDArray

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'character_runtime'))

from attach_character_live_shadows import SHADOW_MODIFIER, source_groups
from character_eye_lighting import SOURCE_COMPILED_EYE_VARIANTS
from character_fill_fields import MODIFIER
from character_fur_transmission import FUR_LIGHTING, supports_fur_lighting
from character_live_shadow_nodes import CHARACTER_SHADOW_ATTRIBUTE, MAIN_SHADOW_ATTRIBUTE, RAY_INDEX
from character_live_uniforms import COLOR, STATE, SUN, VISIBILITY, _LAMP_FIELDS
from character_material_authoring import active_shader_nodes
from character_shadow_alpha_nodes import ALPHA_MODIFIER, COVERAGE
from character_tangent_fields import ISLAND, MIRROR_OFFSET, TANGENT
from character_viewport_preview import PROPERTY
from patch_character_hgrp import by_label, source_keywords
from review_character_live_shadows import shadow_fields


def check_active_lighting(scene: bpy.types.Scene) -> None:
    """Follow relocated nodes upstream from rendered outputs, including nested authoring groups."""
    materials: set[bpy.types.Material] = {slot.material for obj in scene.objects
                                        if obj.type == 'MESH' and not obj.hide_render for slot in obj.material_slots
                                        if slot.material and slot.material.use_nodes}
    checked: int = 0
    for material in materials:
        sources: tuple[bpy.types.ShaderNodeTree, ...] = tuple(
            n.node_tree for n in material.node_tree.nodes if n.type == 'GROUP' and n.node_tree
            and any(n.node_tree.get(key) for key in ('eye_additional_lights_connected',
                                                     'standard_additional_lights_connected',
                                                     'additional_hair_lights_connected')))
        if not sources:
            continue
        active: frozenset[tuple[int, int]] = active_shader_nodes(material)
        labels: set[str] = {child.label for group in material.node_tree.nodes if group.get('endfield_authoring_computation')
                            for child in group.node_tree.nodes if (group.node_tree.as_pointer(), child.as_pointer()) in active}
        if any(s.get('eye_additional_lights_connected') for s in sources) and 'Eye with live additional lights' not in labels:
            raise AssertionError(f'No live Eye fill in packaged material: {material.name}')
        if 'Source directional rim' not in labels or 'Main light plus directional rim' not in labels:
            raise AssertionError(f'No live directional rim in packaged material: {material.name}')
        checked += 1
    if not checked:
        raise AssertionError('Use a full export with supported packaged materials')


def eye_owners(scene: bpy.types.Scene) -> tuple[bpy.types.Object, ...]:
    owners: set[bpy.types.Object] = set()
    for obj in scene.objects:
        if obj.type != 'MESH' or obj.hide_render:
            continue
        for tree in source_groups(obj):
            if tree['source_shader'] != 'HGRP/CharacterNPR_Eye':
                continue
            keywords: tuple[str, ...] = source_keywords(tree)
            variant: tuple[int, int, int] = (int('_MATCAP_ON' in keywords), int('_EYE_HIGHLIGHT' in keywords),
                                             int('_DIFF_RAMP_ON' in keywords))
            if variant not in SOURCE_COMPILED_EYE_VARIANTS:
                continue
            if tree.get('eye_additional_lights_connected') != 2 or MODIFIER not in obj.modifiers:
                raise AssertionError(f'Missing Eye mode0 fill: {obj.name}, {tree.name}')
            output: bpy.types.Node = by_label(tree, 'Artist-lit NPR diffuse - shared engines')
            link, = output.inputs['Color'].links
            if link.from_node != by_label(tree, 'Eye with live additional lights'):
                raise AssertionError(f'Eye fill disconnected from emission: {tree.name}')
            owners.add(obj)
    return tuple(owners)


def check_lights(scene: bpy.types.Scene, receivers: tuple[bpy.types.Object, ...]) -> None:
    sun: bpy.types.Object = scene.objects['EF HGRP Main Sun']
    point: bpy.types.Object = scene.objects['EF Fill Point']
    spot: bpy.types.Object = scene.objects['EF Fill Spot']
    if not any(MODIFIER in obj.modifiers for obj in receivers):
        raise AssertionError('Use a full model with active extra-light materials')
    for step, flags in enumerate(((True, True), (False, True), (True, False), (False, False))):
        point.hide_render, spot.hide_render = flags
        point.location.x += 0.23
        point['hgrp_visibility'] = .15 + .2 * step
        spot.data.energy += 12.
        spot.data.color = (0.45, 0.75, 0.2 + step * 0.1)
        sun.rotation_euler.z += 0.3
        sun.data.color = (0.8, 0.7, 0.4 + step * 0.1)
        bpy.context.view_layer.update()
        graph: bpy.types.Depsgraph = bpy.context.evaluated_depsgraph_get()
        for obj in receivers:
            owner: bpy.types.Object = obj.evaluated_get(graph)
            if SUN in owner:
                axis: Vector = sun.matrix_world.to_3x3().col[2].normalized()
                if (Vector(owner[SUN][:3]) - axis).length > 1e-5 or (Vector(owner[COLOR][:3]) - Vector(sun.data.color)).length > 1e-5:
                    raise AssertionError(f'Stale Sun inputs: {obj.name}')
            if MODIFIER not in owner.modifiers:
                continue
            fill: bpy.types.Modifier = owner.modifiers[MODIFIER]
            if tuple(owner[STATE][2:]) != flags or not fill.show_viewport or not fill.show_render:
                raise AssertionError(f'Fill visibility mismatch: {obj.name}, hidden={flags}')
            if 'ef_lamp_point_energy' in owner:
                visibility: NDArray[np.float32] = np.empty((len(owner.data.vertices), 4), np.float32)
                owner.data.attributes[VISIBILITY].data.foreach_get('color', visibility.ravel())
                if not np.allclose(visibility[:, 3], point['hgrp_visibility'], rtol=0., atol=1.e-6):
                    raise AssertionError(f'Stale point visibility: {obj.name}')
                for index, name in enumerate((MAIN_SHADOW_ATTRIBUTE, CHARACTER_SHADOW_ATTRIBUTE)):
                    if name not in owner.data.attributes:
                        continue
                    values: NDArray[np.float32] = np.empty(len(visibility), np.float32)
                    owner.data.attributes[name].data.foreach_get('value', values)
                    if not np.array_equal(visibility[:, index], values):
                        raise AssertionError(f'Packed shadow mismatch: {obj.name}/{name}')
            for field, channel in _LAMP_FIELDS.items():
                if channel in owner:
                    expected: Vector = Vector(owner.data.attributes[field].data[0].color)
                    if (Vector(owner[channel][:]) - expected).length > 1e-5:
                        raise AssertionError(f'Stale light channel: {obj.name}/{channel}')
            for lamp in (point, spot):
                prefix: str = 'ef_fill_' + lamp.data.type.lower()
                xyz = owner.data.attributes[prefix + '_energy'].data[0].color
                rgb = owner.data.attributes[prefix + '_range'].data[0].color
                if ((Vector(xyz[:3]) - lamp.matrix_world.translation).length > 1e-5
                        or abs(xyz[3] - lamp.data.energy) > 1e-5
                        or (Vector(rgb[:3]) - Vector(lamp.data.color)).length > 1e-5):
                    raise AssertionError(f'Stale fill inputs: {obj.name}, light={lamp.name}')


def check_tangents(scene: bpy.types.Scene, rig: bpy.types.Object, receivers: tuple[bpy.types.Object, ...]) -> None:
    """Compare both preview modes with the native UV basis on the deformed mesh."""
    meshes: tuple[bpy.types.Object, ...] = tuple(obj for obj in receivers if ISLAND in obj.data.attributes)
    if not meshes:
        raise AssertionError('Use a full character with at least one live UV frame')
    for engine, enabled in (('BLENDER_EEVEE_NEXT', False), ('CYCLES', True), ('BLENDER_EEVEE_NEXT', True)):
        scene.render.engine = engine
        rig[PROPERTY] = enabled
        rig.update_tag()
        bpy.context.view_layer.update()
        graph: bpy.types.Depsgraph = bpy.context.evaluated_depsgraph_get()
        for obj in meshes:
            owner: bpy.types.Object = obj.evaluated_get(graph)
            mesh: bpy.types.Mesh = owner.data
            count: int = len(mesh.loops)
            basis: NDArray[np.float32] = np.empty((count, 4), dtype=np.float32)
            tangent: NDArray[np.float32] = np.empty((count, 3), dtype=np.float32)
            sign: NDArray[np.float32] = np.empty(count, dtype=np.float32)
            mesh.attributes[TANGENT].data.foreach_get('color', basis.ravel())
            mesh.calc_tangents(uvmap='UV0')
            try:
                mesh.loops.foreach_get('tangent', tangent.ravel())
                mesh.loops.foreach_get('bitangent_sign', sign)
            finally:
                mesh.free_tangents()
            if (owner[COLOR][3] > 0.) != (engine == 'CYCLES'):
                raise AssertionError(f'Incorrect shader space for {obj.name}/{engine}: {owner[COLOR][3]}')
            if owner.matrix_world.determinant() < 0.:
                sign = MIRROR_OFFSET - sign
            expected: NDArray[np.float32] = tangent @ np.asarray(owner.matrix_world.inverted().to_3x3(), np.float32)
            length: NDArray[np.float32] = np.linalg.norm(expected, axis=1)
            expected /= np.where(length > 0., length, 1.)[:, None]
            error: NDArray[np.float32] = np.linalg.norm(basis[:, :3] - expected, axis=1)
            if not np.isfinite(basis).all() or np.mean(error) > 1.e-3 or np.any(basis[:, 3] != sign):
                raise AssertionError(f'UV basis mismatch: {obj.name}/{engine}, preview={enabled}, mean={np.mean(error)}')


def check_selection(receivers: tuple[bpy.types.Object, ...]) -> None:
    """Changing the active object must not rebuild the receiver geometry."""
    layer: bpy.types.ViewLayer = bpy.context.view_layer
    original: bpy.types.Object | None = layer.objects.active
    visible: tuple[bpy.types.Object, ...] = tuple(obj for obj in receivers if obj.visible_get())
    if len(visible) < 2:
        raise AssertionError('Selection regression requires two visible shadow receivers')
    names: set[str] = {obj.name for obj in receivers}
    rebuilt: set[str] = set()

    def observe(_scene: bpy.types.Scene, graph: bpy.types.Depsgraph) -> None:
        rebuilt.update(item.id.name for item in graph.updates if item.is_updated_geometry and item.id.name in names)

    layer.update()
    bpy.app.handlers.depsgraph_update_post.append(observe)
    try:
        for obj in visible[:2]:
            layer.objects.active = obj
            layer.update()
    finally:
        bpy.app.handlers.depsgraph_update_post.remove(observe)
        layer.objects.active = original
        layer.update()
    if rebuilt:
        raise AssertionError(f'Selection invalidated shadow geometry: {sorted(rebuilt)}')


def check_layered_cutouts(receivers: tuple[bpy.types.Object, ...]) -> None:
    """Layered cutouts need independent overlap settings even when cards use the same source."""
    cards: set[bpy.types.Material] = {obj.material_slots[0].material for obj in receivers
                                     if len(obj.material_slots) == 1}
    for obj in receivers:
        groups: tuple[bpy.types.ShaderNodeTree, ...] = source_groups(obj)
        if len(groups) < 2 or len(groups) != len(obj.material_slots):
            continue
        if not all('source_alpha_test_feature' in group and 'source_uv2_alpha_mask' in group for group in groups):
            continue
        thresholds: set[float] = {float(json.loads(group['source_alpha_test_feature'])['threshold'])
                                  for group in groups}
        if len(thresholds) < 2:
            continue
        for slot in obj.material_slots:
            if slot.material in cards or not slot.material.use_transparency_overlap:
                raise AssertionError(f'Layered cutout lost independent overlap: {obj.name}/{slot.material.name}')


def check_shell_lighting(scene: bpy.types.Scene, receivers: tuple[bpy.types.Object, ...]) -> None:
    for obj in scene.objects:
        if obj.hide_render or obj.type != 'MESH':
            continue
        for tree in source_groups(obj):
            if 'source_fur_transmission' not in tree:
                continue
            if not supports_fur_lighting(tree, frozenset(source_keywords(tree))):
                if tree.get(FUR_LIGHTING):
                    raise AssertionError(f'Unsupported Fur received the ordinary lighting path: {tree.name}')
                continue
            if obj not in receivers or not tree.get(FUR_LIGHTING) or MODIFIER not in obj.modifiers:
                raise AssertionError(f'Fur shell missing live lights: {obj.name}/{tree.name}')
            main: bpy.types.Node = by_label(tree, 'Compiled Standard ordinary main-light contribution')
            snow: bpy.types.Node = by_label(tree, 'Compiled Fur snow before retained host lighting')
            if '_METALLICSPECGLOSSMAP' not in source_keywords(tree):
                mask = snow.inputs['Metallic Gloss B']
                if mask.is_linked or mask.default_value != 1.:
                    raise AssertionError(f'Scalar Fur sampled the inactive metal texture: {tree.name}')
            if main.inputs['Specular Albedo'].links[0].from_socket != snow.outputs['Albedo']:
                raise AssertionError(f'Shell specular albedo disconnected from weather: {tree.name}')
            for lamp in ('Point', 'Spot'):
                fill: bpy.types.Node = by_label(tree, 'Compiled Standard mode0 EF Fill ' + lamp)
                if (fill.inputs['Specular Normal'].links[0].from_socket != main.inputs['Normal'].links[0].from_socket
                        or fill.inputs['Normal'].links[0].from_node.label != 'Native weather normal to HGRP surface frame result'):
                    raise AssertionError(f'Fur normals mixed between passes: {tree.name}/{lamp}')


def check_alpha_coverage(scene: bpy.types.Scene, receivers: tuple[bpy.types.Object, ...]) -> int:
    """Compare the posed pass with live subdivision, including opacity edits."""
    names: tuple[str, ...] = tuple(obj.name for obj in receivers)
    checked: int = 0
    for proxy in scene.objects:
        modifier: bpy.types.Modifier | None = proxy.modifiers.get(ALPHA_MODIFIER)
        if modifier is None or len(proxy.data.loops) != 3 * len(proxy.data.polygons):
            continue
        posed: bpy.types.GeometryNodeTree = modifier.node_group
        info, = (n for n in posed.nodes if n.label == 'Live opacity coverage')
        holder: bpy.types.Object = info.inputs['Object'].default_value
        if holder.data != proxy.data or not holder.hide_render or not holder.hide_get():
            raise AssertionError(f'Coverage must share the hidden source mesh: {proxy.name}')
        coverage: bpy.types.NodesModifier = holder.modifiers[COVERAGE]
        if not coverage.show_viewport or not coverage.show_render or holder.animation_data:
            raise AssertionError(f'UV-only coverage must be independent of the rig: {proxy.name}')
        source: bpy.types.GeometryNodeTree = coverage.node_group
        reference: bpy.types.GeometryNodeTree = source.copy()
        # Recreate the original full subdivision with the original opacity and face-index test.
        decisions: bpy.types.Node = by_label(reference, 'Opacity decisions')
        delete, = (n for n in reference.nodes if n.bl_idname == 'GeometryNodeDeleteGeometry')
        for key, target in (('Geometry', 'Geometry'), ('Rejected', 'Selection')):
            reference.links.new(decisions.inputs[key].links[0].from_socket, delete.inputs[target])
        label: str = 'BaseMap alpha times BaseColor alpha'
        opacity: bpy.types.NodeSocket = by_label(source, label).inputs[1]
        initial: float = opacity.default_value
        graph: bpy.types.Depsgraph = bpy.context.evaluated_depsgraph_get()
        try:
            for alpha in (initial, 0.0, initial):
                opacity.default_value = alpha
                by_label(reference, label).inputs[1].default_value = alpha
                live = shadow_fields(names)
                count: int = len(proxy.evaluated_get(graph).data.loop_triangles)
                modifier.node_group = reference
                direct = shadow_fields(names)
                if live != direct or len(proxy.evaluated_get(graph).data.loop_triangles) < count:
                    raise AssertionError(f'Opacity topology changed a shadow: {proxy.name}, alpha={alpha}')
                modifier.node_group = posed
        finally:
            modifier.node_group = posed
            opacity.default_value = initial
            bpy.data.node_groups.remove(reference)
        checked += 1
    return checked


def check_shadow_regions(receivers: tuple[bpy.types.Object, ...]) -> None:
    """Compare the regional ray targets to the same posed triangles with no partitioning."""
    trim, = (item for tree in bpy.data.node_groups for item in tree.nodes
             if item.bl_idname == 'GeometryNodeDeleteGeometry' and item.label == 'Wholly outside faces')
    names: tuple[str, ...] = tuple(obj.name for obj in receivers)
    before = shadow_fields(names)
    trim.mute = True
    try:
        reference = shadow_fields(names)
    finally:
        trim.mute = False
    for name in names:
        if before[name] != reference[name]:
            raise AssertionError(f'Local Sun target changed visibility: {name}')


def check_seams(receivers: tuple[bpy.types.Object, ...]) -> None:
    """Separate coincident points with a real shape key and compare with one ray per vertex."""
    target: bpy.types.Object = max(receivers, key=lambda obj: len(obj.data.vertices))
    indices: bpy.types.Attribute = target.data.attributes[RAY_INDEX]
    hints: array = array('i', (item.value for item in indices.data))
    direct: array = array('i', range(len(hints)))
    seams: tuple[int, ...] = tuple(i for i, peer in enumerate(hints) if i != peer)
    if not seams:
        raise AssertionError(f'The largest mesh must have seam vertices: {target.name}')
    if target.data.shape_keys is None:
        target.shape_key_add(name='Basis', from_mix=False)
    key: bpy.types.ShapeKey = target.shape_key_add(name='Separate seams', from_mix=False)
    shift: Vector = target.matrix_world.to_3x3().inverted() @ Vector((0.2, -0.075, 0.1))
    for vertex in seams:
        key.data[vertex].co += shift
    # Grazing light puts the seam on both sides of a real caster shadow.
    bpy.context.scene.objects['EF HGRP Main Sun'].rotation_euler = (1.8, 0., 1.1)
    for strength in (0., 1.):
        key.value = strength
        shared = shadow_fields((target.name,))[target.name]
        indices.data.foreach_set('value', direct)
        target.data.update()
        reference = shadow_fields((target.name,))[target.name]
        indices.data.foreach_set('value', hints)
        target.data.update()
        if shared != reference:
            raise AssertionError(f'Shared rays changed visibility: {target.name}, strength={strength}')
        values = shared[CHARACTER_SHADOW_ATTRIBUTE]
        if strength and not any(values[i] != values[hints[i]] for i in seams):
            raise AssertionError(f'Test did not split any differently shadowed vertices: {target.name}')


def main() -> None:
    scene: bpy.types.Scene = bpy.context.scene
    rig, = (obj for obj in scene.objects if obj.type == 'ARMATURE' and PROPERTY in obj)
    rig[PROPERTY] = True
    rig.update_tag()
    receivers = tuple(obj for obj in scene.objects if SHADOW_MODIFIER in obj.modifiers)
    check_active_lighting(scene)
    check_selection(receivers)
    check_tangents(scene, rig, receivers)
    check_lights(scene, (*receivers, *eye_owners(scene)))
    check_layered_cutouts(receivers)
    check_shell_lighting(scene, receivers)
    coverage_count: int = check_alpha_coverage(scene, receivers)
    check_shadow_regions(receivers)
    check_seams(receivers)
    print('LIVE_INPUTS_REGRESSION_PASSED', rig.name, len(receivers), coverage_count)


if __name__ == '__main__':
    main()
