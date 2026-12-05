import ctypes
import os
import subprocess
import sys
import tempfile
import unittest
from ctypes import wintypes
from pathlib import Path
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from installer import setup_installer as setup


@unittest.skipUnless(sys.platform == "win32", "Windows setup test")
class InstallerDiagnosticsTests(unittest.TestCase):
    def test_zip_installer_waits_without_stopping_app(self):
        script = Path(__file__).resolve().parents[1] / "installer" / "install.ps1"
        ps = r"""
$ErrorActionPreference = 'Stop'
$tokens = $null
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($env:ALP_TEST_ZIP_SCRIPT, [ref]$tokens, [ref]$errors)
if ($errors.Count -ne 0) { throw ($errors | Out-String) }
$commands = $ast.FindAll({param($n) $n -is [System.Management.Automation.Language.CommandAst]}, $true)
if ($commands.GetCommandName() -match '^(taskkill(\.exe)?|Stop-Process)$') { throw 'Installer still stops processes' }
$wait = $ast.Find({param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Wait-RunningApp'}, $true)
. ([scriptblock]::Create($wait.Extent.Text))
$exeName = 'ALP_Ziraat_Suru_Takip.exe'
$running = $true
function Get-Process {
    [CmdletBinding()] param([string]$Name)
    if ($Name -ne 'ALP_Ziraat_Suru_Takip') { throw "Unexpected image name: $Name" }
    if ($running) { return @{Id=123} }
}
try {
    Wait-RunningApp -TimeoutSeconds 0
    throw 'Installer continued while application was open'
} catch {
    if ($_.Exception.Message -notlike 'Uygulama hala acik*') { throw }
}
$running = $false
Wait-RunningApp -TimeoutSeconds 0
"""
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps],
            env={**os.environ, "ALP_TEST_ZIP_SCRIPT": str(script)}, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="alp_installer_test_")))
        self.install_dir = self.root / "program"
        self.target = self.install_dir / setup.APP_EXE
        self.source = self.root / setup.APP_EXE
        self.source.write_bytes(b"replacement EXE fixture")
        self.enterContext(patch.object(setup, "LOCAL_DATA", self.root))
        self.enterContext(patch.object(setup, "INSTALL_DIR", self.install_dir))
        self.enterContext(patch.object(setup, "resource_path", side_effect=lambda name: self.root / name))
        self.enterContext(patch.object(setup, "create_shortcuts"))
        self.enterContext(patch.object(setup, "cleanup_legacy_install"))
        self.enterContext(patch.object(sys, "argv", ["setup.exe"]))
        self.dialog = self.enterContext(patch.object(setup, "show_message"))

    def report(self):
        log, = (self.root / "ALP Ziraat" / "KurulumLoglari").glob("kurulum-*.log")
        message = self.dialog.call_args.args[1]
        return message, log, log.read_text(encoding="utf-8")

    def test_clean_install_rename_denied_produces_report(self):
        original_copy = setup.copy_replace_with_retry
        denied = PermissionError(13, "fixture permission error")
        denied.winerror = 5
        with (
            patch.object(setup.os, "replace", side_effect=denied),
            patch.object(setup, "copy_replace_with_retry", side_effect=lambda a, b: original_copy(a, b, 0)),
            patch.object(setup, "alp_process_ids", return_value="none"),
        ):
            self.assertEqual(setup.main(), 1)
        message, log, report = self.report()
        self.assertIn("WinError 5", message)
        self.assertIn(str(log), message)
        self.assertIn("stage=replace_destination", report)
        self.assertIn("destination=missing staged=present", report)
        self.assertIn("alp_process_ids=none", report)
        self.assertIn("winerror=5 errno=13", report)
        self.assertNotIn(str(self.root), report)
        self.assertFalse(self.target.exists())
        self.assertEqual(list(self.install_dir.glob("*.new.*")), [])

    def test_reports_copy_failure_before_rename(self):
        denied = PermissionError(13, "fixture copy error")
        denied.winerror = 5
        original_copy = setup.copy_replace_with_retry
        with (
            patch.object(setup.shutil, "copy2", side_effect=denied),
            patch.object(setup.os, "replace") as replace,
            patch.object(setup, "copy_replace_with_retry", side_effect=lambda a, b: original_copy(a, b, 0)),
            patch.object(setup, "alp_process_ids", return_value="none"),
        ):
            self.assertEqual(setup.main(), 1)
        replace.assert_not_called()
        _, _, report = self.report()
        self.assertIn("stage=copy_payload", report)
        self.assertIn("destination=missing staged=missing", report)

    def test_handles_real_locked_target_and_reports_success_after_unlock(self):
        self.install_dir.mkdir()
        self.target.write_bytes(b"existing EXE fixture")
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        create_file = kernel.CreateFileW
        create_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        create_file.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = create_file(str(self.target), 0x80000000, 0, None, 3, 0, None)
        if handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            with self.assertLogs(setup.LOG) as captured:
                with self.assertRaises(OSError):
                    setup.copy_replace_with_retry(self.source, self.target, timeout=0)
        finally:
            kernel.CloseHandle(handle)
        self.assertIn("stage=replace_destination", "\n".join(captured.output))
        self.assertRegex("\n".join(captured.output), r"winerror=(5|32)\b")
        self.assertEqual(self.target.read_bytes(), b"existing EXE fixture")
        self.assertEqual(setup.main(), 0)
        _, _, report = self.report()
        self.assertIn("install_complete", report)
        self.assertEqual(self.target.read_bytes(), self.source.read_bytes())

    def test_uses_temp_when_primary_log_folder_is_unwritable(self):
        blocked = self.root / "not_a_directory"
        blocked.touch()
        with patch.object(setup, "LOCAL_DATA", blocked), patch.dict(os.environ, {"TEMP": str(self.root)}):
            handler = setup.open_diagnostic_log()
            self.assertIsNotNone(handler)
            try:
                self.assertEqual(Path(handler.baseFilename).parent, self.root / "ALP_KurulumLoglari")
            finally:
                handler.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
