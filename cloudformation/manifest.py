#!/usr/bin/env python3
"""Load and validate the OpsFusion deployment manifest.

The manifest is the deployment control plane.  It owns stack identifiers,
template/configuration pairing, dependency edges, stable names, and the
allow-listed lifecycle actions that run around stack boundaries.  The loader
performs all structural validation before an orchestrator or adapter can make
an AWS call.

Stack resources remain independent.  Ordinary CloudFormation outputs are
passed through a local deployment context rather than through nested stacks or
CloudFormation exports/imports.  The actual stack write path lives in
``cloudformation/sam_deploy.py``; this module does not call AWS.
"""

from __future__ import annotations

import heapq
import re
from dataclasses import dataclass
from pathlib import Path
from string import Formatter
from typing import Any, Iterable

try:
    import yaml
except ImportError:  # pragma: no cover - deployment dependencies include PyYAML.
    yaml = None


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MANIFEST_PATH = ROOT / "infrastructure" / "cloudformation" / "deployment.yaml"

_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*$")
_ALLOWED_NAME_FIELDS = {"name", "environment", "id"}

# These names are the only lifecycle operations the OpsFusion orchestrator
# will execute.  A manifest cannot select arbitrary Python attributes.
ALLOWED_LIFECYCLE_HANDLERS = frozenset(
    {
        "run_tests",
        "validate_contracts",
        "check_aws_identity",
        "build_web",
        "finalize_agentcore_policy",
        "publish_runbooks",
        "publish_web",
        "reconcile_registry",
    }
)


@dataclass(frozen=True, slots=True)
class StackDefinition:
    """One independent stack and its derived parameter configuration."""

    stack_id: str
    template_path: Path
    config_path: Path
    depends_on: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class LifecycleStep:
    """An allow-listed action positioned around stack boundaries."""

    step_id: str
    handler: str
    after: tuple[str, ...]
    before: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class DeploymentManifest:
    """Validated deployment metadata and graph operations."""

    path: Path
    version: int
    name: str
    stack_name_pattern: str
    stacks: tuple[StackDefinition, ...]
    steps: tuple[LifecycleStep, ...]

    @property
    def stack_ids(self) -> tuple[str, ...]:
        """Return a stable topological order.

        Dependencies determine eligibility.  The original manifest position
        breaks ties between independent stacks, making full and targeted runs
        deterministic without turning the manifest into a hard-coded list.
        """

        positions = {stack.stack_id: index for index, stack in enumerate(self.stacks)}
        dependencies = {stack.stack_id: set(stack.depends_on) for stack in self.stacks}
        dependents: dict[str, list[str]] = {stack.stack_id: [] for stack in self.stacks}
        for stack in self.stacks:
            for dependency in stack.depends_on:
                dependents[dependency].append(stack.stack_id)

        ready = [(positions[stack_id], stack_id) for stack_id, deps in dependencies.items() if not deps]
        heapq.heapify(ready)
        order: list[str] = []
        while ready:
            _, stack_id = heapq.heappop(ready)
            order.append(stack_id)
            for dependent in dependents[stack_id]:
                dependencies[dependent].remove(stack_id)
                if not dependencies[dependent]:
                    heapq.heappush(ready, (positions[dependent], dependent))

        if len(order) != len(self.stacks):
            raise ValueError("deployment manifest contains a dependency cycle")
        return tuple(order)

    def definition(self, stack_id: str) -> StackDefinition:
        """Return one stack definition with a useful unknown-ID error."""

        for stack in self.stacks:
            if stack.stack_id == stack_id:
                return stack
        choices = ", ".join(self.stack_ids)
        raise ValueError(f"unknown stack {stack_id}; choose from {choices}")

    def stack_name(self, environment: str, stack_id: str) -> str:
        """Build the stable CloudFormation stack name for an environment."""

        self.definition(stack_id)
        try:
            return self.stack_name_pattern.format(
                name=self.name,
                environment=environment,
                id=stack_id,
            )
        except (KeyError, IndexError, ValueError) as exc:
            raise ValueError(
                f"invalid stack_name_pattern in {self.path}: {self.stack_name_pattern!r}"
            ) from exc

    def predecessors(self, stack_id: str) -> tuple[str, ...]:
        """Return all transitive predecessors in canonical order."""

        self.definition(stack_id)
        needed: set[str] = set()

        def visit(current: str) -> None:
            for dependency in self.definition(current).depends_on:
                if dependency not in needed:
                    needed.add(dependency)
                    visit(dependency)

        visit(stack_id)
        return tuple(candidate for candidate in self.stack_ids if candidate in needed)

    # ``dependencies`` was the original OpsFusion method name.  Keep it as a
    # compatibility alias while using the clearer reference-repo terminology.
    def dependencies(self, stack_id: str) -> tuple[str, ...]:
        return self.predecessors(stack_id)

    def select_stack_ids(self, selected: str | None = None, start: str | None = None) -> tuple[str, ...]:
        """Select all stacks, one stack, or a downstream slice."""

        if selected and start:
            raise ValueError("--stack and --from cannot be used together")
        if selected:
            self.definition(selected)
            return (selected,)
        if not start:
            return self.stack_ids

        self.definition(start)
        selected_ids = {start}
        changed = True
        while changed:
            changed = False
            for stack in self.stacks:
                if stack.stack_id not in selected_ids and any(
                    dependency in selected_ids for dependency in stack.depends_on
                ):
                    selected_ids.add(stack.stack_id)
                    changed = True
        return tuple(stack_id for stack_id in self.stack_ids if stack_id in selected_ids)

    # Compatibility alias used by the previous implementation.
    def selected(self, stack: str | None = None, start: str | None = None) -> tuple[str, ...]:
        return self.select_stack_ids(stack, start)

    def steps_before(self, stack_id: str) -> tuple[LifecycleStep, ...]:
        """Return steps that run immediately before a stack boundary."""

        self.definition(stack_id)
        return tuple(
            step for step in self.steps if stack_id in step.before and not step.after
        )

    def steps_after(
        self,
        stack_id: str,
        deployed: Iterable[str] = (),
    ) -> tuple[LifecycleStep, ...]:
        """Return eligible post-stack actions whose prerequisites are complete."""

        self.definition(stack_id)
        deployed_ids = set(deployed)
        return tuple(
            step
            for step in self.steps
            if stack_id in step.after and set(step.after).issubset(deployed_ids | {stack_id})
        )


def _as_string(value: Any, *, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"manifest field {field} must be a non-empty string")
    return value.strip()


def _as_string_list(value: Any, *, field: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not item.strip() for item in value
    ):
        raise ValueError(f"manifest field {field} must be a list of non-empty strings")
    return tuple(item.strip() for item in value)


def _relative_path(root: Path, value: Any, *, field: str) -> Path:
    """Resolve a manifest path while preventing directory traversal."""

    relative = Path(_as_string(value, field=field))
    if relative.is_absolute():
        raise ValueError(f"manifest field {field} must be relative to {root}")
    resolved = (root / relative).resolve()
    try:
        resolved.relative_to(root.resolve())
    except ValueError as exc:
        raise ValueError(
            f"manifest field {field} escapes the manifest directory: {relative}"
        ) from exc
    return resolved


def _validate_name_pattern(pattern: str, path: Path) -> None:
    try:
        fields = list(Formatter().parse(pattern))
    except ValueError as exc:
        raise ValueError(f"invalid stack_name_pattern in {path}: {pattern!r}") from exc
    for _, field_name, format_spec, conversion in fields:
        if field_name is not None and (
            field_name not in _ALLOWED_NAME_FIELDS or format_spec or conversion
        ):
            raise ValueError(
                "stack_name_pattern may only use {name}, {environment}, and {id}: "
                f"{pattern!r}"
            )


def _load_stacks(payload: dict[str, Any], root: Path) -> tuple[StackDefinition, ...]:
    raw_stacks = payload.get("stacks")
    if not isinstance(raw_stacks, list) or not raw_stacks:
        raise ValueError("manifest field stacks must be a non-empty list")

    stacks: list[StackDefinition] = []
    seen: set[str] = set()
    for index, raw_stack in enumerate(raw_stacks):
        if not isinstance(raw_stack, dict):
            raise ValueError(f"manifest stacks[{index}] must be a mapping")
        stack_id = _as_string(raw_stack.get("id"), field=f"stacks[{index}].id")
        if not _IDENTIFIER.fullmatch(stack_id):
            raise ValueError(f"invalid stack id {stack_id!r}")
        if stack_id in seen:
            raise ValueError(f"duplicate stack id {stack_id}")
        seen.add(stack_id)

        template_path = _relative_path(
            root,
            raw_stack.get("template"),
            field=f"stacks[{index}].template",
        )
        if not template_path.is_file():
            raise ValueError(f"missing stack template for {stack_id}: {template_path}")
        config_path = template_path.with_suffix(".json")
        if not config_path.is_file():
            raise ValueError(f"missing derived stack configuration for {stack_id}: {config_path}")

        depends_on = _as_string_list(
            raw_stack.get("depends_on", []),
            field=f"stacks[{index}].depends_on",
        )
        if stack_id in depends_on:
            raise ValueError(f"stack {stack_id} cannot depend on itself")
        if len(set(depends_on)) != len(depends_on):
            raise ValueError(f"stack {stack_id} contains duplicate dependencies")
        stacks.append(StackDefinition(stack_id, template_path, config_path, depends_on))

    known = {stack.stack_id for stack in stacks}
    for stack in stacks:
        unknown = set(stack.depends_on) - known
        if unknown:
            raise ValueError(
                f"stack {stack.stack_id} depends on unknown stack(s): "
                f"{', '.join(sorted(unknown))}"
            )

    manifest = DeploymentManifest(
        path=Path("<memory>"),
        version=1,
        name="manifest",
        stack_name_pattern="{id}",
        stacks=tuple(stacks),
        steps=(),
    )
    _ = manifest.stack_ids
    return tuple(stacks)


def _load_steps(payload: dict[str, Any], stack_ids: set[str]) -> tuple[LifecycleStep, ...]:
    raw_steps = payload.get("steps", [])
    if not isinstance(raw_steps, list):
        raise ValueError("manifest field steps must be a list")

    steps: list[LifecycleStep] = []
    seen: set[str] = set()
    for index, raw_step in enumerate(raw_steps):
        if not isinstance(raw_step, dict):
            raise ValueError(f"manifest steps[{index}] must be a mapping")
        step_id = _as_string(raw_step.get("id"), field=f"steps[{index}].id")
        handler = _as_string(raw_step.get("handler"), field=f"steps[{index}].handler")
        if not _IDENTIFIER.fullmatch(step_id):
            raise ValueError(f"invalid lifecycle step id {step_id!r}")
        if step_id in seen:
            raise ValueError(f"duplicate lifecycle step id {step_id}")
        if handler not in ALLOWED_LIFECYCLE_HANDLERS:
            raise ValueError(f"unsupported lifecycle handler {handler!r}")
        seen.add(step_id)

        after = _as_string_list(raw_step.get("after", []), field=f"steps[{index}].after")
        before = _as_string_list(raw_step.get("before", []), field=f"steps[{index}].before")
        if not after and not before:
            raise ValueError(f"lifecycle step {step_id} must specify after and/or before")
        unknown = (set(after) | set(before)) - stack_ids
        if unknown:
            raise ValueError(
                f"lifecycle step {step_id} references unknown stack(s): "
                f"{', '.join(sorted(unknown))}"
            )
        steps.append(LifecycleStep(step_id, handler, after, before))
    return tuple(steps)


def _validate_step_boundaries(manifest: DeploymentManifest) -> None:
    positions = {stack_id: index for index, stack_id in enumerate(manifest.stack_ids)}
    for step in manifest.steps:
        if step.after and step.before:
            latest_after = max(positions[stack_id] for stack_id in step.after)
            earliest_before = min(positions[stack_id] for stack_id in step.before)
            if latest_after >= earliest_before:
                raise ValueError(
                    f"lifecycle step {step.step_id} is placed across an invalid stack boundary"
                )


def load_manifest(path: str | Path = DEFAULT_MANIFEST_PATH) -> DeploymentManifest:
    """Read, validate, and return the deployment manifest model."""

    manifest_path = Path(path).expanduser().resolve()
    if yaml is None:
        raise RuntimeError("PyYAML is required to load the deployment manifest")
    payload = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"deployment manifest must contain a mapping: {manifest_path}")
    if payload.get("version") != 1:
        raise ValueError(
            f"unsupported deployment manifest version {payload.get('version')!r}; expected 1"
        )

    name = _as_string(payload.get("name"), field="name")
    stack_name_pattern = _as_string(
        payload.get("stack_name_pattern"), field="stack_name_pattern"
    )
    _validate_name_pattern(stack_name_pattern, manifest_path)

    stack_tuple = _load_stacks(payload, manifest_path.parent)
    steps = _load_steps(payload, {stack.stack_id for stack in stack_tuple})
    manifest = DeploymentManifest(
        path=manifest_path,
        version=1,
        name=name,
        stack_name_pattern=stack_name_pattern,
        stacks=stack_tuple,
        steps=steps,
    )
    _validate_step_boundaries(manifest)
    return manifest


__all__ = [
    "ALLOWED_LIFECYCLE_HANDLERS",
    "DEFAULT_MANIFEST_PATH",
    "DeploymentManifest",
    "LifecycleStep",
    "StackDefinition",
    "load_manifest",
]

