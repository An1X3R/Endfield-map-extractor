"""Check real affine scene placements, shared meshes and editable parents."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

import bpy
from mathutils import Matrix, Quaternion, Vector

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from blender_export_prepared_scene import build_instances, scene_signature
from blender_scene_affine import assign_scene_world_matrix
from endfield_scene_export_plan import PlanInstance


def source_row(entity: int, path: Path, world: Matrix) -> PlanInstance:
    axes = Matrix(((1., 0., 0., 0.), (0., 0., -1., 0.),
                   (0., 1., 0., 0.), (0., 0., 0., 1.)))
    source = axes.inverted() @ world @ axes
    return {
        'entity_id': entity, 'entity_base': 'AffineFixture', 'category': 'building',
        'source_path': 'fixture', 'source_sha256': '0' * 64,
        'group_index': 0, 'entity_index': entity,
        'matrix': [float(source[row][column]) for column in range(4) for row in range(4)],
        'mesh_path': str(path), 'mesh_file': str(path),
        'mesh_asset': {'Source': 'fixture', 'PathId': 1, 'Name': 'AffineFixture'},
        'renderer_pairs': [], 'submesh_slot_indices': [0], 'material_refs': [None],
        'undrawn_submeshes': [0],
    }


def check_vertices(obj: bpy.types.Object, expected: Matrix, vertices: tuple[Vector, ...]) -> float:
    bpy.context.view_layer.update()
    evaluated = obj.evaluated_get(bpy.context.evaluated_depsgraph_get())
    error = max((evaluated.matrix_world @ vertex.co - expected @ original).length
                for vertex, original in zip(evaluated.data.vertices, vertices, strict=True))
    if error > 5e-4:
        raise AssertionError(f'Affine world vertices changed: object={obj.name}, error={error}')
    return error


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(sys.argv[sys.argv.index('--') + 1:])
    args.output.mkdir(parents=True, exist_ok=False)
    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    collection = bpy.data.collections.new('Affine scene fixture')
    scene.collection.children.link(collection)
    # A captured nonorthogonal source basis exercises actual scene-scale shear.
    shear = Matrix(((.5718672276, -.0407593884, .8193512559, 92.0746765),
                    (-.0159497410, -1.2160207033, -.0448601916, 1100.8713379),
                    (.8201914430, .0047717150, -.5721528530, -300.1406860),
                    (0., 0., 0., 1.)))
    ordinary = Matrix.LocRotScale(Vector((2., -3., 1.)),
        Quaternion(Vector((0., 0., 1.)), .4), Vector((1.2, .8, 1.7)))
    mesh_path = args.output / 'fixture.obj'
    mesh_path.write_text('o Fixture\nv 0 0 0\nv 7 1 2\nv -3 4 1\nf 1 2 3\n', encoding='utf-8')
    if build_instances((source_row(1, mesh_path, shear), source_row(2, mesh_path, ordinary)),
                       collection, {}, {}):
        raise AssertionError('Scene fixture unexpectedly skipped a resource')
    first = next(obj for obj in collection.objects if obj.get('entity_id') == '1')
    second = next(obj for obj in collection.objects if obj.get('entity_id') == '2')
    if first.data != second.data or first.parent is None or second.parent is not None:
        raise AssertionError('Affine placement changed mesh sharing or ordinary TRS hierarchy')
    vertices = tuple(vertex.co.copy() for vertex in first.data.vertices)
    lost_shear = Matrix.LocRotScale(*shear.decompose())
    if max((lost_shear @ vertex - shear @ vertex).length for vertex in vertices) < .01:
        raise AssertionError('Source fixture does not expose the previous TRS shear loss')
    errors = {'source_shear': check_vertices(first, shear, vertices),
              'ordinary_trs': check_vertices(second, ordinary, vertices)}
    anchor = first.parent
    for label, delta in (('translation', Matrix.Translation((.3, -.2, .7))),
                         ('rotation', Matrix.Rotation(.3, 4, 'Z')),
                         ('scale', Matrix.Diagonal((1.2, .8, 1.1, 1.)))):
        anchor.matrix_world = delta
        errors[label] = check_vertices(first, delta @ shear, vertices)
        check_vertices(second, ordinary, vertices)
    anchor.matrix_world = Matrix.Identity(4)
    bpy.context.view_layer.update()
    parent = bpy.data.objects.new('Existing transformed parent', None)
    collection.objects.link(parent)
    parent.matrix_world = ordinary
    bpy.context.view_layer.update()
    third = bpy.data.objects.new('Existing inverse binding', first.data)
    collection.objects.link(third)
    third.parent = parent
    inverse = Matrix.Translation((-.4, .2, -.1))
    third.matrix_parent_inverse = inverse
    assign_scene_world_matrix(third, shear, collection)
    errors['existing_parent_inverse'] = check_vertices(third, shear, vertices)
    original_parent = parent.matrix_world.copy()
    parent.matrix_world = Matrix.Translation((.2, .1, -.3)) @ original_parent
    bpy.context.view_layer.update()
    delta = parent.matrix_world @ original_parent.inverted()
    errors['existing_parent_edit'] = check_vertices(third, delta @ shear, vertices)
    fourth = bpy.data.objects.new('Existing TRS binding', first.data)
    collection.objects.link(fourth)
    fourth.parent = parent
    fourth.matrix_parent_inverse = inverse
    expected_fourth = parent.matrix_world @ inverse @ ordinary
    assign_scene_world_matrix(fourth, expected_fourth, collection)
    if fourth.parent != parent or fourth.matrix_parent_inverse != inverse:
        raise AssertionError('Ordinary local TRS changed its existing inverse binding')
    errors['existing_trs'] = check_vertices(fourth, expected_fourth, vertices)
    expected = {first.name: shear, second.name: ordinary,
                third.name: delta @ shear, fourth.name: expected_fourth}
    before = scene_signature()
    output = args.output / 'affine_scene.blend'
    bpy.ops.wm.save_as_mainfile(filepath=str(output), check_existing=False)
    bpy.ops.wm.open_mainfile(filepath=str(output), load_ui=False, use_scripts=False)
    if scene_signature() != before:
        raise AssertionError('Saved affine scene signature changed after reopening')
    for name, world in expected.items():
        obj = bpy.context.scene.objects[name]
        errors['reopened_' + name] = check_vertices(obj, world, vertices)
        if tuple(vertex.co for vertex in obj.data.vertices) != vertices:
            raise AssertionError(f'Affine placement mutated shared mesh data: object={name}')
    if len({bpy.context.scene.objects[name].data.as_pointer() for name in expected}) != 1:
        raise AssertionError('Shared meshes became copies after reopening')
    (args.output / 'affine_scene_receipt.json').write_text(json.dumps({
        'status': 'passed', 'world_vertex_errors': errors, 'shared_mesh_preserved': True,
        'ordinary_hierarchy_preserved': True, 'saved_scene_signature_preserved': True,
    }, indent=2), encoding='utf-8')


if __name__ == '__main__':
    main()
