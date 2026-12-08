"""The vendored Ionic (singlepane/web/vendor): its LOCK, the vendoring script's lock writer, and the Pages build copying it."""
import hashlib
import importlib.util
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "singlepane" / "web"
VENDOR = WEB / "vendor"


def lock_lines(vendor):
    lines = [line for line in (vendor / "LOCK").read_text().splitlines() if line.strip() and not line.startswith("#")]
    return [line.split("  ", 1) for line in lines]


def test_vendor_lock_matches_files():
    listed = lock_lines(VENDOR)
    assert listed
    for digest, name in listed:
        assert hashlib.sha256((VENDOR / name).read_bytes()).hexdigest() == digest, name
    on_disk = {path.relative_to(VENDOR).as_posix() for path in VENDOR.rglob("*") if path.is_file() and path.name != "LOCK"}
    assert on_disk == {name for _, name in listed}


def test_vendor_has_what_the_page_loads():
    names = {name for _, name in lock_lines(VENDOR)}
    assert {"ionic/ionic.esm.js", "css/ionic.bundle.css", "css/dark.class.css"} <= names
    for icon in ("mail-unread-outline", "list-outline", "stats-chart-outline", "settings-outline", "chevron-back", "ellipsis-horizontal"):
        assert f"ionic/svg/{icon}.svg" in names, icon
    assert not [name for name in names if name.startswith("ionic/svg/") and name.count("/") != 2]


def script():
    spec = importlib.util.spec_from_file_location("vendor_ionic", ROOT / "scripts" / "vendor_ionic.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_script_writes_a_lock_of_exactly_the_files_under_vendor(tmp_path):
    (tmp_path / "ionic").mkdir()
    (tmp_path / "ionic" / "a.js").write_bytes(b"a")
    (tmp_path / "b.css").write_bytes(b"b")
    (tmp_path / "LOCK").write_text("stale\n")
    script().write_lock(tmp_path, "9.0.15")
    lines = (tmp_path / "LOCK").read_text().splitlines()
    assert lines[0].startswith("# ") and "9.0.15" in lines[0]
    assert lines[1:] == [f"{hashlib.sha256(b'b').hexdigest()}  b.css", f"{hashlib.sha256(b'a').hexdigest()}  ionic/a.js"]


def test_pages_build_copies_vendor(tmp_path):
    done = subprocess.run([sys.executable, str(ROOT / "scripts" / "build_pages.py"), str(WEB), str(tmp_path / "_site")],
                          capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    for _, name in lock_lines(VENDOR):
        assert (tmp_path / "_site" / "vendor" / name).read_bytes() == (VENDOR / name).read_bytes(), name
    assert (tmp_path / "_site" / "vendor" / "LOCK").read_bytes() == (VENDOR / "LOCK").read_bytes()
    for name in ("strings.js", "strings/en.json", "strings/ru.json", "screens/tasks.js", "screens/inbox.js"):
        assert (tmp_path / "_site" / name).read_bytes() == (WEB / name).read_bytes(), name
