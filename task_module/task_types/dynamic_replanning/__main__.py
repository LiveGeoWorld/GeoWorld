"""Generate Dynamic Replanning tasks in a registered world."""

import argparse
import sys
from pathlib import Path


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--world-id", required=True, help="Registered world ID")
    parser.add_argument("--city", required=True, help="Registered city ID")
    parser.add_argument("--count", type=int, default=10)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--output", default="outputs/benchmarks", help="Benchmark root containing the static source batches")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--stage-model", default="scenario_patch")
    parser.add_argument(
        "--pretask-admission", default="all_validated_static",
        choices=["all_validated_static", "audit_approved_only"],
    )
    args = parser.parse_args(argv)
    if args.count < 1:
        parser.error("--count must be a positive integer")

    from task_module.generator import main as generate
    from task_module.task_types.dynamic_replanning.source_loader import SourceLoader
    from world_module.registry import city_version_context

    try:
        version = city_version_context(args.world_id)["active_city_versions"].get(args.city)
        if not version:
            print(f"Error: City {args.city} is not registered in world {args.world_id}.", file=sys.stderr)
            return 1
        sources = SourceLoader(
            args.city, admission_mode=args.pretask_admission, require_time_context=True,
            benchmark_root=Path(args.output), world_id=args.world_id,
            city_version=version, inventory_only=True,
        ).inventory_rows()
    except (OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    if not any(row["available"] for row in sources):
        print(
            f"Error: No eligible static source tasks for {args.world_id}/{args.city}/v{version}."
            " Generate or import a validated static batch for this city first.",
            file=sys.stderr,
        )
        return 1

    return generate([
        "--world-id", args.world_id, "--city", args.city, "--types", "dynamic_replanning",
        "--counts", str(args.count), "--seed", str(args.seed), "--output", args.output,
        "--config", args.config, "--stage-model", args.stage_model, "--new-batch",
        "--dynamic-pretask-admission", args.pretask_admission,
    ])


if __name__ == "__main__":
    raise SystemExit(main())
