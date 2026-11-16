"""Private, in-memory route coloring from frozen geometry, never an overlap proof."""

from __future__ import annotations

from io import BytesIO
import math
from typing import Any

from PIL import Image, ImageDraw

from task_module.task_types.safety_planning.map_scene import build_scene


def render_route_history_coloring(
    route_records: list[dict[str, Any]], protections: list[dict[str, Any]],
    *, facts: dict[str, Any] | None = None,
) -> tuple[bytes, list[dict[str, str]]]:
    """Render the same source-backed routes and local protection shapes sent as text."""
    from .identity_dependencies import spatial_records
    protections = spatial_records(protections)
    facts = facts or {}
    if facts.get("constraints") and facts.get("core_places"):
        from .transition_builder import _route_candidates
        constraints = dict(facts["constraints"])
        constraints.pop("time_budget_min", None)
        ids = {route_id for row in _route_candidates(facts, effective_constraints=constraints)
               for route_id in row.get("route_ids") or []}
        route_records = [row for row in route_records if row.get("route_id") in ids]
    places = [row for row in facts.get("core_places") or []
              if isinstance(row, dict) and row.get("location")]
    scene = {
        "protection_contract": "safety_occupancy.v6",
        "places": [{**row, "source_ref": f"frozen_place:{row.get('place_id')}",
                    "name": str(row.get("place_id") or index)} for index, row in enumerate(places)],
        "route_evidence": [
            {"candidate_ref": str(row.get("route_id") or index),
             "source_ref": f"frozen_route:{row.get('route_id') or index}",
             "mode": row.get("mode"), "route": row.get("route") or {},
             "steps": [{"source_ref": f"frozen_route:{row.get('route_id')}/steps/{step_index}",
                        "facts": step}
                       for step_index, step in enumerate((row.get("route") or {}).get("steps") or [])]}
            for index, row in enumerate(route_records) if isinstance(row, dict)
        ],
        "prior_spacetime_records": [
            {"record_ref": str(row.get("owner_task_id") or "prior"),
             "scopes": [{"geometry": row["geometry"]}]}
            for row in protections
        ],
    }
    objects, missing = build_scene(scene)
    colored = [row for row in objects if row["kind"] == "coloring"]
    if len(colored) != len(protections):
        raise ValueError("private coloring omits a protected geometry")
    paths = [path for row in objects for path in row.get("paths", []) if path]
    points = [point for path in paths for point in path]
    if not points:
        raise ValueError("private coloring has no frozen geometry")
    west, east = min(p[0] for p in points), max(p[0] for p in points)
    south, north = min(p[1] for p in points), max(p[1] for p in points)
    if not all(math.isfinite(value) for value in (west, east, south, north)):
        raise ValueError("private coloring has non-finite coordinates")
    width, height, margin = 900, 570, 50
    cosine = max(0.01, math.cos(math.radians((south + north) / 2)))
    x_span = max((east - west) * cosine, 0.00001)
    y_span = max(north - south, 0.00001)
    scale = min((width - 2 * margin) / x_span, (height - 2 * margin) / y_span)

    def pixel(point: tuple[float, float]) -> tuple[float, float]:
        return (width / 2 + (point[0] - (west + east) / 2) * cosine * scale,
                height / 2 - (point[1] - (south + north) / 2) * scale)

    image = Image.new("RGB", (width, height), "#fafafa")
    draw = ImageDraw.Draw(image)
    draw.text((16, 12), "Frozen routes and prior protection coloring (private, north up)", fill="#222222")
    for row in objects:
        if row["kind"] not in {"route", "step", "place"}:
            continue
        for path in row["paths"]:
            pixels = [pixel(point) for point in path]
            if len(pixels) > 1:
                draw.line(pixels, fill="#adb4bd" if row["kind"] == "route" else "#317cb0", width=3)
            else:
                x, y = pixels[0]
                draw.ellipse((x - 4, y - 4, x + 4, y + 4), fill="#317cb0")
            x, y = pixels[0]
            draw.text((x + 4, y - 12), row["label"], fill="#235478")
    for row in colored:
        for path in row["paths"]:
            pixels = [pixel(point) for point in path]
            if len(pixels) == 1:
                x, y = pixels[0]
                draw.ellipse((x - 5, y - 5, x + 5, y + 5), fill="#80509d")
            elif len(pixels) > 1:
                draw.line(pixels, fill="#80509d", width=7)
        centroid = next((pixel(path[0]) for path in row["paths"] if path), None)
        if centroid:
            draw.text((centroid[0] + 5, centroid[1] + 5), row["label"], fill="#402451")
    if missing:
        draw.text((16, height - 20), "Some route context lacks drawable geometry; source text remains authoritative.",
                  fill="#555555")
    output = BytesIO()
    image.save(output, format="PNG")
    legend = [{"label": row["label"]} if row["kind"] == "coloring" else
              {"label": row["label"], "source_ref": str(row.get("source_ref") or "")}
              for row in objects]
    return output.getvalue(), legend
