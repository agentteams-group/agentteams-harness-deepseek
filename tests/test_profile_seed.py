"""Regression tests for the idempotent DSH profile seed in the worker entrypoint.

The entrypoint seeds ${DSH_HOME} from /opt/agentteams/dsh-template on every
startup. The seed must not revert profile-level plugin state installed or
modified by the worker (install -> restart -> still in effect), while template
files the profile is missing should still be seeded.
"""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path


ENTRYPOINT = (
    Path(__file__).resolve().parents[1]
    / "scripts"
    / "deepseek-harness-worker-entrypoint.sh"
)


@unittest.skipIf(os.name == "nt", "requires POSIX bash")
class DeepSeekHarnessProfileSeedTest(unittest.TestCase):
    def _seed_script(self) -> str:
        source = ENTRYPOINT.read_text(encoding="utf-8")
        start = source.index('mkdir -p "${DSH_HOME}"')
        end = source.index("if ! PYTHONPATH=/opt/agentteams/scripts/lib")
        return source[start:end]

    def _run_seed(self, root: Path) -> None:
        worker_home = root / "worker-home"
        script_lines = [
            'export DSH_HOME="%s"' % (worker_home / ".dsh"),
            'export TEAMHARNESS_WORKSPACE="%s"' % (worker_home / "workspace"),
            'TEMPLATE_DIR="%s"' % (root / "dsh-template"),
            'ADAPTER_PACK_DIR="%s"' % (root / "adapter-pack"),
            'LEGACY_ADAPTER_PACK_DIR="%s"' % (root / "legacy-adapter-pack"),
        ]
        seed = (
            self._seed_script()
            .replace("/opt/agentteams/dsh-template", "$TEMPLATE_DIR")
            .replace("/opt/agentteams/adapter-pack", "$ADAPTER_PACK_DIR")
            .replace("/tmp/adapter-pack", "$LEGACY_ADAPTER_PACK_DIR")
        )
        script = "\n".join(script_lines) + "\n" + seed
        result = subprocess.run(
            ["bash", "-e", "-c", script],
            text=True,
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_seed_preserves_worker_owned_profile_state(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            template = root / "dsh-template"
            headless = template / "profiles" / "headless"
            headless.mkdir(parents=True)
            (headless / "package.json").write_text('{"name": "tpl"}\n')
            (headless / "cordis.yml").write_text("from-template: true\n")
            (headless / "pnpm-workspace.yaml").write_text("storeDir: /image\n")

            profile = root / "worker-home" / ".dsh" / "profiles" / "headless"
            profile.mkdir(parents=True)
            # Worker-owned state: the controller installed a plugin and
            # disabled another entry since the image build.
            worker_manifest = (
                '{"name": "tpl", "dependencies": {"left-pad": "1.3.0"}, '
                '"dsh": {"profile": {"bundles": ["agentteams-teamharness-dsh"]}}}\n'
            )
            worker_patch = "- id: some-plugin\n  disabled: true\n"
            (profile / "package.json").write_text(worker_manifest, encoding="utf-8")
            (profile / "cordis.patch.yml").write_text(worker_patch, encoding="utf-8")
            installed = profile / "node_modules" / "agentteams-teamharness-dsh"
            installed.mkdir(parents=True)
            (installed / "index.js").write_text("export const version = 'newer';\n")

            self._run_seed(root)

            self.assertEqual(
                (profile / "package.json").read_text(encoding="utf-8"),
                worker_manifest,
                "worker-owned manifest must survive the seed",
            )
            self.assertEqual(
                (profile / "cordis.patch.yml").read_text(encoding="utf-8"),
                worker_patch,
                "worker-owned loader patch must survive the seed",
            )
            self.assertEqual(
                (installed / "index.js").read_text(encoding="utf-8"),
                "export const version = 'newer';\n",
                "installed plugin files must survive the seed",
            )
            # Missing template files are still seeded.
            self.assertEqual(
                (profile / "cordis.yml").read_text(encoding="utf-8"),
                "from-template: true\n",
            )
            self.assertEqual(
                (profile / "pnpm-workspace.yaml").read_text(encoding="utf-8"),
                "storeDir: /image\n",
            )

    def test_seed_updates_bundled_runner_without_overwriting_plugins(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            modules = Path("profiles/headless/node_modules")
            adapter = modules / "agentteams-teamharness-dsh"
            template = root / "dsh-template" / adapter
            template.mkdir(parents=True)
            (template / "runner.js").write_text("current")
            home = root / "worker-home/.dsh"
            (home / adapter).mkdir(parents=True)
            old_store = root / "old-store"
            old_store.write_text("legacy")
            os.link(old_store, home / adapter / "runner.js")
            custom = home / modules / "worker-plugin"
            custom.mkdir()
            (custom / "index.js").write_text("installed")
            self._run_seed(root)
            self._run_seed(root)
            self.assertEqual((home / adapter / "runner.js").read_text(), "current")
            self.assertEqual(old_store.read_text(), "legacy")
            self.assertEqual((custom / "index.js").read_text(), "installed")

    def test_legacy_pnpm_store_survives_worker_home_change(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            template = root / "dsh-template/profiles/headless"
            template.mkdir(parents=True)
            (template / "pnpm-workspace.yaml").write_text("minimumReleaseAge: 0\n")
            profile = root / "worker-home/.dsh/profiles/headless"
            (profile / "node_modules").mkdir(parents=True)
            workspace = profile / "pnpm-workspace.yaml"
            defaults = "packages:\n  - .\n\nnodeLinker: hoisted\nautoInstallPeers: false\n"
            workspace.write_text(defaults)
            (profile / "node_modules/.modules.yaml").write_text(
                '{"storeDir": "/root/.local/share/pnpm/store/v11"}'
            )
            self._run_seed(root)
            self._run_seed(root)
            self.assertEqual(workspace.read_text(), defaults + "storeDir: /root/.local/share/pnpm/store\nminimumReleaseAge: 0\n")
            workspace.write_text(defaults + "storeDir: /custom\n")
            self._run_seed(root)
            self.assertEqual(workspace.read_text(), defaults + "storeDir: /custom\n")

    def test_seed_repairs_missing_profile(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            headless = root / "dsh-template" / "profiles" / "headless"
            headless.mkdir(parents=True)
            (headless / "package.json").write_text('{"name": "tpl"}\n')
            (headless / "cordis.patch.yml").write_text("[]\n")

            self._run_seed(root)

            profile = root / "worker-home" / ".dsh" / "profiles" / "headless"
            self.assertEqual(
                (profile / "package.json").read_text(encoding="utf-8"),
                '{"name": "tpl"}\n',
            )
            self.assertEqual(
                (profile / "cordis.patch.yml").read_text(encoding="utf-8"),
                "[]\n",
            )

    def test_seed_refreshes_legacy_adapter_pack(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            headless = root / "dsh-template" / "profiles" / "headless"
            headless.mkdir(parents=True)
            (headless / "package.json").write_text('{"name": "tpl"}\n')

            adapter_pack = root / "adapter-pack"
            adapter_pack.mkdir()
            tarball = "agentteams-teamharness-dsh-0.0.0.tgz"
            (adapter_pack / tarball).write_text("current adapter\n")
            legacy_pack = root / "legacy-adapter-pack"
            legacy_pack.mkdir()
            (legacy_pack / tarball).write_text("stale adapter\n")

            self._run_seed(root)

            self.assertEqual(
                (legacy_pack / tarball).read_text(encoding="utf-8"),
                "current adapter\n",
                "legacy /tmp adapter-pack specs must resolve to the in-image tarball",
            )


if __name__ == "__main__":
    unittest.main()
