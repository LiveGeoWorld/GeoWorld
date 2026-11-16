"""Construction-only access to the existing shared route acquisition service.

No RNG, provider retry, pricing, or route identity policy is implemented here.
Evaluation and inventory keep using the read-only asset adapter.
"""

from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from pathlib import Path

from task_module.task_types.route_planning.route_cache import RouteCache

_active = ContextVar("dynamic_route_authoring", default=None)


class RouteAcquisitionError(RuntimeError):
    """Infrastructure/data acquisition failure, not an infeasible target."""


class RouteAuthoring:
    def __init__(self, generator):
        self.generator = generator
        self.caches = {}
        self.client = None
        self.queries = []
        self.audit_sink = None

    def cache_at(self, path):
        path = Path(path).resolve()
        if path not in self.caches:
            cache = RouteCache(path.parent.parent.name,
                               output_root=str(path.parent.parent.parent),
                               cache_namespace=path.parent.name)
            if cache.cache_path.resolve() != path:
                raise RouteAcquisitionError("dynamic_route_cache_binding_mismatch")
            self.caches[path] = cache
        return self.caches[path]

    def lookup(self, cache, origin, destination, mode):
        # Lazily create the client only for a true miss; cache-only jobs need
        # neither credentials nor a network client.
        before = cache.stats_snapshot()
        query = {"origin_place_id": origin["place_id"], "dest_place_id": destination["place_id"],
                 "mode": mode, "seed_lineage": deepcopy(getattr(self.generator, "_active_seed_lineage", None))}
        try:
            if self.client is None and not cache.get(origin, destination, mode):
                from shared.config_loader import PipelineConfig
                from shared.maps_client import GoogleMapsClient
                self.client = GoogleMapsClient(PipelineConfig(self.generator.config_yaml))
            row = cache.get_or_compute(origin, destination, mode, self.client)
            if row.get("api_error"):
                raise RouteAcquisitionError("dynamic_route_acquisition_failed")
            query.update(status="unavailable" if row.get("route", {}).get("available") is False else "available",
                         route_id=row.get("route_id"))
            return deepcopy(row)
        except Exception as exc:
            query.update(status="error", error_type=type(exc).__name__, reason=str(exc))
            raise
        finally:
            after = cache.stats_snapshot()
            query["route_cost_delta"] = {
                key: value - before.get(key, 0) for key, value in after.items()
                if isinstance(value, (int, float)) and isinstance(before.get(key, 0), (int, float))}
            self.queries.append(query)
            if self.audit_sink:
                self.audit_sink(self.queries)

    def persist(self):
        if not self.caches:
            return
        for cache in self.caches.values():
            cache.save()
        binding = getattr(self.generator, "_task_world_binding", None)
        if binding:
            from world_module.registry import refresh_city_route_cache_asset, write_task_world_provenance
            refresh_city_route_cache_asset(binding["world_id"], binding["city_id"])
            provenance = write_task_world_provenance(
                binding["world_id"], binding["city_id"], binding["batch_dir"],
                task_type=binding["task_type"], mode=binding["mode"], task_folders=[])
            binding["generation_context"] = provenance["generation_contexts"][-1]

    def supplement_selected(self, source, target):
        """Reuse static commute projection, only for the already selected POI."""
        kind = source.get("task_type")
        if kind not in {"multi_entity", "safety_planning", "region_aware"}:
            return
        from world_module.registry import resolve_world_route_cache
        from .route_projection import source_places
        from .source_route_effects import frozen_routes
        parts = str(source.get("world_binding") or "").split("/")
        if len(parts) != 3:
            raise RouteAcquisitionError("dynamic_route_effect_world_binding_missing")
        path = resolve_world_route_cache(parts[0], parts[1], parts[2].removeprefix("v"))
        if not path:
            raise RouteAcquisitionError("dynamic_route_effect_cache_missing")
        cache = self.cache_at(path)
        identity = target["target_selection"]["selected_p1_identity"]
        ids = identity.get("place_ids") or [identity.get("place_id")]
        gt = source["gt"]
        places = source_places(source)
        selected = [places[value] for value in ids if value in places]
        if len(selected) != len(ids):
            raise RouteAcquisitionError("dynamic_selected_route_endpoint_missing")
        rows = frozen_routes(source)
        author = self
        class Adapter:
            def get_or_compute(self, origin, destination, mode, client):
                row = author.lookup(cache, origin, destination, mode)
                rows.append(row)
                return row
            def get(self, origin, destination, mode):
                return self.get_or_compute(origin, destination, mode, None)
            def stats_snapshot(self):
                return cache.stats_snapshot()
        from types import SimpleNamespace
        from task_module.task_types.route_planning.sampler import RouteSampler
        sampler = SimpleNamespace(route_cache=Adapter(), route_sampler=RouteSampler)
        if kind == "multi_entity":
            from task_module.task_types.multi_entity.sampler import MultiEntitySampler
            data, queries = MultiEntitySampler.precheck_commutes(
                sampler, gt["participants"], selected, maps_client=True)
        elif kind == "safety_planning" and "safety_choice" in gt:
            from .frozen_assets import region_commutes
            data, _ = region_commutes(Adapter(), gt["safety_choice"]["character"], selected)
            queries = []
        elif kind == "safety_planning":
            from task_module.task_types.safety_planning.sampler import SafetySampler
            data, queries = SafetySampler.precheck_commutes(
                sampler, gt["character"], selected[0], selected[1:], [], maps_client=True)
        else:
            from .frozen_assets import region_commutes
            data, _ = region_commutes(Adapter(), gt["character"], selected)
            queries = []
        storage = gt["dynamic_source_graph"] if kind == "region_aware" else gt
        # Existing frozen projections are authoritative; add missing facts only.
        for key, modes in data.items():
            entry = storage.setdefault("route_data", {}).setdefault(key, {})
            for mode, value in modes.items():
                entry.setdefault(mode, value)
        unique = {row["route_id"]: row for row in rows if row.get("route_id")}
        if kind == "region_aware":
            storage["route_records"] = list(unique.values())
        else:
            gt["dynamic_route_graph"] = {"route_records": list(unique.values())}
        source.setdefault("dynamic_route_queries", []).extend(queries)


@contextmanager
def acquisition_scope(authoring):
    token = _active.set(authoring)
    try:
        yield
    finally:
        _active.reset(token)


def current_authoring():
    return _active.get()
