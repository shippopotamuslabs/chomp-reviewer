"""Tests for skills/chomp-local/install.sh (offline, stdlib only)."""

import io
import os
import tarfile
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
INSTALLER = REPO_ROOT / "skills" / "chomp-local" / "install.sh"

SKILL_CONTENT = """---
name: chomp-local
description: fixture skill
---

# Chomp Local

- Embed `agent/prompts/correctness.md` verbatim in the brief.
- Embed `agent/prompts/structure.md` verbatim in the brief.
- Embed `agent/prompts/contract.md` verbatim in the brief.
"""

PROMPT_CONTENTS = {
    "correctness": "CORRECTNESS-MARKER\ncorrectness prompt body\n",
    "structure": "STRUCTURE-MARKER\nstructure prompt body\n",
    "contract": "CONTRACT-MARKER\ncontract prompt body\n",
}


def build_fixture_tarball(path):
    top = "fixture-top"
    with tarfile.open(path, "w:gz") as tf:
        def add(name, content):
            data = content.encode("utf-8")
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mtime = 0
            tf.addfile(info, io.BytesIO(data))

        add(f"{top}/skills/chomp-local/SKILL.md", SKILL_CONTENT)
        for lens, content in PROMPT_CONTENTS.items():
            add(f"{top}/agent/prompts/{lens}.md", content)
    return path


PROMPT_TOML_CONTENT = """[pr_review_prompt]
system = "FIXTURE-SYSTEM-MARKER"
user = "FIXTURE-USER-MARKER"
"""


class ChompLocalInstallTest(unittest.TestCase):
    def setUp(self):
        self.assertTrue(INSTALLER.is_file(), f"installer missing: {INSTALLER}")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tmp_path = Path(self.tmp.name)
        self.tarball = build_fixture_tarball(self.tmp_path / "fixture.tar.gz")
        self.prompt_toml = self.tmp_path / "pr_reviewer_prompts.toml"
        self.prompt_toml.write_text(PROMPT_TOML_CONTENT, encoding="utf-8")

    def run_installer(self, args, extra_env=None):
        import subprocess

        env = dict(os.environ)
        env["CHOMP_LOCAL_TARBALL"] = str(self.tarball)
        env["CHOMP_LOCAL_PR_AGENT_PROMPT"] = str(self.prompt_toml)
        env.pop("CHOMP_LOCAL_DEST", None)
        env.pop("CHOMP_LOCAL_REF", None)
        env.pop("CHOMP_LOCAL_PR_AGENT_REF", None)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            ["sh", str(INSTALLER), *args],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
        )

    def test_installs_layout_and_patches_paths(self):
        dest = self.tmp_path / "dest"
        result = self.run_installer([str(dest)])
        self.assertEqual(result.returncode, 0, result.stderr)

        skill = dest / "SKILL.md"
        self.assertTrue(skill.is_file())
        content = skill.read_text(encoding="utf-8")
        self.assertIn("Embed `prompts/correctness.md`", content)
        self.assertIn("Embed `prompts/structure.md`", content)
        self.assertIn("Embed `prompts/contract.md`", content)
        self.assertNotIn("Embed `agent/prompts/", content)

        for lens, expected in PROMPT_CONTENTS.items():
            installed = dest / "prompts" / f"{lens}.md"
            self.assertTrue(installed.is_file(), f"missing {installed}")
            self.assertEqual(installed.read_text(encoding="utf-8"), expected)

        installed_prompt = dest / "pr_agent" / "pr_reviewer_prompts.toml"
        self.assertTrue(installed_prompt.is_file(), f"missing {installed_prompt}")
        self.assertEqual(
            installed_prompt.read_bytes(), PROMPT_TOML_CONTENT.encode("utf-8")
        )

        license_file = dest / "pr_agent" / "LICENSE"
        self.assertTrue(license_file.is_file(), f"missing {license_file}")
        license_text = license_file.read_text(encoding="utf-8")
        self.assertIn("MIT License", license_text)
        self.assertIn("PR Agent", license_text)

    def test_refuses_overwrite_without_force(self):
        dest = self.tmp_path / "dest"
        first = self.run_installer([str(dest)])
        self.assertEqual(first.returncode, 0, first.stderr)

        second = self.run_installer([str(dest)])
        self.assertNotEqual(second.returncode, 0)
        self.assertIn("force", second.stderr)

        third = self.run_installer([str(dest), "--force"])
        self.assertEqual(third.returncode, 0, third.stderr)
        self.assertTrue((dest / "SKILL.md").is_file())

    def test_env_dest(self):
        dest = self.tmp_path / "env-dest"
        result = self.run_installer([], extra_env={"CHOMP_LOCAL_DEST": str(dest)})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((dest / "SKILL.md").is_file())
        for lens in PROMPT_CONTENTS:
            self.assertTrue((dest / "prompts" / f"{lens}.md").is_file())


if __name__ == "__main__":
    unittest.main()
