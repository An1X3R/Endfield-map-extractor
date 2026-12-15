"""Resolve bounded DynamicSceneEffect records to source-qualified SceneProbe prefabs."""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from endfield_scene_io import read_scene_manifest, scene_manifest_index
from typing import TYPE_CHECKING, Mapping, NamedTuple, TypedDict, cast

from endfield_scene_material_contract import (
    MaterialRecord,
    load_catalog,
    mesh_material_requires_uv1,
    reference_key,
    require_object,
    validate_texture_sampler,
)
from extractor_core.particle_snapshot import UnsupportedParticleSnapshot, validate_particle_parameter_schema

if TYPE_CHECKING:
    from extractor_core.effects import MapEffectInventory


class EffectAsset(TypedDict):
    Source: str
    PathId: int
    Type: str


class EffectInstance(TypedDict):
    entity_id: int
    source_key: str
    source_virtual_path: str
    source_md5: str
    path_hash_hex: str
    prefab_path: str
    prefab_root: EffectAsset
    scene_manifest: str
    matrix: list[float]
    matrix_space: str
    component_kind: str


class EffectPending(TypedDict):
    entity_id: int
    entity_base: str
    component: str
    reason: str
    detail: str


@dataclass(frozen=True)
class EffectPlanResult:
    rows: tuple[EffectInstance, ...]
    pending: tuple[EffectPending, ...]
    required_resource_paths: tuple[str, ...]
    selected_count: int


_NodeKey = tuple[str, int]
_Node = dict[str, object]


class _Hierarchy(NamedTuple):
    nodes: Mapping[_NodeKey, _Node]
    transforms: Mapping[_NodeKey, _NodeKey]
    positions: Mapping[_NodeKey, int]
    children: Mapping[_NodeKey, list[_NodeKey]]


@dataclass(frozen=True)
class _PrefabSource:
    """Share lazy indexes across the roots of one immutable scene manifest."""

    data: dict[str, object]

    @cached_property
    def container_paths(self) -> Mapping[_NodeKey, str]:
        paths: dict[_NodeKey, str] = {}
        for value in _array(self.data["Containers"], "prefab containers"):
            row = require_object(value, "prefab source container")
            if row.get("Asset") is not None:
                key = reference_key(require_object(row["Asset"], "source container asset"))
                path = str(row["Container"]).replace("\\", "/").casefold()
                paths[key] = min(paths.get(key, path), path)
        return paths

    @cached_property
    def hierarchy(self) -> _Hierarchy:
        nodes: dict[_NodeKey, _Node] = {}
        transforms: dict[_NodeKey, _NodeKey] = {}
        for value in _array(self.data["Nodes"], "FX Nodes"):
            node = require_object(value, "FX node")
            key = reference_key(node)
            transform = node.get("TransformPathId")
            if type(transform) is not int:
                raise ValueError(f"FX node TransformPathId missing: asset={key}")
            nodes[key] = node
            transforms[key[0], transform] = key
        parents: dict[_NodeKey, _NodeKey] = {}
        children: dict[_NodeKey, list[_NodeKey]] = {}
        for key, node in nodes.items():
            pointer = _asset(node.get("Parent"), "FX node Parent")
            parent = transforms.get(reference_key(pointer)) if pointer["PathId"] else None
            if parent is not None:
                parents[key] = parent
                children.setdefault(parent, []).append(key)
        checked: set[_NodeKey] = set()
        for start in parents:
            if start in checked:
                continue
            path: set[_NodeKey] = set()
            current = start
            while current in parents and current not in checked:
                if current in path:
                    raise ValueError(f"FX prefab transform cycle: asset={current}")
                path.add(current)
                current = parents[current]
            checked.update(path)
        return _Hierarchy(nodes, transforms, {key: i for i, key in enumerate(nodes)}, children)

    @cached_property
    def mesh_bounds(self) -> Mapping[_NodeKey, _Node]:
        return _asset_index(self.data.get("MeshBounds"), "MeshBounds")

    @cached_property
    def exports(self) -> Mapping[_NodeKey, _Node]:
        return _asset_index(self.data.get("MeshExports"), "MeshExports")

    @cached_property
    def particles(self) -> _Node:
        return require_object(self.data["Particles"], "FX Particles")

    @cached_property
    def systems(self) -> Mapping[_NodeKey, _Node]:
        return _asset_index(self.particles["Systems"], "FX Systems")

    @cached_property
    def renderers(self) -> Mapping[_NodeKey, _Node]:
        return _asset_index(self.particles["Renderers"], "FX Renderers")

    @cached_property
    def owner_pairs(self) -> Mapping[_NodeKey, list[tuple[int, _Node]]]:
        pairs: dict[_NodeKey, list[tuple[int, _Node]]] = {}
        for index, value in enumerate(_array(self.particles["Pairs"], "FX Pairs")):
            pair = require_object(value, "FX pair")
            owner = reference_key(_asset(pair.get("GameObject"), "FX pair GameObject"))
            pairs.setdefault(owner, []).append((index, pair))
        return pairs

    @cached_property
    def owner_components(self) -> Mapping[_NodeKey, list[_Node]]:
        components: dict[_NodeKey, list[_Node]] = {}
        for field in ("Systems", "Renderers"):
            for value in _array(self.particles[field], f"FX Particles.{field}"):
                component = require_object(value, f"FX particle {field}")
                pointer = component.get("GameObject")
                if pointer is not None:
                    target = require_object(pointer, "FX particle owner").get("Target")
                    owner = reference_key(_asset(target, "FX particle owner Target"))
                    components.setdefault(owner, []).append(component)
        return components

    @cached_property
    def lod_groups(self) -> Mapping[_NodeKey, list[tuple[int, _Node]]]:
        groups: dict[_NodeKey, list[tuple[int, _Node]]] = {}
        for i, value in enumerate(_array(self.data.get("LodGroups"), "LodGroups")):
            group = require_object(value, "prefab LODGroup")
            key = reference_key(require_object(group["GameObject"], "LODGroup owner"))
            groups.setdefault(key, []).append((i, group))
        return groups


def prefab_source(data: dict[str, object]) -> _PrefabSource:
    return scene_manifest_index(data, _PrefabSource)


def _asset_index(values: object, label: str) -> dict[_NodeKey, _Node]:
    return {reference_key(require_object(row["Asset"], label)): row
            for value in _array(values, label) for row in [require_object(value, label)]}


@dataclass(frozen=True)
class _PrefabCandidate:
    path: str
    root: EffectAsset
    manifest: Path
    source: _PrefabSource

    @property
    def data(self) -> dict[str, object]:
        return self.source.data

    @cached_property
    def members(self) -> frozenset[_NodeKey]:
        graph = self.source.hierarchy
        root = reference_key(self.root)
        if root not in graph.nodes:
            raise ValueError(f"FX prefab root node missing: path={self.path}, asset={root}")
        pending = [root]
        members: set[_NodeKey] = set()
        while pending:
            key = pending.pop()
            members.add(key)
            pending.extend(graph.children.get(key, ()))
        return frozenset(members)

    @cached_property
    def nodes(self) -> tuple[_Node, ...]:
        graph = self.source.hierarchy
        return tuple(graph.nodes[key] for key in sorted(self.members, key=graph.positions.__getitem__))


class _MaterialIssue(NamedTuple):
    code: str
    detail: str


_INITIAL_V3_FIELDS = frozenset({
    "StartRotationX", "StartRotationY", "StartRotation", "GravityModifier",
    "RandomizeRotationDirection", "Rotation3D",
})
_MISSING_MATERIAL_DEPENDENCIES = frozenset({
    "material_pointer_unresolved", "material_record_missing", "texture_export_missing",
    "texture_color_space_missing", "texture_sampler_missing",
    "mesh_export_missing", "mesh_vertex_colors_missing",
    "mesh_component_schema_missing", "mesh_uv_metadata_missing", "mesh_uv0_missing", "mesh_uv1_missing",
    "shader_texture_defaults_missing",
})
_NON_BLOCKING_MESH_COMPONENT_ISSUES = frozenset({"mesh_uv1_unsupported"})


def _array(value: object, label: str) -> list[object]:
    if not isinstance(value, list):
        raise ValueError(f"{label} must be an array")
    return cast(list[object], value)


def _asset(value: object, label: str) -> EffectAsset:
    row = require_object(value, label)
    source = row.get("Source")
    path_id = row.get("PathId")
    kind = row.get("Type")
    if not isinstance(source, str) or not source or type(path_id) is not int or not isinstance(kind, str) or not kind:
        raise ValueError(f"{label} requires Source, integer PathId, and Type")
    return {"Source": source, "PathId": path_id, "Type": kind}


def _manifest(path: Path) -> dict[str, object]:
    data = require_object(read_scene_manifest(path), str(path))
    if data.get("Format") != "EndfieldSceneProbe/1":
        raise ValueError(f"Unsupported FX SceneProbe manifest: {path}")
    _array(data.get("Containers"), f"{path}.Containers")
    return data


def _particle_schema(data: dict[str, object], path: Path) -> bool:
    particles = data.get("Particles")
    if particles is None:
        return False
    section = require_object(particles, f"{path}.Particles")
    for field in ("DataScope", "ModuleDataScope"):
        if not isinstance(section.get(field), str) or not section[field]:
            return False
    for field in ("Systems", "Renderers", "Pairs", "Diagnostics"):
        _array(section.get(field), f"{path}.Particles.{field}")
    _array(data.get("Nodes"), f"{path}.Nodes")
    return True


def observed_effect_prefabs(manifests: tuple[Path, ...]) -> frozenset[str]:
    """Treat a probed prefab as present even when its components prove unsupported."""
    materials, textures = load_catalog(manifests)
    return observed_effect_prefabs_from_catalog(manifests, materials, textures)


def observed_effect_prefabs_from_catalog(
    manifests: tuple[Path, ...],
    materials: Mapping[tuple[str, int], MaterialRecord],
    textures: Mapping[tuple[str, int], tuple[Path, str]],
) -> frozenset[str]:
    """Check prefab dependencies using this caller's freshly validated catalog."""
    return _observed_effect_candidates(_candidates(manifests, None), materials, textures)


def observed_requested_effect_prefabs(
    manifests: tuple[Path, ...], requested: frozenset[str],
    materials: Mapping[tuple[str, int], MaterialRecord],
    textures: Mapping[tuple[str, int], tuple[Path, str]],
) -> frozenset[str]:
    """Check the particle sections of manifests containing requested prefabs."""
    return _observed_effect_candidates(_candidates(manifests, requested), materials, textures)


def _observed_effect_candidates(
    candidates_by_path: Mapping[str, list[_PrefabCandidate]],
    materials: Mapping[tuple[str, int], MaterialRecord],
    textures: Mapping[tuple[str, int], tuple[Path, str]],
) -> frozenset[str]:
    observed: set[str] = set()
    for prefab_path, candidates in candidates_by_path.items():
        paired_seen = False
        fallback_observed = False
        for candidate in candidates:
            try:
                pairs = _root_pairs(candidate)
            except ValueError:
                fallback_observed = True
                continue
            if not pairs:
                mesh_nodes = _root_mesh_nodes(candidate)
                if mesh_nodes:
                    issues = _mesh_issues(candidate, mesh_nodes, materials, textures)
                    if not issues or all(issue.code in _NON_BLOCKING_MESH_COMPONENT_ISSUES for issue in issues):
                        observed.add(prefab_path)
                else:
                    fallback_observed = True
                continue
            paired_seen = True
            if _schema_issue(pairs) is not None:
                continue
            issues = _material_issues(tuple(renderer for _, renderer in pairs), materials, textures)
            mesh_nodes = _root_mesh_nodes(candidate)
            mesh_issues = _mesh_issues(candidate, mesh_nodes, materials, textures)
            if not any(issue.code in _MISSING_MATERIAL_DEPENDENCIES for issue in (*issues, *mesh_issues)):
                observed.add(prefab_path)
        if not paired_seen and fallback_observed:
            observed.add(prefab_path)
    return frozenset(observed)


def _candidates(manifests: tuple[Path, ...], requested: frozenset[str] | None) -> dict[str, list[_PrefabCandidate]]:
    result: dict[str, list[_PrefabCandidate]] = {}
    if requested is not None and not requested:
        return result
    for path in manifests:
        data = _manifest(path)
        source: _PrefabSource | None = None
        for value in _array(data["Containers"], f"{path}.Containers"):
            row = require_object(value, "FX container")
            name = row.get("Container")
            normalized = name.replace("\\", "/").casefold() if isinstance(name, str) else ""
            if requested is not None and normalized not in requested:
                continue
            asset_value = row.get("Asset")
            if asset_value is None:
                continue
            asset = _asset(asset_value, "FX container Asset")
            if asset["Type"] != "GameObject":
                continue
            if not normalized:
                raise ValueError(f"FX GameObject container requires a path: manifest={path}")
            if source is None:
                if not _particle_schema(data, path):
                    break
                source = prefab_source(data)
            result.setdefault(normalized, []).append(_PrefabCandidate(normalized, asset, path, source))
    return result


def _root_pairs(candidate: _PrefabCandidate) -> tuple[tuple[_Node, _Node], ...]:
    source = candidate.source
    systems = source.systems
    renderers = source.renderers
    pairs = (row for key in candidate.members for row in source.owner_pairs.get(key, ()))
    selected: list[tuple[_Node, _Node]] = []
    # Particle ordering is part of the export even when owners span several subtrees.
    for _, pair in sorted(pairs, key=lambda row: row[0]):
        system = reference_key(_asset(pair.get("System"), "FX pair System"))
        renderer = reference_key(_asset(pair.get("Renderer"), "FX pair Renderer"))
        if system not in systems or renderer not in renderers:
            raise ValueError(f"FX pair has no matching system/renderer: path={candidate.path}, pair={pair}")
        selected.append((systems[system], renderers[renderer]))
    return tuple(selected)


def _root_mesh_nodes(candidate: _PrefabCandidate) -> tuple[_Node, ...]:
    return tuple(node for node in candidate.nodes if node.get("RendererType") == "MeshRenderer")


def _unpaired_particle_components(candidate: _PrefabCandidate,
                                  pairs: tuple[tuple[dict[str, object], dict[str, object]], ...]) -> bool:
    paired = {reference_key(require_object(component.get("Asset"), "FX paired component"))
              for pair in pairs for component in pair}
    owners = candidate.source.owner_components
    return any(reference_key(_asset(component.get("Asset"), "FX particle Asset")) not in paired
               for key in candidate.members for component in owners.get(key, ()))


def _mesh_issues(candidate: _PrefabCandidate, nodes: tuple[dict[str, object], ...],
                 materials: Mapping[tuple[str, int], MaterialRecord],
                 textures: Mapping[tuple[str, int], tuple[Path, str]]) -> tuple[_MaterialIssue, ...]:
    if not nodes:
        return ()
    exports = candidate.source.exports
    issues: list[_MaterialIssue] = []
    for member in candidate.nodes:
        if type(member.get("GameObjectActive")) is not bool:
            issues.append(_MaterialIssue("mesh_component_schema_missing",
                                         f"GameObject activity flag missing: owner={reference_key(member)}"))
    for node in nodes:
        owner = reference_key(node)
        if type(node.get("GameObjectActive")) is not bool or type(node.get("RendererEnabled")) is not bool:
            issues.append(_MaterialIssue("mesh_component_schema_missing", f"MeshRenderer activity flags missing: owner={owner}"))
            continue
        if not node["GameObjectActive"] or not node["RendererEnabled"]:
            continue
        renderer = _asset(node.get("RendererAsset"), "FX MeshRenderer Asset")
        if renderer["Type"] != "MeshRenderer":
            issues.append(_MaterialIssue("mesh_renderer_pointer_invalid", f"MeshRenderer source pointer invalid: owner={owner}, renderer={renderer}"))
        mesh = _asset(node.get("Mesh"), "FX mesh Asset")
        if mesh["Type"] != "Mesh":
            issues.append(_MaterialIssue("mesh_pointer_invalid", f"Mesh source pointer invalid: owner={owner}, mesh={mesh}"))
            continue
        export = exports.get(reference_key(mesh))
        if export is None or not isinstance(export.get("File"), str) or not export["File"]:
            issues.append(_MaterialIssue("mesh_export_missing", f"Mesh OBJ export missing: owner={owner}, mesh={mesh}"))
        elif not (candidate.manifest.parent / cast(str, export["File"]).replace("\\", "/")).is_file():
            issues.append(_MaterialIssue("mesh_export_missing", f"Mesh OBJ file missing: owner={owner}, mesh={mesh}, file={export['File']}"))
        if export is not None:
            vertex_count = export.get("VertexCount")
            color_components = export.get("VertexColorComponents")
            if type(vertex_count) is not int or vertex_count <= 0 or type(color_components) is not int:
                issues.append(_MaterialIssue("mesh_component_schema_missing", f"Mesh vertex stream metadata missing: owner={owner}, mesh={mesh}"))
            elif color_components not in (0, 4):
                issues.append(_MaterialIssue("mesh_vertex_color_unsupported", f"Mesh vertex color component count unsupported: owner={owner}, mesh={mesh}, components={color_components}"))
            elif color_components == 4:
                color_file = export.get("VertexColorsFile")
                if not isinstance(color_file, str) or not color_file or not (candidate.manifest.parent / color_file.replace("\\", "/")).is_file():
                    issues.append(_MaterialIssue("mesh_vertex_colors_missing", f"Mesh source RGBA export missing: owner={owner}, mesh={mesh}"))
            for channel in (0, 1):
                components = export.get(f"Uv{channel}Components")
                if type(components) is not int or components < 0:
                    issues.append(_MaterialIssue("mesh_uv_metadata_missing", f"Mesh UV{channel} component metadata missing: owner={owner}, mesh={mesh}"))
                    continue
                if components > 0:
                    uv_file = export.get(f"Uv{channel}File")
                    if not isinstance(uv_file, str) or not uv_file or not (candidate.manifest.parent / uv_file.replace("\\", "/")).is_file():
                        issues.append(_MaterialIssue(f"mesh_uv{channel}_missing", f"Mesh source UV{channel} export missing: owner={owner}, mesh={mesh}"))
        refs = _array(node.get("Materials"), f"FX MeshRenderer {owner} Materials")
        if not refs:
            issues.append(_MaterialIssue("no_material_pointer", f"MeshRenderer has no material slots: owner={owner}"))
        for value in refs:
            material_ref = _asset(value, "FX MeshRenderer Material")
            if material_ref["Type"] != "Material":
                issues.append(_MaterialIssue("material_target_invalid", f"MeshRenderer material pointer invalid: owner={owner}, material={material_ref}"))
                continue
            material = materials.get(reference_key(material_ref))
            if material is None:
                issues.append(_MaterialIssue("material_record_missing", f"MeshRenderer material record missing: owner={owner}, material={material_ref}"))
                continue
            if mesh_material_requires_uv1(material) and export is not None:
                uv_file = export.get("Uv1File")
                uv1_components = export.get("Uv1Components")
                if uv1_components == 0:
                    issues.append(_MaterialIssue(
                        "mesh_uv1_unsupported",
                        f"Mesh source has no UV1 channel required by material: owner={owner}, mesh={mesh}, material={material['Name']}",
                    ))
                elif (uv1_components != 2 or not isinstance(uv_file, str) or
                      not uv_file or not (candidate.manifest.parent / uv_file.replace("\\", "/")).is_file()):
                    issues.append(_MaterialIssue("mesh_uv1_missing", f"Mesh source UV1 export missing: owner={owner}, mesh={mesh}, material={material['Name']}"))
            shader = require_object(material["Shader"], "FX material Shader")
            issues.extend(_shader_default_issues(material))
            if not isinstance(shader.get("Name"), str) or not shader["Name"]:
                issues.append(_MaterialIssue("shader_name_missing", f"MeshRenderer shader name missing: material={material['Name']}"))
            for slot in material["Textures"]:
                texture = slot["Texture"]
                if texture is not None and reference_key(texture) not in textures:
                    issues.append(_MaterialIssue("texture_export_missing", f"MeshRenderer texture export missing: material={material['Name']}, property={slot['Property']}, asset={reference_key(texture)}"))
            issues.extend(_vertex_offset_sampler_issues(material, textures))
    return tuple(issues)


def _vertex_offset_sampler_issues(
    material: MaterialRecord,
    textures: Mapping[tuple[str, int], tuple[Path, str]],
) -> tuple[_MaterialIssue, ...]:
    """Require source sampling metadata only for an enabled, bound VFX offset texture."""
    if (material["Shader"].get("Name") != "HGRP/Effect/VFXBaseV2" or
            material["Floats"].get("_UseVertexOffset", 0) == 0):
        return ()
    bindings = [slot for slot in material["Textures"] if slot["Property"] == "_OffsetTex"]
    if len(bindings) != 1 or bindings[0]["Texture"] is None:
        return ()
    reference = bindings[0]["Texture"]
    key = reference_key(reference)
    if key not in textures:
        return ()
    if "TextureSampler" not in reference:
        return (_MaterialIssue(
            "texture_sampler_missing",
            f"Enabled VFX vertex offset requires source sampler metadata: material={material['Name']}, property=_OffsetTex, asset={key}",
        ),)
    validate_texture_sampler(
        reference["TextureSampler"], f"material={material['Name']}, property=_OffsetTex")
    return ()


def _schema_issue(pairs: tuple[tuple[dict[str, object], dict[str, object]], ...]) -> str | None:
    for system, _ in pairs:
        asset = _asset(system.get("Asset"), "FX system Asset")
        try:
            parameters = validate_particle_parameter_schema(system.get("Parameters"))
        except UnsupportedParticleSnapshot as exc:
            return f"Particle parameter schema unsupported: system={asset}, detail={exc}"
        version = parameters.get("SchemaVersion")
        initial = require_object(parameters.get("Initial"), "FX system Initial")
        missing = sorted(_INITIAL_V3_FIELDS - initial.keys())
        if missing:
            return (f"Particle parameter schema missing Initial fields: "
                    f"system={asset}, version={version}, missing_initial={missing}")
        for field in ("StartRotationX", "StartRotationY", "StartRotation", "GravityModifier"):
            require_object(initial[field], f"FX Initial {field}")
        direction = initial["RandomizeRotationDirection"]
        if type(direction) not in (int, float) or not math.isfinite(direction):
            return f"Particle RandomizeRotationDirection must be finite: system={asset}, value={direction}"
        if type(initial["Rotation3D"]) is not bool:
            return f"Particle Rotation3D must be boolean: system={asset}, value={initial['Rotation3D']}"
        require_object(parameters.get("Emission"), "FX system Emission")
    return None


def _schema_score(pairs: tuple[tuple[dict[str, object], dict[str, object]], ...]) -> tuple[int, int, int]:
    parameters = [require_object(system["Parameters"], "FX system Parameters") for system, _ in pairs]
    return (min(cast(int, value["SchemaVersion"]) for value in parameters),
            sum(len(require_object(value["Initial"], "FX system Initial")) for value in parameters),
            sum(len(require_object(value["Emission"], "FX system Emission")) for value in parameters))


def _material_issues(
    renderers: tuple[dict[str, object], ...],
    materials: Mapping[tuple[str, int], MaterialRecord],
    textures: Mapping[tuple[str, int], tuple[Path, str]],
) -> tuple[_MaterialIssue, ...]:
    issues: list[_MaterialIssue] = []
    for renderer in renderers:
        asset = _asset(renderer.get("Asset"), "FX renderer Asset")
        pointers = _array(renderer.get("Materials"), f"FX renderer {asset} Materials")
        if not pointers:
            issues.append(_MaterialIssue("no_material_pointer", f"Renderer has no material pointers: {asset}"))
            continue
        for value in pointers:
            pointer = require_object(value, "FX renderer material pointer")
            if pointer.get("IsResolved") is not True or pointer.get("ResolutionStatus") != "resolved":
                issues.append(_MaterialIssue("material_pointer_unresolved", f"Renderer material pointer is unresolved: renderer={asset}, pointer={pointer}"))
                continue
            target = _asset(pointer.get("Target"), "FX renderer material Target")
            if target["Type"] != "Material":
                issues.append(_MaterialIssue("material_target_invalid", f"Renderer material target is not Material: renderer={asset}, target={target}"))
                continue
            material = materials.get(reference_key(target))
            if material is None:
                issues.append(_MaterialIssue("material_record_missing", f"Renderer material record is missing: renderer={asset}, target={target}"))
                continue
            shader = require_object(material["Shader"], "FX material Shader")
            issues.extend(_shader_default_issues(material))
            if not isinstance(shader.get("Name"), str) or not shader["Name"]:
                issues.append(_MaterialIssue("shader_name_missing", f"Renderer material shader name is missing: material={material['Name']}"))
            for slot in material["Textures"]:
                texture = slot["Texture"]
                if texture is None:
                    continue
                key = reference_key(texture)
                if key not in textures:
                    issues.append(_MaterialIssue("texture_export_missing", f"Renderer material texture export is missing: material={material['Name']}, property={slot['Property']}, asset={key}"))
                    continue
                if texture.get("ColorSpace") not in (0, 1):
                    issues.append(_MaterialIssue("texture_color_space_missing", f"Renderer material texture ColorSpace is missing: material={material['Name']}, property={slot['Property']}, asset={key}"))
            issues.extend(_vertex_offset_sampler_issues(material, textures))
    return tuple(issues)


def _shader_default_issues(material: MaterialRecord) -> tuple[_MaterialIssue, ...]:
    """Refresh legacy VFX metadata only for active, explicitly empty texture bindings."""
    shader = material["Shader"]
    if shader.get("Name") != "HGRP/Effect/VFXBaseV2" or "TextureDefaults" in shader:
        return ()
    active = {"_MainTex"} | {
        f"_SampleTex{index}" for index in range(6)
        if material["Floats"].get(f"_UseSampleTex{index}", 0) != 0
    }
    empty = sorted(slot["Property"] for slot in material["Textures"]
                   if slot["Property"] in active and slot["Texture"] is None)
    if not empty:
        return ()
    return (_MaterialIssue("shader_texture_defaults_missing",
                           f"Legacy FX shader defaults require reprobe: material={material['Name']}, properties={empty}"),)


def _anchor_matrix(position: tuple[float, float, float], euler: tuple[float, float, float],
                   scale: tuple[float, float, float]) -> list[float]:
    x, y, z = (math.radians(value) for value in euler)
    cx, sx = math.cos(x), math.sin(x)
    cy, sy = math.cos(y), math.sin(y)
    cz, sz = math.cos(z), math.sin(z)
    columns = (
        ((cy * cz + sy * sx * sz) * scale[0], (cx * sz) * scale[0], (-sy * cz + cy * sx * sz) * scale[0]),
        ((-cy * sz + sy * sx * cz) * scale[1], (cx * cz) * scale[1], (sy * sz + cy * sx * cz) * scale[1]),
        ((sy * cx) * scale[2], (-sx) * scale[2], (cy * cx) * scale[2]),
    )
    matrix = [*columns[0], 0.0, *columns[1], 0.0, *columns[2], 0.0, *position, 1.0]
    if not all(math.isfinite(value) for value in matrix):
        raise ValueError(f"FX anchor matrix is non-finite: position={position}, euler={euler}, scale={scale}")
    return matrix


def build_effect_plan(
    inventory: MapEffectInventory,
    bounds: Mapping[str, float],
    manifests: tuple[Path, ...],
    materials: Mapping[tuple[str, int], MaterialRecord],
    textures: Mapping[tuple[str, int], tuple[Path, str]],
) -> EffectPlanResult:
    """Select half-open FX anchors and preserve each distinct source record."""
    selected = tuple((record, record.prefab_path.replace("\\", "/").casefold()) for record in inventory.records
                     if bounds["xmin"] <= record.position[0] < bounds["xmax"]
                     and bounds["zmin"] <= record.position[2] < bounds["zmax"])
    required = frozenset(path for _, path in selected)
    candidates = _candidates(manifests, required)
    source_md5 = {source.virtual_path: source.data_md5 for source in inventory.sources}
    rows: list[EffectInstance] = []
    pending: list[EffectPending] = []
    seen_ids: set[int] = set()
    for record, prefab_path in selected:
        entity_id = -(int.from_bytes(hashlib.sha256(record.key.encode("utf-8")).digest()[:8], "big")
                      & ((1 << 63) - 1))
        if entity_id in seen_ids:
            raise ValueError(f"FX source key hash collision: source_key={record.key}, entity_id={entity_id}")
        seen_ids.add(entity_id)

        def add_pending(reason: str, detail: str) -> None:
            pending.append({"entity_id": entity_id, "entity_base": prefab_path.rsplit("/", 1)[-1],
                            "component": "effects", "reason": reason, "detail": f"source_key={record.key}; {detail}"})

        available = candidates.get(prefab_path, [])
        unique = {(reference_key(candidate.root), candidate.manifest): candidate for candidate in available}
        root_keys = {reference_key(candidate.root) for candidate in unique.values()}
        if not available:
            add_pending("prefab_container_missing", f"No current SceneProbe GameObject container: path={prefab_path}")
            continue
        if len(root_keys) != 1:
            add_pending("prefab_root_ambiguous", f"GameObject container has {len(root_keys)} source-qualified roots: path={prefab_path}")
            continue
        compatible: list[tuple[tuple[int, int, int], _PrefabCandidate,
                               tuple[tuple[dict[str, object], dict[str, object]], ...],
                               tuple[dict[str, object], ...], str]] = []
        failures: list[tuple[str, str]] = []
        for candidate in unique.values():
            try:
                paired = _root_pairs(candidate)
                mesh_nodes = _root_mesh_nodes(candidate)
                if _unpaired_particle_components(candidate, paired):
                    failures.append(("particle_component_invalid", f"Prefab contains an unpaired ParticleSystem component under root: path={prefab_path}, manifest={candidate.manifest}"))
                    continue
                if not paired and not mesh_nodes:
                    failures.append(("particle_component_unsupported", f"Prefab has no paired ParticleSystem and Renderer under root: path={prefab_path}, manifest={candidate.manifest}"))
                    continue
                if paired:
                    issue = _schema_issue(paired)
                    if issue is not None:
                        failures.append(("particle_parameter_schema_unsupported", f"path={prefab_path}, manifest={candidate.manifest}; {issue}"))
                        continue
                    issues = _material_issues(tuple(renderer for _, renderer in paired), materials, textures)
                    if issues:
                        failures.append(("particle_material_incomplete", f"path={prefab_path}, manifest={candidate.manifest}; {issues[0].detail}"))
                        continue
                mesh_issues = _mesh_issues(candidate, mesh_nodes, materials, textures)
                blocking_mesh_issues = tuple(issue for issue in mesh_issues
                                             if issue.code not in _NON_BLOCKING_MESH_COMPONENT_ISSUES)
                if blocking_mesh_issues:
                    failures.append(("mesh_component_incomplete", f"path={prefab_path}, manifest={candidate.manifest}; {blocking_mesh_issues[0].detail}"))
                    continue
                kind = "mixed" if paired and mesh_nodes else "particle" if paired else "mesh_renderer"
                compatible.append((_schema_score(paired) if paired else (0, 0, 0), candidate,
                                   paired, mesh_nodes, kind))
            except ValueError as error:
                failures.append(("particle_component_invalid", f"path={prefab_path}, manifest={candidate.manifest}; {error}"))
        if not compatible:
            reason, detail = failures[0]
            add_pending(reason, detail)
            continue
        best_score = max(score for score, _, _, _, _ in compatible)
        best = [(candidate, pairs, mesh_nodes, kind)
                for score, candidate, pairs, mesh_nodes, kind in compatible if score == best_score]
        signatures = {json.dumps((pairs, mesh_nodes, kind), sort_keys=True, ensure_ascii=False)
                      for _, pairs, mesh_nodes, kind in best}
        if len(signatures) != 1:
            add_pending("prefab_snapshot_ambiguous", f"Equally complete FX snapshots disagree: path={prefab_path}, manifests={[str(candidate.manifest) for candidate, _, _, _ in best]}")
            continue
        candidate, _, _, kind = min(best, key=lambda item: str(item[0].manifest).casefold())
        try:
            digest = source_md5.get(record.source_virtual_path)
            if digest is None:
                raise ValueError(f"FX source digest is missing: source_key={record.key}")
            rows.append({"entity_id": entity_id, "source_key": record.key,
                         "source_virtual_path": record.source_virtual_path, "source_md5": digest,
                         "path_hash_hex": record.path_hash_hex, "prefab_path": prefab_path,
                         "prefab_root": candidate.root, "scene_manifest": str(candidate.manifest.resolve()),
                         "matrix": _anchor_matrix(record.position, record.rotation_euler_degrees, record.scale),
                         "matrix_space": "dynamic_effect_anchor", "component_kind": kind})
        except ValueError as error:
            add_pending("particle_component_invalid", f"path={prefab_path}, manifest={candidate.manifest}; {error}")
    return EffectPlanResult(tuple(rows), tuple(pending), tuple(sorted(required)), len(selected))
