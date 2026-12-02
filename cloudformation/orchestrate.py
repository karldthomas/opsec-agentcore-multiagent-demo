#!/usr/bin/env python3
"""Run the manifest-defined OpsFusion deployment workflow.

The orchestrator owns process-level sequencing and allow-listed lifecycle
actions.  It does not contain stack-write commands; each stack is delegated to
``sam_deploy.py`` with the same manifest, context, parameter, and artifact
rules used by a direct targeted retry.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from .deploy import CONTEXT_ROOT, build_plan, load_context, parse_overrides, save_context
    from .manifest import (
        ALLOWED_LIFECYCLE_HANDLERS,
        DEFAULT_MANIFEST_PATH,
        DeploymentManifest,
        LifecycleStep,
        load_manifest,
    )
except ImportError:  # Running as ``python cloudformation/orchestrate.py``.
    from deploy import CONTEXT_ROOT, build_plan, load_context, parse_overrides, save_context
    from manifest import (
        ALLOWED_LIFECYCLE_HANDLERS,
        DEFAULT_MANIFEST_PATH,
        DeploymentManifest,
        LifecycleStep,
        load_manifest,
    )


ROOT = Path(__file__).resolve().parents[1]
SAM_DEPLOY = Path(__file__).with_name("sam_deploy.py")
VALIDATE = Path(__file__).with_name("validate.py")


def _run(
    command: list[str],
    *,
    env: dict[str, str],
    cwd: Path = ROOT,
) -> subprocess.CompletedProcess[str]:
    print("+ " + " ".join(command))
    return subprocess.run(command, cwd=cwd, env=env, check=True, text=True)


def _context_path(value: Path | None, environment: str) -> Path:
    path = value or CONTEXT_ROOT / f"deployment-context-{environment}.json"
    return path if path.is_absolute() else ROOT / path


def _s3_client(region: str, profile: str | None) -> Any:
    try:
        import boto3
    except ImportError as exc:  # pragma: no cover - deployment dependency boundary.
        raise RuntimeError("boto3 is required for artifact publication") from exc
    return boto3.Session(profile_name=profile, region_name=region).client("s3")


class DeploymentRunner:
    """Execute one validated manifest from lifecycle preflight to completion."""

    def __init__(self, args: argparse.Namespace, manifest: DeploymentManifest) -> None:
        self.args = args
        self.manifest = manifest
        self.environment = args.environment
        self.region = args.region
        self.profile = args.profile
        self.release_id = args.release_id or datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
        self.context_path = _context_path(args.context_file, self.environment)
        self.selected = manifest.select_stack_ids(args.stack, args.start_stack)
        self.overrides = parse_overrides(args.overrides)
        self.sam_s3_prefix = args.s3_prefix or f"opsfusion-sam-{self.release_id}"
        self.completed_steps: set[str] = set()
        self.deployed: set[str] = set()
        self.agentcore_policy_was_supplied = False
        self.context = load_context(self.context_path)
        self.context.update(
            {
                "EnvironmentName": self.environment,
                "ENVIRONMENT_NAME": self.environment,
                "DeploymentContractVersion": args.deployment_contract_version,
                "ReleaseId": self.release_id,
                "ModelId": args.model_id,
            }
        )
        self.child_env = os.environ.copy()
        self.child_env.update(
            {
                "AWS_REGION": self.region,
                "AWS_DEFAULT_REGION": self.region,
                "ENVIRONMENT_NAME": self.environment,
                "RELEASE_ID": self.release_id,
                "DEPLOYMENT_CONTRACT_VERSION": args.deployment_contract_version,
                "MODEL_ID": args.model_id,
                "SAM_S3_PREFIX": self.sam_s3_prefix,
            }
        )
        if self.profile:
            self.child_env["AWS_PROFILE"] = self.profile

    def validate_handlers(self) -> None:
        """Fail closed if a hand-built manifest bypasses loader validation."""

        unknown = sorted(
            {step.handler for step in self.manifest.steps} - ALLOWED_LIFECYCLE_HANDLERS
        )
        if unknown:
            raise SystemExit(
                "deployment manifest contains unsupported lifecycle handler(s): "
                + ", ".join(unknown)
            )

    def _base_overrides(self) -> dict[str, str]:
        return {
            "DeploymentContractVersion": self.args.deployment_contract_version,
            "ReleaseId": self.release_id,
            "ModelId": self.args.model_id,
            **self.overrides,
        }

    def _adapter_command(
        self,
        stack_id: str,
        *,
        extra_overrides: dict[str, str] | None = None,
    ) -> list[str]:
        command = [
            sys.executable,
            str(SAM_DEPLOY),
            "--manifest",
            str(self.manifest.path),
            "--environment",
            self.environment,
            "--region",
            self.region,
            "--context-file",
            str(self.context_path),
            "--stack",
            stack_id,
            "--sam-command",
            self.args.sam_command,
            "--s3-prefix",
            self.sam_s3_prefix,
        ]
        if self.profile:
            command.extend(["--profile", self.profile])
        if self.args.s3_bucket:
            command.extend(["--s3-bucket", self.args.s3_bucket])
        else:
            command.append("--resolve-s3")
        values = {**self._base_overrides(), **(extra_overrides or {})}
        for key, value in sorted(values.items()):
            command.extend(["--set", f"{key}={value}"])
        return command

    def deploy_stack(self, stack_id: str) -> None:
        """Delegate one stack write to the SAM-only adapter."""

        if stack_id == "04-agentcore":
            self.agentcore_policy_was_supplied = bool(
                str(self.context.get("CF_OUT_PolicyEngineArn") or "").strip()
            )
        _run(self._adapter_command(stack_id), env=self.child_env)
        self.context = load_context(self.context_path)

    def run_tests(self) -> None:
        _run([sys.executable, "-m", "pytest", "-q"], env=self.child_env)

    def validate_contracts(self) -> None:
        _run(
            [sys.executable, str(VALIDATE), "--manifest", str(self.manifest.path)],
            env=self.child_env,
        )

    def check_aws_identity(self) -> None:
        _run(
            ["aws", "--region", self.region, "sts", "get-caller-identity"],
            env=self.child_env,
        )

    def build_web(self) -> None:
        _run(["npm", "run", "build"], env=self.child_env, cwd=ROOT / "apps" / "web")

    def finalize_agentcore_policy(self) -> None:
        """Attach the first-pass PolicyEngine output through a second SAM pass."""

        if self.agentcore_policy_was_supplied:
            print("AgentCore policy engine context already existed; skipping second pass")
            return
        policy_engine_arn = str(self.context.get("CF_OUT_PolicyEngineArn") or "").strip()
        if not policy_engine_arn:
            raise RuntimeError("04-agentcore did not provide PolicyEngineArn for finalization")
        _run(
            self._adapter_command(
                "04-agentcore",
                extra_overrides={"PolicyEngineArn": policy_engine_arn},
            ),
            env=self.child_env,
        )
        self.context = load_context(self.context_path)

    def _save_context_value(self, key: str, value: str) -> None:
        self.context[key] = value
        save_context(self.context_path, self.context)

    def publish_runbooks(self) -> None:
        """Publish versioned runbooks after the knowledge bucket exists."""

        if self.args.skip_artifacts:
            print("Skipping runbook publication")
            return
        bucket = str(self.context.get("CF_OUT_RunbookBucketName") or "").strip()
        if not bucket:
            raise RuntimeError("03-knowledge did not provide RunbookBucketName")
        client = _s3_client(self.region, self.profile)
        for path in sorted((ROOT / "knowledge" / "runbooks").glob("*.md")):
            client.upload_file(
                str(path),
                bucket,
                f"runbooks/v1/{path.name}",
                ExtraArgs={"ContentType": "text/markdown"},
            )
        self._save_context_value("RunbookReleaseId", self.release_id)

    def publish_web(self) -> None:
        """Publish the built web bundle after the web bucket exists."""

        if self.args.skip_artifacts:
            print("Skipping web artifact publication")
            return
        bucket = str(self.context.get("CF_OUT_WebArtifactBucketName") or "").strip()
        if not bucket:
            raise RuntimeError("07-web did not provide WebArtifactBucketName")
        dist = ROOT / "apps" / "web" / "dist"
        if not (dist / "index.html").is_file():
            raise RuntimeError("apps/web/dist/index.html is missing")
        client = _s3_client(self.region, self.profile)
        for path in sorted(item for item in dist.rglob("*") if item.is_file()):
            key = path.relative_to(dist).as_posix()
            content_type = {
                ".html": "text/html",
                ".js": "text/javascript",
                ".css": "text/css",
            }.get(path.suffix, "application/octet-stream")
            client.upload_file(
                str(path),
                bucket,
                key,
                ExtraArgs={
                    "ContentType": content_type,
                    "CacheControl": "no-cache" if key == "index.html" else "max-age=31536000",
                },
            )
        client.put_object(
            Bucket=bucket,
            Key="release.json",
            Body=(
                json.dumps(
                    {"release_id": self.release_id, "environment": self.environment},
                    sort_keys=True,
                )
                + "\n"
            ).encode(),
            ContentType="application/json",
        )
        self._save_context_value("WebArtifactUri", f"s3://{bucket}/")

    def reconcile_registry(self) -> None:
        """Run the explicit registry governance action when requested."""

        if not self.args.reconcile_registry:
            print("Skipping Registry reconciliation")
            return
        command = [
            sys.executable,
            "-m",
            "registry.provision",
            "--region",
            self.region,
            "--environment",
            self.environment,
            "--records",
            "--context-file",
            str(self.context_path),
        ]
        if self.profile:
            command.extend(["--profile", self.profile])
        if self.args.submit_registry:
            command.append("--submit")
        if self.args.approve_registry:
            command.append("--approve")
        _run(command, env=self.child_env)
        self.context = load_context(self.context_path)

    def _skip_step(self, step: LifecycleStep) -> bool:
        if step.handler == "run_tests":
            return self.args.skip_tests
        if step.handler == "validate_contracts":
            return self.args.skip_validation
        if step.handler == "build_web":
            return self.args.skip_web
        if step.handler in {"publish_runbooks", "publish_web"}:
            return self.args.skip_artifacts
        if step.handler == "reconcile_registry":
            return not self.args.reconcile_registry
        return False

    def execute_step(self, step: LifecycleStep) -> None:
        """Execute one manifest step once, honoring safe skip switches."""

        if step.step_id in self.completed_steps:
            return
        self.completed_steps.add(step.step_id)
        if self._skip_step(step):
            print(f"Skipping lifecycle step: {step.step_id}")
            return
        print(f"\n==> Lifecycle step: {step.step_id}")
        getattr(self, step.handler)()

    def plan(self) -> None:
        """Print plans without credentials, AWS reads, builds, or writes."""

        plans: list[dict[str, Any]] = []
        for stack_id in self.selected:
            plan, _ = build_plan(
                stack_id,
                environment=self.environment,
                context=self.context,
                overrides=self._base_overrides(),
                allow_unresolved=True,
                manifest=self.manifest,
            )
            plans.append(plan.to_dict())
        if self.args.s3_bucket:
            artifact_mode = "s3-bucket"
        elif self.args.resolve_s3:
            artifact_mode = "resolve-s3"
        else:
            artifact_mode = "unspecified (deployment requires --s3-bucket or --resolve-s3)"
        print(
            json.dumps(
                {
                    "environment": self.environment,
                    "region": self.region,
                    "manifest": str(self.manifest.path),
                    "context_file": str(self.context_path),
                    "artifact_mode": artifact_mode,
                    "stacks": plans,
                },
                indent=2,
                sort_keys=True,
            )
        )

    def run(self) -> None:
        self.validate_handlers()
        if self.args.s3_bucket and self.args.resolve_s3:
            raise SystemExit("--s3-bucket and --resolve-s3 cannot be used together")
        if self.args.plan:
            self.plan()
            return
        if bool(self.args.s3_bucket) == bool(self.args.resolve_s3):
            raise SystemExit("choose exactly one of --s3-bucket or --resolve-s3")

        for stack_id in self.selected:
            for step in self.manifest.steps_before(stack_id):
                self.execute_step(step)
            print(f"\n==> Deploying stack: {stack_id}")
            self.deploy_stack(stack_id)
            self.deployed.add(stack_id)
            for step in self.manifest.steps_after(stack_id, self.deployed):
                self.execute_step(step)

        print("\n==> Deployment complete")
        print(f"Environment: {self.environment}")
        print(f"Region: {self.region}")
        print(f"Deployment context: {self.context_path}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST_PATH)
    parser.add_argument("--environment", default=os.environ.get("ENVIRONMENT_NAME", "dev"))
    parser.add_argument(
        "--region",
        default=os.environ.get("AWS_REGION", os.environ.get("AWS_DEFAULT_REGION", "us-east-1")),
    )
    parser.add_argument("--profile", default=os.environ.get("AWS_PROFILE"))
    parser.add_argument("--release-id", default=os.environ.get("RELEASE_ID"))
    parser.add_argument("--deployment-contract-version", default="opsfusion.v1")
    parser.add_argument("--model-id", default=os.environ.get("MODEL_ID", "us.amazon.nova-2-lite-v1:0"))
    parser.add_argument("--context-file", type=Path)
    parser.add_argument("--stack")
    parser.add_argument("--from", dest="start_stack")
    parser.add_argument("--set", dest="overrides", action="append", default=[], metavar="KEY=VALUE")
    parser.add_argument("--s3-bucket")
    parser.add_argument("--s3-prefix", default=os.environ.get("SAM_S3_PREFIX"))
    parser.add_argument("--resolve-s3", action="store_true")
    parser.add_argument("--sam-command", default=os.environ.get("SAM_COMMAND", "sam"))
    parser.add_argument("--skip-tests", action="store_true")
    parser.add_argument("--skip-validation", action="store_true")
    parser.add_argument("--skip-web", action="store_true")
    parser.add_argument("--skip-artifacts", action="store_true")
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--reconcile-registry", action="store_true")
    parser.add_argument("--submit-registry", action="store_true")
    parser.add_argument("--approve-registry", action="store_true")
    return parser


def _require_tools(args: argparse.Namespace, selected: tuple[str, ...]) -> None:
    for command in ("aws", args.sam_command):
        if shutil.which(command) is None:
            raise SystemExit(f"{command} is required for deployment")
    if not args.skip_web and any(stack in selected for stack in ("06-application", "07-web")):
        if shutil.which("npm") is None:
            raise SystemExit("npm is required for the web lifecycle step")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        manifest = load_manifest(args.manifest)
        selected = manifest.select_stack_ids(args.stack, args.start_stack)
        # Parse once here so malformed --set values fail before any lifecycle
        # action or subprocess is started.
        parse_overrides(args.overrides)
    except (OSError, ValueError, RuntimeError) as exc:
        raise SystemExit(str(exc)) from exc
    if not args.plan:
        _require_tools(args, selected)
    DeploymentRunner(args, manifest).run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

