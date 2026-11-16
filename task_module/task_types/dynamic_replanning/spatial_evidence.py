"""Read-only reuse of Safety's frozen area evidence and geometry validation."""

from copy import deepcopy
from shapely.geometry import mapping

from task_module.task_types.safety_planning.geographic_evidence import geographic_evidence
from task_module.task_types.safety_planning.occupancy import scope_geometry


def frozen_area_evidence(world, world_binding):
    return {"world_binding": world_binding,
            "places": [{"source_ref": f"world#/places/{index}", "place_id": place.get("place_id"),
                        "name": place.get("name"), "location": deepcopy(place.get("location")),
                        "facts": deepcopy(place)} for index, place in enumerate(world.get("places") or [])],
            "districts": geographic_evidence({"districts": world.get("districts") or []}, [])["districts"]}


def district_footprint(source, district_id):
    evidence = source.get("dynamic_spatial_evidence") or {}
    if not source.get("world_binding") or evidence.get("world_binding") != source["world_binding"]:
        raise ValueError("dynamic_area_world_binding_unresolved")
    matches = [row for row in evidence.get("districts") or [] if row.get("district_id") == district_id]
    if len(matches) != 1:
        raise ValueError("dynamic_area_source_not_unique")
    row = matches[0]
    ref = row.get("source_ref")
    if not ref:
        raise ValueError("dynamic_area_source_reference_missing")
    # Reuse the exact Safety rule: a representative district point is NOT
    # an area boundary. Do not invent a polygon, radius or exposure membership.
    shape = scope_geometry({"geometry": deepcopy(row.get("geometry")), "source_refs": [ref]}, {})
    if shape.geom_type not in {"Polygon", "MultiPolygon"}:
        raise ValueError("dynamic_area_requires_frozen_boundary")
    return {"geometry": mapping(shape), "source_refs": [ref]}
