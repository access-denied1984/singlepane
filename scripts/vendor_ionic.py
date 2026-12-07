"""Vendor Ionic into singlepane/web/vendor: download @ionic/core with `npm pack`, copy its web components, the bundled stylesheet,
the class-based dark palette and the named icons, and write LOCK (a sha256 of every file).

The page loads nothing remote, so everything it needs of Ionic is committed. Re-run it to change the version or the icons.
Usage: python scripts/vendor_ionic.py VERSION ICON...
"""
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

VENDOR = Path(__file__).resolve().parent.parent / "singlepane" / "web" / "vendor"


def pack(package, directory):
    """The unpacked `package` (`name@version`), as the folder `package/` of its npm tarball."""
    done = subprocess.run(["npm", "pack", package, "--silent"], cwd=directory, capture_output=True, text=True)
    if done.returncode:
        raise SystemExit(f"npm pack {package}: {done.stderr.strip()}")
    tarball = Path(directory) / done.stdout.strip().splitlines()[-1]
    shutil.unpack_archive(tarball, Path(directory) / tarball.stem, "gztar")
    return Path(directory) / tarball.stem / "package"


def write_lock(vendor, version):
    """LOCK: a comment line, then `<sha256>  <path>` for every file under `vendor`, sorted by path."""
    vendor = Path(vendor)
    files = sorted(path for path in vendor.rglob("*") if path.is_file() and path.name != "LOCK")
    lines = [f"# vendored by scripts/vendor_ionic.py: @ionic/core {version}"]
    if (vendor / "fonts").is_dir():
        lines.append("# fonts/: @fontsource-variable/{inter,roboto,golos-text,ibm-plex-sans,manrope}, latin and cyrillic subsets, wght axis (SIL OFL)")
    lines += [f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.relative_to(vendor).as_posix()}" for path in files]
    (vendor / "LOCK").write_text("\n".join(lines) + "\n")


def vendor(version, icons, destination=VENDOR):
    destination = Path(destination)
    with tempfile.TemporaryDirectory() as scratch:
        core = pack(f"@ionic/core@{version}", scratch)
        wanted = json.loads((core / "package.json").read_text())["dependencies"]["ionicons"].lstrip("^~")
        pictures = pack(f"ionicons@{wanted}", scratch)
        fonts = Path(scratch) / "fonts"
        if (destination / "fonts").is_dir():
            shutil.copytree(destination / "fonts", fonts)      # the fonts are not Ionic's: they stay
        if destination.exists():
            shutil.rmtree(destination)
        if fonts.is_dir():
            shutil.copytree(fonts, destination / "fonts")
        # every icon of ionicons is in dist/ionic/svg: only the named ones are kept
        shutil.copytree(core / "dist" / "ionic", destination / "ionic", ignore=shutil.ignore_patterns("svg", "*.map"))
        (destination / "css").mkdir()
        shutil.copy(core / "css" / "ionic.bundle.css", destination / "css" / "ionic.bundle.css")
        shutil.copy(core / "css" / "palettes" / "dark.class.css", destination / "css" / "dark.class.css")
        (destination / "ionic" / "svg").mkdir()
        for name in icons:
            source = pictures / "dist" / "svg" / f"{name}.svg"
            if not source.is_file():
                raise SystemExit(f"no such icon: {name}")
            shutil.copy(source, destination / "ionic" / "svg" / f"{name}.svg")
        shutil.copy(core / "LICENSE", destination / "LICENSE.ionic")
        shutil.copy(pictures / "LICENSE", destination / "LICENSE.ionicons")
    write_lock(destination, version)


def main(argv):
    if len(argv) < 3:
        raise SystemExit("usage: vendor_ionic.py VERSION ICON...")
    vendor(argv[1], argv[2:])


if __name__ == "__main__":
    main(sys.argv)
