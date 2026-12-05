import importlib.util
import os
import subprocess
import sys
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]

SMOKE_ENV_BLOCKLIST = (
    "ALP_API_URL",
    "DATABASE_URL",
    "SUPABASE_URL",
    "SUPABASE_SERVICE_ROLE_KEY",
    "ALP_PHOTO_BUCKET",
    "ALP_MAINTENANCE_MODE",
    "ALP_MAINTENANCE_MESSAGE",
    "ALP_MIN_WINDOWS_VERSION",
    "ALP_MIN_ANDROID_BUILD",
    "ALP_BLOCK_LEGACY_CLIENTS",
    "ALP_ANDROID_UPDATE",
    "ALP_ALLOW_TEST_RESET",
    "ALP_BACKUP_SERVICE_TOKEN",
    "ALP_BACKUP_SUPABASE_URL",
    "ALP_BACKUP_SUPABASE_KEY",
    "ALP_ENABLE_API_DOCS",
)

PYTHON_FILES = [
    "alp_ziraat_hayvan_takip.py",
    "alp_ziraat_ciftlik_ekranlari.py",
    "api.py",
    "api_deploy/api.py",
    "schemas.py",
    "api_deploy/schemas.py",
    "models.py",
    "api_deploy/models.py",
    "database.py",
    "api_deploy/database.py",
    "init_db.py",
    "api_deploy/init_db.py",
    "alp_ziraat_export.py",
    "alp_ziraat_is_kurallari.py",
    "alp_ziraat_windows_secrets.py",
    "api_deploy/alp_ziraat_is_kurallari.py",
    "tools/server_backup.py",
    "tools/smoke_api.py",
    "tools/smoke_release_24.py",
    "tools/smoke_safety_controls.py",
    "tools/smoke_client_policy.py",
    "tools/smoke_database_config.py",
    "tools/smoke_sync_integrity.py",
    "tools/smoke_workflow_regressions.py",
    "tools/smoke_mobile_desktop_bridge.py",
    "tools/smoke_admin_popups.py",
    "tools/smoke_exports.py",
    "tools/smoke_update.py",
    "tools/smoke_installer_diagnostics.py",
    "tools/smoke_login.py",
    "tools/smoke_offline_login.py",
    "tools/smoke_remember_logout.py",
    "tools/smoke_admin_panel_logout.py",
    "tools/smoke_login_responsive.py",
    "tools/smoke_dashboard_history.py",
    "tools/smoke_startup_corrupt_cache.py",
    "tools/smoke_api_cache_only_startup.py",
    "tools/smoke_render_resilience.py",
    "tools/smoke_breeding_rules.py",
    "tools/smoke_ui.py",
    "installer/setup_installer.py",
]


def run_step(name, command):
    print(f"\n== {name} ==", flush=True)
    env = os.environ.copy()
    for key in SMOKE_ENV_BLOCKLIST:
        env.pop(key, None)
    env["ALP_SMOKE_TEST"] = "1"
    with tempfile.TemporaryDirectory(prefix="alp_test_env_") as test_dir:
        env["APPDATA"] = test_dir
        env["DATABASE_URL"] = "sqlite:///" + str(Path(test_dir) / "test.db").replace("\\", "/")
        result = subprocess.run(command, cwd=ROOT, env=env, timeout=180)
    if result.returncode != 0:
        raise SystemExit(result.returncode)


def main():
    files = [str(ROOT / path) for path in PYTHON_FILES]
    run_step("Python syntax check", [sys.executable, "-m", "py_compile", *files])

    if importlib.util.find_spec("pyflakes"):
        run_step("Pyflakes static check", [sys.executable, "-m", "pyflakes", *files])
    else:
        print("\n== Pyflakes static check ==\npyflakes not installed, skipped.", flush=True)

    run_step("Database configuration isolation", [sys.executable, str(ROOT / "tools" / "smoke_database_config.py")])
    run_step("Desktop UI smoke", [sys.executable, str(ROOT / "tools" / "smoke_ui.py")])
    run_step("Admin popup UI smoke", [sys.executable, str(ROOT / "tools" / "smoke_admin_popups.py")])
    run_step("Export smoke", [sys.executable, str(ROOT / "tools" / "smoke_exports.py")])
    run_step("Update smoke", [sys.executable, str(ROOT / "tools" / "smoke_update.py")])
    run_step("Windows installer diagnostics", [sys.executable, str(ROOT / "tools" / "smoke_installer_diagnostics.py")])
    run_step("Login UI smoke", [sys.executable, str(ROOT / "tools" / "smoke_login.py")])
    run_step("Offline login smoke", [sys.executable, str(ROOT / "tools" / "smoke_offline_login.py")])
    run_step("Remembered logout smoke", [sys.executable, str(ROOT / "tools" / "smoke_remember_logout.py")])
    run_step("Admin panel logout smoke", [sys.executable, str(ROOT / "tools" / "smoke_admin_panel_logout.py")])
    run_step("Login responsiveness smoke", [sys.executable, str(ROOT / "tools" / "smoke_login_responsive.py")])
    run_step("Dashboard history smoke", [sys.executable, str(ROOT / "tools" / "smoke_dashboard_history.py")])
    run_step("Sync integrity smoke", [sys.executable, str(ROOT / "tools" / "smoke_sync_integrity.py")])
    run_step("Workflow regressions", [sys.executable, str(ROOT / "tools" / "smoke_workflow_regressions.py")])
    run_step("Startup corrupt cache smoke", [sys.executable, str(ROOT / "tools" / "smoke_startup_corrupt_cache.py")])
    run_step("API cache-only startup smoke", [sys.executable, str(ROOT / "tools" / "smoke_api_cache_only_startup.py")])
    run_step("Render sleep resilience smoke", [sys.executable, str(ROOT / "tools" / "smoke_render_resilience.py")])
    run_step("Breeding rule smoke", [sys.executable, str(ROOT / "tools" / "smoke_breeding_rules.py")])
    run_step("API HTTP smoke", [sys.executable, str(ROOT / "tools" / "smoke_api.py")])
    run_step("Client policy HTTP smoke", [sys.executable, str(ROOT / "tools" / "smoke_client_policy.py")])
    run_step("Release v2.4 regressions", [sys.executable, str(ROOT / "tools" / "smoke_release_24.py")])
    run_step("Safety controls", [sys.executable, str(ROOT / "tools" / "smoke_safety_controls.py")])

    print("\nAll smoke tests passed.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
