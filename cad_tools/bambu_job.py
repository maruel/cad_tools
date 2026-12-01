"""Resolve authored print jobs, package Studio projects and verify actual toolpaths."""

from __future__ import annotations

import itertools
import json
import math
import tomllib
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from cad_tools.bambu_profiles import Purge, configure_flush_volumes, resolve_profile, validate_flush_volumes
from cad_tools.bambu_project import (
    PresetOverrides,
    ProjectPatch,
    filament_setting_indices,
    inspect_component,
    metadata,
    package_project,
)
from cad_tools.bambu_slicing import SLICED_PROJECT, read_slice
from cad_tools.bambu_studio import studio_command, studio_version
from cad_tools.execution import run
from cad_tools.gcode import Material
from cad_tools.metadata import archive_metadata
from cad_tools.reports import dumps_report
from cad_tools.stl import MeshInfo, rotate_stl, rotated_min_z, rotation_matrix, validate_stl
from cad_tools.stock import Stock

CORE = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
LAYER_RANGES_FILE = "Metadata/layer_config_ranges.xml"


@dataclass(frozen=True)
class FilamentRef:
    type: str
    color: str

    def __post_init__(self) -> None:
        if not all(isinstance(v, str) and v.strip() for v in (self.type, self.color)):
            raise ValueError("Filaments require a type and color")

    def __str__(self) -> str:
        return f"{self.type} / {self.color}"


type PrintSettings = dict[str, str | FilamentRef]
SUPPORT_MATERIAL_KEYS = {"support_filament", "support_interface_filament"}
# G-code features whose speed a band's region setting bounds.
FEATURE_SPEEDS = {
    "Bridge": "bridge_speed",
    "Gap infill": "gap_infill_speed",
    "Inner wall": "inner_wall_speed",
    "Internal solid infill": "internal_solid_infill_speed",
    "Outer wall": "outer_wall_speed",
    "Sparse infill": "sparse_infill_speed",
    "Top surface": "top_surface_speed",
}
# Studio's assemble-list part subtypes: a modifier prints nothing and applies its
# part settings to the host volumes it overlaps; a support blocker prints nothing
# and keeps automatic supports out of the volume it covers.
PART_SUBTYPES = ("normal_part", "modifier_part", "support_blocker")


def read_settings(settings: dict[str, object]) -> PrintSettings:
    result = {}
    for key, value in settings.items():
        if key in SUPPORT_MATERIAL_KEYS:
            if isinstance(value, dict):
                result[key] = FilamentRef(**value)
            elif value == "auto":
                result[key] = value
            else:
                raise ValueError(f"{key} requires type/color or auto")
        elif isinstance(value, str):
            result[key] = value
        else:
            raise ValueError(f"Native process setting {key} must be a string")
    return result


def native_settings(settings: PrintSettings, filaments: list[FilamentRef]) -> dict[str, str]:
    """Convert identities to numeric IDs only for Studio's native formats."""
    return {
        key: str(filaments.index(value) + 1)
        if isinstance(value, FilamentRef)
        else "0"
        if key in SUPPORT_MATERIAL_KEYS and value == "auto"
        else value
        for key, value in settings.items()
    }


@dataclass(frozen=True)
class PrintObject:
    path: str
    filament: FilamentRef
    x: float
    y: float
    assembly: int = 0
    print_params: PrintSettings = field(default_factory=dict)
    subtype: str = "normal_part"
    part_params: PrintSettings = field(default_factory=dict)  # This part's own region settings.
    rotation_deg: tuple[float, float, float] = (0.0, 0.0, 0.0)  # See JobObject.

    def bambu(self, directory: Path, print_params: PrintSettings, filaments: list[FilamentRef]) -> dict[str, object]:
        result = {
            "path": str(directory / self.path),
            "count": 1,
            "filaments": [filaments.index(self.filament) + 1],
            "pos_x": [self.x],
            "pos_y": [self.y],
            "assemble_index": [self.assembly],
        }
        if self.subtype != "normal_part":
            result["subtype"] = self.subtype
        if not self.assembly:
            result["print_params"] = native_settings(print_params | self.print_params, filaments)
        elif self.part_params:
            # BambuStudio.cpp applies an assembled entry's params to its own volume only.
            result["print_params"] = native_settings(self.part_params, filaments)
        return result


@dataclass(frozen=True)
class LayerRange:
    """A height band of every object on a plate: Studio's height range modifier.

    Studio applies a band's layer height and its region settings, such as wall and infill speeds;
    PrintObject.cpp region_config_from_model_volume silently drops object and print settings such as
    travel speed, and read_job accepts them, having no list of Studio's region keys. The slice check
    bounds only the features in FEATURE_SPEEDS; overhang walls and floating vertical shells, whose
    speeds mix several settings, go unchecked. Studio reads a layer height from every range (Slicing.cpp
    layer_height_profile_from_ranges), so a band without one takes its plate's.
    """

    min_z_mm: float
    max_z_mm: float
    layer_height_mm: float | None = None
    print_params: PrintSettings = field(default_factory=dict)

    def __post_init__(self) -> None:
        bounds = (self.min_z_mm, self.max_z_mm)
        if not all(isinstance(v, int | float) and math.isfinite(v) for v in bounds) or not 0 <= bounds[0] < bounds[1]:
            raise ValueError(f"Layer range {bounds} must be finite, nonnegative and ascending")
        if self.layer_height_mm is not None and (
            not isinstance(self.layer_height_mm, int | float)
            or not math.isfinite(self.layer_height_mm)
            or self.layer_height_mm <= 0
        ):
            raise ValueError(f"Layer range {bounds} needs a positive layer height")
        if self.layer_height_mm is None and not self.print_params:
            raise ValueError(f"Layer range {bounds} needs a layer height, settings or both")
        if "layer_height" in self.print_params:
            raise ValueError(f"Layer range {bounds} sets its layer height with layer_height_mm")


@dataclass(frozen=True)
class FilamentOverride:
    """One filament's profile or native settings on one plate, such as an interface's hotter nozzle."""

    filament: FilamentRef
    overrides: dict[str, object] = field(default_factory=dict)
    profile: str | None = None


@dataclass(frozen=True)
class PrintPlate:
    name: str
    objects: list[PrintObject]
    print_params: PrintSettings = field(default_factory=dict)
    layer_ranges: list[LayerRange] = field(default_factory=list)
    prime_tower_xy: tuple[float, float] | None = None
    separate_interface_hotends: bool = False
    minimum_clearance_mm: float = 0.0
    # A 3MF holds one printer configuration, so a job builds these only when it has one plate.
    machine_profile: str | None = None
    process_profile: str | None = None
    process_overrides: PrintSettings = field(default_factory=dict)
    project: dict[str, object] = field(default_factory=dict)
    filament_overrides: list[FilamentOverride] = field(default_factory=list)
    purge: JobPurge | None = None  # Sized for the plate's printer, such as one with fewer extruders.

    def __post_init__(self) -> None:
        if not math.isfinite(self.minimum_clearance_mm) or self.minimum_clearance_mm < 0:
            raise ValueError("Plate clearance must be finite and nonnegative")
        if any(above.min_z_mm < below.max_z_mm for below, above in itertools.pairwise(self.layer_ranges)):
            raise ValueError(f"Plate {self.name}: layer ranges must ascend without overlapping")
        if any(b.layer_height_mm is None for b in self.layer_ranges) and any(
            "layer_height" in o.print_params for o in self.objects
        ):
            raise ValueError(f"Plate {self.name}: a layer range without a height takes the plate's, not an object's")
        targets = [o.filament for o in self.filament_overrides]
        if len(set(targets)) != len(targets):
            raise ValueError(f"Plate {self.name}: filament overrides need distinct filaments")


@dataclass(frozen=True)
class Filament:
    type: str
    color: str
    brand: str
    profile: str
    extruder: int
    overrides: dict[str, object] = field(default_factory=dict)

    @property
    def reference(self) -> FilamentRef:
        return FilamentRef(self.type, self.color)


@dataclass(frozen=True)
class ResolvedFilament:
    type: str
    color: str
    color_hex: str
    extruder: int

    @property
    def reference(self) -> FilamentRef:
        return FilamentRef(self.type, self.color)


@dataclass(frozen=True)
class PrintLayout:
    filaments: list[ResolvedFilament]
    plates: list[PrintPlate]

    @property
    def references(self) -> list[FilamentRef]:
        return [f.reference for f in self.filaments]

    @property
    def filament_colors(self) -> list[str]:
        return [f.color_hex for f in self.filaments]

    @property
    def filament_map(self) -> list[int]:
        return [f.extruder for f in self.filaments]

    def color(self, filament: FilamentRef) -> str:
        return self.filaments[self.references.index(filament)].color_hex

    def color_for_part(self, path: str) -> str:
        references = {o.filament for p in self.plates for o in p.objects if o.path == path}
        if len(references) != 1:
            raise ValueError(f"Expected one material for {path}: {references}")
        return self.color(next(iter(references)))

    def write(self, path: Path) -> None:
        path.write_text(dumps_report(asdict(self)))


@dataclass(frozen=True)
class FilamentUsage:
    type: str
    color: str
    total_used_g: float


@dataclass(frozen=True)
class PlateReport:
    name: str
    filaments: list[FilamentUsage]
    support_mass_g: float
    support_interface_mass_g: float
    supported_layers: int
    prime_tower_mass_g: float
    layer_heights_mm: list[float]
    extrusion_bounds_xy_mm: dict[str, list[float]]
    minimum_clearance_checked_mm: float


@dataclass(frozen=True)
class SliceReport:
    plates: list[PlateReport]
    filament_usage: list[FilamentUsage]


@dataclass(frozen=True)
class PurgeTransition:
    source: FilamentRef
    destination: FilamentRef
    extruder: int
    volume_mm3: float


@dataclass(frozen=True)
class JobPurge:
    default_transition_mm3: float
    load_unload_mm3: float
    multipliers: list[float]
    fast_multipliers: list[float]
    transitions: list[PurgeTransition] = field(default_factory=list)

    def native(self, filaments: list[FilamentRef]) -> Purge:
        tables = [
            [
                [0 if source == destination else self.default_transition_mm3 for destination in filaments]
                for source in filaments
            ]
            for _ in self.multipliers
        ]
        seen = set()
        for transition in self.transitions:
            key = (transition.source, transition.destination, transition.extruder)
            if key in seen or not isinstance(transition.extruder, int) or not 1 <= transition.extruder <= len(tables):
                raise ValueError(f"Duplicate or invalid purge transition: {transition}")
            seen.add(key)
            source = filaments.index(transition.source)
            destination = filaments.index(transition.destination)
            tables[transition.extruder - 1][source][destination] = transition.volume_mm3
        return Purge(tables, [self.load_unload_mm3] * (2 * len(filaments)), self.multipliers, self.fast_multipliers)


@dataclass(frozen=True)
class JobOverrides:
    process: PrintSettings = field(default_factory=dict)
    printer: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class PrintJob:
    filename: str
    machine_profile: str
    process_profile: str
    filaments: list[Filament]
    plates: list[PrintPlate]
    purge: JobPurge
    overrides: JobOverrides = field(default_factory=JobOverrides)
    project: dict[str, object] = field(default_factory=dict)

    @property
    def references(self) -> list[FilamentRef]:
        return [f.reference for f in self.filaments]

    @property
    def native_overrides(self) -> PresetOverrides:
        return PresetOverrides(
            native_settings(self.overrides.process, self.references),
            [f.overrides for f in self.filaments],
            self.overrides.printer,
        )

    def with_plate_printer(self) -> PrintJob:
        """Fold a single plate's printer, process, project and filament settings into the job."""
        if not any(
            p.machine_profile
            or p.process_profile
            or p.process_overrides
            or p.project
            or p.filament_overrides
            or p.purge
            for p in self.plates
        ):
            return self
        if len(self.plates) != 1:
            raise ValueError("Plate printer settings need a single-plate job")
        plate = self.plates[0]
        by_ref = {o.filament: o for o in plate.filament_overrides}
        filaments = [
            replace(f, profile=o.profile or f.profile, overrides=f.overrides | o.overrides)
            if (o := by_ref.get(f.reference))
            else f
            for f in self.filaments
        ]
        return replace(
            self,
            machine_profile=plate.machine_profile or self.machine_profile,
            process_profile=plate.process_profile or self.process_profile,
            overrides=replace(self.overrides, process=self.overrides.process | plate.process_overrides),
            project=self.project | plate.project,
            purge=plate.purge or self.purge,
            filaments=filaments,
            plates=[
                replace(
                    plate,
                    machine_profile=None,
                    process_profile=None,
                    process_overrides={},
                    project={},
                    filament_overrides=[],
                    purge=None,
                )
            ],
        )

    def filament_for_part(self, path: str) -> Filament:
        references = {obj.filament for plate in self.plates for obj in plate.objects if obj.path == path}
        if len(references) != 1:
            raise ValueError(f"Expected one material for {path}: {references}")
        return next(f for f in self.filaments if f.reference == next(iter(references)))

    def patch(self, layout: PrintLayout) -> ProjectPatch:
        x, y = tower_coordinates(layout.plates)
        return ProjectPatch(
            layout.filament_colors,
            layout.filament_map,
            self.purge.native(self.references),
            self.native_overrides,
            "Manual",
            self.project | {"wipe_tower_x": x, "wipe_tower_y": y},
        )


@dataclass(frozen=True)
class JobPart:
    path: str
    filament: FilamentRef
    subtype: str = "normal_part"
    print_params: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class JobObject:
    parts: list[JobPart]
    placements_xy: list[list[float]]
    print_params: PrintSettings = field(default_factory=dict)
    # Degrees about the fixed X, then Y, then Z axes through the mesh origin. Every part turns
    # together and rises by one amount, so the parts stay assembled and the lowest point keeps its height.
    rotation_deg: tuple[float, float, float] = (0.0, 0.0, 0.0)


def relative_path(value: str) -> str:
    if not value or Path(value).is_absolute() or ".." in Path(value).parts:
        raise ValueError(f"Expected a relative path without parent traversal: {value}")
    return value


def read_job(path: Path) -> PrintJob:
    """Load type/color material identities; numeric filament IDs belong to Studio.

    Profile paths are relative to Studio's profile root; mesh paths are relative
    to the supplied mesh root. Coordinates are mesh-origin translations. Top-level
    layer_ranges apply to every plate without its own layer_ranges.
    """
    if path.stat().st_size > 1024 * 1024:
        raise ValueError("Oversized print job")
    with path.open("rb") as stream:
        value = tomllib.load(stream)
    filaments = [Filament(**choice) for choice in value.pop("filaments")]
    references = [f.reference for f in filaments]
    if (
        not filaments
        or len(set(references)) != len(filaments)
        or any(not isinstance(f.extruder, int) or f.extruder < 1 for f in filaments)
    ):
        raise ValueError("Print jobs require unique type/color filaments and positive physical extruder numbers")
    for filament in filaments:
        relative_path(filament.profile)

    def params(settings: dict[str, object]) -> PrintSettings:
        parsed = read_settings(settings)
        for ref in parsed.values():
            if isinstance(ref, FilamentRef) and ref not in references:
                raise ValueError(f"Unknown support material: {ref}")
        return parsed

    def layer_ranges(bands: list[dict[str, object]]) -> list[LayerRange]:
        return [LayerRange(**{**band, "print_params": params(band.get("print_params", {}))}) for band in bands]

    job_ranges = layer_ranges(value.pop("layer_ranges", []))
    plates = []
    for row in value.pop("plates"):
        objects = []
        assembly = 0
        for raw in row.pop("objects"):
            group = JobObject(
                **{
                    **raw,
                    "parts": [
                        JobPart(**{**part, "filament": FilamentRef(**part["filament"])}) for part in raw["parts"]
                    ],
                    "rotation_deg": tuple(raw.get("rotation_deg", (0.0, 0.0, 0.0))),
                }
            )
            if not group.parts or not group.placements_xy:
                raise ValueError("Print objects require parts and placements")
            if len(group.rotation_deg) != 3 or any(
                not isinstance(v, int | float) or not math.isfinite(v) for v in group.rotation_deg
            ):
                raise ValueError(f"Invalid object rotation: {group.rotation_deg}")
            hosts = [part for part in group.parts if part.subtype == "normal_part"]
            for part in group.parts:
                if part.filament not in references:
                    raise ValueError(f"Unknown part material: {part.filament}")
                if part.subtype not in PART_SUBTYPES:
                    raise ValueError(f"Unknown part subtype: {part.subtype}")
                if (part.subtype != "normal_part" or part.print_params) and len(group.parts) == 1:
                    raise ValueError(f"Part settings and modifiers need a multi-part object: {part.path}")
                # Studio writes the object's extruder onto a modifier or blocker; a different filament would recolor.
                if part.subtype != "normal_part" and (not hosts or part.filament != hosts[0].filament):
                    raise ValueError(f"{part.subtype} {part.path} must share its host part's filament")
                if part.subtype == "support_blocker" and part.print_params:
                    raise ValueError(f"Support blocker {part.path} applies no settings")
            for xy in group.placements_xy:
                if len(xy) != 2 or any(not math.isfinite(v) for v in xy):
                    raise ValueError(f"Invalid XY placement: {xy}")
                if len(group.parts) > 1:
                    assembly += 1
                objects.extend(
                    PrintObject(
                        relative_path(part.path),
                        part.filament,
                        *xy,
                        assembly if len(group.parts) > 1 else 0,
                        params(group.print_params),
                        part.subtype,
                        params(part.print_params),
                        group.rotation_deg,
                    )
                    for part in group.parts
                )
        ranges = layer_ranges(row.pop("layer_ranges")) if "layer_ranges" in row else job_ranges
        filament_overrides = [
            FilamentOverride(**{**o, "filament": FilamentRef(**o["filament"])})
            for o in row.pop("filament_overrides", [])
        ]
        if any(o.filament not in references for o in filament_overrides):
            raise ValueError(f"Unknown plate filament override: {[o.filament for o in filament_overrides]}")
        profiles = (row.get("machine_profile"), row.get("process_profile"), *(o.profile for o in filament_overrides))
        for path in profiles:
            if path is not None:
                relative_path(path)
        plate = PrintPlate(
            **{
                **row,
                "objects": objects,
                "layer_ranges": ranges,
                "print_params": params(row.get("print_params", {})),
                "process_overrides": params(row.get("process_overrides", {})),
                "filament_overrides": filament_overrides,
                "purge": read_purge(row["purge"], references) if "purge" in row else None,
            }
        )
        if not plate.objects:
            raise ValueError("Empty print plate")
        if plate.prime_tower_xy is not None and (
            len(plate.prime_tower_xy) != 2 or any(not math.isfinite(v) for v in plate.prime_tower_xy)
        ):
            raise ValueError("Invalid prime tower coordinates")
        plates.append(plate)
    raw_overrides = value.pop("overrides", {})
    overrides = JobOverrides(**{**raw_overrides, "process": params(raw_overrides.get("process", {}))})
    purge = read_purge(value.pop("purge"), references)
    job = PrintJob(**value, filaments=filaments, plates=plates, overrides=overrides, purge=purge)
    if not plates or Path(job.filename).name != job.filename or Path(job.filename).suffix != ".3mf":
        raise ValueError("Print jobs require plates and a .3mf output filename")
    relative_path(job.machine_profile)
    relative_path(job.process_profile)
    return job


def read_purge(raw: dict[str, object], references: list[FilamentRef]) -> JobPurge:
    """Load a job's or plate's purge and check its dimensions before loading hardware profiles."""
    purge = JobPurge(
        **{
            **raw,
            "transitions": [
                PurgeTransition(
                    **{**t, "source": FilamentRef(**t["source"]), "destination": FilamentRef(**t["destination"])}
                )
                for t in raw.get("transitions", [])
            ],
        }
    )
    configure_flush_volumes(
        {"nozzle_diameter": [None] * len(purge.multipliers), "filament_colour": references},
        purge.native(references),
    )
    return purge


def resolve_job(job: PrintJob, stock: list[Stock]) -> tuple[PrintLayout, list[Stock]]:
    """Select available owned stock; colors and consumption use the same spools."""
    stocks = []
    for filament in job.filaments:
        matches = [
            s for s in stock if (s.brand, s.material, s.color) == (filament.brand, filament.type, filament.color)
        ]
        if not matches:
            raise ValueError(f"Required filament missing: {filament.brand} / {filament.reference}")
        stocks.append(max(matches, key=lambda s: s.remaining_g))
    return PrintLayout(
        [
            ResolvedFilament(f.type, f.color, s.color_hex, f.extruder)
            for f, s in zip(job.filaments, stocks, strict=True)
        ],
        job.plates,
    ), stocks


def read_layout(path: Path) -> PrintLayout:
    if path.stat().st_size > 1024 * 1024:
        raise ValueError("Oversized print layout")
    value = json.loads(path.read_text())
    return PrintLayout(
        [ResolvedFilament(**row) for row in value["filaments"]],
        [
            PrintPlate(
                **{
                    **row,
                    "print_params": read_settings(row["print_params"]),
                    "process_overrides": read_settings(row.get("process_overrides", {})),
                    "objects": [
                        PrintObject(
                            **{
                                **obj,
                                "filament": FilamentRef(**obj["filament"]),
                                "print_params": read_settings(obj["print_params"]),
                                "part_params": read_settings(obj["part_params"]),
                            }
                        )
                        for obj in row["objects"]
                    ],
                    "layer_ranges": [
                        LayerRange(**{**band, "print_params": read_settings(band["print_params"])})
                        for band in row["layer_ranges"]
                    ],
                    "filament_overrides": [
                        FilamentOverride(**{**o, "filament": FilamentRef(**o["filament"])})
                        for o in row.get("filament_overrides", [])
                    ],
                    "purge": read_purge(row["purge"], [ResolvedFilament(**f).reference for f in value["filaments"]])
                    if row.get("purge")
                    else None,
                }
            )
            for row in value["plates"]
        ],
    )


def printable_bounds(machine: dict[str, object], extruders: set[int]) -> tuple[float, ...]:
    """Common rectangle for the used extruders. Reject nonrectangular areas."""
    areas = machine.get("extruder_printable_area")
    polygons = (
        [areas[e - 1].split(",") for e in sorted(extruders)] if areas and extruders else [machine["printable_area"]]
    )
    bounds = []
    for polygon in polygons:
        points = {tuple(map(float, point.split("x"))) for point in polygon}
        xs, ys = {p[0] for p in points}, {p[1] for p in points}
        if len(xs) != 2 or len(ys) != 2 or len(points) != 4:
            raise ValueError("Print-job bounds checking requires rectangular printable areas")
        bounds.append((min(xs), max(xs), min(ys), max(ys)))
    return max(b[0] for b in bounds), min(b[1] for b in bounds), max(b[2] for b in bounds), min(b[3] for b in bounds)


def tower_coordinates(plates: list[PrintPlate]) -> tuple[list[str], list[str]]:
    return tuple(
        [str(plate.prime_tower_xy[axis]) if plate.prime_tower_xy else "0" for plate in plates] for axis in (0, 1)
    )


def plate_labels_config(path: Path, plates: list[PrintPlate]) -> bytes:
    """Write authored labels; Studio may omit them for single-part plates."""
    with zipfile.ZipFile(path) as archive:
        config = ET.fromstring(archive_metadata(archive, "Metadata/model_settings.config"))
    for planned, saved in zip(plates, config.findall("plate"), strict=True):
        label = saved.find("metadata[@key='plater_name']")
        if label is None:
            label = ET.SubElement(saved, "metadata", key="plater_name")
        label.set("value", planned.name)
    return ET.tostring(config, encoding="utf-8", xml_declaration=True)


def layer_ranges_config(path: Path, plates: list[PrintPlate], process: dict[str, object], job: PrintJob) -> ET.Element:
    """Map plate ranges to Studio's 1-based model indices, not 3MF resource IDs.

    process is the resolved process profile. A band's value fills every extruder and hotend
    variant of the profile's array setting: PrintObject.cpp apply_to_print_region_config copies a
    range's array by variant index (ConfigOptionVector::set_to_index), so a single value reaches
    only the first variant and the other extruder keeps the profile's speeds. Native height-range
    format: BambuStudio bbs_3mf.cpp, _add_layer_config_ranges_file_to_archive.
    """
    with zipfile.ZipFile(path) as archive:
        model = ET.fromstring(archive_metadata(archive, "3D/3dmodel.model"))
        config = ET.fromstring(archive_metadata(archive, "Metadata/model_settings.config"))
    indices = {
        item.attrib["objectid"]: str(index)
        for index, item in enumerate(model.findall(f"{{{CORE}}}build/{{{CORE}}}item"), 1)
    }
    result = ET.Element("objects")
    for plate, saved in zip(plates, config.findall("plate"), strict=True):
        if not plate.layer_ranges:
            continue
        job_height = job.native_overrides.process.get("layer_height", process["layer_height"])
        plate_height = str(plate.print_params.get("layer_height", job_height))
        for instance in saved.findall("model_instance"):
            obj = ET.SubElement(result, "object", id=indices[metadata(instance)["object_id"]])
            for segment in plate.layer_ranges:
                span = ET.SubElement(obj, "range", min_z=str(segment.min_z_mm), max_z=str(segment.max_z_mm))
                height = plate_height if segment.layer_height_mm is None else str(segment.layer_height_mm)
                options = {"layer_height": height} | native_settings(segment.print_params, job.references)
                for key, value in options.items():
                    variants = process.get(key)
                    ET.SubElement(span, "option", opt_key=key).text = (
                        ",".join([value] * len(variants)) if isinstance(variants, list) else value
                    )
    return result


def same_setting(actual: object, expected: object) -> bool:
    """Studio normalizes native numeric strings when saving, e.g. 0.20 -> 0.2."""
    if isinstance(actual, dict) and isinstance(expected, dict):
        return actual.keys() == expected.keys() and all(same_setting(actual[k], v) for k, v in expected.items())
    if isinstance(actual, list) and isinstance(expected, list):
        return len(actual) == len(expected) and all(same_setting(a, b) for a, b in zip(actual, expected, strict=True))
    if isinstance(actual, list) and isinstance(expected, str):
        # A scalar override fills every extruder and hotend variant of an array setting.
        return bool(actual) and all(same_setting(a, expected) for a in actual)
    if actual == expected:
        return True
    if isinstance(actual, str) and isinstance(expected, str):
        try:
            return float(actual) == float(expected)
        except ValueError:
            return False
    return False


def validate_project(
    path: Path,
    plates: list[PrintPlate],
    meshes: dict[str, MeshInfo],
    colors: list[str],
    filament_map: list[int],
    machine: dict[str, object],
    process: dict[str, object],
    filaments: list[dict[str, object]],
    job: PrintJob,
) -> None:
    """Reopen parts, assignments, plate membership and actual transformed mesh bounds."""
    expected_ranges = layer_ranges_config(path, plates, process, job)
    tower_x, tower_y = tower_coordinates(plates)
    with zipfile.ZipFile(path) as archive:
        if len(expected_ranges):
            saved_ranges = ET.fromstring(archive_metadata(archive, LAYER_RANGES_FILE))

            # Studio changes whitespace, float spelling and option order when saving.
            def ranges(tree: ET.Element) -> dict[str, list[dict[str, object]]]:
                return {
                    obj.attrib["id"]: [
                        {
                            "min_z": span.attrib["min_z"],
                            "max_z": span.attrib["max_z"],
                            "options": {option.attrib["opt_key"]: option.text for option in span.findall("option")},
                        }
                        for span in obj.findall("range")
                    ]
                    for obj in tree.findall("object")
                }

            if not same_setting(ranges(saved_ranges), ranges(expected_ranges)):
                raise ValueError("Project lost layer ranges")
        settings = json.loads(archive_metadata(archive, "Metadata/project_settings.config"))
        validate_flush_volumes(settings)
        expected = {
            "filament_colour": colors,
            "filament_map": [str(extruder) for extruder in filament_map],
            "printer_settings_id": machine["name"],
            "print_settings_id": process["name"],
            **{
                key: process[key]
                for key in (
                    "layer_height",
                    "initial_layer_print_height",
                    "wall_loops",
                    "sparse_infill_density",
                    "enable_support",
                    "support_type",
                    "support_filament",
                    "support_interface_filament",
                    "support_threshold_angle",
                    "support_on_build_plate_only",
                    "enable_prime_tower",
                )
            },
            **job.native_overrides.process,
            **job.overrides.printer,
            **{k: v for k, v in job.project.items() if k not in ("wipe_tower_x", "wipe_tower_y")},
        }
        changed = [k for k, v in expected.items() if not same_setting(settings.get(k), v)]
        if changed:
            raise ValueError(f"Unexpected printer configuration: {changed}")
        differences = settings["different_settings_to_system"]
        groups = [
            job.native_overrides.process,
            *(job.native_overrides.filaments or [{} for _ in colors]),
            job.overrides.printer,
        ]
        if len(differences) != len(groups) or any(
            not set(group).issubset(saved.split(";")) for group, saved in zip(groups, differences, strict=True)
        ):
            raise ValueError("GUI preset loading would discard intentional overrides")
        if any(settings.get(k) != value for k, value in machine.items() if k.endswith("gcode")):
            raise ValueError("Project lost inherited printer commands")
        filament_overrides = job.native_overrides.filaments or [{} for _ in filaments]
        expected_filaments = {
            key: [group.get(key, profile[key][0]) for profile, group in zip(filaments, filament_overrides, strict=True)]
            for key in ("filament_type", "filament_density", "filament_diameter")
        }
        for slot, group in enumerate(filament_overrides):
            if any(
                not same_setting(settings[key][entry], value)
                for key, value in group.items()
                for entry in filament_setting_indices(settings, key, slot)
            ):
                raise ValueError(f"Project lost filament overrides for {job.references[slot]}")
        if (
            settings["filament_settings_id"] != [profile["name"] for profile in filaments]
            or settings["filament_type"] != expected_filaments["filament_type"]
            or any(
                [float(value) for value in settings[key]] != [float(value) for value in expected_filaments[key]]
                for key in ("filament_density", "filament_diameter")
            )
        ):
            raise ValueError("Project lost selected filament profiles or material properties")
        config = ET.fromstring(archive_metadata(archive, "Metadata/model_settings.config"))
        saved_plates = config.findall("plate")
        if len(saved_plates) != len(plates):
            raise ValueError("Incorrect plate count")
        objects = {o.attrib["id"]: o for o in config.findall("object")}
        process_keys = (
            set(settings)
            | {key for p in plates for key in p.print_params}
            | {key for p in plates for o in p.objects for key in o.print_params | o.part_params}
        ) - {"extruder", "name"}
        root = ET.fromstring(archive_metadata(archive, "3D/3dmodel.model"))
        resources = {o.attrib["id"]: o for o in root.findall(f"{{{CORE}}}resources/{{{CORE}}}object")}
        items = {o.attrib["objectid"]: o for o in root.findall(f"{{{CORE}}}build/{{{CORE}}}item")}
        for number, (plate, saved) in enumerate(zip(plates, saved_plates, strict=True)):
            saved_metadata = metadata(saved)
            # Studio may reset the global mode when loading the printer; the
            # explicit plate mode and assignments must still preserve routing.
            if (
                saved_metadata.get("filament_map_mode") != "Manual"
                or [int(value) for value in saved_metadata.get("filament_maps", "").split()] != filament_map
            ):
                raise ValueError(f"Plate {number + 1} overrides intended nozzle routing")
            if plate.prime_tower_xy and (
                float(settings["wipe_tower_x"][number]) != float(tower_x[number])
                or float(settings["wipe_tower_y"][number]) != float(tower_y[number])
            ):
                raise ValueError(f"Plate {number + 1} lost its active tower placement")
            columns = math.ceil(math.sqrt(len(plates)))
            bed = printable_bounds(machine, set())
            offset = (number % columns * (bed[1] - bed[0]) * 1.2, -(number // columns) * (bed[3] - bed[2]) * 1.2, 0)
            object_ids = [metadata(instance)["object_id"] for instance in saved.findall("model_instance")]
            expected_count = sum(o.assembly == 0 for o in plate.objects) + len(
                {o.assembly for o in plate.objects if o.assembly}
            )
            # Studio resets single-part labels when saving a slice. Labels are
            # authored by plate_labels_config; here check printable membership.
            if len(object_ids) != expected_count:
                raise ValueError(f"Missing plate objects: plate {number + 1}, {object_ids}")
            actual_parts = []
            remaining = list(plate.objects)
            for object_id in object_ids:
                obj = objects[object_id]
                obj_meta = metadata(obj)
                # Reject redundant process overrides as well as missing exceptions.
                overrides = {key: value for key, value in obj_meta.items() if key in process_keys}
                expected_overrides = []
                translation = [float(v) for v in items[object_id].attrib["transform"].split()]
                if translation[:9] != [1, 0, 0, 0, 1, 0, 0, 0, 1]:
                    raise ValueError("Unexpected build rotation")
                components = resources[object_id].findall(f"{{{CORE}}}components/{{{CORE}}}component")
                for part, component in zip(obj.findall("part"), components, strict=True):
                    info = metadata(part)
                    source_name = info["source_file"]
                    observation = inspect_component(archive, component, items[object_id])
                    if observation.transform[:9] != [1, 0, 0, 0, 1, 0, 0, 0, 1]:
                        raise ValueError("Slicer changed part orientation")
                    actual_bounds = [v - offset[i // 2] for i, v in enumerate(observation.bounds_mm)]
                    matches = [
                        o
                        for o in remaining
                        if Path(o.path).name == source_name
                        and all(
                            math.isclose(actual, value + (o.x, o.y, 0)[i // 2], abs_tol=0.002)
                            for i, (actual, value) in enumerate(
                                zip(actual_bounds, meshes[o.path].bounds_mm, strict=True)
                            )
                        )
                    ]
                    if len(matches) != 1 or observation.triangles != meshes[matches[0].path].triangles:
                        raise ValueError(f"Slicer changed mesh or placement: {source_name}")
                    if part.get("subtype", "normal_part") != matches[0].subtype:
                        raise ValueError(f"Slicer changed part subtype: {source_name}")
                    # Reject redundant part overrides as well as lost part settings.
                    part_overrides = {key: value for key, value in info.items() if key in process_keys}
                    if not same_setting(part_overrides, native_settings(matches[0].part_params, job.references)):
                        raise ValueError(f"Unexpected part print overrides on {source_name}: {part_overrides}")
                    # A support blocker prints nothing; Studio saves it with or without an extruder.
                    if matches[0].subtype != "support_blocker":
                        actual_parts.append((matches[0].path, int(info.get("extruder", obj_meta.get("extruder", "0")))))
                    expected_overrides.append(
                        native_settings(plate.print_params | matches[0].print_params, job.references)
                    )
                    remaining.remove(matches[0])
                if not expected_overrides or any(
                    not same_setting(overrides, expected) for expected in expected_overrides
                ):
                    raise ValueError(f"Unexpected object print overrides: {overrides}")
            expected_parts = [
                (o.path, job.references.index(o.filament) + 1) for o in plate.objects if o.subtype != "support_blocker"
            ]
            if sorted(actual_parts) != sorted(expected_parts):
                raise ValueError("Incorrect per-part filament assignments")


def validate_slice(
    directory: Path,
    studio_version_value: str,
    stocks: list[Stock],
    plan: PrintLayout,
    materials: list[Material],
    machine: dict[str, object],
    process: dict[str, object],
) -> SliceReport:
    report, analyses = read_slice(
        directory,
        dict(enumerate(materials, 1)),
        studio_version_value,
    )
    if len(report["sliced_plates"]) != len(plan.plates):
        raise ValueError("Failed or incomplete slice")
    totals = [0.0] * len(stocks)
    plates = []
    for number, (plate, analysis, planned) in enumerate(
        zip(report["sliced_plates"], analyses, plan.plates, strict=True), 1
    ):
        masses = {int(f["id"]): float(f["total_used_g"]) for f in plate["filaments"]}
        with (directory / f"plate_{number}.gcode").open() as stream:
            routing = next(line for line in stream if line.startswith("; filament_map = "))
            nozzles = next((line for line in stream if line.startswith("; filament_nozzle_map = ")), None)
        if [int(value) for value in routing.split("=", 1)[1].split(",")] != plan.filament_map:
            raise ValueError(f"Slice changed intended nozzle routing on plate {number}")
        nozzle_map = [int(value) for value in nozzles.split("=", 1)[1].split(",")] if nozzles else None
        effective = process | native_settings(planned.print_params, plan.references)

        model_slots_expected = {plan.references.index(obj.filament) + 1 for obj in planned.objects}
        interface_slots = {
            int((effective | native_settings(obj.print_params, plan.references))["support_interface_filament"])
            for obj in planned.objects
        }
        body_slots_expected = {
            int((effective | native_settings(obj.print_params, plan.references))["support_filament"])
            for obj in planned.objects
        }
        used_slots = {slot for slot, mass in masses.items() if mass > 0}
        allowed = model_slots_expected | interface_slots | body_slots_expected
        if 0 in allowed:
            allowed.update(model_slots_expected)
        if not model_slots_expected.issubset(used_slots) or not used_slots.issubset(allowed):
            raise ValueError(f"Incorrect material usage on plate {number}: {masses}")
        actual_interfaces = {
            slot for slot, length in analysis.feature_lengths_mm.get("Support interface", {}).items() if length > 0
        }
        if planned.separate_interface_hotends and actual_interfaces:
            if not nozzle_map:
                raise ValueError("Separate interface hotends require a slicer nozzle map")
            for support in actual_interfaces:
                if any(
                    (plan.filament_map[support - 1], nozzle_map[support - 1])
                    == (plan.filament_map[model - 1], nozzle_map[model - 1])
                    for model in model_slots_expected
                ):
                    raise ValueError(f"Support interface shares a model hotend on plate {number}")
        for slot, mass in masses.items():
            totals[slot - 1] += mass
        features = set(analysis.feature_bounds_xy_mm)
        layer_heights = analysis.layer_heights_mm
        feature_bounds = analysis.feature_bounds_xy_mm
        if ("Prime tower" in features) != (len(used_slots) > 1 and effective["enable_prime_tower"] == "1") or float(
            effective["layer_height"]
        ) not in layer_heights:
            raise ValueError(f"Unexpected toolpaths or layer heights on plate {number}: {features}, {layer_heights}")
        area = printable_bounds(machine, {plan.filament_map[slot - 1] for slot in used_slots})
        for feature_name, limits in feature_bounds.items():
            if limits[0] < area[0] or limits[1] > area[1] or limits[2] < area[2] or limits[3] > area[3]:
                raise ValueError(f"{feature_name} extrusion outside common nozzle area: {limits}")
        analysis.footprints.validate(planned.minimum_clearance_mm)
        analysis.footprints.render(directory / f"plate_{number}_footprints.webp")
        summary = PlateReport(
            name=planned.name,
            filaments=[
                FilamentUsage(**asdict(plan.references[int(f["id"]) - 1]), total_used_g=f["total_used_g"])
                for f in plate["filaments"]
            ],
            support_mass_g=analysis.feature_mass_g.get("Support", 0),
            support_interface_mass_g=analysis.feature_mass_g.get("Support interface", 0),
            supported_layers=len(analysis.supported_layers),
            prime_tower_mass_g=analysis.feature_mass_g.get("Prime tower", 0),
            layer_heights_mm=sorted(layer_heights),
            extrusion_bounds_xy_mm=feature_bounds,
            minimum_clearance_checked_mm=planned.minimum_clearance_mm,
        )
        plates.append(summary)
        # A modifier's own settings override a band's inside it.
        modified = {key for o in planned.objects if o.subtype == "modifier_part" for key in o.part_params}
        limits = [
            {
                feature: float(segment.print_params[key])
                for feature, key in FEATURE_SPEEDS.items()
                if key in segment.print_params and key not in modified
            }
            for segment in planned.layer_ranges
        ]
        # Studio fixes the first layer's height and speeds. A layer crossing a band's edge takes either
        # side's settings; outside the bands, the process and object settings apply. Cooling and
        # volumetric limits only slow a feature, so a band's speed bounds it.
        for (bottom, top), speeds in list(analysis.layer_feature_speeds_mm_s.items())[1:]:
            for segment, limit in zip(planned.layer_ranges, limits, strict=True):
                if not segment.min_z_mm - 0.001 <= bottom < top <= segment.max_z_mm + 0.001:
                    continue
                if segment.layer_height_mm is not None and not math.isclose(
                    top - bottom, segment.layer_height_mm, abs_tol=0.001
                ):
                    raise ValueError(f"Incorrect layer height at Z={top}: {top - bottom}")
                if fast := {f: v for f, v in speeds.items() if f in limit and v > limit[f] + 0.01}:
                    raise ValueError(f"Layer at Z={top} on plate {number} exceeds its band's speeds: {fast}")
        model_slots = {
            slot
            for feature, lengths in analysis.feature_lengths_mm.items()
            if feature not in ("Support", "Support interface", "Prime tower", "Skirt", "Brim")
            for slot, length in lengths.items()
            if length > 0
        }
        for feature, expected in (("Support interface", interface_slots), ("Support", body_slots_expected)):
            actual = {slot for slot, length in analysis.feature_lengths_mm.get(feature, {}).items() if length > 0}
            allowed_support = (expected - {0}) | (model_slots_expected if 0 in expected else set())
            if not actual.issubset(allowed_support):
                raise ValueError(f"Wrong {feature} material on plate {number}: {actual}")
        if model_slots != model_slots_expected:
            raise ValueError(f"Missing intended model colors on plate {number}: {model_slots}")
    consumption = {}
    for total, spool in zip(totals, stocks, strict=True):
        consumption[spool.id] = consumption.get(spool.id, 0) + total
    if any(consumption[spool.id] > spool.remaining_g for spool in stocks):
        raise ValueError("Insufficient filament stock")
    return SliceReport(
        plates,
        [FilamentUsage(**asdict(ref), total_used_g=total) for ref, total in zip(plan.references, totals, strict=True)],
    )


def build_job(
    job: PrintJob,
    mesh_root: Path,
    directory: Path,
    validation: Path,
    studio: Path,
    profiles: Path,
    environment: dict[str, str],
    *,
    stock: list[Stock],
) -> SliceReport:
    job = job.with_plate_printer()
    plan, stocks = resolve_job(job, stock)
    validation.mkdir(parents=True)
    directory.mkdir(parents=True, exist_ok=True)
    log = validation / "studio.log"
    plates = plan.plates
    colors = plan.filament_colors
    machine = resolve_profile(profiles / job.machine_profile)
    process = resolve_profile(profiles / job.process_profile)
    filaments = [resolve_profile(profiles / f.profile) for f in job.filaments]
    materials = [
        Material(
            float(group.get("filament_density", profile["filament_density"][0])),
            float(group.get("filament_diameter", profile["filament_diameter"][0])),
        )
        for profile, group in zip(filaments, job.native_overrides.filaments or [{} for _ in filaments], strict=True)
    ]
    studio_version_value = studio_version(studio)
    if any(any(obj.rotation_deg) for plate in plates for obj in plate.objects):
        # Studio keeps an identity build orientation here, so a turned object's meshes turn instead.
        groups = {
            (number, obj.assembly or obj.path): [
                o for o in plate.objects if (o.assembly or o.path) == (obj.assembly or obj.path)
            ]
            for number, plate in enumerate(plates)
            for obj in plate.objects
        }
        turns: dict[str, tuple[tuple[float, float, float], float]] = {}
        unturned = rotation_matrix((0.0, 0.0, 0.0))
        for group in groups.values():
            degrees = group[0].rotation_deg
            matrix = rotation_matrix(degrees)
            lift = min(rotated_min_z(mesh_root / o.path, unturned) for o in group) - min(
                rotated_min_z(mesh_root / o.path, matrix) for o in group
            )
            for obj in group:
                if turns.setdefault(obj.path, (degrees, lift)) != (degrees, lift):
                    raise ValueError(f"A mesh placed more than once needs one rotation: {obj.path}")
        staged = validation / "meshes"
        for path, (degrees, lift) in turns.items():
            rotate_stl(mesh_root / path, staged / path, rotation_matrix(degrees), lift)
        mesh_root = staged
    print_meshes = {
        obj.path: validate_stl(mesh_root / obj.path, require_one_shell=False)
        for plate in plates
        for obj in plate.objects
    }
    machine_path, process_path = [validation / f"{n}.json" for n in ("machine", "process")]
    filament_paths = [validation / f"filament_{slot}.json" for slot in range(1, len(stocks) + 1)]
    for path, settings in zip(
        [machine_path, process_path, *filament_paths], [machine, process, *filaments], strict=True
    ):
        path.write_text(json.dumps(settings))
    assemble = validation / "assemble.json"
    assemble.write_text(
        json.dumps(
            {
                "plates": [
                    {
                        "plate_name": p.name,
                        "need_arrange": False,
                        "objects": [o.bambu(mesh_root, p.print_params, job.references) for o in p.objects],
                        # Touching color parts inherit overrides from their assembled object.
                        "assembled_params": [
                            {
                                "assemble_index": index,
                                "print_params": native_settings(
                                    p.print_params | next(o.print_params for o in p.objects if o.assembly == index),
                                    job.references,
                                ),
                            }
                            for index in sorted({o.assembly for o in p.objects if o.assembly})
                        ],
                    }
                    for p in plates
                ]
            }
        )
    )
    raw = validation / "raw.3mf"
    run(
        studio_command(
            studio,
            "--load-assemble-list",
            str(assemble),
            "--export-3mf",
            str(raw),
            "--load-settings",
            f"{machine_path};{process_path}",
            "--load-filaments",
            ";".join(str(path) for path in filament_paths),
        ),
        log,
        validation,
        environment,
    )
    replacements = {"Metadata/model_settings.config": plate_labels_config(raw, plates)}
    if any(plate.layer_ranges for plate in plates):
        replacements[LAYER_RANGES_FILE] = ET.tostring(
            layer_ranges_config(raw, plates, process, job),
            encoding="utf-8",
            xml_declaration=True,
        )
    package_project(raw, directory / job.filename, job.patch(plan), replacements)
    validate_project(
        directory / job.filename, plates, print_meshes, colors, plan.filament_map, machine, process, filaments, job
    )
    sliced = validation / "slice"
    sliced.mkdir()
    print(f"Reopening and slicing all {len(plates)} print plates", flush=True)
    run(
        studio_command(
            studio,
            "--slice",
            "0",
            "--export-3mf",
            SLICED_PROJECT,
            "--outputdir",
            str(sliced),
            str(directory / job.filename),
        ),
        log,
        directory,
        environment,
    )
    validate_project(
        sliced / SLICED_PROJECT,
        plates,
        print_meshes,
        colors,
        plan.filament_map,
        machine,
        process,
        filaments,
        job,
    )
    result = validate_slice(
        sliced,
        studio_version_value,
        stocks,
        plan,
        materials,
        machine | job.overrides.printer,
        process | job.native_overrides.process,
    )
    plan.write(directory / "print_layout.json")
    (directory / "slice_report.json").write_text(dumps_report(asdict(result)))
    return result


def describe_usage(report: SliceReport) -> str:
    return "Estimated filament use: " + "; ".join(
        f"{entry.type} / {entry.color}: {entry.total_used_g:.1f} g" for entry in report.filament_usage
    )
