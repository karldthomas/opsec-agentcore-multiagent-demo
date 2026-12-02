#!/usr/bin/env python3
"""Resolve OpsFusion stack plans and deployment context.

This module deliberately owns planning and context only.  It never writes a
stack.  ``sam_deploy.py`` is the only stack-write adapter and imports these
helpers so a direct one-stack retry follows the same validation, parameter,
and predecessor-hydration rules as a full deployment.
"""

from __future__ import annotations

import argparse
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    from .manifest import DEFAULT_MANIFEST_PATH, DeploymentManifest, load_manifest
    from .scripts.replace_environment_vars import (
        UnresolvedVariable,
        configuration_values,
        load_configuration,
        resolve_configuration,
    )
    from .scripts.validate_stack_contract import validate
except ImportError:  # Running as ``python cloudformation/deploy.py``.
    from manifest import DEFAULT_MANIFEST_PATH, DeploymentManifest, load_manifest
    from scripts.replace_environment_vars import (
        UnresolvedVariable,
        configuration_values,
        load_configuration,
        resolve_configuration,
    )
    from scripts.validate_stack_contract import validate


ROOT = Path(__file__).resolve().parents[1]
CONTEXT_ROOT = ROOT / "infrastructure" / "cloudformation" / "build"
PLACEHOLDER = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*\}")

# Compatibility for callers that used the old tuple.  The manifest remains
# the single source of stack-order truth.
STACK_ORDER = load_manifest(DEFAULT_MANIFEST_PATH).stack_ids


@dataclass(frozen=True, slots=True)
class StackPlan:
    """A fully resolved or inspectably unresolved single-stack plan."""

    stack_id: str
    stack_name: str
    template_path: str
    config_path: str
    parameters: dict[str, str]
    unresolved: list[str]
    depends_on: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "stack_id": self.stack_id,
            "stack_name": self.stack_name,
            "template_path": self.template_path,
            "config_path": self.config_path,
            "parameters": self.parameters,
            "unresolved": self.unresolved,
            "depends_on": list(self.depends_on),
        }


def parse_overrides(items: list[str]) -> dict[str, str]:
    """Parse repeatable ``--set KEY=VALUE`` arguments."""

    result: dict[str, str] = {}
    for item in items:
        if "=" not in item:
            raise ValueError(f"--set requires KEY=VALUE, got {item!r}")
        key, value = item.split("=", 1)
        if not key.strip():
            raise ValueError(f"--set key cannot be empty: {item!r}")
        result[key.strip()] = value
    return result


def load_context(path: Path) -> dict[str, str]:
    """Load the local context cache, treating a missing file as empty."""

    if not path.exists():
        return {}
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"deployment context must be an object: {path}")
    return {str(key): str(value) for key, value in payload.items()}


def save_context(path: Path, context: dict[str, str]) -> None:
    """Persist context atomically so a failed process cannot truncate it."""

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(
        json.dumps(dict(sorted(context.items())), indent=2) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def stack_name(
    environment: str,
    stack_id: str,
    *,
    manifest: DeploymentManifest | None = None,
) -> str:
    return (manifest or load_manifest()).stack_name(environment, stack_id)


def stack_ids(
    selected: str | None,
    start: str | None,
    *,
    manifest: DeploymentManifest | None = None,
) -> list[str]:
    return list((manifest or load_manifest()).select_stack_ids(selected, start))


def build_plan(
    stack_id: str,
    *,
    environment: str,
    context: dict[str, str],
    overrides: dict[str, str],
    allow_unresolved: bool,
    manifest: DeploymentManifest | None = None,
) -> tuple[StackPlan, dict[str, str]]:
    """Validate and resolve one stack without making an AWS call."""

    deployment_manifest = manifest or load_manifest()
    definition = deployment_manifest.definition(stack_id)
    contract_errors = validate(definition.template_path, definition.config_path)
    if contract_errors:
        raise ValueError("; ".join(contract_errors))

    raw_configuration = load_configuration(definition.config_path)
    merged_overrides = {
        "EnvironmentName": environment,
        "ENVIRONMENT_NAME": environment,
        **overrides,
    }
    try:
        resolved = resolve_configuration(
            raw_configuration,
            context=context,
            overrides=merged_overrides,
            allow_unresolved=allow_unresolved,
        )
    except UnresolvedVariable:
        raise

    values = configuration_values(resolved)
    unresolved = sorted(
        {
            match.group(0)
            for value in values.values()
            for match in PLACEHOLDER.finditer(value)
        }
    )
    plan = StackPlan(
        stack_id=stack_id,
        stack_name=deployment_manifest.stack_name(environment, stack_id),
        template_path=str(definition.template_path),
        config_path=str(definition.config_path),
        parameters=values,
        unresolved=unresolved,
        depends_on=definition.depends_on,
    )
    return plan, context


def _boto3_client(region: str, profile: str | None = None) -> Any:
    try:
        import boto3
    except ImportError as exc:  # pragma: no cover - deployment dependency boundary.
        raise RuntimeError(
            "boto3 is required for context hydration and stack outputs"
        ) from exc
    return boto3.Session(profile_name=profile, region_name=region).client("cloudformation")


def output_context(client: Any, name: str, context: dict[str, str]) -> dict[str, str]:
    """Add ordinary CloudFormation outputs under stable ``CF_OUT_*`` keys."""

    stack = client.describe_stacks(StackName=name)["Stacks"][0]
    for output in stack.get("Outputs", []):
        if output.get("OutputKey") and output.get("OutputValue") is not None:
            context[f"CF_OUT_{output['OutputKey']}"] = str(output["OutputValue"])
    return context


def hydrate_prior_outputs(
    client: Any,
    *,
    environment: str,
    first_stack: str,
    context: dict[str, str],
    manifest: DeploymentManifest | None = None,
) -> dict[str, str]:
    """Rebuild transitive predecessor context from CloudFormation outputs."""

    deployment_manifest = manifest or load_manifest()
    for predecessor in deployment_manifest.predecessors(first_stack):
        name = stack_name(environment, predecessor, manifest=deployment_manifest)
        try:
            context = output_context(client, name, context)
        except Exception as exc:
            raise RuntimeError(
                f"cannot hydrate outputs for predecessor stack {name}; "
                "deploy it first or provide a complete --context-file"
            ) from exc
    return context


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST_PATH)
    parser.add_argument("--environment", default=os.environ.get("ENVIRONMENT_NAME", "dev"))
    parser.add_argument(
        "--region",
        default=os.environ.get("AWS_REGION", os.environ.get("AWS_DEFAULT_REGION", "us-east-1")),
    )
    parser.add_argument("--stack")
    parser.add_argument("--from", dest="start_stack")
    parser.add_argument("--plan", action="store_true", help="resolve and validate without AWS calls")
    parser.add_argument("--set", dest="overrides", action="append", default=[], metavar="KEY=VALUE")
    parser.add_argument("--context-file", type=Path)
    parser.add_argument("--release-id", default=os.environ.get("RELEASE_ID", "local"))
    parser.add_argument(
        "--deployment-contract-version",
        default=os.environ.get("DEPLOYMENT_CONTRACT_VERSION", "opsfusion.v1"),
    )
    parser.add_argument("--model-id", default=os.environ.get("MODEL_ID", "us.amazon.nova-2-lite-v1:0"))
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.plan:
        raise SystemExit("deploy.py is a plan/context helper; use cloudformation/sam_deploy.py to deploy")
    try:
        manifest = load_manifest(args.manifest)
        selected = stack_ids(args.stack, args.start_stack, manifest=manifest)
        overrides = parse_overrides(args.overrides)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc

    context_path = args.context_file or CONTEXT_ROOT / f"deployment-context-{args.environment}.json"
    if not context_path.is_absolute():
        context_path = ROOT / context_path
    context = load_context(context_path)
    context.update(
        {
            "EnvironmentName": args.environment,
            "ENVIRONMENT_NAME": args.environment,
            "DeploymentContractVersion": args.deployment_contract_version,
            "ReleaseId": args.release_id,
            "ModelId": args.model_id,
        }
    )
    resolved_overrides = {
        "DeploymentContractVersion": args.deployment_contract_version,
        "ReleaseId": args.release_id,
        "ModelId": args.model_id,
        **overrides,
    }
    plans: list[dict[str, Any]] = []
    for stack_id in selected:
        plan, context = build_plan(
            stack_id,
            environment=args.environment,
            context=context,
            overrides=resolved_overrides,
            allow_unresolved=True,
            manifest=manifest,
        )
        plans.append(plan.to_dict())
    print(
        json.dumps(
            {
                "environment": args.environment,
                "region": args.region,
                "manifest": str(manifest.path),
                "context_file": str(context_path),
                "stacks": plans,
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

