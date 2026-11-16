"""Load static tasks as provenance-preserving dynamic replanning pretasks."""

from __future__ import annotations

import hashlib
import random
from copy import deepcopy
from pathlib import Path
from typing import Any

from shared.io import read_json
from task_module._shared.benchmark_layout import latest_batch
from .frozen_assets import route_cache_at, region_commutes
from task_module.task_types.itinerary.sampler import ItinerarySampler
from task_module.task_types.itinerary.generator import _resolve_itinerary_routing_place_ids
from world_module.registry import PIPELINE_ROOT, WORLD_ROOT, resolve_world_route_cache
from task_module.task_types.region_aware.stage3_candidate_builder import Stage3CandidateBuilder
from .source_identity import identity, derived_sources


# All planning task families may supply an initial, frozen episode state.  The
# Dynamic layer preserves those static constraints and introduces a later delta;
# it must not relabel initial Safety/Region facts as events.
SOURCE_TYPES = ["route_planning", "multi_entity", "itinerary", "safety_planning", "region_aware"]
BENCHMARK_ROOT = Path("outputs/benchmarks")
ADMISSION_MODES = {"all_validated_static", "audit_approved_only", "audit_preferred"}


class SourceLoader:
    """Select city-local static tasks under an explicit pretask admission policy."""

    def __init__(self, city_id: str, admission_mode: str = "all_validated_static",
                 require_time_context: bool = False, rng: random.Random | None = None,
                 benchmark_root: str | Path = BENCHMARK_ROOT, world_id: str = "",
                 city_version: int = 0, private_world: dict[str, Any] | None = None,
                 private_characters: dict[str, Any] | None = None,
                 inventory_only: bool = False, output_batch: str | Path | None = None):
        if admission_mode not in ADMISSION_MODES:
            raise ValueError(f"Unknown pretask admission mode: {admission_mode}")
        self.city_id = city_id
        self.admission_mode = admission_mode
        self.require_time_context = require_time_context
        self.rng = rng or random.Random()
        self.benchmark_root = Path(benchmark_root)
        self.world_id = str(world_id or "")
        self.city_version = int(city_version or 0)
        self.private_world = private_world or {}
        self.private_characters = private_characters or {}
        self.inventory_only = inventory_only
        self.derived = derived_sources(output_batch, self.world_id, self.city_id)
        self.source_batches: dict[str, str] = {}
        self._cache: dict[str, list[dict[str, Any]]] = {}
        self._sampled_source_keys: set[tuple[str, ...]] = set()
        # The route cache is a world-level immutable asset.  Keep one loaded
        # copy for this loader rather than re-reading it for every static
        # source task.
        self._route_cache_error: str = ""
        self._itinerary_route_cache = None
        self._region_builder = None
        self._region_retrievals = {}
        self._itinerary_universe = None
        self._spatial_evidence = None

    def _scan_type(self, task_type: str) -> list[dict[str, Any]]:
        if task_type in self._cache:
            return self._cache[task_type]

        tasks: list[dict[str, Any]] = []
        if not self.world_id:
            self._cache[task_type] = tasks
            return tasks
        batch_dir = latest_batch(self.benchmark_root, task_type, self.world_id, self.city_id)
        self.source_batches[task_type] = batch_dir.name if batch_dir else ''
        if not batch_dir:
            self._cache[task_type] = tasks
            return tasks

        review_path = batch_dir / "review_status.json"
        reviews = read_json(review_path) if review_path.exists() else {}
        tasks_dir = batch_dir / "tasks"
        if not tasks_dir.exists():
            self._cache[task_type] = tasks
            return tasks

        sandbox_name = "route_sandbox.json" if task_type == "route_planning" else "task_sandbox.json"
        for folder in tasks_dir.iterdir():
            if not folder.is_dir():
                continue
            task_path = folder / "task.json"
            sandbox_path = folder / sandbox_name
            if not task_path.exists() or not sandbox_path.exists():
                continue
            task = read_json(task_path)
            sandbox = read_json(sandbox_path)
            world_slice_path = folder / "world_slice.json"
            world_slice = read_json(world_slice_path) if world_slice_path.exists() else {}
            snapshot_path = folder / "static_app_state.json"
            static_app_state = read_json(snapshot_path) if snapshot_path.exists() else {}
            review = reviews.get(folder.name, {}) if isinstance(reviews, dict) else {}
            automated_valid = self._automated_valid(task_type, task, sandbox, folder)
            time_context = task.get("time_context", sandbox.get("time_context", {}))
            has_time_context = isinstance(time_context, dict) and bool(
                time_context.get("instruction_time") or time_context.get("episode_start"))
            source_row = {
                "identity": identity(self.world_id, self.city_id, self.city_version, task_type, batch_dir.name, task.get('task_id', '')),
                "folder": str(folder),
                "task_type": task_type,
                "task_id": task.get("task_id", ""),
                "city_id": task.get("city_id", ""),
                "user_prompt": task.get("user_prompt", ""),
                "gt": sandbox,
                "summary": task.get("summary", {}),
                "world_slice": world_slice,
                "static_app_state": _dynamic_static_snapshot(
                    static_app_state if isinstance(static_app_state, dict) else {}, sandbox,
                ),
                # The original task sandbox is the only permitted solver
                # source. Dynamic adapters re-run that task type's solver on
                # a cloned post-event state; they never infer replacements
                # from a precomputed plan catalog.
                "time_context": time_context if isinstance(time_context, dict) else {},
                "automated_valid": automated_valid,
                "audit_status": review.get("status", "unreviewed"),
                "audit_record_version": review.get("version", ""),
                "has_time_context": has_time_context,
                # The Dynamic proof adapter must bind to exact static source
                # artifacts, not merely a folder name or a later "latest" batch.
                "task_json_sha256": hashlib.sha256(task_path.read_bytes()).hexdigest(),
                "sandbox_sha256": hashlib.sha256(sandbox_path.read_bytes()).hexdigest(),
                "world_binding": f"{self.world_id}/{self.city_id}/v{self.city_version}",
                "city_version": self.city_version,
            }
            if task_type == "region_aware":
                # Stage-1 extraction logs are optional diagnostic evidence;
                # they are never manufactured or treated as formal GT.
                candidate_root = self.benchmark_root.parent / "worlds" / self.world_id / "artifacts" / "cultural" / self.city_id
                source_row["region_source_root"] = str(candidate_root)
            tasks.append(source_row)

        self._cache[task_type] = tasks
        return tasks

    def prepare(self, source):
        """Prepare only a sampled source; leave inventory and static data intact."""
        from .writer_constraints import attach_selected_c
        result = attach_selected_c(deepcopy(source))
        kind = result.get("task_type")
        if kind == 'safety_planning' and 'safety_choice' in result.get('gt', {}) and self.private_world.get('places'):
            places = deepcopy(self.private_world['places'])
            services = deepcopy(self.private_world.get('services', []))
            categories = {s.get('place_id'): s.get('service_type') for s in services}
            districts = {d['district_id']: d['name'] for d in self.private_world.get('districts', [])}
            for place in places:
                if categories.get(place['place_id']):
                    place['service_category'] = categories[place['place_id']]
                if place.get('district_id') in districts:
                    place['district_name'] = districts[place['district_id']]
            result['_p1_city_context'] = {'places': places, 'services': services, 'district_names': districts,
                'route_cache_path': str(resolve_world_route_cache(self.world_id, self.city_id, str(self.city_version)) or '')}
        if kind == 'multi_entity':
            from .multi_entity_direction import original_p0_place_id, selected_c0
            p0_id = original_p0_place_id(result.get('gt') or {})
            matches = [p for p in self.private_world.get('places', [])
                       if p0_id and str(p.get('place_id') or '') == p0_id]
            if len(matches) == 1:
                # Same prepared frozen world as the existing loader; only P0,
                # never a new candidate pool or a live map request.
                result['_direction_p0_place'] = deepcopy(matches[0])
            # Both saved activity and meeting contracts enter the new city
            # pipeline. The latter preserves its original service predicates.
            try:
                from .multi_entity_legacy_input import runtime_c0
                saved_c = runtime_c0(result)
            except ValueError:
                saved_c = {}  # Reported explicitly by source_contract below.
            if ((saved_c.get('activity') or {}).get('arrival_mode') == 'independent'
                    and self.private_world.get('places')):
                services = {s.get('place_id'): s for s in self.private_world.get('services', [])}
                districts = {d['district_id']: d['name'] for d in self.private_world.get('districts', [])}
                places = deepcopy(self.private_world['places'])
                if (saved_c.get('activity') or {}).get('legacy_selected_conditions'):
                    from .multi_entity_legacy_input import attach_venue_facts
                    places = attach_venue_facts(result, places)
                for place in places:
                    category = services.get(place['place_id'], {}).get('service_type')
                    if category:
                        place['service_category'] = category
                    if place.get('district_id') in districts:
                        place['district_name'] = districts[place['district_id']]
                    if 'types' not in place and isinstance((place.get('map_projection') or {}).get('types'), list):
                        place['types'] = deepcopy(place['map_projection']['types'])
                path = resolve_world_route_cache(self.world_id, self.city_id, str(self.city_version))
                if not path:
                    raise ValueError('multi_city_route_cache_missing')
                result['_p1_city_context'] = {'places': places, 'route_cache_path': str(path)}
        adapter = {"route_planning": self._with_route_dynamic_graph,
                   "region_aware": self._with_region_dynamic_graph,
                   "itinerary": self._with_itinerary_dynamic_graph}.get(kind)
        if adapter and "gt" in result:
            result["gt"] = adapter(result["gt"])
        if kind == 'region_aware' and result.get('gt', {}).get('stage3_private_evidence'):
            districts = {d['district_id']: d['name'] for d in self.private_world.get('districts', [])}
            categories = {s.get('place_id'): s.get('service_type') for s in self.private_world.get('services', [])}
            region_gt = result['gt']
            matched = {p['place_id']: p for p in (region_gt.get('dynamic_source_graph') or {}).get('main_pois', [])}
            places = deepcopy(self.private_world.get('places') or [])
            for place in places:
                pid = place['place_id']
                if categories.get(pid):
                    place['service_category'] = categories[pid]
                if place.get('district_id') in districts:
                    place['district_name'] = districts[place['district_id']]
                if matched.get(pid, {}).get('source_backed_service_evidence'):
                    place['source_backed_service_evidence'] = deepcopy(matched[pid]['source_backed_service_evidence'])
            result['_p1_city_context'] = {'places': places, 'district_names': districts,
                'regional_place_ids': list(matched),
                'regional_retrieval_error': region_gt.get('dynamic_source_graph_error'),
                'route_cache_path': str(resolve_world_route_cache(self.world_id, self.city_id, str(self.city_version)) or '')}
        if self._spatial_evidence is None:
            from .spatial_evidence import frozen_area_evidence
            self._spatial_evidence = frozen_area_evidence(
                self.private_world, f"{self.world_id}/{self.city_id}/v{self.city_version}")
        # Script-only world facts remain complete. The author gets a separate
        # local projection, not this shared index.
        result["dynamic_spatial_evidence"] = self._spatial_evidence
        from .generation_contract import source_contract
        result['dynamic_pipeline_contract'] = source_contract(result)
        return result

    def _with_route_dynamic_graph(self, sandbox: dict[str, Any]) -> dict[str, Any]:
        """Attach the task's route view from the bound world cache.

        ``all_routes_in_task`` is a static task projection used by legacy
        authoring/evaluation views.  It is not the authority for Dynamic
        construction.  Dynamic must use the immutable, version-bound world
        route cache and select only records whose endpoints belong to this
        source task's public candidate graph.
        """
        result = deepcopy(sandbox)
        route_path = resolve_world_route_cache(
            self.world_id, self.city_id, self.city_version,
        )
        if not route_path:
            result["dynamic_source_graph_error"] = "missing_frozen_world_or_route_cache"
            return result
        try:
            cache = route_cache_at(route_path)
            place_ids = {
                str(item.get("place_id") or "")
                for key in ("core_places", "distractor_places")
                for item in result.get(key, []) or []
                if isinstance(item, dict) and item.get("place_id")
            }
            from .route_projection import lookup_pairs
            places = {p["place_id"]: p for key in ("core_places", "distractor_places")
                      for p in result.get(key, []) if p.get("place_id")}
            places.update({p["place_id"]: p for p in self.private_world.get("places", [])
                           if p.get("place_id") in place_ids})
            route_records = lookup_pairs(cache, {(a, b) for a in place_ids for b in place_ids if a != b}, places)
        except (OSError, TypeError, ValueError) as exc:
            self._route_cache_error = f"frozen_route_cache_read_failed:{exc}"
            result["dynamic_source_graph_error"] = self._route_cache_error
            return result
        result["dynamic_route_graph"] = {
            "route_records": route_records,
            # Older ledger events outside this task's candidate graph are
            # resolved lazily from the same world-version cache by the
            # occupancy adapter.  Never duplicate the entire city cache into
            # every source task or formal private sandbox.
            "asset_scope": "frozen_active_city_version_route_cache",
            "snapshot_id": "static_v1",
        }
        if not route_records:
            result["dynamic_source_graph_error"] = "no_task_routes_in_frozen_route_cache"
        return result

    def _with_region_dynamic_graph(self, sandbox: dict[str, Any]) -> dict[str, Any]:
        """Attach the same R+ candidate pool that selected the static GT.

        Region's dynamic source must begin from the Stage-3 retrieval result
        used before the static target was selected.  The later
        ``stage3_private_evidence.local_candidate_pool`` is an audit slice,
        not the authoritative GT candidate pool.  Replaying the retrieval is
        local and deterministic: it reads the frozen world, Stage-2 phrases,
        and the version-bound service-detail cache; it never calls a map API.
        """
        result = deepcopy(sandbox)
        route_path = resolve_world_route_cache(
            self.world_id, self.city_id, self.city_version,
        )
        if not self.private_world:
            result["dynamic_source_graph_error"] = "missing_frozen_world"
            return result
        try:
            evidence = result.get("stage3_private_evidence") or {}
            rule = evidence.get("selected_regional_rule") or {}
            rule_id = str(rule.get("rule_id") or "")
            if not rule_id:
                raise ValueError("static Region evidence has no selected regional rule")
            rules_root = WORLD_ROOT / self.world_id / "artifacts" / "cultural" / self.city_id / "region_source_pipeline_formal"
            rules_path = rules_root / "regional_rules.json"
            bindings_path = rules_root / "regional_rule_stage2_assessments.json"
            city_registry = WORLD_ROOT / self.world_id / "cities" / f"{self.city_id}.json"
            if not rules_path.is_file() or not bindings_path.is_file() or not city_registry.is_file():
                raise FileNotFoundError("missing frozen Region Stage-1/2 assets")
            if self._region_builder is None:
                registry = read_json(city_registry)
                active = next(
                    (item for item in registry.get("city_versions", [])
                     if int(item.get("version", 0) or 0) == self.city_version), registry)
                artifacts = (active or {}).get("artifacts", {})
                cache_path = PIPELINE_ROOT / str((artifacts.get("service_detail_cache") or {}).get("path") or "")
                if not cache_path.is_file():
                    raise FileNotFoundError("missing frozen Region service-detail cache")
                self._region_builder = Stage3CandidateBuilder(
                    world=self.private_world, characters=self.private_characters,
                    rules_asset=read_json(rules_path), stage2_asset=read_json(bindings_path),
                    service_detail_cache=read_json(cache_path))
            if rule_id not in self._region_retrievals:
                self._region_retrievals[rule_id] = self._region_builder.retrieve_rule_candidates(rule_id)
            matched, retrieval_audit = deepcopy(self._region_retrievals[rule_id])
            target_id = str((evidence.get("target") or {}).get("place_id") or "")
            if not target_id or not any(str(item.get("place", {}).get("place_id") or "") == target_id for item in matched):
                raise ValueError("static Region target is absent from replayed R+ candidates")
            # The static generator fixes the selected target first.  Preserve
            # that ordering so the deterministic Region solver reproduces P0.
            matched.sort(key=lambda item: 0 if str(item.get("place", {}).get("place_id") or "") == target_id else 1)
            character_id = str((evidence.get("character") or {}).get("character_id") or "")
            character = next(
                (item for item in self.private_characters.get("characters", [])
                 if str(item.get("character_id") or "") == character_id),
                {},
            )
            if not character:
                character = deepcopy(evidence.get("character") or {})
            from .frozen_assets import region_actor
            character = region_actor(character)
            graph_pois = []
            from .region_author_evidence import service_excerpts
            from world_module.service_detail_snapshot import identity_key
            document_rows = {identity_key(row): row.get('service_documents') or []
                             for row in self._region_builder.candidate_rows(rule_id)}
            for item in matched:
                place = deepcopy(item.get("place") or {})
                place['source_backed_service_evidence'] = service_excerpts(
                    item, document_rows.get(identity_key(place), []))
                place.setdefault("cultural_tags", sorted({str(place.get("primary_type") or "")} - {""}))
                graph_pois.append(place)
            from .region_constraints import read_ordinary_constraints
            ordinary = read_ordinary_constraints(evidence)
            # R is represented by the replayed R+ pool. Ordinary C is kept
            # losslessly and checked with the static field predicates at proof
            # time, never translated into fictional cultural type requirements.
            constraints = [{"id": "region_replayed_candidate_pool", "keywords": [], "hidden_rule": {}}]
            graph_routes, route_records = (region_commutes(route_cache_at(route_path), character, graph_pois)
                                           if route_path else ({}, []))
        except (OSError, TypeError, ValueError) as exc:
            result["dynamic_source_graph_error"] = f"frozen_graph_build_failed:{exc}"
            return result
        result["constraints"] = constraints
        result["region_ordinary_constraints"] = ordinary
        result["region_district_names"] = {
            str(row["district_id"]): str(row["name"])
            for row in self.private_world.get("districts") or []
            if row.get("district_id") and row.get("name")}
        result["character"] = character
        result["region_candidate_replay"] = {
            "source": "stage3_candidate_builder.retrieve_rule_candidates",
            "rule_id": rule_id,
            "candidate_count": len(graph_pois),
            "retrieval_audit": retrieval_audit,
        }
        result["dynamic_source_graph"] = {
            "main_pois": graph_pois,
            "distractors": [],
            "route_data": graph_routes,
            "route_records": route_records,
            "asset_scope": "frozen_active_city_version_route_cache",
        }
        return result

    def _with_itinerary_dynamic_graph(self, sandbox: dict[str, Any]) -> dict[str, Any]:
        """Attach slot candidate pools for the shared Itinerary P1 selector.

        The static menus retain the selected candidate, not the complete
        sampler pool.  Rebuild the slot-level semantic pool from the same
        frozen routing universe; route/opening checks remain post-P1 work.
        """
        result = deepcopy(sandbox)
        route_path = resolve_world_route_cache(self.world_id, self.city_id, self.city_version)
        menus = result.get("menus") or []
        if not self.private_world or not route_path or not menus:
            result["itinerary_dynamic_source_error"] = "missing_frozen_itinerary_source_context"
            return result
        try:
            if self._itinerary_route_cache is None:
                self._itinerary_route_cache = route_cache_at(route_path)
            route_cache = self._itinerary_route_cache
            if self._itinerary_universe is None:
                route_pool_path = route_cache.cache_dir / "route_poi_pool.json"
                route_pool = read_json(route_pool_path) if route_pool_path.is_file() else {}
                routing_ids = _resolve_itinerary_routing_place_ids(
                    self.private_world, route_pool, list(route_cache._cache.values()))
                sampler = ItinerarySampler(self.private_world, self.private_characters, route_cache,
                    rng=self.rng, routing_place_ids=routing_ids)
                self._itinerary_universe = (routing_ids, sampler.routing_activity_candidates(),
                                           sampler.activity_candidates(routing_only=False))
            routing_ids, universe, constraint_universe = self._itinerary_universe
            # Static C construction compares city-wide service candidates, not
            # the narrower Routing-covered pool used to draw a target.
            result["itinerary_constraint_candidates"] = deepcopy(constraint_universe)
            pools: dict[str, dict[str, Any]] = {}
            for menu in menus:
                if not isinstance(menu, dict):
                    continue
                for collection in ("required_slots", "optional_slots"):
                    for slot in menu.get(collection, []) or []:
                        if not isinstance(slot, dict):
                            continue
                        if str(slot.get("event_type") or "") == "personal_activity":
                            continue
                        slot_id = str(slot.get("slot_id") or "")
                        current = next(
                            (item for item in slot.get("candidates", []) or [] if isinstance(item, dict)),
                            {},
                        )
                        required = set(str(value) for value in current.get("required_service_types", []) or [])
                        selected_type = str(current.get("selected_service_type") or current.get("service_type") or "")
                        if selected_type:
                            required.add(selected_type)
                        candidates = [
                            item for item in universe
                            if required.issubset(set(str(value) for value in item.get("service_types", []) or []))
                        ]
                        pools[slot_id] = {
                            "day": menu.get("day"),
                            "weekday": ((result.get("construction_dag") or {}).get("days") or [{}])[int(menu.get("day", 1)) - 1].get("weekday", "")
                            if str(menu.get("day", "")).isdigit() else "",
                            "activity_direction": str(slot.get("category") or slot.get("event_type") or ""),
                            "selected_service_type": selected_type,
                            "required_service_types": sorted(required),
                            "candidate_pool": deepcopy(candidates),
                        }
            result["itinerary_dynamic_candidate_pools"] = pools
            result["itinerary_dynamic_source"] = {
                "source": "frozen_itinerary_sampler.routing_activity_candidates",
                "routing_candidate_count": len(universe),
                "routing_place_count": len(routing_ids),
            }
            from .route_projection import dag_pairs, lookup_pairs, source_places
            places = source_places({"gt": result})
            places.update({p["place_id"]: p for p in self.private_world.get("places", []) if p.get("place_id")})
            result["itinerary_dynamic_route_cache"] = lookup_pairs(
                route_cache, dag_pairs(result.get("construction_dag")), places)
        except (OSError, TypeError, ValueError, IndexError) as exc:
            result["itinerary_dynamic_source_error"] = f"frozen_itinerary_pool_build_failed:{exc}"
        return result

    def sample(self, remaining=None) -> dict[str, Any] | None:
        if self.inventory_only:
            raise RuntimeError('Inventory-only loader cannot construct Dynamic tasks')
        candidates = [
            task for task_type in SOURCE_TYPES for task in self._scan_type(task_type)
            if self._eligible(task) and tuple(task['identity']) not in self.derived
            and (remaining is None or remaining.get(task_type, 0) > 0)
            and self._source_key(task) not in self._sampled_source_keys
        ]
        if not candidates:
            return None
        if self.admission_mode == "audit_preferred":
            approved = [task for task in candidates if task["audit_status"] == "approved"]
            candidates = approved or candidates
        selected = dict(self.rng.choice(candidates))
        self._sampled_source_keys.add(self._source_key(selected))
        selected["admission_mode"] = self.admission_mode
        return self.prepare(selected)

    def release_sample(self, task: dict[str, Any]) -> None:
        """Release a source after a construction attempt did not write an episode.

        Static-source admission and Dynamic construction are separate stages.
        A failed construction attempt must not consume the source identity;
        only a successfully written formal episode occupies the batch slot.
        """
        key = self._source_key(task)
        self._sampled_source_keys.discard(key)

    @staticmethod
    def _source_key(task: dict[str, Any]) -> tuple[str, ...]:
        """Identity is stable across hosts, hashes, and Dynamic output batches."""
        return tuple(task['identity'])

    def count_available(self) -> dict[str, int]:
        counts = {task_type: 0 for task_type in SOURCE_TYPES}
        counts.update({"total": 0, "automated_valid": 0, "approved": 0, "eligible": 0})
        for task_type in SOURCE_TYPES:
            tasks = self._scan_type(task_type)
            counts[task_type] = len(tasks)
            counts["total"] += len(tasks)
            counts["automated_valid"] += sum(task["automated_valid"] for task in tasks)
            counts["approved"] += sum(task["audit_status"] == "approved" for task in tasks)
            counts["eligible"] += sum(self._eligible(task) for task in tasks)
        return counts

    def inventory_rows(self) -> list[dict[str, Any]]:
        rows = []
        for kind in SOURCE_TYPES:
            tasks = [task for task in self._scan_type(kind) if task['automated_valid']]
            rows.append(dict(task_type=kind, batch=self.source_batches.get(kind, ''),
                             static_total=len(tasks),
                             current=sum(tuple(t['identity']) in self.derived for t in tasks),
                             eligible=sum(self._eligible(t) for t in tasks),
                             available=sum(self._eligible(t) and tuple(t['identity']) not in self.derived for t in tasks)))
        return rows

    def _eligible(self, task: dict[str, Any]) -> bool:
        if not task["automated_valid"]:
            return False
        if self.require_time_context and not task["has_time_context"]:
            return False
        return self.admission_mode != "audit_approved_only" or task["audit_status"] == "approved"

    def _automated_valid(self, task_type: str, task: dict[str, Any], sandbox: dict[str, Any],
                         folder: Path) -> bool:
        """Accept only a formal, exact-world static task as a Dynamic source."""
        if not (
            task.get("task_type") == task_type
            and task.get("city_id") == self.city_id
            and bool(task.get("task_id"))
            and isinstance(sandbox, dict)
            and bool(task.get("user_prompt", "").strip())
        ):
            return False
        validation_path = folder / "task_validation.json"
        provenance_path = folder / "task_provenance.json"
        if not validation_path.is_file() or not provenance_path.is_file():
            return False
        try:
            validation = read_json(validation_path)
            provenance = read_json(provenance_path)
            task_digest = hashlib.sha256((folder / "task.json").read_bytes()).hexdigest()
        except (OSError, ValueError, TypeError):
            return False
        if validation.get("state") != "formal" or validation.get("valid") is not True:
            return False
        if (provenance.get("world_id") != self.world_id
                or provenance.get("city_id") != self.city_id
                or provenance.get("task_type") != task_type
                or provenance.get("task_json_sha256") != task_digest):
            return False
        expected_version = f"v{self.city_version}" if self.city_version else ""
        context = provenance.get("generation_context") or {}
        return not expected_version or context.get("city_version") == expected_version


def _dynamic_static_snapshot(existing: dict[str, Any], sandbox: dict[str, Any]) -> dict[str, Any]:
    """Project only ordinary public App state when a legacy source lacks it."""
    if existing.get("schema_version") == "geoword.static_app_state.v1":
        return existing
    apps: dict[str, Any] = {}
    services = [
        item for key in ("candidate_places", "candidate_restaurants", "alternatives", "main_pois", "all_pois")
        for item in sandbox.get(key, []) or [] if isinstance(item, dict)
    ]
    if services:
        apps["LocalServiceApp"] = {"services": services}
    people = [item for item in sandbox.get("participants", []) or [] if isinstance(item, dict)]
    if isinstance(sandbox.get("character"), dict):
        people.append(sandbox["character"])
    if people:
        apps["CalendarApp"] = {"participants": people}
        apps["MessagingApp"] = {"participants": people}
    risk_case = sandbox.get("safety_risk_case", {})
    if isinstance(risk_case, dict) and risk_case:
        apps["WeatherApp" if risk_case.get("app") == "WeatherApp" else "CityNewsApp"] = {
            "initial_risk": {key: risk_case.get(key) for key in ("family", "variant", "hazard", "mitigation")},
        }
    return {
        "schema_version": "geoword.static_app_state.v1",
        "lifecycle": "episode_start_frozen",
        "apps": apps,
        "projection_source": "dynamic_source_loader.v1",
    }
