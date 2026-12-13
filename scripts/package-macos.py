#!/usr/bin/env python3
"""Manifest-driven macOS app bundler and installer builder for Sim Bridge.

Reads ``installer/macos.json`` and packages a Flutter/Xcode-built ``Sim Bridge.app``
(passed via ``--app-bundle``) or a single executable (``--binary``) into:
  - ``<AppName>.app`` (signed, verified macOS application bundle)
  - ``<prefix>-<version>-macos-<arch>.zip`` (ditto archive preserving signatures/symlinks)
  - ``<prefix>-<version>-macos-<arch>.dmg`` (drag-to-Applications disk image)
  - ``<prefix>-<version>-macos-<arch>.pkg`` (macOS Installer package supporting user/system install)
  - ``SHA256SUMS.txt`` over all archive artifacts

Uses only Python 3 stdlib and built-in macOS Xcode/Apple tools. Signing and notarization are
optional: when ``MACOS_SIGN_IDENTITY`` is unset or ``-``, outputs are ad-hoc signed while
preserving Flutter/Runner sandbox entitlements and verified with ``codesign --verify --strict --deep``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import pathlib
import platform
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any
from xml.sax.saxutils import escape as xml_escape

LOG = logging.getLogger("package-macos")
VALID_FORMATS = ("app", "zip", "dmg", "pkg")
FORBIDDEN_DYLIB_PREFIXES = ("/opt/homebrew/", "/usr/local/")
MACH_O_MAGICS = (
    b"\xfe\xed\xfa\xce",
    b"\xce\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf",
    b"\xcf\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe",
    b"\xbe\xba\xfe\xca",
    b"\xca\xfe\xba\xbf",
    b"\xbf\xba\xfe\xca",
)


def configure_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        datefmt="%H:%M:%S",
    )


def run(
    cmd: list[str],
    *,
    cwd: pathlib.Path | None = None,
    capture: bool = False,
) -> subprocess.CompletedProcess[str]:
    LOG.debug("Running: %s", " ".join(cmd))
    return subprocess.run(
        cmd,
        cwd=cwd,
        check=True,
        text=True,
        capture_output=capture,
    )


def detect_arch() -> str:
    machine = platform.machine().lower()
    if machine in ("arm64", "aarch64"):
        return "arm64"
    if machine in ("x86_64", "amd64"):
        return "x86_64"
    return machine


def load_manifest(path: pathlib.Path) -> dict[str, Any]:
    if not path.is_file():
        raise SystemExit(f"Manifest not found: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    for key in ("app_name", "binary_name", "bundle_id"):
        if not data.get(key):
            raise SystemExit(f"Manifest {path} is missing required key: {key}")
    return data


def detect_version_from_pubspec(root: pathlib.Path) -> tuple[str | None, str | None]:
    pubspec = root / "app/pubspec.yaml"
    if not pubspec.is_file():
        return None, None
    m = re.search(
        r'^version:\s*[\'"]?([^\s\'"]+)[\'"]?(?:\s+#.*)?\s*$',
        pubspec.read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    if not m:
        return None, None
    raw = m.group(1)
    if "+" in raw:
        name, build = raw.split("+", 1)
        return name, build
    return raw, None


def is_mach_o(path: pathlib.Path) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    try:
        with path.open("rb") as f:
            magic = f.read(4)
        return magic in MACH_O_MAGICS
    except OSError:
        return False


def verify_no_non_system_dylibs(binary: pathlib.Path) -> None:
    if not is_mach_o(binary):
        return
    linked = subprocess.check_output(["otool", "-L", str(binary)], text=True)
    bad = [
        line.strip()
        for line in linked.splitlines()[1:]
        if any(prefix in line for prefix in FORBIDDEN_DYLIB_PREFIXES)
    ]
    if bad:
        joined = "\n  ".join(bad)
        raise SystemExit(
            f"{binary.name} links against non-system libraries and is not self-contained:\n  {joined}"
        )


def find_nested_signable_targets(
    app_dir: pathlib.Path, main_executable: pathlib.Path
) -> list[pathlib.Path]:
    """Find nested Mach-O binaries, dylibs, and framework/plugin bundles deepest-first."""
    main_resolved = main_executable.resolve()
    files: list[pathlib.Path] = []
    bundles: list[pathlib.Path] = []

    contents = app_dir / "Contents"
    if not contents.is_dir():
        return []

    for dirpath, dirnames, filenames in os.walk(contents):
        current = pathlib.Path(dirpath)
        for d in dirnames:
            candidate = current / d
            if candidate.is_symlink():
                continue
            if candidate.suffix in (".framework", ".app", ".xpc", ".appex", ".bundle"):
                bundles.append(candidate)
        for name in filenames:
            candidate = current / name
            if candidate.is_symlink():
                continue
            try:
                if candidate.resolve() == main_resolved:
                    continue
            except OSError:
                continue
            if candidate.suffix in (".dylib", ".so") or is_mach_o(candidate):
                files.append(candidate)

    files.sort(key=lambda p: len(p.parts), reverse=True)
    bundles.sort(key=lambda p: len(p.parts), reverse=True)
    return files + bundles


def write_licenses_and_notices(
    root: pathlib.Path,
    manifest: dict[str, Any],
    resources_dir: pathlib.Path,
) -> pathlib.Path | None:
    lic_cfg = manifest.get("licenses")
    if not lic_cfg:
        return None

    files = lic_cfg.get("files", [])
    parts: list[str] = []
    if lic_cfg.get("intro"):
        parts.append(lic_cfg["intro"])

    sep = "\n" + ("=" * 80) + "\n"
    for rel in files:
        src = (root / rel).resolve()
        if not src.is_file():
            raise SystemExit(f"License file not found: {src}")
        shutil.copy2(src, resources_dir / src.name)
        parts.append(src.read_text(encoding="utf-8").strip())

    combined_path: pathlib.Path | None = None
    if parts:
        combined_path = resources_dir / "LICENSE.txt"
        combined_path.write_text(sep.join(parts) + "\n", encoding="utf-8")

    return combined_path


def codesign(
    target: pathlib.Path,
    identity: str,
    *,
    entitlements: pathlib.Path | None = None,
    is_app_bundle: bool = False,
) -> None:
    cmd = ["codesign", "--force", "--sign", identity]
    if identity != "-":
        cmd.extend(["--options", "runtime", "--timestamp"])
    if entitlements and is_app_bundle:
        cmd.extend(["--entitlements", str(entitlements)])
    cmd.append(str(target))
    run(cmd)


def create_zip(app_dir: pathlib.Path, zip_path: pathlib.Path) -> None:
    if zip_path.exists():
        zip_path.unlink()
    LOG.info("Creating zip archive %s...", zip_path.name)
    run(
        [
            "ditto",
            "-c",
            "-k",
            "--sequesterRsrc",
            "--keepParent",
            str(app_dir),
            str(zip_path),
        ]
    )


def create_dmg(
    app_dir: pathlib.Path,
    dmg_path: pathlib.Path,
    *,
    volume_name: str,
    license_file: pathlib.Path | None,
    sign_identity: str,
    work_dir: pathlib.Path,
) -> None:
    if dmg_path.exists():
        dmg_path.unlink()
    stage = work_dir / "dmg-stage"
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)
    # ditto preserves bundle metadata, symlinks, frameworks, and signatures.
    run(["ditto", str(app_dir), str(stage / app_dir.name)])
    (stage / "Applications").symlink_to("/Applications")
    if license_file and license_file.is_file():
        shutil.copy2(license_file, stage / "LICENSE.txt")

    LOG.info("Creating DMG image %s (volume '%s')...", dmg_path.name, volume_name)
    run(
        [
            "hdiutil",
            "create",
            "-volname",
            volume_name,
            "-srcfolder",
            str(stage),
            "-ov",
            "-format",
            "UDZO",
            str(dmg_path),
        ]
    )
    if sign_identity != "-":
        codesign(dmg_path, sign_identity)


def create_pkg(
    app_dir: pathlib.Path,
    pkg_path: pathlib.Path,
    *,
    manifest: dict[str, Any],
    version: str,
    license_file: pathlib.Path | None,
    installer_identity: str | None,
    work_dir: pathlib.Path,
) -> None:
    if pkg_path.exists():
        pkg_path.unlink()
    pkg_cfg = manifest.get("pkg", {})
    pkg_id = pkg_cfg.get("identifier", f"{manifest['bundle_id']}.pkg")
    install_loc = pkg_cfg.get("install_location", "/Applications")
    allow_user = bool(pkg_cfg.get("allow_current_user_home", True))
    allow_system = bool(pkg_cfg.get("allow_local_system", True))

    pkg_root = work_dir / "pkg-root"
    if pkg_root.exists():
        shutil.rmtree(pkg_root)
    pkg_root.mkdir(parents=True)
    run(["ditto", str(app_dir), str(pkg_root / app_dir.name)])

    component_plist = work_dir / "component.plist"
    with component_plist.open("wb") as f:
        plistlib.dump(
            [
                {
                    "RootRelativeBundlePath": app_dir.name,
                    "BundleIsRelocatable": False,
                    "BundleIsVersionChecked": True,
                    "BundleHasStrictIdentifier": True,
                    "BundleOverwriteAction": "upgrade",
                }
            ],
            f,
        )

    archive_prefix = manifest.get("archive_prefix", manifest["binary_name"])
    component_pkg = work_dir / f"{archive_prefix}-component.pkg"
    LOG.info("Building component pkg...")
    run(
        [
            "pkgbuild",
            "--root",
            str(pkg_root),
            "--component-plist",
            str(component_plist),
            "--identifier",
            pkg_id,
            "--version",
            version,
            "--install-location",
            install_loc,
            str(component_pkg),
        ]
    )

    pkg_resources = work_dir / "pkg-resources"
    pkg_resources.mkdir(exist_ok=True)
    license_tag = ""
    if license_file and license_file.is_file():
        shutil.copy2(license_file, pkg_resources / "LICENSE.txt")
        license_tag = '    <license file="LICENSE.txt" mime-type="text/plain"/>\n'

    display_name = xml_escape(manifest.get("display_name", manifest["app_name"]))
    dist_xml = work_dir / "distribution.xml"
    dist_xml.write_text(
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<installer-gui-script minSpecVersion="2">\n'
        f"    <title>{display_name} {xml_escape(version)}</title>\n"
        f"{license_tag}"
        '    <options customize="never" require-scripts="false" hostArchitectures="arm64,x86_64"/>\n'
        f'    <domains enable_anywhere="false" enable_currentUserHome="{str(allow_user).lower()}" '
        f'enable_localSystem="{str(allow_system).lower()}"/>\n'
        '    <choices-outline>\n'
        '        <line choice="default">\n'
        '            <line choice="app"/>\n'
        '        </line>\n'
        '    </choices-outline>\n'
        '    <choice id="default"/>\n'
        '    <choice id="app" visible="false">\n'
        f'        <pkg-ref id="{xml_escape(pkg_id)}"/>\n'
        '    </choice>\n'
        f'    <pkg-ref id="{xml_escape(pkg_id)}" version="{xml_escape(version)}" '
        f'onConclusion="none">{xml_escape(component_pkg.name)}</pkg-ref>\n'
        '</installer-gui-script>\n',
        encoding="utf-8",
    )

    cmd = [
        "productbuild",
        "--distribution",
        str(dist_xml),
        "--package-path",
        str(work_dir),
        "--resources",
        str(pkg_resources),
    ]
    if installer_identity:
        cmd.extend(["--sign", installer_identity, "--timestamp"])
    cmd.append(str(pkg_path))
    LOG.info("Building product installer %s...", pkg_path.name)
    run(cmd)


def notarize_and_staple(
    target: pathlib.Path,
    *,
    staple_targets: list[pathlib.Path],
    apple_id: str | None,
    team_id: str | None,
    app_password: str | None,
    keychain_profile: str | None,
) -> None:
    cmd = ["xcrun", "notarytool", "submit", str(target), "--wait"]
    if keychain_profile:
        cmd.extend(["--keychain-profile", keychain_profile])
    elif apple_id and team_id and app_password:
        cmd.extend(
            [
                "--apple-id",
                apple_id,
                "--team-id",
                team_id,
                "--password",
                app_password,
            ]
        )
    else:
        raise SystemExit(
            "--notarize requires either --notary-profile or APPLE_ID, APPLE_TEAM_ID and APPLE_APP_PASSWORD."
        )
    LOG.info("Submitting %s for Apple notarization...", target.name)
    run(cmd)
    for item in staple_targets:
        if item.exists():
            LOG.info("Stapling notarization ticket to %s...", item.name)
            run(["xcrun", "stapler", "staple", str(item)])


def sha256_file(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def populate_bundle(
    root: pathlib.Path,
    manifest: dict[str, Any],
    args: argparse.Namespace,
    app_dir: pathlib.Path,
    version: str,
    build_number: str | None,
) -> tuple[pathlib.Path, pathlib.Path | None]:
    """Copy a prebuilt .app bundle intact or assemble one from --binary."""
    app_name = manifest["app_name"]
    display_name = manifest.get("display_name", app_name)
    binary_name = manifest["binary_name"]
    preserve_bundle_version = bool(manifest.get("preserve_bundle_version", False))

    if args.app_bundle:
        src_bundle = args.app_bundle.resolve()
        if not src_bundle.is_dir():
            raise SystemExit(f"App bundle not found: {src_bundle}")
        run(["ditto", str(src_bundle), str(app_dir)])
        macos_dir = app_dir / "Contents/MacOS"
        resources_dir = app_dir / "Contents/Resources"
        macos_dir.mkdir(parents=True, exist_ok=True)
        resources_dir.mkdir(parents=True, exist_ok=True)

        app_binary = macos_dir / binary_name
        if not app_binary.is_file():
            raise SystemExit(f"Expected executable missing in app bundle: {app_binary}")
        app_binary.chmod(0o755)

        license_file = write_licenses_and_notices(root, manifest, resources_dir)

        plist_path = app_dir / "Contents/Info.plist"
        plist_data: dict[str, Any] = (
            plistlib.loads(plist_path.read_bytes()) if plist_path.is_file() else {}
        )
        plist_data.setdefault("CFBundleExecutable", binary_name)
        plist_data.setdefault("CFBundleIdentifier", manifest["bundle_id"])
        plist_data.setdefault("CFBundleName", app_name)
        plist_data.setdefault("CFBundleDisplayName", display_name)
        plist_data.setdefault("CFBundlePackageType", "APPL")
        plist_data.setdefault("CFBundleShortVersionString", version)
        if not preserve_bundle_version:
            plist_data["CFBundleShortVersionString"] = version
            plist_data["CFBundleVersion"] = build_number or version
        else:
            plist_data.setdefault("CFBundleVersion", build_number or version)
        plist_data.setdefault("LSMinimumSystemVersion", manifest.get("min_macos", "12.0"))
        for k, v in manifest.get("info_plist", {}).items():
            plist_data.setdefault(k, v)
        with plist_path.open("wb") as f:
            plistlib.dump(plist_data, f)
        return app_binary, license_file

    if not args.binary:
        raise SystemExit("Pass --app-bundle <path/to/Sim Bridge.app> (or --binary <path>).")

    src_bin = args.binary.resolve()
    if not src_bin.is_file():
        raise SystemExit(f"Binary not found: {src_bin}")

    macos_dir = app_dir / "Contents/MacOS"
    resources_dir = app_dir / "Contents/Resources"
    macos_dir.mkdir(parents=True)
    resources_dir.mkdir(parents=True)
    app_binary = macos_dir / binary_name
    shutil.copy2(src_bin, app_binary)
    app_binary.chmod(0o755)

    license_file = write_licenses_and_notices(root, manifest, resources_dir)

    plist_data = {
        "CFBundleExecutable": binary_name,
        "CFBundleIdentifier": manifest["bundle_id"],
        "CFBundleName": app_name,
        "CFBundleDisplayName": display_name,
        "CFBundlePackageType": "APPL",
        "CFBundleShortVersionString": version,
        "CFBundleVersion": build_number or version,
        "LSMinimumSystemVersion": manifest.get("min_macos", "12.0"),
    }
    plist_data.update(manifest.get("info_plist", {}))
    with (app_dir / "Contents/Info.plist").open("wb") as f:
        plistlib.dump(plist_data, f)
    return app_binary, license_file


def parse_args(argv: list[str]) -> argparse.Namespace:
    root = pathlib.Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(
        description="Build macOS .app bundle and installer packages from installer/macos.json."
    )
    parser.add_argument(
        "--config",
        type=pathlib.Path,
        default=root / "installer/macos.json",
        help="Path to packaging manifest JSON (default: installer/macos.json).",
    )
    parser.add_argument(
        "--app-bundle",
        type=pathlib.Path,
        help="Prebuilt Flutter/Xcode .app bundle directory to sign and package intact.",
    )
    parser.add_argument(
        "--binary",
        type=pathlib.Path,
        help="Prebuilt executable path (fallback if --app-bundle is not used).",
    )
    parser.add_argument(
        "--version",
        help="Override package version (auto-detected from app/pubspec.yaml if omitted).",
    )
    parser.add_argument(
        "--arch",
        help="Architecture label for archive names: arm64, x86_64, universal (default: auto).",
    )
    parser.add_argument(
        "--formats",
        help="Comma-separated output formats from {app,zip,dmg,pkg} (default: manifest formats).",
    )
    parser.add_argument(
        "--output",
        type=pathlib.Path,
        default=root / "artifacts/macos",
        help="Output directory for bundle and installers (default: artifacts/macos).",
    )
    parser.add_argument(
        "--sign-identity",
        default=os.environ.get("MACOS_SIGN_IDENTITY", "-"),
        help="codesign identity (default: $MACOS_SIGN_IDENTITY or '-' for ad-hoc).",
    )
    parser.add_argument(
        "--installer-sign-identity",
        default=os.environ.get("MACOS_INSTALLER_SIGN_IDENTITY") or None,
        help="productbuild signing identity for .pkg (default: $MACOS_INSTALLER_SIGN_IDENTITY).",
    )
    parser.add_argument(
        "--entitlements",
        type=pathlib.Path,
        help="Optional entitlements plist for app bundle signing.",
    )
    parser.add_argument(
        "--notarize",
        action="store_true",
        help="Notarize and staple outputs with xcrun notarytool.",
    )
    parser.add_argument(
        "--notary-profile",
        default=os.environ.get("APPLE_NOTARY_PROFILE") or None,
        help="Keychain profile name for notarytool (alternative to APPLE_ID env vars).",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable debug logging.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    if sys.platform != "darwin":
        raise SystemExit("scripts/package-macos.py must be run on macOS.")

    args = parse_args(argv if argv is not None else sys.argv[1:])
    configure_logging(args.verbose)

    config_path = args.config.resolve()
    root = pathlib.Path(__file__).resolve().parents[1]
    manifest = load_manifest(config_path)

    formats_raw = (
        [f.strip().lower() for f in args.formats.split(",") if f.strip()]
        if args.formats
        else [str(f).lower() for f in manifest.get("formats", ["app", "zip", "dmg", "pkg"])]
    )
    for fmt in formats_raw:
        if fmt not in VALID_FORMATS:
            raise SystemExit(
                f"Unsupported format '{fmt}'. Choose from: {', '.join(VALID_FORMATS)}"
            )
    formats = set(formats_raw)

    arch = args.arch or detect_arch()
    pubspec_version, build_number = detect_version_from_pubspec(root)
    version = args.version or manifest.get("version") or pubspec_version
    if not version:
        raise SystemExit("Could not determine version; pass --version or check app/pubspec.yaml.")

    out_dir = args.output.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    app_name = manifest["app_name"]
    display_name = manifest.get("display_name", app_name)
    binary_name = manifest["binary_name"]
    archive_prefix = manifest.get("archive_prefix", binary_name)
    sign_identity = (args.sign_identity or "").strip() or "-"

    entitlements: pathlib.Path | None = None
    if args.entitlements:
        entitlements = args.entitlements.resolve()
    elif manifest.get("entitlements"):
        entitlements = (root / manifest["entitlements"]).resolve()
    if entitlements and not entitlements.is_file():
        raise SystemExit(f"Entitlements plist not found: {entitlements}")

    app_dir = out_dir / f"{app_name}.app"
    if app_dir.exists():
        shutil.rmtree(app_dir)

    work_dir = pathlib.Path(tempfile.mkdtemp(prefix="package-macos-work-"))
    try:
        app_binary, license_file = populate_bundle(
            root, manifest, args, app_dir, version, build_number
        )
        verify_no_non_system_dylibs(app_binary)

        # Clear any quarantine extended attributes before sealing the bundle.
        subprocess.run(
            ["/usr/bin/xattr", "-cr", str(app_dir)],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        # Sign nested Mach-O binaries, dylibs, and frameworks inside-out, then the outer bundle.
        for nested in find_nested_signable_targets(app_dir, app_binary):
            codesign(nested, sign_identity)
        codesign(app_dir, sign_identity, entitlements=entitlements, is_app_bundle=True)
        run(["codesign", "--verify", "--strict", "--deep", str(app_dir)])
        LOG.info("Built and verified %s (%s, %s)", app_dir, version, arch)

        produced_archives: list[pathlib.Path] = []
        zip_path = out_dir / f"{archive_prefix}-{version}-macos-{arch}.zip"
        dmg_path = out_dir / f"{archive_prefix}-{version}-macos-{arch}.dmg"
        pkg_path = out_dir / f"{archive_prefix}-{version}-macos-{arch}.pkg"

        if args.notarize and sign_identity == "-":
            raise SystemExit(
                "--notarize requires a Developer ID signing identity, not ad-hoc '-'."
            )

        if args.notarize and "zip" not in formats:
            tmp_zip = work_dir / "notarize-app.zip"
            create_zip(app_dir, tmp_zip)
            notarize_and_staple(
                tmp_zip,
                staple_targets=[app_dir],
                apple_id=os.environ.get("APPLE_ID"),
                team_id=os.environ.get("APPLE_TEAM_ID"),
                app_password=os.environ.get("APPLE_APP_PASSWORD"),
                keychain_profile=args.notary_profile,
            )

        if "zip" in formats:
            create_zip(app_dir, zip_path)
            if args.notarize:
                notarize_and_staple(
                    zip_path,
                    staple_targets=[app_dir],
                    apple_id=os.environ.get("APPLE_ID"),
                    team_id=os.environ.get("APPLE_TEAM_ID"),
                    app_password=os.environ.get("APPLE_APP_PASSWORD"),
                    keychain_profile=args.notary_profile,
                )
                create_zip(app_dir, zip_path)
            produced_archives.append(zip_path)

        if "dmg" in formats:
            dmg_cfg = manifest.get("dmg", {})
            vol_tpl = dmg_cfg.get("volume_name", "{app_name} {version}")
            vol_name = vol_tpl.format(app_name=display_name, version=version)
            dmg_lic = license_file if dmg_cfg.get("include_license", True) else None
            create_dmg(
                app_dir,
                dmg_path,
                volume_name=vol_name,
                license_file=dmg_lic,
                sign_identity=sign_identity,
                work_dir=work_dir,
            )
            if args.notarize:
                notarize_and_staple(
                    dmg_path,
                    staple_targets=[dmg_path],
                    apple_id=os.environ.get("APPLE_ID"),
                    team_id=os.environ.get("APPLE_TEAM_ID"),
                    app_password=os.environ.get("APPLE_APP_PASSWORD"),
                    keychain_profile=args.notary_profile,
                )
            produced_archives.append(dmg_path)

        if "pkg" in formats:
            create_pkg(
                app_dir,
                pkg_path,
                manifest=manifest,
                version=version,
                license_file=license_file,
                installer_identity=args.installer_sign_identity,
                work_dir=work_dir,
            )
            if args.notarize and args.installer_sign_identity:
                notarize_and_staple(
                    pkg_path,
                    staple_targets=[pkg_path],
                    apple_id=os.environ.get("APPLE_ID"),
                    team_id=os.environ.get("APPLE_TEAM_ID"),
                    app_password=os.environ.get("APPLE_APP_PASSWORD"),
                    keychain_profile=args.notary_profile,
                )
            produced_archives.append(pkg_path)

        if produced_archives:
            sums_lines = []
            for archive in produced_archives:
                digest = sha256_file(archive)
                LOG.info("%12d bytes  %s", archive.stat().st_size, archive.name)
                sums_lines.append(f"{digest}  {archive.name}")
            sums_path = out_dir / "SHA256SUMS.txt"
            sums_path.write_text("\n".join(sums_lines) + "\n", encoding="utf-8")
            LOG.info("Wrote %s", sums_path)

        if "app" not in formats and app_dir.exists():
            shutil.rmtree(app_dir)

        print(app_dir if "app" in formats else out_dir)
        return 0
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
