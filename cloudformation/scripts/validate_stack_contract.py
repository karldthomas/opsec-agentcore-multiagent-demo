#!/usr/bin/env python3
"""Validate one CloudFormation/SAM template against its JSON config.

The OpsFusion templates use both compact inline parameter declarations and
expanded YAML blocks.  The small parser below intentionally inspects only the
top-level ``Parameters`` section, so it remains independent of CloudFormation
intrinsic-tag parsing while still handling both forms.
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path


TOP_LEVEL = re.compile(r"^[A-Za-z][A-Za-z0-9-]*:\s*")
PARAMETER = re.compile(r"^  ([A-Za-z][A-Za-z0-9-]*):\s*(.*)$")


def _parameter_entries(template: str) -> dict[str, list[str]]:
    entries: dict[str, list[str]] = {}
    in_parameters = False
    current: str | None = None
    for line in template.splitlines():
        if line == "Parameters:":
            in_parameters = True
            current = None
            continue
        if in_parameters and line and not line.startswith(" ") and TOP_LEVEL.match(line):
            break
        if not in_parameters:
            continue
        match = PARAMETER.match(line)
        if match and not line.startswith("    "):
            current = match.group(1)
            entries[current] = [match.group(2)]
        elif current is not None:
            entries[current].append(line.strip())
    return entries


def parameter_names(template: str) -> set[str]:
    return set(_parameter_entries(template))


def required_parameter_names(template: str) -> set[str]:
    required: set[str] = set()
    for name, lines in _parameter_entries(template).items():
        if not any("Default:" in line for line in lines):
            required.add(name)
    return required


def validate(template_path: str | Path, config_path: str | Path) -> list[str]:
    template = Path(template_path).read_text(encoding="utf-8")
    config = json.loads(Path(config_path).read_text(encoding="utf-8"))
    if not isinstance(config, dict) or not isinstance(config.get("Configuration"), list):
        return [f"{config_path} must contain a Configuration array"]

    declared = parameter_names(template)
    configured = {
        str(entry.get("Key"))
        for entry in config["Configuration"]
        if isinstance(entry, dict) and entry.get("CreateParameter", True) is not False
    }
    errors = [
        f"configuration parameter {name} is not declared in the template"
        for name in sorted(configured - declared)
    ]
    errors.extend(
        f"required template parameter {name} is missing from configuration"
        for name in sorted(required_parameter_names(template) - configured)
    )
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("template")
    parser.add_argument("config")
    args = parser.parse_args(argv)
    errors = validate(args.template, args.config)
    if errors:
        for error in errors:
            print(error)
        return 1
    print("valid")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

