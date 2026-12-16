"""Verify relocated Fur weather consumers and reject disconnected real materials."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

import bpy

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
sys.path.insert(0, str(ROOT / 'src' / 'character_runtime'))

from attach_character_weather_surface import linked_source
from audit_built_character import object_value, string_value
from character_fur_curve_weather import verify_fur_curve_snow
from character_fur_source_shell import verify_prepared_fur_shells
from character_fur_transmission import FUR_LIGHTING
from character_hair_fur_snow_profile import verify_profile_hair_fur_snow
from character_windows_paths import extended_path


def main(build_receipt: Path, output: Path) -> None:
    receipt = object_value(json.loads(build_receipt.read_text(encoding='utf-8')), 'build receipt')
    bpy.ops.wm.open_mainfile(filepath=extended_path(Path(string_value(receipt['output'], 'blend'))), use_scripts=False)
    prepared = object_value(receipt['fur_curves_snow'], 'prepared Fur')
    if prepared['format'] == 'EndfieldPreparedSourceFurShells/1':
        verify_prepared_fur_shells(prepared)
        prepared = object_value(prepared['retained_curves_preparation'], 'retained Fur curves')
    if prepared['format'] != 'EndfieldPreparedFurCurvesSnow/1':
        raise ValueError(f"Unexpected prepared Fur format: {prepared['format']}")
    entries: object = prepared['entries']
    if not isinstance(entries, list) or not entries:
        raise ValueError('Regression requires actual exported Fur weather entries')
    profile = object_value(receipt['hair_fur_snow'], 'Hair/Fur weather')
    verify_profile_hair_fur_snow(profile)
    masks_checked: int = 0
    for binding in profile['bindings']:
        if binding['family'] != 'HGRP/CharacterNPR':
            continue
        group = bpy.data.node_groups[binding['group']]
        snow = group.nodes[binding['instance']]
        mask: bpy.types.NodeSocket = snow.inputs['Metallic Gloss B']
        if group.get(FUR_LIGHTING) and '_METALLICSPECGLOSSMAP' not in binding['keywords']:
            if mask.is_linked or mask.default_value != 1.:
                raise AssertionError(f'Unexpected texture in scalar Fur snow: {group.name}')
            mask.default_value = .25
            try:
                verify_profile_hair_fur_snow(profile)
            except AssertionError as error:
                if str(error) != f'Scalar Fur snow must ignore the unused metallic texture: {group.name}':
                    raise
            else:
                raise AssertionError('Scalar Fur snow accepted an attenuated mask')
            finally:
                mask.default_value = 1.
            masks_checked += 1
            continue
        target = linked_source(mask).node.inputs[0]
        original_color = linked_source(target)
        base, = (n for n in group.nodes if n.type == 'TEX_IMAGE' and n.get('source_slot') == '_BaseMap')
        group.links.new(base.outputs['Color'], target)
        try:
            verify_profile_hair_fur_snow(profile)
        except AssertionError as error:
            if str(error) != 'Saved mapped Hair/Fur packed B mask differs':
                raise
        else:
            raise AssertionError('Fur snow accepted the base texture as a packed mask')
        finally:
            group.links.new(original_color, target)
        masks_checked += 1
    if not masks_checked:
        raise AssertionError('Regression requires a bound Fur mesh snow mask')
    verify_profile_hair_fur_snow(profile)
    checked = 0
    for entry in entries:
        fur = object_value(entry, 'Fur entry')
        weather = object_value(fur['curve_weather'], 'Fur weather')
        verify_fur_curve_snow(weather)
        if bpy.data.node_groups[string_value(fur['source_group'], 'Fur group')].get(FUR_LIGHTING):
            driven = bpy.data.objects[string_value(weather['curves'], 'driven curves')]
            track = driven.data.curves[0]
            required: int = 2 * track.points_length + 8
            if (fur['cycles_transparent_bounces_required'] != required
                    or bpy.context.scene.cycles.transparent_max_bounces < required):
                raise AssertionError('Plain Fur lacks sufficient transparent bounces for its shell layers')
            if (bpy.context.scene.render.hair_type != 'STRIP'
                    or not 0 < track.points[-1].radius < track.points[0].radius):
                raise AssertionError('Plain Fur must preserve tapered widths in both render engines')
        tree = bpy.data.materials[string_value(weather['material'], 'material')].node_tree
        instance = tree.nodes[string_value(weather['instance'], 'weather instance')]
        if not instance.get('endfield_authoring_parameters'):
            raise AssertionError('Regression requires a real repackaged source weather instance')
        surface = tree.nodes[string_value(weather['surface'], 'surface')]
        wrong_source = tree.nodes.new('ShaderNodeValue')
        wrong_source.outputs[0].default_value = 0.123
        for label in ('Base Color', 'Roughness', 'Metallic'):
            link, = surface.inputs[label].links
            original = link.from_socket
            tree.links.new(wrong_source.outputs[0], surface.inputs[label])
            try:
                try:
                    verify_fur_curve_snow(weather)
                except AssertionError as error:
                    if str(error) != 'Saved Fur snow live consumer is disconnected: ' + label:
                        raise
                else:
                    raise AssertionError(f'Disconnected Fur consumer was accepted: {label}')
            finally:
                tree.links.new(original, surface.inputs[label])
            verify_fur_curve_snow(weather)
            checked += 1
        tree.nodes.remove(wrong_source)
    output.write_text(json.dumps({'status': 'passed', 'disconnected_consumers_rejected': checked,
                                  'incorrect_mesh_masks_rejected': masks_checked,
                                  'source_blend_saved': False}, indent=2), encoding='utf-8')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--build-receipt', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(sys.argv[sys.argv.index('--') + 1:])
    main(args.build_receipt, args.output)
