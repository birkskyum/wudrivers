"""Discover, select, install and retire Qualcomm device-tree firmware across Linux distros.

Reads the running machine's device tree (`firmware-name` properties), finds which firmware files are
missing from `/usr/lib/firmware` (or `/lib/firmware`), fetches only the matching driver cabinets from
Windows Update (or reads a local driver store), selects unambiguous files using companion hashes and
INF `DriverVer` ranking, installs them under `updates/`, and retires them safely once packaged
firmware catches up.
"""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import datetime
import gzip
import hashlib
import json
import lzma
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import tempfile

from . import fetch, initramfs, wu

DEFAULT_DT_ROOT = Path("/sys/firmware/devicetree/base")
DEFAULT_STATE_DIR = Path("/var/lib/wudrivers")
DEFAULT_PROVIDED_DIRS = (
    Path("/usr/share/wudrivers/provided.d"),
    Path("/usr/share/qcom-firmware-extract/provided.d"),
)


class Error(Exception):
    pass


@dataclass(frozen=True)
class FirmwareEntry:
    node: str
    name: str


def default_firmware_root(root=Path("/")):
    """Prefer /usr/lib/firmware when present, else /lib/firmware."""
    usr_fw = root / "usr/lib/firmware"
    if usr_fw.exists():
        return usr_fw
    lib_fw = root / "lib/firmware"
    if lib_fw.exists():
        return lib_fw
    return usr_fw


def _valid_rel_firmware(name):
    """Reject empty, whitespace-containing, absolute, or parent-traversing firmware-name values."""
    if not name or name.startswith("/") or "\\" in name or any(ch.isspace() for ch in name):
        return False
    parts = name.split("/")
    return all(part not in ("", ".", "..") for part in parts)


def dt_firmware_entries(dt_root=DEFAULT_DT_ROOT):
    """Return sorted FirmwareEntry items from every `firmware-name` property under dt_root."""
    dt_root = Path(dt_root)
    if not dt_root.is_dir():
        return []
    props = sorted(p for p in dt_root.rglob("firmware-name") if p.is_file())
    entries = []
    for prop in props:
        node = prop.parent.relative_to(dt_root).as_posix()
        try:
            raw = prop.read_bytes()
        except OSError:
            continue
        for chunk in raw.split(b"\x00"):
            name = chunk.decode("utf-8", "replace").strip()
            if _valid_rel_firmware(name):
                entries.append(FirmwareEntry(node=node, name=name))
    return entries


def dt_compatibles(dt_root=DEFAULT_DT_ROOT):
    """Return the root `compatible` strings from the running device tree."""
    compat = Path(dt_root) / "compatible"
    if not compat.is_file():
        return []
    try:
        raw = compat.read_bytes()
    except OSError:
        return []
    out = []
    for chunk in raw.split(b"\x00"):
        val = chunk.decode("utf-8", "replace").strip()
        if val and "/" not in val and val not in (".", ".."):
            out.append(val)
    return out


def load_provided_names(dt_root=DEFAULT_DT_ROOT, provided_dirs=DEFAULT_PROVIDED_DIRS):
    """Return {firmware_name: source_list_path} for names excluded by board provided.d lists."""
    provided = {}
    compatibles = dt_compatibles(dt_root)
    if not compatibles:
        return provided
    for pdir in provided_dirs:
        pdir = Path(pdir)
        if not pdir.is_dir():
            continue
        for compat in compatibles:
            path = pdir / f"{compat}.list"
            if not path.is_file():
                continue
            try:
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for line in lines:
                # Comments start at '#' at beginning of line or after whitespace
                m = re.match(r"^(.*?)(?:^|\s)#.*$", line)
                if m:
                    line = m.group(1)
                line = line.strip()
                if not line or any(ch.isspace() for ch in line):
                    continue
                if _valid_rel_firmware(line) and line not in provided:
                    provided[line] = path
    return provided


def _read_kernel_config(kernel_config=None):
    """Read kernel config text from /proc/config.gz or /boot/config-<release>, or return None."""
    candidates = []
    if kernel_config is not None:
        candidates.append(Path(kernel_config))
    else:
        candidates.append(Path("/proc/config.gz"))
        rel = platform.release()
        if rel:
            candidates.append(Path(f"/boot/config-{rel}"))
    for path in candidates:
        if not path.is_file():
            continue
        try:
            if path.suffix == ".gz":
                with gzip.open(path, "rt", encoding="utf-8", errors="replace") as f:
                    return f.read()
            return path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
    return None


def kernel_firmware_suffixes(kernel_config=None):
    """Return (suffixes, config_known) matching the kernel firmware loader's search order."""
    text = _read_kernel_config(kernel_config)
    if text is None:
        return (("", ".zst", ".xz"), False)
    suffixes = [""]
    lines = set(text.splitlines())
    if "CONFIG_FW_LOADER_COMPRESS_ZSTD=y" in lines:
        suffixes.append(".zst")
    if "CONFIG_FW_LOADER_COMPRESS_XZ=y" in lines:
        suffixes.append(".xz")
    return (tuple(suffixes), True)


def locate_installed(name, fw_root, suffixes=("", ".zst", ".xz"), include_updates=True):
    """Find an installed firmware file in kernel lookup order (updates before packaged)."""
    fw_root = Path(fw_root)
    dirs = [fw_root / "updates", fw_root] if include_updates else [fw_root]
    for ext in suffixes:
        for base in dirs:
            path = base / f"{name}{ext}"
            if path.is_file():
                return path
    return None


def packaged_firmware_file(name, fw_root, suffixes, config_known):
    """Find packaged firmware outside updates/; only trust compressed files if config is known."""
    allowed = suffixes if config_known else ("",)
    return locate_installed(name, fw_root, suffixes=allowed, include_updates=False)


def firmware_sha256(path):
    """Return the lowercase hex SHA-256 of a plain, .xz, or .zst firmware file."""
    path = Path(path)
    h = hashlib.sha256()
    if path.suffix == ".xz":
        with lzma.open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    if path.suffix == ".zst":
        zstd = shutil.which("zstd")
        if not zstd:
            raise Error(f"cannot decompress {path}: `zstd` is not installed")
        proc = subprocess.run([zstd, "-qdc", "--", str(path)], capture_output=True)
        if proc.returncode != 0:
            raise Error(f"failed to decompress {path}")
        h.update(proc.stdout)
        return h.hexdigest()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def windows_firmware_names(basename):
    """Return candidate filenames Windows driver packages use for basename."""
    names = [basename]
    if basename.endswith("_dtb.mbn"):
        names.append(basename[: -len("_dtb.mbn")] + "_dtbs.elf")
    return names


def _decode_inf(path):
    raw = Path(path).read_bytes()
    if raw.startswith(b"\xff\xfe"):
        return raw.decode("utf-16", "replace")
    if raw.startswith(b"\xfe\xff"):
        return raw.decode("utf-16", "replace")
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8", "replace")
    return raw.decode("utf-8", "replace")


_DRIVER_VER_RE = re.compile(
    r"^\s*DriverVer\s*=\s*(\d{1,2})/(\d{1,2})/(\d{4})\s*,\s*(\d+)\.(\d+)\.(\d+)\.(\d+)",
    re.IGNORECASE | re.MULTILINE,
)


def _package_dir(candidate, source_roots):
    """Find the enclosing driver package folder containing an .inf file, stopping at source_roots."""
    resolved_roots = [Path(r).resolve() for r in source_roots]
    cur = Path(candidate).resolve().parent
    best = cur
    while True:
        infs = [p for p in cur.iterdir() if p.is_file() and p.suffix.lower() == ".inf"]
        if infs:
            return cur
        if cur in resolved_roots or cur.parent == cur:
            return best
        cur = cur.parent


def inf_driver_version(package_dir):
    """Parse DriverVer from the single INF in package_dir as a sortable tuple (Y,M,D,v1,v2,v3,v4)."""
    infs = [p for p in Path(package_dir).iterdir() if p.is_file() and p.suffix.lower() == ".inf"]
    if len(infs) != 1:
        return None
    try:
        text = _decode_inf(infs[0])
    except OSError:
        return None
    m = _DRIVER_VER_RE.search(text.replace("\r", ""))
    if not m:
        return None
    month, day, year, v1, v2, v3, v4 = (int(g) for g in m.groups())
    return (year, month, day, v1, v2, v3, v4)


def _find_in_tree_ci(root, names):
    """Find files under root matching any name in names (case-insensitive), trying names in order."""
    for wanted in names:
        wanted_lo = wanted.lower()
        found = []
        for dirpath, _dirnames, filenames in os.walk(root):
            for fn in filenames:
                if fn.lower() == wanted_lo:
                    found.append(Path(dirpath) / fn)
        if found:
            return sorted(found)
    return []


def _unique_candidate(candidates):
    """Return candidates[0] if non-empty and all candidates have identical contents, else None."""
    if not candidates:
        return None
    first = candidates[0]
    first_hash = firmware_sha256(first)
    for other in candidates[1:]:
        if firmware_sha256(other) != first_hash:
            return None
    return first


def _node_files_by_node(entries):
    by_node = {}
    for entry in entries:
        by_node.setdefault(entry.node, []).append(entry.name)
    return by_node


def _find_sibling(pkg_dir, candidate_dir, basename):
    """Look for a companion file in candidate_dir first, then anywhere inside pkg_dir."""
    names = windows_firmware_names(basename)
    for wanted in names:
        wanted_lo = wanted.lower()
        for entry in sorted(candidate_dir.iterdir()):
            if entry.is_file() and entry.name.lower() == wanted_lo:
                return entry
    if pkg_dir != candidate_dir:
        found = _find_in_tree_ci(pkg_dir, names)
        if found:
            return found[0]
    return None


def select_candidate(entry, all_entries, sources, fw_root, suffixes=("", ".zst", ".xz")):
    """Pick an unambiguous source file for entry across sources.

    Returns (Path, status) where status is 'ok', 'missing', or 'ambiguous'.
    """
    base = os.path.basename(entry.name)
    names = windows_firmware_names(base)
    candidates = []
    for wanted in names:
        wanted_lo = wanted.lower()
        for src in sources:
            src_path = Path(src)
            if not src_path.is_dir():
                continue
            for dirpath, _dirnames, filenames in os.walk(src_path):
                for fn in filenames:
                    if fn.lower() == wanted_lo:
                        candidates.append(Path(dirpath) / fn)
        if candidates:
            break
    candidates.sort()
    if not candidates:
        return (None, "missing")

    # 1. Single candidate or identical duplicates
    uniq = _unique_candidate(candidates)
    if uniq is not None:
        return (uniq, "ok")

    node_names = _node_files_by_node(all_entries).get(entry.node, [entry.name])

    # 2. Match against already-installed companion firmware of the same DT node
    installed_companions = {}
    for sibling_name in node_names:
        inst = locate_installed(sibling_name, fw_root, suffixes=suffixes)
        if inst is not None:
            installed_companions[sibling_name] = firmware_sha256(inst)

    if installed_companions:
        matched = []
        for cand in candidates:
            pkg = _package_dir(cand, sources)
            ok = True
            hit = False
            for sibling_name, expected_hash in installed_companions.items():
                sib = _find_sibling(pkg, cand.parent, os.path.basename(sibling_name))
                if sib is None:
                    continue
                if firmware_sha256(sib) == expected_hash:
                    hit = True
                else:
                    ok = False
                    break
            if hit and ok:
                matched.append(cand)
        uniq = _unique_candidate(matched)
        if uniq is not None:
            return (uniq, "ok")
        return (None, "ambiguous")

    # 3. No companion installed yet: pick from the complete package with the highest INF DriverVer
    best_ver = None
    best_matches = []
    for cand in candidates:
        pkg = _package_dir(cand, sources)
        complete = True
        for sibling_name in node_names:
            if _find_sibling(pkg, cand.parent, os.path.basename(sibling_name)) is None:
                complete = False
                break
        if not complete:
            continue
        ver = inf_driver_version(pkg)
        if ver is None:
            return (None, "ambiguous")
        if best_ver is None or ver > best_ver:
            best_ver = ver
            best_matches = [cand]
        elif ver == best_ver:
            best_matches.append(cand)

    uniq = _unique_candidate(best_matches)
    if uniq is not None:
        return (uniq, "ok")
    return (None, "ambiguous")


def inspect_firmware(dt_root=DEFAULT_DT_ROOT, fw_root=None, provided_dirs=DEFAULT_PROVIDED_DIRS, kernel_config=None):
    """Inspect all device-tree firmware requirements and their current status."""
    fw_root = Path(fw_root) if fw_root is not None else default_firmware_root()
    suffixes, config_known = kernel_firmware_suffixes(kernel_config)
    provided = load_provided_names(dt_root, provided_dirs)
    entries = dt_firmware_entries(dt_root)
    updates_root = fw_root / "updates"
    results = []
    for entry in entries:
        if entry.name in provided:
            results.append({
                "node": entry.node,
                "name": entry.name,
                "status": "provided",
                "path": str(provided[entry.name]),
            })
            continue
        inst = locate_installed(entry.name, fw_root, suffixes=suffixes)
        if inst is None:
            results.append({"node": entry.node, "name": entry.name, "status": "missing", "path": None})
            continue
        try:
            inst.resolve().relative_to(updates_root.resolve())
            status = "updates"
        except (ValueError, OSError):
            status = "installed"
        results.append({"node": entry.node, "name": entry.name, "status": status, "path": str(inst)})
    return results, entries, suffixes, config_known, provided


def read_manifest(path):
    """Load the JSON firmware manifest {name: {sha256, source, installed_at}}."""
    path = Path(path)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise Error(f"cannot read manifest {path}: {e}") from e
    if not isinstance(data, dict):
        raise Error(f"invalid manifest format in {path}")
    return data.get("files", data) if "files" in data and isinstance(data["files"], dict) else data


def write_manifest(path, records):
    """Atomically write the JSON firmware manifest."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": 1, "files": {k: records[k] for k in sorted(records)}}
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _cab_member_basename(member):
    return os.path.basename(member.replace("\\", "/")).lower()


def fetch_missing_from_wu(missing_entries, chids, dest_dir, arch="arm64", update_id=None, jobs=8, log=None):
    """Download and unpack only the Windows Update cabinets holding any missing firmware filename."""
    wanted = set()
    for entry in missing_entries:
        for candidate_name in windows_firmware_names(os.path.basename(entry.name)):
            wanted.add(candidate_name.lower())
    if not wanted:
        return []

    client = wu.Client(arch)
    bundles = client.bundles(chids)
    if update_id:
        bundles = [b for b in bundles if b["update_id"].lower() == update_id.lower()]
    if not bundles:
        raise Error("no maker bundle on Windows Update for these hardware IDs")

    unpacked_roots = []
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)

    for b in bundles:
        urls = client.file_urls(b["update_id"], b["revision"])
        missing_urls = [f["name"] for f in b["files"] if f["sha1"] not in urls]
        if missing_urls:
            raise fetch.Error(f"{missing_urls[0]}: Windows Update gave no link for it")

        bundle_dir = dest_dir / f"{b['product'].strip('{}').split('}')[0]}-{b['version']}"
        cabs_dir = bundle_dir / "cab"
        cabs_dir.mkdir(parents=True, exist_ok=True)

        files = b["files"]
        with ThreadPoolExecutor(jobs) as pool:
            name_lists = list(pool.map(lambda f: fetch.cab_names(urls[f["sha1"]]), files))
            matched = [
                f for f, names in zip(files, name_lists)
                if any(_cab_member_basename(n) in wanted for n in names)
            ]
            if log:
                log(f"{b['title'] or b['product']}: {len(matched)}/{len(files)} cabinets match missing firmware")
            paths = list(pool.map(lambda f: fetch.download(f, urls[f["sha1"]], str(cabs_dir)), matched))

        for path in paths:
            fetch.unpack(path, str(bundle_dir))
        shutil.rmtree(cabs_dir, ignore_errors=True)
        if matched:
            unpacked_roots.append(bundle_dir)

    return unpacked_roots


def _copy_atomic(src, dst):
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.tmp.{os.getpid()}")
    try:
        shutil.copyfile(src, tmp)
        os.chmod(tmp, 0o644)
        os.replace(tmp, dst)
    except Exception:
        if tmp.exists():
            tmp.unlink()
        raise


def _zap_shader_files(entries, fw_root, suffixes):
    """Return list of (firmware_name, installed_path) for every zap-shader node in the device tree."""
    out = []
    for entry in entries:
        leaf = entry.node.rsplit("/", 1)[-1]
        if leaf != "zap-shader" and not leaf.startswith("zap-shader@"):
            continue
        found = locate_installed(entry.name, fw_root, suffixes=suffixes)
        if found is not None:
            out.append((entry.name, found))
    return out


def install_firmware(
    *,
    dt_root=DEFAULT_DT_ROOT,
    fw_root=None,
    output_dir=None,
    sources=None,
    chids=None,
    arch="arm64",
    update_id=None,
    jobs=8,
    provided_dirs=DEFAULT_PROVIDED_DIRS,
    kernel_config=None,
    manifest_path=None,
    root=Path("/"),
    initramfs_mode="auto",
    rebuild=True,
    dry_run=False,
    log=None,
    warn=None,
):
    """Install missing device-tree firmware into updates/ (or output_dir when staging/rootless)."""
    log = log or (lambda _msg: None)
    warn = warn or (lambda _msg: None)
    root = Path(root)
    fw_root = Path(fw_root) if fw_root is not None else default_firmware_root(root)
    staging = output_dir is not None
    dest_root = Path(output_dir) if staging else (fw_root / "updates")
    if manifest_path is None:
        manifest_path = (dest_root / "manifest.json") if staging else (root / "var/lib/wudrivers/firmware-manifest.json")
    else:
        manifest_path = Path(manifest_path)

    results, entries, suffixes, _config_known, provided = inspect_firmware(
        dt_root=dt_root, fw_root=fw_root, provided_dirs=provided_dirs, kernel_config=kernel_config
    )
    if not Path(dt_root).is_dir():
        log("no device tree found, nothing to do")
        return {"installed": [], "missing": [], "ambiguous": [], "initramfs_changed": False}
    if not staging and not dry_run and root == Path("/") and hasattr(os, "geteuid") and os.geteuid() != 0:
        raise Error("installing into system firmware directories requires root (or pass -o DIR to stage locally)")

    missing_entries = [
        FirmwareEntry(node=r["node"], name=r["name"])
        for r in results
        if r["status"] == "missing"
    ]
    if not missing_entries:
        log("every firmware file named by the device tree is already installed")
        initramfs_changed = False
        if not staging and not dry_run:
            shaders = _zap_shader_files(entries, fw_root, suffixes)
            initramfs_changed = initramfs.update_config(
                shaders, fw_root=fw_root, suffixes=suffixes, root=root, mode=initramfs_mode
            )
            if initramfs_changed and rebuild:
                initramfs.rebuild(root=root, mode=initramfs_mode, log=log)
        return {"installed": [], "missing": [], "ambiguous": [], "initramfs_changed": initramfs_changed}

    manifest = read_manifest(manifest_path) if not dry_run else {}
    # Stop tracking names newly added to provided.d without deleting files
    if not staging and not dry_run:
        removed_provided = [name for name in provided if name in manifest]
        for name in removed_provided:
            del manifest[name]
            warn(f"{name}: now listed in {provided[name]}; stopped tracking it and left existing copy in place")
        if removed_provided:
            write_manifest(manifest_path, manifest)

    tmp_ctx = None
    search_sources = [Path(s) for s in (sources or [])]
    try:
        if not search_sources:
            resolved_chids = chids() if callable(chids) else chids
            if not resolved_chids:
                raise Error("no --source given and no hardware IDs available to query Windows Update")
            tmp_ctx = tempfile.TemporaryDirectory(prefix="wudrivers-fw-")
            search_sources = fetch_missing_from_wu(
                missing_entries, resolved_chids, tmp_ctx.name, arch=arch, update_id=update_id, jobs=jobs, log=log
            )

        installed = []
        still_missing = []
        ambiguous = []
        now = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

        for entry in missing_entries:
            cand, status = select_candidate(entry, entries, search_sources, fw_root, suffixes=suffixes)
            if status == "missing":
                warn(f"not found: {entry.name}")
                still_missing.append(entry.name)
                continue
            if status == "ambiguous":
                warn(f"refusing ambiguous {entry.name}: no unique match for its device-tree node")
                ambiguous.append(entry.name)
                continue

            dst = dest_root / entry.name
            digest = firmware_sha256(cand)
            if dry_run:
                log(f"would install {entry.name} <- {cand.name} ({digest[:12]})")
            else:
                _copy_atomic(cand, dst)
                manifest[entry.name] = {
                    "sha256": digest,
                    "source": cand.name,
                    "installed_at": now,
                }
                write_manifest(manifest_path, manifest)
                log(f"installed {entry.name}")
            installed.append(entry.name)
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()

    initramfs_changed = False
    if not staging and not dry_run:
        shaders = _zap_shader_files(entries, fw_root, suffixes)
        initramfs_changed = initramfs.update_config(
            shaders, fw_root=fw_root, suffixes=suffixes, root=root, mode=initramfs_mode
        )
        if (installed or initramfs_changed) and rebuild:
            rebuilt = initramfs.rebuild(root=root, mode=initramfs_mode, log=log)
            if rebuilt:
                log("reboot to load the added firmware")

    return {
        "installed": installed,
        "missing": still_missing,
        "ambiguous": ambiguous,
        "initramfs_changed": initramfs_changed,
    }


def _is_retirable_copy(name, fw_root, updates_real, manifest, provided, suffixes, config_known):
    if name in provided or name not in manifest:
        return False
    copy = fw_root / "updates" / name
    if not copy.is_file() or copy.is_symlink():
        return False
    try:
        copy_real = copy.resolve(strict=True)
        copy_real.relative_to(updates_real)
    except (OSError, ValueError):
        return False
    packaged = packaged_firmware_file(name, fw_root, suffixes, config_known)
    if packaged is None:
        return False
    try:
        packaged.resolve(strict=True).relative_to(updates_real)
        return False  # packaged file resolves back into updates/
    except ValueError:
        pass
    except OSError:
        return False
    recorded = manifest[name].get("sha256") if isinstance(manifest[name], dict) else None
    return bool(recorded) and firmware_sha256(copy) == recorded


def retire_firmware(
    *,
    dt_root=DEFAULT_DT_ROOT,
    fw_root=None,
    provided_dirs=DEFAULT_PROVIDED_DIRS,
    kernel_config=None,
    manifest_path=None,
    root=Path("/"),
    initramfs_mode="auto",
    rebuild=True,
    dry_run=False,
    log=None,
    warn=None,
):
    """Remove copies from updates/ node-atomically once packaged firmware ships the whole node."""
    log = log or (lambda _msg: None)
    warn = warn or (lambda _msg: None)
    root = Path(root)
    fw_root = Path(fw_root) if fw_root is not None else default_firmware_root(root)
    manifest_path = Path(manifest_path) if manifest_path is not None else (root / "var/lib/wudrivers/firmware-manifest.json")

    if not Path(dt_root).is_dir():
        log("no device tree found, nothing to do")
        return {"retired": [], "kept": [], "initramfs_changed": False}
    if not dry_run and root == Path("/") and hasattr(os, "geteuid") and os.geteuid() != 0:
        raise Error("retiring firmware from system directories requires root")

    entries = dt_firmware_entries(dt_root)
    suffixes, config_known = kernel_firmware_suffixes(kernel_config)
    provided = load_provided_names(dt_root, provided_dirs)
    manifest = read_manifest(manifest_path) if manifest_path.is_file() else {}
    updates_dir = fw_root / "updates"
    updates_real = updates_dir.resolve() if updates_dir.exists() else updates_dir

    node_retirable = {}
    name_nodes = {}
    for entry in entries:
        node_retirable.setdefault(entry.node, True)
        name_nodes.setdefault(entry.name, set()).add(entry.node)
        if entry.name not in provided and packaged_firmware_file(entry.name, fw_root, suffixes, config_known) is None:
            node_retirable[entry.node] = False
        copy = updates_dir / entry.name
        if (copy.exists() or copy.is_symlink()) and not _is_retirable_copy(
            entry.name, fw_root, updates_real, manifest, provided, suffixes, config_known
        ):
            node_retirable[entry.node] = False

    # Propagate non-retirability across nodes sharing any firmware name
    changed = True
    while changed:
        changed = False
        for name, nodes in name_nodes.items():
            if any(not node_retirable[n] for n in nodes):
                for n in nodes:
                    if node_retirable[n]:
                        node_retirable[n] = False
                        changed = True

    retiring = []
    kept = []
    manifest_changed = False
    for name in sorted(name_nodes):
        copy = updates_dir / name
        can_retire = all(node_retirable[n] for n in name_nodes[name])
        if can_retire:
            if copy.exists() or copy.is_symlink():
                retiring.append(name)
            if name in manifest:
                del manifest[name]
                manifest_changed = True
        else:
            if (
                name in manifest
                and name not in provided
                and (copy.exists() or copy.is_symlink())
                and packaged_firmware_file(name, fw_root, suffixes, config_known) is not None
                and not _is_retirable_copy(name, fw_root, updates_real, manifest, provided, suffixes, config_known)
            ):
                warn(f"keeping {copy} and its node: copy is modified or no longer matches manifest")
                kept.append(name)

    if dry_run:
        for name in retiring:
            log(f"would retire {updates_dir / name}")
        return {"retired": retiring, "kept": kept, "initramfs_changed": False}

    # Update manifest before deleting files so a partial unlink never leaves a deleted file recorded
    if manifest_changed and manifest_path.is_file():
        write_manifest(manifest_path, manifest)

    for name in retiring:
        copy = updates_dir / name
        copy.unlink(missing_ok=True)
        parent = copy.parent
        while parent != updates_dir:
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent
        log(f"retired {copy}: packaged firmware now ships {name}")

    if not retiring:
        log("no firmware copy to retire")

    shaders = _zap_shader_files(entries, fw_root, suffixes)
    initramfs_changed = initramfs.update_config(
        shaders, fw_root=fw_root, suffixes=suffixes, root=root, mode=initramfs_mode
    )
    if (retiring or initramfs_changed) and rebuild:
        rebuilt = initramfs.rebuild(root=root, mode=initramfs_mode, log=log)
        if rebuilt:
            log("reboot to load the packaged firmware")

    return {"retired": retiring, "kept": kept, "initramfs_changed": initramfs_changed}
