#!/usr/bin/env python3
"""Prepare a fork update from a public upstream tag in an isolated directory."""

import argparse
from io import BytesIO
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
from tempfile import TemporaryDirectory

from restore_vaillant_telemetry import (
    PATCH, PatchError, describe, require_preserved_patches, restore, upstream_version_key,
)


UPSTREAM = "https://github.com/signalkraft/mypyllant-component.git"
TAG = re.compile(r"v\d+\.\d+\.\d+")
COMPONENT = Path("custom_components/mypyllant")
PROFILE = Path("patches/mypyllant/compatibility.json")


def git(directory, *args):
    return subprocess.check_output(["git", "-C", str(directory), "-c", "core.autocrlf=false", *args])


def qualify(profiles, tag, commit, contract):
    """Propose a new profile only when all reviewed contracts still match."""
    if known := profiles.get(tag):
        if known.get("commit") != commit:
            raise PatchError(f"{tag} no longer points at the reviewed upstream commit")
        require_preserved_patches(tag, known)
        return profiles
    for known_tag in sorted(profiles, key=upstream_version_key, reverse=True):
        known = profiles[known_tag]
        if all(known.get(key) == value for key, value in contract.items()):
            candidate = dict(known, commit=commit)
            require_preserved_patches(tag, candidate)
            return dict(profiles, **{tag: candidate})
    raise PatchError(f"{tag} {commit} needs a compatibility review. Observed {json.dumps(contract)}")


def prepare(tag, output, revision=1):
    if not TAG.fullmatch(tag) or revision < 1:
        raise PatchError("Use a stable upstream tag vX.Y.Z and a positive fork revision")
    output = output.resolve()
    if os.path.lexists(output):
        raise PatchError(f"Output already exists: {output}")
    with TemporaryDirectory(prefix=".vaillant-upstream-", dir=output.parent) as tmp:
        scratch = Path(tmp)
        git(scratch, "init", "--quiet")
        git(scratch, "fetch", "--quiet", "--no-tags", "--depth=1", UPSTREAM, f"refs/tags/{tag}")
        commit = git(scratch, "rev-parse", "FETCH_HEAD^{commit}").decode().strip()
        tree = scratch / "upstream"
        tree.mkdir()
        archive = git(scratch, "archive", commit, COMPONENT.as_posix(), "hacs.json")
        with tarfile.open(fileobj=BytesIO(archive)) as source:
            if any(not (m.isfile() or m.isdir()) for m in source.getmembers()):
                raise PatchError("Upstream archive contains linked or special paths")
            source.extractall(tree, filter="data")
        upstream = tree / COMPONENT
        manifest = json.loads((upstream / "manifest.json").read_bytes())
        if manifest.get("version") != tag:
            raise PatchError(f"Upstream manifest does not match {tag}")
        hacs = json.loads((tree / "hacs.json").read_bytes())
        if not hacs.get("zip_release") or hacs.get("filename") != "mypyllant-component.zip":
            raise PatchError("Upstream changed the HACS release layout")
        _, contract, *_ = describe(upstream)
        profiles = qualify(json.loads((PATCH / "compatibility.json").read_bytes()), tag, commit, contract)
        candidate = scratch / "candidate"
        (candidate / COMPONENT.parent).mkdir(parents=True)
        restore(upstream, output=candidate / COMPONENT, profiles=profiles)
        version = f"{tag}.{revision}"
        manifest["version"] = version
        (candidate / COMPONENT / "manifest.json").write_text(
            json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n",
        )
        shutil.copyfile(tree / "hacs.json", candidate / "hacs.json")
        (candidate / PROFILE.parent).mkdir(parents=True)
        (candidate / PROFILE).write_text(json.dumps(profiles, indent=2) + "\n", encoding="utf-8", newline="\n")
        candidate.rename(output)
    return version, commit


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag")
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--revision", type=int, default=1)
    args = parser.parse_args(argv)
    try:
        version, commit = prepare(args.tag, args.output, args.revision)
    except (PatchError, ValueError, OSError, SyntaxError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Upstream preparation stopped: {error}\n")
    print(f"Prepared {version} from upstream {commit} at {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
