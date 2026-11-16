"""Dynamic read-only adapter to the static route cache's lookup semantics."""

from functools import lru_cache
from pathlib import Path

from task_module.task_types.route_planning.route_cache import RouteCache


class FrozenRouteCache(RouteCache):
    def _load(self):
        import json
        from shared.io import read_json
        rows = {}
        self.raw_rows = read_json(self.cache_path).get("cache", [])
        for entry in self.raw_rows:
            self._merge_loaded_entry(rows, entry)
        if self.pending_path.is_file():
            # Frozen assets are not concurrently authored here. No writer lock
            # file, recovery write or normalization save is created on reads.
            for line in self.pending_path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    entry = json.loads(line)
                    self.raw_rows.append(entry)
                    self._merge_loaded_entry(rows, entry)
        return rows

    # RouteCache.get also journals coordinate aliases. Dynamic may reuse that
    # lookup, but aliases live in this in-memory index only, never in the world.
    def _append_pending(self, *args, **kwargs):
        pass

    def _append_cost_event(self, *args, **kwargs):
        pass

    def save(self, *args, **kwargs):
        raise RuntimeError("dynamic_frozen_cache_is_read_only")

    put = save
    get_or_compute = save


@lru_cache(maxsize=4)
def _cache(path, stamp, size, pending_stamp):
    file = Path(path)
    # Initialize at the exact registered path (also handles nonstandard test
    # locations), without relying on ambient static-generation environment.
    cache = FrozenRouteCache.__new__(FrozenRouteCache)
    cache.city_id = file.parent.parent.name
    cache.cache_path = file
    cache.cache_dir = file.parent
    cache.pending_path = file.with_name("route_cache.pending.jsonl")
    cache._cache = cache._load()
    cache._route_id_index = {}
    cache._coordinate_index = {}
    cache._rebuild_indexes()
    cache.stats = {"coordinate_reuse_materialized": 0}
    return cache


def route_cache_at(path):
    file = Path(path).resolve(strict=True)
    stat = file.stat()
    pending = file.with_name("route_cache.pending.jsonl")
    return _cache(str(file), stat.st_mtime_ns, stat.st_size,
                  pending.stat().st_mtime_ns if pending.is_file() else None)


def region_actor(character):
    """Expose the native static route endpoint to the legacy solver adapter."""
    from copy import deepcopy
    from task_module.task_types.region_aware.generator import _character_route_endpoint
    result = deepcopy(character)
    location = _character_route_endpoint(character)['location']
    if location.get('lat') is not None and location.get('lng') is not None:
        result['location'] = location
    return result


def region_commutes(cache, character, places):
    """Same forward edges, modes and minute projection as RegionSampler.

    Only cache access differs: reuse the static alias/coordinate resolver,
    rather than interpreting absence of an embedded route as missing facts.
    """
    from task_module.task_types.region_aware.generator import (
        _character_route_endpoint, _stage3_route_modes_for,
    )
    from copy import deepcopy
    origin = _character_route_endpoint(character)
    data, records = {}, []
    for place in places:
        if not origin.get("place_id") or not place.get("place_id"):
            continue
        entry = data.setdefault(f"{origin['place_id']}->{place['place_id']}", {})
        for mode in _stage3_route_modes_for(character, place):
            row = cache.get(origin, place, mode) or {}
            route = row.get("route") or {}
            if row:
                records.append(deepcopy(row))
            if route.get("distance_m", 0) > 0 and route.get("available") is not False:
                entry[mode] = {"duration_min": max(1, route.get("duration_s", 0) // 60),
                               "distance_m": route["distance_m"], "route_id": row.get("route_id", "")}
    return data, records
