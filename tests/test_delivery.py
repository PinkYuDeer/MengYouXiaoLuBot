from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "build_delivery", ROOT / "tools/delivery/build_delivery.py"
)
assert SPEC is not None and SPEC.loader is not None
delivery = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(delivery)


class DeliveryTest(unittest.TestCase):
    def populate(self, root: Path) -> None:
        for name in (*delivery.FILES, delivery.README_SOURCE):
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"example: {name}", encoding="utf-8")

    def test_allowlist_excludes_private_runtime_and_embeds_portable_readme(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.populate(root)
            private_files = (
                ".env", "data/wechat-ai/config.yaml", "data/wechat-ai/account.db",
                "outputs/online/points-2.xlsx", "lib/kdocs/token.json",
                "config/credentials.json", "src/wechat_group_stats/__pycache__/points.pyc",
            )
            for name in private_files:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("PRIVATE-DO-NOT-PACK", encoding="utf-8")
            output = root / "outputs/delivery/test.zip"
            count = delivery.build(root, output)
            with ZipFile(output) as archive:
                names = set(archive.namelist())
                prefix = delivery.PACKAGE_ROOT + "/"
                self.assertEqual(count, len(delivery.FILES) + 2)
                self.assertEqual(len(names), count)
                self.assertTrue(all(prefix + name not in names for name in private_files))
                self.assertEqual(
                    archive.read(prefix + "README.md"),
                    (root / delivery.README_SOURCE).read_bytes(),
                )
                manifest = json.loads(archive.read(prefix + "MANIFEST.json"))
                for name, digest in manifest["files"].items():
                    data = archive.read(prefix + name)
                    self.assertNotIn(b"PRIVATE-DO-NOT-PACK", data)
                    self.assertEqual(hashlib.sha256(data).hexdigest(), digest)
            original = output.read_bytes()
            with self.assertRaises(FileExistsError):
                delivery.build(root, output)
            self.assertEqual(output.read_bytes(), original)

    def test_missing_required_input_fails_before_archive_is_created(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.populate(root)
            (root / "data/赛季历史积分基线.csv").unlink()
            output = root / "missing.zip"
            with self.assertRaises(FileNotFoundError):
                delivery.build(root, output)
            self.assertFalse(output.exists())

    def test_delivered_modules_include_every_package_import(self) -> None:
        delivered = {name for name in delivery.FILES if name.endswith(".py")}
        missing: set[str] = set()
        for name in delivered:
            path = ROOT / name
            package = path.parent
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if not isinstance(node, ast.ImportFrom) or node.level != 1:
                    continue
                targets = (
                    [node.module] if node.module
                    else [alias.name for alias in node.names]
                )
                for target in targets:
                    module = package / f"{target.replace('.', '/')}.py"
                    relative = module.relative_to(ROOT).as_posix()
                    if module.is_file() and relative not in delivered:
                        missing.add(f"{name} -> {relative}")
        self.assertEqual(missing, set())

    def test_input_link_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.populate(root)
            target = root / "original.env.example"
            path = root / ".env.example"
            path.rename(target)
            try:
                path.symlink_to(target)
            except OSError:
                self.skipTest("Creating symlinks is not available")
            with self.assertRaisesRegex(ValueError, "is a link"):
                delivery.build(root, root / "linked.zip")


if __name__ == "__main__":
    unittest.main()
