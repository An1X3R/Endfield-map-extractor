"""Exercise weather editing and persistence on a real exported character."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

import bpy

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'character_runtime'))
from character_authoring_validation import material_signature_details
from character_live_uniforms import EFFECTS, STATE
from character_material_authoring import shader_dependencies, socket_dependencies
from character_weather_panel import (
    CONTROL_ROWS, WEATHER_EQUATIONS, attach_weather_panel, verify_weather_panel, weather_groups, weather_socket,
)


def verify_receivers(controls: bpy.types.NodeTree) -> None:
    """Check live evaluated inputs rather than only the UI values."""
    if WEATHER_EQUATIONS not in controls:
        return
    bpy.context.view_layer.update()
    graph: bpy.types.Depsgraph = bpy.context.evaluated_depsgraph_get()
    receivers: tuple[bpy.types.Object, ...] = tuple(
        obj for obj in bpy.context.scene.objects if obj.type in {'MESH', 'CURVES'} and not obj.hide_render
        and any(slot.material and controls in weather_groups(slot.material) for slot in obj.material_slots))
    assert receivers
    for obj in receivers:
        evaluated: bpy.types.Object = obj.evaluated_get(graph)
        for key, labels in ((EFFECTS, tuple('User Effect ' + axis for axis in 'XYZW')),
                            (STATE, ('User Water Height', 'User Override Weight'))):
            for channel, label in enumerate(labels):
                expected: float = weather_socket(controls, label).default_value
                assert abs(evaluated[key][channel] - expected) < 1e-6, (obj.name, label, evaluated[key][channel], expected)


def verify_independent_wetness(controls: bpy.types.NodeTree) -> int:
    """Check the saved artist branch in live mesh and curve materials."""
    equations: bpy.types.NodeTree = controls[WEATHER_EQUATIONS] if WEATHER_EQUATIONS in controls else controls
    output, = (node for node in equations.nodes if node.type == 'GROUP_OUTPUT' and node.is_active_output)
    dependencies = socket_dependencies((output.inputs['Artist Wetness'],))
    if equations != controls:
        channels: set[tuple[str, str]] = {
            (node.inputs[0].links[0].from_node.attribute_name, socket.name)
            for node in equations.nodes if node.type == 'SEPXYZ' for socket in node.outputs
            if socket.as_pointer() in dependencies.output_sockets}
        assert channels == {(EFFECTS, 'Z'), (STATE, 'Y')}, channels
    else:
        sources: set[str] = {node.label for node in controls.nodes if node.type == 'VALUE'
                             and node.outputs[0].as_pointer() in dependencies.output_sockets}
        assert sources == {'User Effect Z', 'User Override Weight'}, sources
    materials: set[bpy.types.Material] = {slot.material for obj in bpy.context.scene.objects
        if obj.type in {'MESH', 'CURVES'} and not obj.hide_render for slot in obj.material_slots
        if slot.material is not None and controls in weather_groups(slot.material)}
    # The authoring pass can route the output through intermediate group interfaces.
    film, = output.inputs['Artist Wetness'].links
    checked: int = sum(film.from_socket.as_pointer() in shader_dependencies(material).output_sockets
                       for material in materials)
    assert checked > 0, 'Manual wet film is disconnected from the final material output'
    return checked


def main(arguments: list[str]) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, required=True)
    output = parser.parse_args(arguments).output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    materials = tuple(material for material in bpy.data.materials if material.use_nodes)
    before = material_signature_details()
    report = attach_weather_panel(materials)
    assert report['status'] == 'attached'
    assert verify_weather_panel(report) == 'passed'
    assert material_signature_details() == before
    supported = tuple(material for material in materials if weather_groups(material))
    controls = weather_groups(supported[0])[0]
    original = {label: weather_socket(controls, label).default_value for label, _ in CONTROL_ROWS}
    wet = weather_socket(controls, 'User Effect Z')
    snow = weather_socket(controls, 'User Effect W')
    wet.default_value = 0.65
    snow.default_value = 0.4
    controls.update_tag()
    verify_receivers(controls)
    shared_count = sum(any(tree == controls for tree in weather_groups(material)) for material in supported)
    assert shared_count > 1
    for material in supported:
        for tree in weather_groups(material):
            if tree == controls:
                assert abs(weather_socket(tree, 'User Effect Z').default_value - 0.65) < 1e-6
    bpy.context.preferences.filepaths.save_version = 0
    target = output / 'pelica_weather_controls.blend'
    bpy.ops.wm.save_as_mainfile(filepath=str(target))
    name = controls.name
    bpy.ops.wm.open_mainfile(filepath=str(target), use_scripts=False, load_ui=False)
    controls = bpy.data.node_groups[name]
    verify_receivers(controls)
    wet_film_consumers: int = verify_independent_wetness(controls)
    assert abs(weather_socket(controls, 'User Effect Z').default_value - 0.65) < 1e-6
    assert abs(weather_socket(controls, 'User Effect W').default_value - 0.4) < 1e-6
    assert verify_weather_panel(report) == 'passed'
    for label, value in original.items():
        weather_socket(controls, label).default_value = value
    controls.update_tag()
    verify_receivers(controls)
    assert material_signature_details()['sha256'] == before['sha256']
    code = bpy.data.texts[report['text']].as_string()
    exec(compile(code, report['text'], 'exec'), {'__name__': '__main__'})
    exec(compile(code, report['text'], 'exec'), {'__name__': '__main__'})
    assert getattr(bpy.types, 'ENDFIELD_PT_material_weather', None) is not None
    obj = next(obj for obj in bpy.context.scene.objects if obj.type == 'MESH' and not obj.hide_render and any(
        slot.material and controls in weather_groups(slot.material) for slot in obj.material_slots))
    for selected in bpy.context.selected_objects:
        selected.select_set(False)
    obj.hide_set(False)
    obj.select_set(True)
    bpy.context.view_layer.objects.active = obj
    obj.active_material_index = next(index for index, slot in enumerate(obj.material_slots)
                                     if slot.material and controls in weather_groups(slot.material))
    for area in bpy.context.screen.areas:
        if area.type == 'PROPERTIES':
            area.spaces.active.context = 'MATERIAL'
    bpy.ops.wm.save_as_mainfile(filepath=str(target))
    result = {'status': 'passed', 'panel': report, 'shared_materials': shared_count,
              'live_artist_wet_film_consumers': wet_film_consumers,
              'original_material_signature': 'unchanged', 'nonzero_values_persist_without_scripts': True,
              'repeated_embedded_registration': 'passed', 'blend': str(target)}
    (output / 'weather_panel_verification.json').write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main(sys.argv[sys.argv.index('--') + 1:])
