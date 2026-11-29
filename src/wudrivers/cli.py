"""wudrivers: find and download the driver bundle a PC maker publishes on Windows Update."""

import argparse
import base64
import json
import os
import re
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor

from . import __version__, chid, fetch, firmware, initramfs, wu


def _machine(args):
    """The CHIDs to ask about: given ones, a hwids file's, or this machine's from SMBIOS."""
    chids = [c.strip("{} ").lower() for c in args.chid or []]
    if args.hwids:
        with open(args.hwids) as f:
            fields, listed = chid.from_text(f.read())
        computed = [c for _, c in chid.chids(fields)]
        chids += computed or listed
    elif not chids:
        fields = chid.from_sysfs()
        chids += [c for _, c in chid.chids(fields)]
    if not chids:
        sys.exit("wudrivers: no hardware IDs; give --hwids FILE or --chid GUID, or run on the machine itself")
    return list(dict.fromkeys(chids))


def _size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def cmd_chids(args):
    if args.hwids:
        with open(args.hwids) as f:
            fields, _ = chid.from_text(f.read())
    else:
        fields = chid.from_sysfs(include_edid=args.stubble and not args.edid)
    if args.edid:
        fields["EDID"] = args.edid.strip()
    if args.stubble:
        sys.stdout.write(chid.format_stubble(fields))
        return
    include_edid = "EDID" in fields
    for n, c in chid.chids(fields, include_edid=include_edid):
        print(f"{{{c}}}  HardwareID-{n:<2}  " + " + ".join(chid.ALL_TYPES[n]))


def cmd_list(args):
    bundles = wu.Client(args.arch).bundles(_machine(args))
    if args.json:
        json.dump(bundles, sys.stdout, indent=2)
        print()
        return
    if not bundles:
        print("No maker bundle on Windows Update for these hardware IDs.")
        return
    for b in bundles:
        print(f"{b['title'] or b['product']}\n  update {b['update_id']} revision {b['revision']}, product {b['product']}, "
              f"version {b['version']}, {len(b['files'])} files, {_size(b['size'])}")


def cmd_download(args):
    client = wu.Client(args.arch)
    bundles = client.bundles(_machine(args))
    if args.update:
        bundles = [b for b in bundles if b["update_id"].lower() == args.update.lower()]
    if not bundles:
        sys.exit("wudrivers: no maker bundle on Windows Update for these hardware IDs")
    for b in bundles:
        target = os.path.join(args.output, f"{b['product'].strip('{}').split('}')[0]}-{b['version']}")
        cabs = os.path.join(target, "cab")
        os.makedirs(cabs, exist_ok=True)
        with open(os.path.join(target, "bundle.json"), "w") as f:
            json.dump(b, f, indent=2)
        # Folders a previous run unpacked are replaced, so a rerun doesn't number them twice
        listing = os.path.join(target, "packages.txt")
        if args.extract and os.path.exists(listing):
            for name in open(listing).read().split():
                shutil.rmtree(os.path.join(target, name), ignore_errors=True)
        unpacked = []
        urls = client.file_urls(b["update_id"], b["revision"])
        print(f"{b['title'] or b['product']}: {len(b['files'])} files, {_size(b['size'])} -> {target}", file=sys.stderr)
        missing = [f["name"] for f in b["files"] if f["sha1"] not in urls]
        if missing:
            raise fetch.Error(f"{missing[0]}: Windows Update gave no link for it")
        files = b["files"]
        with ThreadPoolExecutor(args.jobs) as pool:
            if args.only:
                lists = pool.map(lambda f: fetch.cab_names(urls[f["sha1"]]), files)
                files = [f for f, names in zip(files, lists) if fetch.matches(names, args.only)]
            paths = pool.map(lambda f: fetch.download(f, urls[f["sha1"]], cabs), files)
        for i, (file, path) in enumerate(zip(files, paths), 1):
            if args.extract:
                unpacked.append(os.path.basename(fetch.unpack(path, target)))
                with open(listing, "w") as f:
                    f.write("\n".join(unpacked) + "\n")
                print(f"  [{i}/{len(files)}] {unpacked[-1]}", file=sys.stderr)
            else:
                print(f"  [{i}/{len(files)}] {file['name']}", file=sys.stderr)
        if args.extract and not args.keep_cabs:
            for name in os.listdir(cabs):
                os.remove(os.path.join(cabs, name))
            os.rmdir(cabs)


def cmd_fetch(args):
    m = re.fullmatch(r"wu://([0-9a-fA-F-]{36})/(\d+)/([0-9a-fA-F]{40})", args.file)
    if not m:
        sys.exit("wudrivers: give the file as wu://<update ID>/<revision>/<SHA-1 in hex>")
    update_id, revision, sha1 = m.group(1), int(m.group(2)), base64.b64encode(bytes.fromhex(m.group(3))).decode()
    urls = wu.Client(args.arch).file_urls(update_id, revision)
    if sha1 not in urls:
        raise fetch.Error(f"update {update_id} revision {revision} has no file with SHA-1 {m.group(3).lower()}")
    output = args.output or m.group(3).lower()
    fetch.save(urls[sha1], output, sha1, name=os.path.basename(output))
    print(output, file=sys.stderr)


def _provided_dirs(args):
    if args.provided_dir:
        return tuple(args.provided_dir)
    return firmware.DEFAULT_PROVIDED_DIRS


def cmd_firmware_list(args):
    results, _entries, _suffixes, _known, _provided = firmware.inspect_firmware(
        dt_root=args.dt_root,
        fw_root=args.firmware_root,
        provided_dirs=_provided_dirs(args),
    )
    if args.missing:
        results = [r for r in results if r["status"] == "missing"]
    if args.json:
        json.dump(results, sys.stdout, indent=2)
        print()
        return
    if args.missing:
        for r in results:
            print(r["name"])
        return
    if not results:
        print("No device-tree firmware-name entries found.")
        return
    for r in results:
        print(f"{r['status']:<9}  {r['name']}")


def cmd_firmware_install(args):
    chids = None if args.source else (lambda: _machine(args))
    res = firmware.install_firmware(
        dt_root=args.dt_root,
        fw_root=args.firmware_root,
        output_dir=args.output,
        sources=args.source,
        chids=chids,
        arch=args.arch,
        update_id=args.update,
        jobs=args.jobs,
        provided_dirs=_provided_dirs(args),
        manifest_path=args.manifest,
        initramfs_mode=args.initramfs,
        rebuild=not args.no_rebuild,
        dry_run=args.dry_run,
        log=lambda m: print(f"wudrivers: {m}", file=sys.stderr),
        warn=lambda m: print(f"wudrivers: {m}", file=sys.stderr),
    )
    if args.json:
        json.dump(res, sys.stdout, indent=2)
        print()


def cmd_firmware_retire(args):
    res = firmware.retire_firmware(
        dt_root=args.dt_root,
        fw_root=args.firmware_root,
        provided_dirs=_provided_dirs(args),
        manifest_path=args.manifest,
        initramfs_mode=args.initramfs,
        rebuild=not args.no_rebuild,
        dry_run=args.dry_run,
        log=lambda m: print(f"wudrivers: {m}", file=sys.stderr),
        warn=lambda m: print(f"wudrivers: {m}", file=sys.stderr),
    )
    if args.json:
        json.dump(res, sys.stdout, indent=2)
        print()


def main(argv=None):
    parser = argparse.ArgumentParser(prog="wudrivers", description=__doc__)
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    def machine(p):
        p.add_argument("--hwids", metavar="FILE", help="SMBIOS fields in `fwupdtool hwids` format (default: this machine's)")
        p.add_argument("--chid", action="append", metavar="GUID", help="a computer hardware ID to ask about (repeatable)")
        p.add_argument("--arch", default="arm64", choices=("arm64", "amd64"), help="Windows architecture (default: arm64)")

    def firmware_paths(p):
        p.add_argument("--dt-root", default=str(firmware.DEFAULT_DT_ROOT), metavar="DIR",
                       help="device-tree root (default: /sys/firmware/devicetree/base)")
        p.add_argument("--firmware-root", default=None, metavar="DIR",
                       help="system firmware directory (default: /usr/lib/firmware or /lib/firmware)")
        p.add_argument("--provided-dir", action="append", metavar="DIR",
                       help="directory of <compatible>.list board exclusion files (repeatable)")

    p = sub.add_parser("chids", help="print the computer hardware IDs Windows derives from SMBIOS")
    p.add_argument("--hwids", metavar="FILE", help="SMBIOS fields in `fwupdtool hwids` or `stubble` format (default: this machine's)")
    p.add_argument("--edid", metavar="ID", help="panel EDID ID (e.g. LGD077b) to include stubble/systemd-stub EDID CHIDs (#15-#17)")
    p.add_argument("--stubble", action="store_true", help="print ubuntu/stubble hwids/txt format including panel EDID CHIDs (#3-#17)")
    p.set_defaults(func=cmd_chids)
    p = sub.add_parser("list", help="list the maker bundles Windows Update holds for a machine")
    machine(p)
    p.add_argument("--json", action="store_true", help="print the bundles' metadata as JSON")
    p.set_defaults(func=cmd_list)
    p = sub.add_parser("download", help="download a machine's maker bundles, checked against their digests")
    machine(p)
    p.add_argument("-o", "--output", default=".", help="directory to download into (default: .)")
    p.add_argument("-x", "--extract", action="store_true", help="unpack each driver cabinet into a folder named after its INF")
    p.add_argument("--keep-cabs", action="store_true", help="keep the cabinet files after unpacking")
    p.add_argument("-j", "--jobs", type=int, default=8, help="downloads at the same time (default: 8)")
    p.add_argument("--update", metavar="ID", help="only the bundle with this update ID")
    p.add_argument("--only", action="append", metavar="GLOB", help="only cabinets holding a file that matches, like '*.mbn' or 'qcsubsys*.inf' (repeatable); "
                   "their file lists are read without downloading them")
    p.set_defaults(func=cmd_download)
    p = sub.add_parser("fetch", help="download one file of an update, by its update ID, revision and SHA-1",
                       description="Download one file of an update, as wu://<update ID>/<revision>/<SHA-1 in hex>. "
                       "`wudrivers list --json` gives the three. It needs no hardware IDs, so a build recipe can pin "
                       "a file and fetch it through a fresh link each time.")
    p.add_argument("file", metavar="URI", help="wu://<update ID>/<revision>/<SHA-1 in hex>")
    p.add_argument("-o", "--output", metavar="PATH", help="where to save it (default: the SHA-1 in the current directory)")
    p.add_argument("--arch", default="arm64", choices=("arm64", "amd64"), help="Windows architecture (default: arm64)")
    p.set_defaults(func=cmd_fetch)

    fw_parser = sub.add_parser("firmware", help="inspect, install or retire device-tree firmware across Linux distros")
    fw_sub = fw_parser.add_subparsers(dest="firmware_command", required=True)

    p = fw_sub.add_parser("list", help="list firmware-name entries from the device tree and their status")
    firmware_paths(p)
    p.add_argument("--missing", action="store_true", help="only print missing firmware paths")
    p.add_argument("--json", action="store_true", help="print status entries as JSON")
    p.set_defaults(func=cmd_firmware_list)

    p = fw_sub.add_parser("install", help="fetch and install missing device-tree firmware into updates/ or a staging directory")
    machine(p)
    firmware_paths(p)
    p.add_argument("-s", "--source", action="append", metavar="DIR",
                   help="search local driver directory or Windows DriverStore instead of Windows Update (repeatable)")
    p.add_argument("-o", "--output", metavar="DIR",
                   help="write matched firmware into DIR instead of <firmware-root>/updates (no root or initramfs rebuild)")
    p.add_argument("--manifest", metavar="FILE",
                   help="manifest file recording installed copies (default: /var/lib/wudrivers/firmware-manifest.json)")
    p.add_argument("--update", metavar="ID", help="only the Windows Update bundle with this update ID")
    p.add_argument("-j", "--jobs", type=int, default=8, help="downloads at the same time (default: 8)")
    p.add_argument("--initramfs", default="auto", choices=initramfs.MODES,
                   help="initramfs backend for GPU zap shaders (default: auto)")
    p.add_argument("--no-rebuild", action="store_true", help="skip rebuilding the initramfs after installing")
    p.add_argument("--dry-run", action="store_true", help="show what would be installed without writing files")
    p.add_argument("--json", action="store_true", help="print summary as JSON")
    p.set_defaults(func=cmd_firmware_install)

    p = fw_sub.add_parser("retire", help="remove updates/ copies once packaged firmware ships the whole device-tree node")
    firmware_paths(p)
    p.add_argument("--manifest", metavar="FILE",
                   help="manifest file recording installed copies (default: /var/lib/wudrivers/firmware-manifest.json)")
    p.add_argument("--initramfs", default="auto", choices=initramfs.MODES,
                   help="initramfs backend for GPU zap shaders (default: auto)")
    p.add_argument("--no-rebuild", action="store_true", help="skip rebuilding the initramfs after retiring")
    p.add_argument("--dry-run", action="store_true", help="show what would be retired without deleting files")
    p.add_argument("--json", action="store_true", help="print summary as JSON")
    p.set_defaults(func=cmd_firmware_retire)

    args = parser.parse_args(argv)
    try:
        args.func(args)
    except (wu.Error, fetch.Error, firmware.Error, initramfs.Error) as e:
        sys.exit(f"wudrivers: {e}")


if __name__ == "__main__":
    main()
