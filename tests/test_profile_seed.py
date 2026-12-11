"""Regression tests for the idempotent DSH profile seed in the worker entrypoint.

The entrypoint seeds ${DSH_HOME} from /opt/agentteams/dsh-template on every
startup. The seed must not revert profile-level plugin state installed by the
controller (install -> restart -> still in effect), while template files that
the profile is missing should still be seeded.
"""
import os
import subprocess
import unittest
from pathlib import Path


ENTRYPOINT = Path(__file__).resolve().parents[1] / "scripts" / "deepseek-harness-worker-entrypoint.sh"


@unittest.skipIf(os.name == "nt", "requires POSIX bash")
class DeepSeekHarnessProfileSeedTest(unittest.TestCase):
    def _seed_script(self):
        source = ENTRYPOINT.read_text()
        start = source.index('mkdir -p "${DSH_HOME}"')
        end = source.index("if ! PYTHONPATH=/opt/agentteams/scripts/lib")
        return source[start:end]

    def test_seed_does_not_revert_worker_owned_manifest(self):
        import tempfile

        with tempfile.TemporaryDirectory() as root:
            template = Path(root) / "dsh-template"
            headless = template / "profiles" / "headless"
            headless.mkdir(parents=True)
            (headless / "package.json").write_text('{"name": "tpl"}\n')
            (headless / "cordis.yml").write_text("from-template: true\n")
            worker_home = Path(root) / "worker-home"
            profile = worker_home / ".dsh" / "profiles" / "headless"
            profile.mkdir(parents=True)
            # Worker-owned state: the controller installed a plugin since the
            # image build. The seed must leave it untouched.
            (profile / "package.json").write_text(
                '{"name": "tpl", "dependencies": {"left-pad": "1.3.0"}}\n')
            script_lines = [
                'export DSH_HOME="%s"' % (worker_home / ".dsh"),
                'export TEAMHARNESS_WORKSPACE="%s"' % (worker_home / "workspace"),
                'TEMPLATE_DIR="%s"' % template,
                'ADAPTER_PACK_DIR="%s"' % (Path(root) / "adapter-pack"),
            ]
            seed = self._seed_script()
            seed = seed.replace("/opt/agentteams/dsh-template", "$TEMPLATE_DIR")
            seed = seed.replace("/opt/agentteams/adapter-pack", "$ADAPTER_PACK_DIR")
            script = "\n".join(script_lines) + "\n" + seed
            result = subprocess.run(
                ["bash", "-e", "-c", script],
                text=True, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            manifest = (profile / "package.json").read_text()
            self.assertIn("left-pad", manifest,
                          "worker-owned manifest must survive the seed")
            self.assertEqual(
                (profile / "cordis.yml").read_text(),
                "from-template: true\n")


if __name__ == "__main__":
    unittest.main()
