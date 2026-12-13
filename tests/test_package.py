import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from tools import package


class PackageTests(unittest.TestCase):
    def test_package_includes_production_dashboard_and_runtime(self):
        required = {
            "main.py",
            "metadata.yaml",
            "_conf_schema.json",
            "requirements.txt",
            ".astrbot-plugin/i18n/zh-CN.json",
            "github_bridge/__init__.py",
            "github_bridge/service.py",
            "github_bridge/panel.py",
            "views/dashboard/index.html",
            "views/dashboard/style.css",
            "views/dashboard/app.js",
            "views/dashboard/issues.js",
            "views/dashboard/import_files.js",
        }
        paths = {path.relative_to(package.ROOT).as_posix() for path in package.files()}
        self.assertFalse(required - paths, sorted(required - paths))

    def test_archive_keeps_runtime_views_and_excludes_local_secrets(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "plugin"
            root.mkdir()
            runtime = {
                "main.py",
                "metadata.yaml",
                "views/dashboard/index.html",
                "views/dashboard/app.js",
                ".astrbot-plugin/i18n/zh-CN.json",
            }
            excluded = {
                ".env",
                ".env.production",
                "settings.json",
                "settings.before-preset-cleanup.example.json",
                "panel.auth.json",
                "token.key",
                "cert.pem",
                "data.db",
                "bridge.sqlite3-wal",
                "build.zip",
                "tools/preview.py",
                "tests/test_fake.py",
                ".git/config",
                ".ruff_cache/cache",
                ".secrets/session",
            }
            for name in runtime | excluded:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("fixture", encoding="utf-8")
            archive = Path(temp) / "plugin.zip"
            with patch.object(package, "ROOT", root):
                package.build(archive)
            with zipfile.ZipFile(archive) as result:
                self.assertIsNone(result.testzip())
                self.assertEqual(set(result.namelist()), runtime)

    def test_archive_excludes_local_scan_data(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "plugin"
            root.mkdir()
            (root / ".mimosa" / "reports").mkdir(parents=True)
            (root / ".mimosa" / "reports" / "scan.json").write_text(
                "local scan output", encoding="utf-8"
            )
            (root / "main.py").write_text("# runtime", encoding="utf-8")
            archive = Path(temp) / "plugin.zip"
            with patch.object(package, "ROOT", root):
                package.build(archive)
            with zipfile.ZipFile(archive) as result:
                self.assertEqual(result.namelist(), ["main.py"])
