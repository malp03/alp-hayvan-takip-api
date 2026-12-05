import ctypes
import csv
import logging
import os
import shutil
import stat
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path


APP_NAME = "Alp Ziraat Sürü Takip"
APP_EXE = "ALP_Ziraat_Suru_Takip.exe"
APP_ICON = "alp_ziraat_pdf_dark.ico"
LOCAL_DATA = Path(os.environ.get("LOCALAPPDATA", str(Path.home())))
INSTALL_DIR = LOCAL_DATA / "Programs" / APP_NAME
COPY_RETRY_SECONDS = 90
LOCKED_WINERRORS = {5, 32}
LEGACY_APP_NAMES = ("ALP Ziraat Hayvan Takip",)
LEGACY_INSTALL_DIRS = (
    LOCAL_DATA / "Programs" / "ALP Ziraat Hayvan Takip",
)
LOG = logging.getLogger("alp.setup")
LOG.setLevel(logging.INFO)
LOG.propagate = False


def open_diagnostic_log() -> logging.FileHandler | None:
    filename = f"kurulum-{datetime.now():%Y%m%d-%H%M%S-%f}-{os.getpid()}.log"
    directories = (
        LOCAL_DATA / "ALP Ziraat" / "KurulumLoglari",
        Path(os.environ.get("TEMP") or Path.home()) / "ALP_KurulumLoglari",
    )
    for directory in directories:
        try:
            directory.mkdir(parents=True, exist_ok=True)
            handler = logging.FileHandler(directory / filename, mode="x", encoding="utf-8")
        except OSError:
            continue
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        return handler
    return None


def file_state(path: Path) -> str:
    try:
        info = path.stat()
    except FileNotFoundError:
        return "missing"
    except OSError as exc:
        return f"unknown(winerror={getattr(exc, 'winerror', None)},errno={exc.errno})"
    attributes = getattr(info, "st_file_attributes", 0)
    return f"present(readonly={bool(attributes & stat.FILE_ATTRIBUTE_READONLY)},size={info.st_size})"


def alp_process_ids() -> str:
    tasklist = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "tasklist.exe"
    try:
        result = subprocess.run(
            [str(tasklist), "/FI", f"IMAGENAME eq {APP_EXE}", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, errors="replace", timeout=5,
            check=True, creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    pids = [row[1] for row in csv.reader(result.stdout.splitlines())
            if len(row) >= 2 and row[0].casefold() == APP_EXE.casefold() and row[1].isdigit()]
    return ",".join(pids) or "none"


def resource_path(name: str) -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base / name


def ps_quote(value: Path | str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def show_message(title: str, message: str, error: bool = False) -> None:
    flags = 0x10 if error else 0x40
    ctypes.windll.user32.MessageBoxW(None, message, title, flags)


def is_locked_error(exc: BaseException) -> bool:
    return isinstance(exc, OSError) and getattr(exc, "winerror", None) in LOCKED_WINERRORS


def copy_replace_with_retry(source: Path, destination: Path, timeout: int = COPY_RETRY_SECONDS) -> None:
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        LOG.error("file_failed stage=create_install_folder file=%s winerror=%s errno=%s",
                  destination.name, getattr(exc, "winerror", None), exc.errno)
        raise
    temp_destination = destination.with_name(f"{destination.name}.new.{os.getpid()}")
    LOG.info("file_start file=%s payload=%s destination=%s",
             destination.name, file_state(source), file_state(destination))
    deadline = time.monotonic() + timeout
    attempt = 0
    while True:
        attempt += 1
        stage = "copy_payload"
        try:
            shutil.copy2(source, temp_destination)
            stage = "replace_destination"
            os.replace(temp_destination, destination)
            LOG.info("file_complete file=%s attempts=%s", destination.name, attempt)
            return
        except OSError as exc:
            retry = is_locked_error(exc) and time.monotonic() < deadline
            if attempt == 1 or not retry:
                LOG.log(logging.WARNING if retry else logging.ERROR,
                        "file_failed stage=%s file=%s attempt=%s retry=%s winerror=%s errno=%s "
                        "destination=%s staged=%s alp_process_ids=%s",
                        stage, destination.name, attempt, retry, getattr(exc, "winerror", None), exc.errno,
                        file_state(destination), file_state(temp_destination),
                        alp_process_ids() if destination.name == APP_EXE else "not_checked")
            try:
                temp_destination.unlink(missing_ok=True)
            except OSError as cleanup_error:
                if attempt == 1 or not retry:
                    LOG.warning("staged_cleanup_failed file=%s winerror=%s errno=%s",
                                destination.name, getattr(cleanup_error, "winerror", None), cleanup_error.errno)
            if retry:
                time.sleep(1.0)
                continue
            if is_locked_error(exc) and destination.name == APP_EXE:
                detail = ("Dosya başka bir işlem tarafından kullanılıyor." if exc.winerror == 32
                          else "Windows dosyaya erişimi engelledi.")
                raise OSError(f"Uygulama dosyası kurulamadı (WinError {exc.winerror}). {detail}") from exc
            raise


def create_shortcuts() -> None:
    exe_path = INSTALL_DIR / APP_EXE
    icon_path = INSTALL_DIR / APP_ICON
    uninstall_path = INSTALL_DIR / "uninstall.ps1"
    script = f"""
$appName = {ps_quote(APP_NAME)}
$installDir = {ps_quote(INSTALL_DIR)}
$exePath = {ps_quote(exe_path)}
$iconPath = {ps_quote(icon_path)}
$uninstallPath = {ps_quote(uninstall_path)}
$shortcutIcon = if (Test-Path $iconPath) {{ "$iconPath,0" }} else {{ "$exePath,0" }}
$shell = New-Object -ComObject WScript.Shell
$desktopShortcut = Join-Path ([Environment]::GetFolderPath("Desktop")) "$appName.lnk"
$shortcut = $shell.CreateShortcut($desktopShortcut)
$shortcut.TargetPath = $exePath
$shortcut.WorkingDirectory = $installDir
$shortcut.IconLocation = $shortcutIcon
$shortcut.Description = "Alp Ziraat Sürü Takip Sistemi"
$shortcut.Save()
$startDir = Join-Path ([Environment]::GetFolderPath("Programs")) "ALP Ziraat"
New-Item -ItemType Directory -Force -Path $startDir | Out-Null
$startShortcut = Join-Path $startDir "$appName.lnk"
$shortcut = $shell.CreateShortcut($startShortcut)
$shortcut.TargetPath = $exePath
$shortcut.WorkingDirectory = $installDir
$shortcut.IconLocation = $shortcutIcon
$shortcut.Description = "Alp Ziraat Sürü Takip Sistemi"
$shortcut.Save()
$uninstallShortcut = Join-Path $startDir "ALP Ziraat Kaldir.lnk"
$shortcut = $shell.CreateShortcut($uninstallShortcut)
$shortcut.TargetPath = "powershell.exe"
$shortcut.Arguments = "-NoProfile -ExecutionPolicy Bypass -File `"$uninstallPath`""
$shortcut.WorkingDirectory = $installDir
$shortcut.Save()
"""
    subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
        check=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )


def cleanup_legacy_install() -> None:
    desktop = Path(os.path.expandvars(r"%USERPROFILE%\Desktop"))
    start_dir = Path(os.environ.get("APPDATA", str(Path.home()))) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "ALP Ziraat"
    for old_name in LEGACY_APP_NAMES:
        for shortcut in (desktop / f"{old_name}.lnk", start_dir / f"{old_name}.lnk"):
            try:
                shortcut.unlink(missing_ok=True)
            except Exception:
                pass
    for old_dir in LEGACY_INSTALL_DIRS:
        try:
            if old_dir.exists() and old_dir.resolve() != INSTALL_DIR.resolve():
                shutil.rmtree(old_dir, ignore_errors=True)
        except Exception:
            pass


def wait_for_process(pid: int, timeout: int = 45) -> None:
    if not pid:
        return
    handle = ctypes.windll.kernel32.OpenProcess(0x00100000, False, int(pid))
    if handle:
        try:
            result = ctypes.windll.kernel32.WaitForSingleObject(handle, timeout * 1000)
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
        LOG.info("wait_for_app pid=%s result=%s", pid, result)
        if result == 0x102:
            raise OSError("Güncelleme bekliyor. Açık işlemlerinizi kaydedin, uygulamayı kapatın ve kurulumu yeniden başlatın.")
    else:
        LOG.warning("wait_for_app pid=%s result=process_handle_unavailable", pid)


def install() -> None:
    source_exe = resource_path(APP_EXE)
    source_icon = resource_path(APP_ICON)
    uninstall_script = resource_path("uninstall.ps1")
    uninstall_bat = resource_path("Kaldir.bat")

    if not source_exe.exists():
        raise FileNotFoundError(f"Kurulum paketi eksik: {source_exe}")

    copy_replace_with_retry(source_exe, INSTALL_DIR / APP_EXE)
    if source_icon.exists():
        copy_replace_with_retry(source_icon, INSTALL_DIR / APP_ICON)

    if uninstall_script.exists():
        copy_replace_with_retry(uninstall_script, INSTALL_DIR / "uninstall.ps1")
    if uninstall_bat.exists():
        copy_replace_with_retry(uninstall_bat, INSTALL_DIR / "Kaldir.bat")

    LOG.info("step=create_shortcuts")
    create_shortcuts()
    LOG.info("step=cleanup_legacy_install")
    cleanup_legacy_install()


def parse_args(argv: list[str]) -> dict:
    args = {"launch": False, "wait_pid": 0}
    index = 0
    while index < len(argv):
        value = argv[index]
        if value == "--launch":
            args["launch"] = True
        elif value == "--wait-pid" and index + 1 < len(argv):
            try:
                args["wait_pid"] = int(argv[index + 1])
            except ValueError:
                args["wait_pid"] = 0
            index += 1
        index += 1
    return args


def launch_app() -> None:
    exe_path = INSTALL_DIR / APP_EXE
    if exe_path.exists():
        subprocess.Popen([str(exe_path)], cwd=str(INSTALL_DIR), close_fds=True)


def main() -> int:
    args = parse_args(sys.argv[1:])
    handler = open_diagnostic_log()
    if handler:
        LOG.addHandler(handler)
    try:
        LOG.info("setup_start windows_build=%s mode=%s",
                 sys.getwindowsversion().build, "update" if args["wait_pid"] else "manual")
        step = "wait_for_app"
        error_title = "Kurulum tamamlanamadı:"
        try:
            wait_for_process(args["wait_pid"])
            step = "install"
            install()
            LOG.info("install_complete")
            show_message(APP_NAME, f"Kurulum tamamlandı:\n{INSTALL_DIR}")
            if args["launch"]:
                step = "launch"
                error_title = "Kurulum tamamlandı, ancak uygulama açılamadı:"
                launch_app()
        except Exception as exc:
            reason = exc.__cause__ or exc
            LOG.error("setup_failed step=%s error_type=%s winerror=%s errno=%s returncode=%s",
                      step, type(reason).__name__, getattr(reason, "winerror", None),
                      getattr(reason, "errno", None), getattr(reason, "returncode", None))
            log_hint = (f"Destek için şu tanı dosyasını gönderin:\n{handler.baseFilename}" if handler
                        else "Tanı dosyası yazılamadı. Bu ekranın görüntüsünü desteğe gönderin.")
            show_message(APP_NAME, f"{error_title}\n{exc}\n\n{log_hint}", error=True)
            return 1
        LOG.info("setup_complete")
        return 0
    finally:
        if handler:
            LOG.removeHandler(handler)
            handler.close()


if __name__ == "__main__":
    raise SystemExit(main())
