#!/usr/bin/env python3
"""Deploy exactly one OpsFusion stack through AWS SAM.

SAM is the only stack-write adapter.  Every stack, including templates that
contain only native CloudFormation resources, follows the same sequence:

    validate and resolve -> sam build -> verify built template -> sam deploy
    -> read outputs -> save deployment context

Lambda-bearing stacks use an explicit temporary source tree so repository
tests, documentation, images, local build output, and unrelated packages are
not accidentally included in a function artifact.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

try:
    from .deploy import (
        CONTEXT_ROOT,
        _boto3_client,
        build_plan,
        hydrate_prior_outputs,
        load_context,
        output_context,
        parse_overrides,
        save_context,
    )
    from .manifest import DEFAULT_MANIFEST_PATH, load_manifest
except ImportError:  # Running as ``python cloudformation/sam_deploy.py``.
    from deploy import (
        CONTEXT_ROOT,
        _boto3_client,
        build_plan,
        hydrate_prior_outputs,
        load_context,
        output_context,
        parse_overrides,
        save_context,
    )
    from manifest import DEFAULT_MANIFEST_PATH, load_manifest


ROOT = Path(__file__).resolve().parents[1]
SAM_TMP_ROOT = Path(tempfile.gettempdir()) / "opsfusion-sam"

# Keep this map explicit.  It documents the source contract of each function
# stack and makes a missing runtime package fail during staging/tests rather
# than silently producing a broken Lambda artifact.
LAMBDA_STACKS = frozenset({"02-simulator", "05-workflow", "06-application"})
SOURCE_PACKAGES = {
    "02-simulator": ("simulator", "gateway", "contracts", "evidence"),
    "05-workflow": ("workflow",),
    "06-application": (
        "agents",
        "contracts",
        "evidence",
        "evaluation",
        "gateway",
        "registry",
        "simulator",
        "workflow",
    ),
}


def _run(command: list[str], *, env: dict[str, str]) -> None:
    print("+ " + " ".join(command))
    subprocess.run(command, cwd=ROOT, env=env, check=True)


def _build_dir(value: Path, stack_id: str) -> Path:
    directory = value if value.is_absolute() else ROOT / value
    return directory / stack_id


def _copy_file(source: Path, destination: Path) -> None:
    if not source.is_file():
        raise FileNotFoundError(f"required deployment source is missing: {source}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, destination)


def _copy_package(package: str, source_root: Path) -> None:
    source = ROOT / package
    destination = source_root / package
    if not source.is_dir():
        raise FileNotFoundError(f"required deployment package is missing: {source}")
    shutil.copytree(
        source,
        destination,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache"),
    )


def _stage_source(stack_id: str, directory: Path) -> tuple[Path, str]:
    """Stage only the source and assets required by one Lambda stack."""

    if stack_id not in LAMBDA_STACKS:
        raise ValueError(f"stack {stack_id} does not have a Lambda source contract")
    source = directory / "source"
    source.mkdir(parents=True, exist_ok=True)
    for package in SOURCE_PACKAGES[stack_id]:
        _copy_package(package, source)
    _copy_file(ROOT / "requirements.txt", source / "requirements.txt")

    if stack_id == "06-application":
        # apps/api/app.py resolves the static bundle as ../web/dist relative to
        # the staged apps package.  The build-web lifecycle step runs before
        # this stack, so the bundle is available without copying frontend
        # source or Node dependencies into Lambda.
        _copy_file(ROOT / "apps" / "__init__.py", source / "apps" / "__init__.py")
        shutil.copytree(
            ROOT / "apps" / "api",
            source / "apps" / "api",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        web_dist = ROOT / "apps" / "web" / "dist"
        if not (web_dist / "index.html").is_file():
            raise FileNotFoundError(
                "apps/web/dist/index.html is missing; run the build_web lifecycle step first"
            )
        shutil.copytree(web_dist, source / "apps" / "web" / "dist")

    # The original templates intentionally remain human-readable and keep
    # their repository-relative CodeUri.  The caller rewrites that URI only in
    # a disposable staged template.
    return source, "../../.."


def _stage_template(
    template_path: Path,
    directory: Path,
    source: Path,
    original_code_uri: str,
) -> Path:
    template = template_path.read_text(encoding="utf-8")
    marker = f"CodeUri: {original_code_uri}"
    replacement = f"CodeUri: {source}"
    if marker not in template:
        raise RuntimeError(f"could not find {marker!r} in {template_path}")
    staged = directory / "template.yaml"
    staged.write_text(template.replace(marker, replacement), encoding="utf-8")
    return staged


def _deployment_env(region: str, profile: str | None) -> dict[str, str]:
    env = os.environ.copy()
    env.update({"AWS_REGION": region, "AWS_DEFAULT_REGION": region})
    if profile:
        env["AWS_PROFILE"] = profile
    return env


def _context_path(value: Path | None, environment: str) -> Path:
    path = value or CONTEXT_ROOT / f"deployment-context-{environment}.json"
    return path if path.is_absolute() else ROOT / path


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST_PATH)
    parser.add_argument("--environment", default=os.environ.get("ENVIRONMENT_NAME", "dev"))
    parser.add_argument(
        "--region",
        default=os.environ.get("AWS_REGION", os.environ.get("AWS_DEFAULT_REGION", "us-east-1")),
    )
    parser.add_argument("--profile", default=os.environ.get("AWS_PROFILE"))
    parser.add_argument("--stack", required=True)
    parser.add_argument("--s3-bucket", help="shared SAM artifact bucket")
    parser.add_argument("--s3-prefix", default=os.environ.get("SAM_S3_PREFIX", "opsfusion-sam"))
    parser.add_argument(
        "--resolve-s3",
        action="store_true",
        help="ask SAM to create or reuse its managed artifact bucket",
    )
    parser.add_argument("--build-dir", type=Path, default=SAM_TMP_ROOT / "build")
    parser.add_argument("--cache-dir", type=Path, default=SAM_TMP_ROOT / "cache")
    parser.add_argument("--context-file", type=Path)
    parser.add_argument("--set", dest="overrides", action="append", default=[], metavar="KEY=VALUE")
    parser.add_argument("--release-id", default=os.environ.get("RELEASE_ID", "local"))
    parser.add_argument(
        "--deployment-contract-version",
        default=os.environ.get("DEPLOYMENT_CONTRACT_VERSION", "opsfusion.v1"),
    )
    parser.add_argument("--model-id", default=os.environ.get("MODEL_ID", "us.amazon.nova-2-lite-v1:0"))
    parser.add_argument("--sam-command", default=os.environ.get("SAM_COMMAND", "sam"))
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if bool(args.s3_bucket) == bool(args.resolve_s3):
        raise SystemExit("choose exactly one of --s3-bucket or --resolve-s3")

    try:
        manifest = load_manifest(args.manifest)
        definition = manifest.definition(args.stack)
        overrides = parse_overrides(args.overrides)
    except (OSError, ValueError, RuntimeError) as exc:
        raise SystemExit(str(exc)) from exc

    context_path = _context_path(args.context_file, args.environment)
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

    client = _boto3_client(args.region, args.profile)
    context = hydrate_prior_outputs(
        client,
        environment=args.environment,
        first_stack=args.stack,
        context=context,
        manifest=manifest,
    )
    plan, _ = build_plan(
        args.stack,
        environment=args.environment,
        context=context,
        overrides={
            "DeploymentContractVersion": args.deployment_contract_version,
            "ReleaseId": args.release_id,
            "ModelId": args.model_id,
            **overrides,
        },
        allow_unresolved=False,
        manifest=manifest,
    )
    if plan.unresolved:
        raise SystemExit(f"unresolved values for {args.stack}: {', '.join(plan.unresolved)}")

    build_dir = _build_dir(args.build_dir, args.stack)
    cache_dir = args.cache_dir if args.cache_dir.is_absolute() else ROOT / args.cache_dir
    build_dir.parent.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)
    env = _deployment_env(args.region, args.profile)

    with tempfile.TemporaryDirectory(prefix=f"opsfusion-sam-{args.stack}-") as staging:
        staging_dir = Path(staging)
        if args.stack in LAMBDA_STACKS:
            source, original_code_uri = _stage_source(args.stack, staging_dir)
            template_for_build = _stage_template(
                definition.template_path,
                staging_dir,
                source,
                original_code_uri,
            )
        else:
            template_for_build = definition.template_path

        built_template = build_dir / "template.yaml"
        _run(
            [
                args.sam_command,
                "build",
                "--template-file",
                str(template_for_build),
                "--build-dir",
                str(build_dir),
                "--cache-dir",
                str(cache_dir),
                "--cached",
            ],
            env=env,
        )
        if not built_template.is_file():
            raise RuntimeError(f"SAM did not produce the translated template: {built_template}")

        parameter_overrides = [
            f"{key}={value}"
            for key, value in sorted(plan.parameters.items())
            if value != ""
        ]
        deploy_command = [
            args.sam_command,
            "deploy",
            "--template-file",
            str(built_template),
            "--stack-name",
            plan.stack_name,
            "--region",
            args.region,
        ]
        if args.s3_bucket:
            deploy_command.extend(
                [
                    "--s3-bucket",
                    args.s3_bucket,
                    "--s3-prefix",
                    f"{args.s3_prefix.rstrip('/')}/{args.environment}/{args.stack}",
                ]
            )
        else:
            deploy_command.append("--resolve-s3")
        deploy_command.extend(
            [
                "--capabilities",
                "CAPABILITY_IAM",
                "CAPABILITY_NAMED_IAM",
                "CAPABILITY_AUTO_EXPAND",
                "--no-confirm-changeset",
                "--no-fail-on-empty-changeset",
                "--parameter-overrides",
                *parameter_overrides,
            ]
        )
        _run(deploy_command, env=env)

    context = output_context(client, plan.stack_name, context)
    save_context(context_path, context)
    print(
        f"Deployed {plan.stack_id} as {plan.stack_name}; deployment context: {context_path}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

