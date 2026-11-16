"""Dynamic Replanning generator: one target-first post-event transition."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from task_module._shared.base_generator import BaseTaskGenerator
from task_module.task_schema import BenchmarkTask


class DynamicReplanningGenerator(BaseTaskGenerator):
    """Build deterministic S0 -> S1 Dynamic episodes.

    The generator deliberately has no low/medium/high overlay mode.  Each
    episode is formal only after its source-specific adapter has selected P1
    and re-run the original solver against the fixed post-event state.
    """

    task_type = "dynamic_replanning"
    label_zh = "持续动态重规划"
    default_count = 15

    def __init__(
        self,
        world: dict,
        characters: dict,
        env_events: list,
        judge_nodes: list,
        output_dir: str,
        seed: int = 42,
        use_llm_prompt: bool = True,
        pretask_admission: str = "all_validated_static",
        require_time_context: bool = True,
        pretask_root: str | Path = "outputs/benchmarks",
        stage_model_key: str = "scenario_patch",
        config_yaml: str = "config.yaml",
        world_id: str = "",
        city_version: int = 0,
        construction_mode: str = "formal",
        derivation_plan: dict | None = None,
    ):
        super().__init__(
            world=world,
            characters=characters,
            env_events=env_events,
            judge_nodes=judge_nodes,
            output_dir=output_dir,
            seed=seed,
            use_llm_prompt=use_llm_prompt,
            config_yaml=config_yaml,
        )
        if construction_mode not in {"candidate_only", "formal"}:
            raise ValueError("construction_mode must be candidate_only or formal")
        self.pretask_admission = pretask_admission
        self.derivation_plan = derivation_plan or {}
        self.require_time_context = require_time_context
        self.pretask_root = Path(pretask_root)
        self.stage_model_key = stage_model_key
        self.world_id = world_id
        self.city_version = int(city_version or 0)
        # candidate_only is retained only for backwards-compatible callers.
        # It now follows the same formal target-first transition path.
        self.construction_mode = construction_mode

    def generate(self, count: int | None = None) -> list[BenchmarkTask]:
        from task_module.task_types.dynamic_replanning.formal_builder import generate_formal_families

        requested = count or self.default_count
        self._requested_count = requested
        return generate_formal_families(self, requested)

    def _scenario_family_id(self, source_task: dict[str, Any], index: int) -> str:
        source = ":".join([
            str(source_task.get("task_type") or ""),
            str(source_task.get("task_id") or ""),
            str(source_task.get("task_json_sha256") or ""),
            str(self.world_id or ""),
            str(self.city_version or ""),
            str(index),
        ])
        return f"dynamic_{hashlib.sha256(source.encode('utf-8')).hexdigest()[:12]}"
