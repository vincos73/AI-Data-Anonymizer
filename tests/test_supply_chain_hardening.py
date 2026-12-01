from __future__ import annotations

import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
LOCK_PATH = ROOT / "requirements-build.lock"
MODEL_SHA256 = "3f617bf9a8ae0418953cf1fbf014e10272684c4229e882a7fd748b637d0100bf"


class SupplyChainHardeningTests(unittest.TestCase):
    def test_build_lock_hashes_every_requirement(self) -> None:
        lock_text = LOCK_PATH.read_text(encoding="utf-8")
        records = re.split(r"\n(?=[A-Za-z0-9])", lock_text)
        requirements = [record for record in records if not record.lstrip().startswith("#")]

        self.assertGreater(len(requirements), 50)
        for requirement in requirements:
            first_line = requirement.splitlines()[0]
            with self.subTest(requirement=first_line):
                self.assertIn("--hash=sha256:", requirement)

    def test_spacy_model_is_versioned_and_digest_pinned(self) -> None:
        project_text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        lock_text = LOCK_PATH.read_text(encoding="utf-8")

        for text in (project_text, lock_text):
            self.assertIn("it_core_news_sm-3.8.0-py3-none-any.whl", text)
            self.assertIn(f"sha256={MODEL_SHA256}", text)

    def test_build_scripts_only_install_hashed_dependencies(self) -> None:
        forbidden = (
            "pip install --upgrade",
            "spacy download",
            "uv python install",
        )
        for relative_path in (
            "scripts/build_macos_app.sh",
            "scripts/build_windows_app.ps1",
        ):
            script = (ROOT / relative_path).read_text(encoding="utf-8")
            with self.subTest(script=relative_path):
                self.assertIn("requirements-build.lock", script)
                self.assertIn("--require-hashes", script)
                self.assertIn("--only-binary=:all:", script)
                self.assertIn("--no-index", script)
                for fragment in forbidden:
                    self.assertNotIn(fragment, script)

    def test_github_actions_are_commit_pinned_and_checkouts_are_ephemeral(self) -> None:
        for workflow_path in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
            workflow = workflow_path.read_text(encoding="utf-8")
            action_refs = re.findall(r"uses:\s+[^@\s]+@([^\s#]+)", workflow)
            with self.subTest(workflow=workflow_path.name):
                self.assertTrue(action_refs)
                self.assertTrue(all(re.fullmatch(r"[0-9a-f]{40}", ref) for ref in action_refs))
                self.assertIsNone(re.search(r"runs-on:\s+[^\n]*-latest", workflow))
                self.assertEqual(
                    workflow.count("actions/checkout@"),
                    workflow.count("persist-credentials: false"),
                )


if __name__ == "__main__":
    unittest.main()
