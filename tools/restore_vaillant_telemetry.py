#!/usr/bin/env python3
"""Prepare or restore the myPyllant telemetry patch without rewriting upstream code."""

import argparse
import ast
from copy import copy
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from textwrap import dedent


ROOT = Path(__file__).resolve().parents[1]
PATCH = ROOT / "patches" / "mypyllant"
REGRESSION_TEST = ROOT / "tests" / "test_vaillant_energy.py"
RUNTIME_TEST = ROOT / "tools" / "check_vaillant_runtime.py"
HELPER = "electrical_energy_summary"
HOOK = "extra_state_attributes"
VERSION = re.compile(r"(v\d+\.\d+\.\d+)(?:\.[1-9]\d*)?")


class PatchError(Exception):
    """A candidate cannot be prepared or safely installed."""


def upstream_version_key(tag):
    """Order stable upstream tags numerically (v0.9.30 follows v0.9.9)."""
    return tuple(int(part) for part in tag[1:].split("."))


def require_preserved_patches(version, profile):
    """The Data Act generation of the fork must always retain both protocol patches."""
    if upstream_version_key(version) < (0, 9, 28):
        return
    for key in ("holiday_patch", "data_act_history_patch"):
        name = profile.get(key)
        if not isinstance(name, str) or Path(name).name != name or not (PATCH / name).is_file():
            raise PatchError(f"{version} requires a reviewed {key}")


def named_class(tree, name):
    matches = [node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == name]
    if len(matches) != 1:
        raise PatchError(f"Expected exactly one top-level {name} class")
    return matches[0]


def tree_hash(*nodes):
    return hashlib.sha256("\n".join(ast.dump(node) for node in nodes).encode()).hexdigest()


def inspect_sensor(source, hook_source):
    tree = ast.parse(source, filename="sensor.py")
    cls = named_class(tree, "EfficiencySensor")
    hooks = [node for node in cls.body if getattr(node, "name", None) == HOOK]
    expected_hook, = ast.parse(dedent(hook_source)).body
    if hooks and (len(hooks) != 1 or ast.dump(hooks[0]) != ast.dump(expected_hook)):
        raise PatchError("EfficiencySensor defines a different extra_state_attributes hook")
    imports = [
        node for node in tree.body if isinstance(node, (ast.Import, ast.ImportFrom))
        and (isinstance(node, ast.ImportFrom) and node.level == 1 and node.module == "energy"
             or any((alias.asname or alias.name.split(".")[0]) == HELPER for alias in node.names))
    ]
    expected_import, = ast.parse(f"from .energy import {HELPER}").body
    if imports and (len(imports) != 1 or ast.dump(imports[0]) != ast.dump(expected_import)):
        raise PatchError("Conflicting energy import in sensor.py")
    if any(isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store) and node.id == HELPER
           for node in ast.walk(tree)):
        raise PatchError(f"sensor.py already binds {HELPER}")
    base = copy(cls)
    base.body = [node for node in cls.body if node not in hooks]
    return tree, base, bool(imports), bool(hooks)


def describe(component):
    manifest = json.loads((component / "manifest.json").read_bytes())
    version = VERSION.fullmatch(manifest.get("version", ""))
    if manifest.get("domain") != "mypyllant" or version is None:
        raise PatchError("Expected a mypyllant manifest with a recognized version")
    source = (component / "sensor.py").read_bytes().decode("utf-8")
    hook_source = (PATCH / "efficiency_sensor.py.inc").read_text(encoding="utf-8")
    tree, sensor_class, imported, hooked = inspect_sensor(source, hook_source)
    coordinator = ast.parse((component / "coordinator.py").read_bytes(), filename="coordinator.py")
    contract = {
        "requirements": manifest.get("requirements"),
        "sensor": tree_hash(sensor_class),
        "coordinator": tree_hash(named_class(coordinator, "SystemCoordinator"),
                                 named_class(coordinator, "DailyDataCoordinator")),
    }
    return version[1], contract, source, hook_source, tree, sensor_class, imported, hooked


def stage_reviewed_patch(component, version, patch_file, required_file, label):
    """Apply a reviewed patch once, refusing conflicts or partial application."""
    patch_bytes = patch_file.read_bytes().replace(b"\r\n", b"\n")
    command = [
        "git", "-c", "core.autocrlf=false", "apply", "--no-index", "--ignore-space-change", "-p3",
    ]
    # Upstream archives are staged inside the temporary repository used to fetch the tag.
    # Ignore its Git metadata so apply interprets paths relative to the component.
    environment = {**os.environ, "GIT_CEILING_DIRECTORIES": str(component.parent)}
    already_applied = subprocess.run(
        [*command, "--check", "--reverse"],
        cwd=component, env=environment, input=patch_bytes, capture_output=True,
    )
    helper_present = (component / required_file).is_file()
    if already_applied.returncode == 0 and helper_present:
        return False
    result = subprocess.run(
        command, cwd=component, env=environment, input=patch_bytes, capture_output=True,
    )
    if result.returncode or not (component / required_file).is_file():
        error = result.stderr.decode(errors="replace").strip()
        raise PatchError(f"{version} changed the reviewed {label} integration: {error}")
    return True


def stage_patch(component, profiles=None):
    if profiles is None:
        profiles = json.loads((PATCH / "compatibility.json").read_bytes())
    version, contract, source, hook, tree, base, imported, hooked = describe(component)
    profile = profiles.get(version)
    if profile is None:
        raise PatchError(f"{version} has no approved compatibility profile")
    require_preserved_patches(version, profile)
    for key, actual in contract.items():
        if actual != profile.get(key):
            raise PatchError(f"{version} changed the reviewed {key} contract")

    canonical = (PATCH / "energy.py").read_bytes().replace(b"\r\n", b"\n")
    energy = component / "energy.py"
    if energy.exists() and energy.read_bytes().replace(b"\r\n", b"\n") != canonical:
        raise PatchError("energy.py differs from the telemetry helper")

    newline = "\r\n" if "\r\n" in source else "\n"
    lines = source.splitlines(keepends=True)
    insertions = []
    if not imported:
        anchors = [node for node in tree.body if isinstance(node, ast.ImportFrom)
                   and node.level == 1 and node.module == "const"
                   and any(alias.name == "DOMAIN" and alias.asname is None for alias in node.names)]
        if len(anchors) != 1:
            raise PatchError("Missing or ambiguous relative DOMAIN import anchor")
        insertions.append((anchors[0].end_lineno, f"from .energy import {HELPER}" + newline))
    if not hooked:
        methods = [node for node in base.body if isinstance(node, ast.FunctionDef)
                   and node.name == "energy_consumed" and node.decorator_list]
        if len(methods) != 1:
            raise PatchError("Missing or ambiguous EfficiencySensor.energy_consumed anchor")
        insertions.append((methods[0].decorator_list[0].lineno - 1, hook.replace("\n", newline) + newline))
    for offset, text in sorted(insertions, reverse=True):
        lines.insert(offset, text)
    if insertions:
        (component / "sensor.py").write_bytes("".join(lines).encode("utf-8"))
    missing_helper = not energy.exists()
    if missing_helper:
        energy.write_bytes(canonical)
    holiday_changed = False
    if version != "v0.9.21":
        holiday_changed = stage_reviewed_patch(
            component, version, PATCH / profile.get("holiday_patch", "native_holiday.patch"),
            "holiday.py", "holiday",
        )
    history_changed = False
    if history_patch := profile.get("data_act_history_patch"):
        history_changed = stage_reviewed_patch(
            component, version, PATCH / history_patch, "data_act.py", "Data Act history",
        )
    return bool(insertions) or missing_helper or holiday_changed or history_changed


def snapshot(root):
    """Hash the files that will be installed. Reject links and special files."""
    result = {}
    for directory, subdirs, files in os.walk(root, followlinks=False):
        parent = Path(directory)
        for name in subdirs + files:
            path = parent / name
            if path.is_symlink() or path.is_junction():
                raise PatchError(f"Linked path in integration: {path.relative_to(root)}")
        if "__pycache__" in subdirs:
            subdirs.remove("__pycache__")
        for name in files:
            path = parent / name
            if not path.is_file():
                raise PatchError(f"Special file in integration: {path.relative_to(root)}")
            result[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).digest()
    return result


def validate_candidate(component):
    for path in component.rglob("*.py"):
        compile(path.read_bytes(), str(path), "exec")
    env = dict(os.environ, MYPYLLANT_TEST_DIR=str(component))
    subprocess.run(
        [sys.executable, "-B", "-m", "unittest", "discover", "-s", str(REGRESSION_TEST.parent),
         "-p", REGRESSION_TEST.name],
        cwd=component.parent, env=env, check=True,
    )


def replace_directory(current, candidate, backup):
    if os.path.lexists(backup):
        raise PatchError(f"Backup already exists: {backup}")
    if backup.parent.stat().st_dev != current.parent.stat().st_dev:
        raise PatchError("The backup and integration must be on the same filesystem")
    current.rename(backup)
    try:
        candidate.rename(current)
    except BaseException:
        try:
            backup.rename(current)
        except OSError as error:
            raise PatchError(f"Rollback was blocked by the filesystem. Original is at {backup}") from error
        raise


def restore(component, *, output=None, backup=None, check=False, profiles=None, ha_version=None):
    if component.is_symlink() or component.is_junction():
        raise PatchError("Integration directory must not be a link")
    for path in (output, backup):
        if path is not None and (path.is_symlink() or path.is_junction()):
            raise PatchError(f"Destination must not be a link: {path}")
    component = component.resolve(strict=True)
    if not component.is_dir():
        raise PatchError("Expected an integration directory")
    output = output.resolve() if output is not None else None
    backup = backup.resolve() if backup is not None else None
    if output is not None and backup is not None:
        raise PatchError("Choose either an output directory or an in-place backup")
    destination = output or backup
    if destination is not None and (destination.is_relative_to(component) or component.is_relative_to(destination)):
        raise PatchError("Output and backup paths must be separate from the integration")
    original = snapshot(component)
    staging_parent = output.parent if output is not None else component.parent if backup is not None else None
    with TemporaryDirectory(prefix=".vaillant-stage-", dir=staging_parent) as tmp:
        candidate = Path(tmp) / "mypyllant"
        shutil.copytree(component, candidate, ignore=shutil.ignore_patterns("__pycache__"))
        if snapshot(candidate) != original:
            raise PatchError("The integration changed while it was being copied")
        changed = stage_patch(candidate, profiles)
        validate_candidate(candidate)
        if ha_version is not None:
            subprocess.run(
                [sys.executable, "-B", str(RUNTIME_TEST), str(candidate), "--ha-version", ha_version],
                cwd=candidate.parent, check=True,
            )
        if check and changed:
            raise PatchError("Telemetry is missing or the holiday patch is absent. A tested restoration is available in dry-run mode")
        if snapshot(component) != original:
            raise PatchError("The integration changed during validation")
        if output is not None:
            if os.path.lexists(output):
                raise PatchError(f"Output already exists: {output}")
            candidate.rename(output)
        if backup is not None and changed:
            replace_directory(component, candidate, backup)
    return changed


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("component", type=Path, help="directory containing the mypyllant manifest")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="fail if telemetry needs restoration")
    mode.add_argument("--output", type=Path, help="write the tested candidate to a new directory")
    mode.add_argument("--apply", action="store_true", help="replace an offline integration after validation")
    parser.add_argument("--backup", type=Path, help="new same-filesystem backup path, required with --apply")
    parser.add_argument("--ha-version", help="exact HA version for the integration test, required with --apply")
    args = parser.parse_args(argv)
    if args.apply != (args.backup is not None):
        parser.error("--apply and --backup must be supplied together")
    if args.apply and not args.ha_version:
        parser.error("--apply requires --ha-version and matching installed HA and myPyllant libraries")
    try:
        changed = restore(
            args.component, output=args.output, backup=args.backup, check=args.check,
            ha_version=args.ha_version,
        )
    except (PatchError, ValueError, OSError, SyntaxError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Vaillant restoration stopped: {error}\n")
    if args.output:
        print(f"Tested candidate written to {args.output}")
    elif args.apply and changed:
        print(f"Telemetry restored. Original integration at {args.backup}")
    else:
        print("Dry run passed. Telemetry can be restored" if changed else "Telemetry already intact")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
