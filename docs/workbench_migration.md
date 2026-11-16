# Tasks & Evaluation migration

World Studio links to the complete workbench at `/tasks/`. Start the normal World Studio server, then select Tasks & Evaluation.

Task and batch browsing, task details, attachments, author maps and routes, task editing/review, the existing App explorer endpoints, and Test Results display/execution endpoints are connected. The table reports backend availability. End-to-end acceptance is tracked separately.

The bundled task records include a dynamic episode exported from the verified target-first generation flow. They are browsing excerpts, not complete evaluation batches. Read `data/manifests/workbench_samples.json` for source records and hashes.

When runtime batches exist under `outputs/benchmarks`, the workbench reads them. Otherwise it reads `examples/workbench/benchmarks`. The `world` query parameter chooses the saved task world. For the bundled samples, use `/tasks/?world=world_002`.

World registry contents and frozen world files are not copied for browsing. Saved task maps and author evidence remain in the bundles. Executing evaluation requires the exact provenance-bound assets and hash validation.

Dynamic Replanning uses the registered world for source selection, cost estimates,
generation and evaluation. The bundled Shanghai task appears as a read-only demo
in the demo world's all-cities overview and stays outside its generation scope.

The Region workbench uses the city rule list, detail, and review endpoints below.

| Method | Interface | Feature | Backend status |
|---|---|---|---|
| GET | `/api/app-content/catalog` | app | Connected |
| GET | `/api/app-content/checkpoints` | app | Connected |
| GET | `/api/app-content/event-overview` | app | Connected |
| GET | `/api/app-content/map-query` | app | Connected |
| GET | `/api/app-content/preview` | app | Connected |
| GET | `/api/app-content/query` | app | Connected |
| GET | `/api/app-content/static-events` | app | Connected |
| GET | `/api/asset` | browse | Connected |
| GET | `/api/batches` | browse | Connected |
| GET | `/api/cached_places` | map | Connected |
| GET | `/api/cities` | browse | Connected |
| GET | `/api/config` | browse | Connected |
| POST | `/api/dynamic/confirm` | generation | Connected |
| GET | `/api/dynamic/cost-actual` | generation | Connected |
| POST | `/api/dynamic/cost-confirm` | generation | Connected |
| POST | `/api/dynamic/cost-preview` | generation | Connected |
| POST | `/api/dynamic/cost-status` | generation | Connected |
| GET | `/api/dynamic/overview` | generation | Connected |
| GET | `/api/dynamic/sources` | generation | Connected |
| POST | `/api/generate` | generation | Connected |
| POST | `/api/generate/cancel` | generation | Connected |
| GET | `/api/generate/status` | generation | Connected |
| POST | `/api/itinerary/cost-preflight` | generation | Connected |
| GET | `/api/itinerary/route-resources` | generation | Connected |
| GET | `/api/manifest` | browse | Connected |
| POST | `/api/multi-entity/cost-preflight` | generation | Connected |
| GET | `/api/multi-entity/route-resources` | generation | Connected |
| POST | `/api/region/build/cancel` | generation | Connected |
| GET | `/api/region/build/config` | generation | Connected |
| POST | `/api/region/build/start` | generation | Connected |
| GET | `/api/region/build/status` | generation | Connected |
| POST | `/api/region/cost-preflight` | generation | Connected |
| GET | `/api/region/route-resources` | generation | Connected |
| GET | `/api/region/rule-cities` | generation | Connected |
| GET | `/api/region/rules` | generation | Connected |
| POST | `/api/region/rules/update` | generation | Connected |
| GET | `/api/region/service-detail/preflight` | generation | Connected |
| POST | `/api/region/service-detail/start` | generation | Connected |
| GET | `/api/region/service-detail/status` | generation | Connected |
| POST | `/api/route-planning/cost-preflight` | generation | Connected |
| GET | `/api/route-planning/resources` | generation | Connected |
| GET | `/api/route_cache` | map | Connected |
| GET | `/api/routes` | map | Connected |
| DELETE | `/api/run` | evaluation | Connected |
| GET | `/api/run` | evaluation | Connected |
| POST | `/api/run/start` | evaluation | Connected |
| GET | `/api/run/status` | evaluation | Connected |
| GET | `/api/run/task` | evaluation | Connected |
| GET | `/api/runs` | evaluation | Connected |
| POST | `/api/safety/cost-preflight` | generation | Connected |
| GET | `/api/safety/route-resources` | generation | Connected |
| GET | `/api/task` | browse | Connected |
| GET | `/api/task/files` | browse | Connected |
| POST | `/api/task/judge` | review | Connected |
| POST | `/api/task/review` | review | Connected |
| POST | `/api/task/save` | review | Connected |
| POST | `/api/task/source` | review | Connected |
| GET | `/api/task_types` | browse | Connected |
| GET | `/api/world/full` | map | Connected |
| GET | `/api/world/points` | map | Connected |
