import contextlib
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import sqlalchemy
from dotenv import set_key


ROOT = Path(__file__).resolve().parents[1]


class DatabaseConfigTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="alp_db_config_")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.module_dir = self.root / "project"
        self.module_dir.mkdir()
        self.source = self.module_dir / "database.py"
        shutil.copy2(ROOT / "database.py", self.source)
        self.env_file = self.module_dir / ".env"
        self.cwd = self.root / "other-project"
        self.cwd.mkdir()

    def write_env(self, url):
        set_key(self.env_file, "DATABASE_URL", url, quote_mode="always")

    def load_config(self, env=None, frozen=False):
        environment = {"APPDATA": str(self.root / "appdata"), **(env or {})}
        real_create_engine = sqlalchemy.create_engine
        urls = []
        engines = []

        def capture_engine(url, **kwargs):
            # Inspect configuration without connecting to any selected database.
            urls.append(url)
            engine = real_create_engine("sqlite:///:memory:")
            engines.append(engine)
            return engine

        with contextlib.chdir(self.cwd), patch.dict(os.environ, environment, clear=True):
            before = dict(os.environ)
            with patch.object(sys, "frozen", frozen, create=True):
                with patch.object(sqlalchemy, "create_engine", side_effect=capture_engine):
                    result = runpy.run_path(str(self.source))
            self.assertEqual(dict(os.environ), before)
        for engine in engines:
            engine.dispose()
        self.assertEqual(urls, [result["SQLALCHEMY_DATABASE_URL"]])
        return result["SQLALCHEMY_DATABASE_URL"]

    def test_local_file_preserves_special_characters_without_exporting(self):
        url = "postgresql://local:p%40ss${KEEP_LITERAL}#part@fake.invalid/db"
        self.write_env(url)
        self.assertEqual(self.load_config(), url.replace("postgresql://", "postgresql+psycopg://", 1))
        self.assertFalse((self.root / "appdata").exists())

    def test_render_process_environment_has_priority(self):
        self.write_env("postgresql://local:fake@local.invalid/local")
        url = "postgres://render:fake@render.invalid/remote"
        self.assertEqual(self.load_config({"DATABASE_URL": url}),
                         "postgresql+psycopg://render:fake@render.invalid/remote")

    def test_explicit_sqlite_test_database_has_priority(self):
        self.write_env("postgresql://local:fake@local.invalid/local")
        url = "sqlite:///isolated.db"
        self.assertEqual(self.load_config({"DATABASE_URL": url, "ALP_SMOKE_TEST": "1"}), url)

    def test_process_configuration_does_not_require_dotenv(self):
        self.write_env("postgresql://local:fake@local.invalid/local")
        with patch.dict(sys.modules, {"dotenv": None}):
            self.assertEqual(self.load_config({"DATABASE_URL": "sqlite:///render-test.db"}),
                             "sqlite:///render-test.db")

    def test_empty_process_value_uses_local_file(self):
        self.write_env("postgresql://local:fake@local.invalid/local")
        self.assertEqual(self.load_config({"DATABASE_URL": ""}),
                         "postgresql+psycopg://local:fake@local.invalid/local")

    def test_smoke_flag_ignores_local_credentials(self):
        self.write_env("postgresql://local:fake@local.invalid/local")
        self.assertTrue(self.load_config({"ALP_SMOKE_TEST": "1"}).startswith("sqlite:///"))

    def test_packaged_desktop_ignores_local_credentials(self):
        self.write_env("postgresql://local:fake@local.invalid/local")
        self.assertTrue(self.load_config(frozen=True).startswith("sqlite:///"))

    def test_no_search_of_working_or_parent_directories(self):
        for folder in (self.cwd, self.root):
            set_key(folder / ".env", "DATABASE_URL", "postgresql://wrong:fake@wrong.invalid/db")
        self.assertTrue(self.load_config().startswith("sqlite:///"))

    def test_empty_local_setting_uses_sqlite(self):
        self.write_env("")
        self.assertTrue(self.load_config().startswith("sqlite:///"))

    def test_deploy_copy_uses_its_own_file(self):
        self.assertEqual((ROOT / "database.py").read_bytes(),
                         (ROOT / "api_deploy" / "database.py").read_bytes())
        shutil.copy2(ROOT / "api_deploy" / "database.py", self.source)
        self.write_env("postgresql://deploy:fake@deploy.invalid/db")
        self.assertEqual(self.load_config(), "postgresql+psycopg://deploy:fake@deploy.invalid/db")

    @unittest.skipUnless(shutil.which("git"), "git is not installed")
    def test_private_env_files_are_ignored_but_examples_are_not(self):
        repo = self.root / "ignore-check"
        git_env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        initialized = subprocess.run(["git", "init", "--quiet", str(repo)],
                                     env=git_env, capture_output=True)
        self.assertEqual(initialized.returncode, 0, initialized.stderr.decode(errors="replace"))
        shutil.copy2(ROOT / ".gitignore", repo / ".gitignore")
        private_names = [".env", ".env.backup", "api_deploy/.env", "api_deploy/.env.local"]
        command = ["git", "-C", str(repo), "check-ignore", "--no-index", "--stdin"]
        result = subprocess.run(command, input=("\n".join(private_names) + "\n").encode(),
                                env=git_env, capture_output=True, check=True)
        self.assertEqual(set(result.stdout.decode().splitlines()), set(private_names))
        samples = subprocess.run(command, input=b".env.example\napi_deploy/.env.example\n",
                                 env=git_env, capture_output=True)
        self.assertEqual(samples.returncode, 1)
        self.assertFalse(samples.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
