#!/usr/bin/env python3
"""Validate the OpsFusion deployment contract without writing AWS resources.

The validator checks manifest/template/configuration pairing, parameter
contracts, output-context references, and forbidden nested-stack coupling.  It
can also run ``cfn-lint`` and non-mutating SAM builds in temporary directories.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

try:
    from .manifest import DEFAULT_MANIFEST_PATH, DeploymentManifest, load_manifest
    from .scripts.replace_environment_vars import PLACEHOLDER
    from .scripts.validate_stack_contract import validate as validate_contract
except ImportError:  # Running as ``python cloudformation/validate.py``.
    from manifest import DEFAULT_MANIFEST_PATH, DeploymentManifest, load_manifest
    from scripts.replace_environment_vars import PLACEHOLDER
    from scripts.validate_stack_contract import validate as validate_contract


TOP_LEVEL = re.compile(r"^[A-Za-z][A-Za-z0-9-]*:\s*")
CHILD_KEY = re.compile(r"^  ([A-Za-z][A-Za-z0-9-]*):")
FORBIDDEN = ("Fn::ImportValue", "Export:", "AWS::CloudFormation::Stack")
# Registry records are deliberately provisioned outside CloudFormation and
# write their ID into the deployment context.  PolicyEngineArn is a known
# same-stack two-pass value for 04-agentcore.
EXTERNAL_CONTEXT_OUTPUTS = {"RegistryId"}
NEW_RESOURCE_CATALOG_CHECKS = ("E3001", "E3002", "E1010", "E1019")


def output_names(template: str) -> set[str]:
    names: set[str] = set()
    in_outputs = False
    for line in template.splitlines():
        if line == "Outputs:":
            in_outputs = True
            continue
        if in_outputs and line and not line.startswith(" ") and TOP_LEVEL.match(line):
            break
        if in_outputs:
            match = CHILD_KEY.match(line)
            if match:
                names.add(match.group(1))
    return names


def configured_placeholders(config_path: Path) -> set[str]:
    payload = json.loads(config_path.read_text(encoding="utf-8"))
    placeholders: set[str] = set()
    for entry in payload.get("Configuration", []):
        if entry.get("CreateParameter", True) is False:
            continue
        placeholders.update(PLACEHOLDER.findall(str(entry.get("Value", ""))))
    return placeholders


def _stack_paths(
    stacks_dir: Path | None,
    manifest: DeploymentManifest,
    stack_id: str,
) -> tuple[Path, Path]:
    if stacks_dir is not None:
        template_path = stacks_dir / f"{stack_id}.yaml"
        return template_path, template_path.with_suffix(".json")
    definition = manifest.definition(stack_id)
    return definition.template_path, definition.config_path


def validate_repository(
    stacks_dir: Path | None = None,
    *,
    manifest: DeploymentManifest | None = None,
) -> list[str]:
    deployment_manifest = manifest or load_manifest(DEFAULT_MANIFEST_PATH)
    stacks_dir = stacks_dir or deployment_manifest.path.parent / "stacks"
    errors: list[str] = []

    actual_templates = {path.stem for path in stacks_dir.glob("*.yaml")}
    expected_templates = set(deployment_manifest.stack_ids)
    if actual_templates != expected_templates:
        errors.append(
            f"expected stack templates {sorted(expected_templates)}, "
            f"found {sorted(actual_templates)}"
        )

    producer_outputs: dict[str, set[str]] = {}
    for stack_id in deployment_manifest.stack_ids:
        template_path, config_path = _stack_paths(stacks_dir, deployment_manifest, stack_id)
        if not template_path.exists():
            errors.append(f"missing template: {template_path}")
            continue
        if not config_path.exists():
            errors.append(f"missing matching configuration: {config_path}")
            continue

        errors.extend(
            f"{stack_id}: {error}"
            for error in validate_contract(template_path, config_path)
        )
        template = template_path.read_text(encoding="utf-8")
        for marker in FORBIDDEN:
            if marker in template:
                errors.append(f"{stack_id}: forbidden CloudFormation coupling {marker}")

        current_outputs = output_names(template)
        producer_outputs[stack_id] = current_outputs
        predecessor_outputs = set().union(
            *(producer_outputs.get(previous, set()) for previous in deployment_manifest.predecessors(stack_id))
        )
        available = predecessor_outputs | current_outputs | EXTERNAL_CONTEXT_OUTPUTS
        for placeholder in sorted(configured_placeholders(config_path)):
            if not placeholder.startswith("CF_OUT_"):
                continue
            output_key = placeholder.removeprefix("CF_OUT_")
            if output_key not in available:
                errors.append(
                    f"{stack_id}: {placeholder} is not produced by a predecessor, "
                    "the stack itself, or an allow-listed external lifecycle"
                )
    return errors


def run_cfn_lint(
    *,
    manifest: DeploymentManifest,
) -> tuple[list[str], list[str]]:
    executable = shutil.which("cfn-lint")
    if not executable:
        return [], ["cfn-lint is not installed; skipped template schema validation"]
    command = [
        executable,
        "--ignore-checks",
        *NEW_RESOURCE_CATALOG_CHECKS,
        "--non-zero-exit-code",
        "error",
        "--template",
        *(str(stack.template_path) for stack in manifest.stacks),
    ]
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    output = "\n".join(
        part for part in (result.stdout.strip(), result.stderr.strip()) if part
    )
    if result.returncode:
        return [f"cfn-lint failed (exit {result.returncode}):\n{output}"], []
    return [], ([f"cfn-lint: {output}"] if output else [])


def run_sam_build_checks(manifest: DeploymentManifest, sam_command: str = "sam") -> list[str]:
    """Build every manifest template in disposable directories."""

    if shutil.which(sam_command) is None:
        return [f"{sam_command} is not installed; skipped SAM build checks"]
    errors: list[str] = []
    with tempfile.TemporaryDirectory(prefix="opsfusion-sam-validation-") as temporary:
        root = Path(temporary)
        cache = root / "cache"
        for stack in manifest.stacks:
            build_dir = root / stack.stack_id
            command = [
                sam_command,
                "build",
                "--template-file",
                str(stack.template_path),
                "--build-dir",
                str(build_dir),
                "--cache-dir",
                str(cache),
                "--cached",
            ]
            result = subprocess.run(command, capture_output=True, text=True, check=False)
            if result.returncode:
                output = "\n".join(
                    part for part in (result.stdout.strip(), result.stderr.strip()) if part
                )
                errors.append(f"SAM build failed for {stack.stack_id}:\n{output}")
                continue
            if not (build_dir / "template.yaml").is_file():
                errors.append(f"SAM build did not produce a template for {stack.stack_id}")
    return errors


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST_PATH)
    parser.add_argument("--stacks-dir", type=Path)
    parser.add_argument("--skip-cfn-lint", action="store_true")
    parser.add_argument("--require-cfn-lint", action="store_true")
    parser.add_argument("--sam-build", action="store_true")
    parser.add_argument("--sam-command", default="sam")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        manifest = load_manifest(args.manifest)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"ERROR: {exc}")
        return 1

    errors = validate_repository(args.stacks_dir, manifest=manifest)
    warnings: list[str] = []
    if not args.skip_cfn_lint:
        if args.require_cfn_lint and shutil.which("cfn-lint") is None:
            errors.append("cfn-lint is required but is not installed")
        else:
            lint_errors, lint_warnings = run_cfn_lint(manifest=manifest)
            errors.extend(lint_errors)
            warnings.extend(lint_warnings)
    if args.sam_build:
        errors.extend(run_sam_build_checks(manifest, args.sam_command))

    for warning in warnings:
        print(f"WARNING: {warning}")
    if errors:
        for error in errors:
            print(f"ERROR: {error}")
        return 1
    print(f"validated {len(manifest.stack_ids)} independent OpsFusion stack contracts")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

