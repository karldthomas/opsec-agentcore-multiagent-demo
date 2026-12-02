from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from cloudformation import sam_deploy
from cloudformation.manifest import load_manifest
from cloudformation.scripts.replace_environment_vars import resolve_configuration


ROOT = Path(__file__).parents[1]


def test_manifest_derives_configs_and_places_opsfusion_lifecycle_steps() -> None:
    manifest = load_manifest()

    assert manifest.stack_ids == (
        "00-foundation",
        "01-state",
        "02-simulator",
        "03-knowledge",
        "04-agentcore",
        "05-workflow",
        "06-application",
        "07-web",
        "08-observability-evaluation",
    )
    assert manifest.definition("06-application").config_path.name == "06-application.json"
    assert [step.handler for step in manifest.steps_before("06-application")] == ["build_web"]
    assert [step.handler for step in manifest.steps_after("04-agentcore", {"04-agentcore"})] == [
        "finalize_agentcore_policy"
    ]
    assert [step.handler for step in manifest.steps_after("07-web", {"07-web"})] == [
        "publish_web"
    ]


def test_configuration_precedence_is_override_context_environment_then_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VALUE_FROM_ENV", "environment")
    resolved = resolve_configuration(
        {
            "Configuration": [
                {"Key": "OverrideValue", "Value": "${VALUE_FROM_CONTEXT}", "Default": "default"},
                {"Key": "EnvironmentValue", "Value": "${VALUE_FROM_ENV}", "Default": "default"},
                {"Key": "DefaultValue", "Value": "${MISSING}", "Default": "default"},
            ]
        },
        context={"VALUE_FROM_CONTEXT": "context"},
        overrides={"VALUE_FROM_CONTEXT": "override"},
    )
    assert {entry["Key"]: entry["Value"] for entry in resolved["Configuration"]} == {
        "OverrideValue": "override",
        "EnvironmentValue": "environment",
        "DefaultValue": "default",
    }


def test_sam_adapter_builds_and_deploys_native_template_through_sam(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    commands: list[list[str]] = []

    class FakeCloudFormation:
        def describe_stacks(self, *, StackName: str):
            return {"Stacks": [{"Outputs": []}]}

    def fake_run(command, **kwargs):
        command = list(command)
        commands.append(command)
        if len(command) > 1 and command[1] == "build":
            build_dir = Path(command[command.index("--build-dir") + 1])
            build_dir.mkdir(parents=True, exist_ok=True)
            build_dir.joinpath("template.yaml").write_text(
                "AWSTemplateFormatVersion: '2010-09-09'\n",
                encoding="utf-8",
            )
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(sam_deploy, "_boto3_client", lambda region, profile=None: FakeCloudFormation())
    monkeypatch.setattr(sam_deploy.subprocess, "run", fake_run)

    result = sam_deploy.main(
        [
            "--environment",
            "test",
            "--stack",
            "00-foundation",
            "--resolve-s3",
            "--build-dir",
            str(tmp_path / "build"),
            "--cache-dir",
            str(tmp_path / "cache"),
            "--context-file",
            str(tmp_path / "context.json"),
        ]
    )

    assert result == 0
    assert [command[:2] for command in commands] == [["sam", "build"], ["sam", "deploy"]]
    assert not any(command[:3] == ["aws", "cloudformation", "deploy"] for command in commands)


def test_lambda_staging_excludes_repository_unrelated_files(tmp_path: Path) -> None:
    source, original_code_uri = sam_deploy._stage_source("02-simulator", tmp_path)
    staged_template = sam_deploy._stage_template(
        ROOT / "infrastructure" / "cloudformation" / "stacks" / "02-simulator.yaml",
        tmp_path,
        source,
        original_code_uri,
    )

    assert (source / "simulator" / "api.py").is_file()
    assert (source / "gateway" / "lambda_handler.py").is_file()
    assert (source / "requirements.txt").is_file()
    assert not (source / "tests").exists()
    assert not (source / "docs").exists()
    assert "CodeUri: " + original_code_uri not in staged_template.read_text(encoding="utf-8")


def test_manifest_rejects_unsupported_lifecycle_handlers(tmp_path: Path) -> None:
    stacks = tmp_path / "stacks"
    stacks.mkdir()
    (stacks / "a.yaml").write_text("Parameters:\n  Name: {Type: String}\n", encoding="utf-8")
    (stacks / "a.json").write_text(
        '{"Configuration": [{"Key": "Name", "Value": "x"}]}\n',
        encoding="utf-8",
    )
    manifest_path = tmp_path / "deployment.yaml"
    manifest_path.write_text(
        """version: 1
name: example
stack_name_pattern: "{name}-{environment}-{id}"
stacks:
  - id: a
    template: stacks/a.yaml
    depends_on: []
steps:
  - id: bad
    handler: run_arbitrary_python
    before: [a]
""",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="unsupported lifecycle handler"):
        load_manifest(manifest_path)

