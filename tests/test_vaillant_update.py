"""Regression checks for the automatic compatibility and patch gates."""

import json
import shutil
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, "path", [str(ROOT / "tools"), *sys.path]):
    from prepare_vaillant_upstream import qualify
    from restore_vaillant_telemetry import PatchError, stage_patch, upstream_version_key

PROFILES = ROOT / "patches/mypyllant/compatibility.json"
COMPONENT = ROOT / "custom_components/mypyllant"


def contract(profile):
    return {key: profile[key] for key in ("requirements", "sensor", "coordinator")}


class TestUpdateProtection(unittest.TestCase):
    def setUp(self):
        self.profiles = json.loads(PROFILES.read_bytes())
        manifest = json.loads((COMPONENT / "manifest.json").read_bytes())
        self.current_tag = manifest["version"].rsplit(".", 1)[0]
        self.current = self.profiles[self.current_tag]
        major, minor, revision = upstream_version_key(
            max(self.profiles, key=upstream_version_key)
        )
        self.next_tag = f"v{major}.{minor}.{revision + 1}"
        self.following_tag = f"v{major}.{minor}.{revision + 2}"

    def test_simulated_compatible_next_tag_preserves_both_patches(self):
        new = qualify(
            self.profiles, self.next_tag, "next-commit", contract(self.current)
        )
        self.assertNotIn(self.next_tag, self.profiles)
        self.assertEqual(new[self.next_tag], dict(self.current, commit="next-commit"))
        self.assertIn("data_act_history_patch", new[self.next_tag])
        self.assertIn("holiday_patch", new[self.next_tag])

    def test_newest_matching_profile_is_preferred(self):
        self.profiles["v0.9.9"] = dict(self.current, commit="older-commit")
        self.profiles[self.next_tag] = dict(self.current, commit="newer-commit")
        self.profiles[self.next_tag]["extra_review_marker"] = "newest"
        new = qualify(
            self.profiles, self.following_tag, "next-commit", contract(self.current)
        )
        self.assertEqual(new[self.following_tag]["extra_review_marker"], "newest")

    def test_new_tag_cannot_inherit_pre_data_act_profile(self):
        with self.assertRaises(PatchError):
            qualify(
                {"v0.9.23": self.profiles["v0.9.23"]},
                self.next_tag,
                "next-commit",
                contract(self.profiles["v0.9.23"]),
            )

    def test_changed_contract_requires_review(self):
        incompatible = dict(contract(self.current), coordinator="changed-coordinator")
        with self.assertRaisesRegex(PatchError, "compatibility review"):
            qualify(self.profiles, self.next_tag, "next-commit", incompatible)

    def test_known_profile_cannot_omit_history_or_holiday_patch(self):
        for field in ("data_act_history_patch", "holiday_patch"):
            with self.subTest(field=field):
                profiles = json.loads(PROFILES.read_bytes())
                profile = profiles[self.current_tag]
                profile.pop(field)
                with self.assertRaisesRegex(PatchError, field):
                    qualify(
                        profiles, self.current_tag, profile["commit"], contract(profile)
                    )
                with TemporaryDirectory() as tmp:
                    candidate = Path(tmp) / "mypyllant"
                    shutil.copytree(COMPONENT, candidate)
                    before = (candidate / "sensor.py").read_bytes()
                    with self.assertRaisesRegex(PatchError, field):
                        stage_patch(candidate, profiles)
                    self.assertEqual((candidate / "sensor.py").read_bytes(), before)

    def test_removed_daily_history_hook_is_rejected(self):
        with TemporaryDirectory() as tmp:
            candidate = Path(tmp) / "mypyllant"
            shutil.copytree(COMPONENT, candidate)
            source = candidate / "data_act.py"
            original = source.read_text(encoding="utf-8")
            hook = (
                "            async_import_daily_history(hass, day, system_coordinator)"
            )
            self.assertEqual(original.count(hook), 1)
            source.write_text(
                original.replace(hook, "            pass"), encoding="utf-8"
            )
            with self.assertRaisesRegex(PatchError, "Data Act history"):
                stage_patch(candidate, self.profiles)
