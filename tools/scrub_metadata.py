#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""In-place overlay-preserving PE/ZIP/filetime metadata scrubber & verifier for Facet."""
import ctypes
import os
import shutil
import struct
import sys
import tempfile
import zipfile
from ctypes import wintypes
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

EPOCH = 315532800
ZIP_DT = (1980, 1, 1, 0, 0, 0)
PE_EXT = (".exe",)
ALL_TIME_EXT = (".exe", ".dll", ".pyd", ".so")


def _pefile():
    try:
        import pefile
        return pefile
    except ImportError:
        print("SCRUB_FAIL нет модуля pefile (pip install pefile)")
        sys.exit(2)


def _iter_rsrc_structs(rsrc_dir, seen=None):
    if seen is None:
        seen = set()
    if rsrc_dir is None:
        return
    st = getattr(rsrc_dir, "struct", None)
    if st is not None:
        off = st.get_file_offset()
        if off in seen:
            return
        seen.add(off)
        yield st
    for entry in getattr(rsrc_dir, "entries", []) or []:
        sub = getattr(entry, "directory", None)
        if sub is not None:
            yield from _iter_rsrc_structs(sub, seen)


def _pe_stamp_offsets(pe):
    offsets = [("COFF", pe.FILE_HEADER.get_file_offset() + 4, pe.FILE_HEADER.TimeDateStamp)]
    for dbg in getattr(pe, "DIRECTORY_ENTRY_DEBUG", []) or []:
        offsets.append(("DEBUG", dbg.struct.get_file_offset() + 4, dbg.struct.TimeDateStamp))
    for attr in (
        "DIRECTORY_ENTRY_EXPORT",
        "DIRECTORY_ENTRY_LOAD_CONFIG",
        "DIRECTORY_ENTRY_BOUND_IMPORT",
        "DIRECTORY_ENTRY_DELAY_IMPORT",
    ):
        obj = getattr(pe, attr, None)
        if obj is None:
            continue
        for item in (obj if isinstance(obj, list) else [obj]):
            st = getattr(item, "struct", None)
            if st is not None and hasattr(st, "TimeDateStamp"):
                if attr == "DIRECTORY_ENTRY_EXPORT" or st.TimeDateStamp not in (0, 0xFFFFFFFF):
                    offsets.append((attr, st.get_file_offset() + 4, st.TimeDateStamp))
    for imp in getattr(pe, "DIRECTORY_ENTRY_IMPORT", []) or []:
        st = getattr(imp, "struct", None)
        if st is not None and st.TimeDateStamp not in (0, 0xFFFFFFFF):
            offsets.append(("IMPORT", st.get_file_offset() + 4, st.TimeDateStamp))
    for st in _iter_rsrc_structs(getattr(pe, "DIRECTORY_ENTRY_RESOURCE", None)):
        offsets.append(("RESOURCE", st.get_file_offset() + 4, st.TimeDateStamp))
    return offsets


def scrub_pe(path):
    """Patch PE timestamps and PDB paths in-place at fixed offsets without altering file length or overlay."""
    pefile = _pefile()
    with open(path, "rb") as f:
        raw = f.read()
    initial_len = len(raw)
    data = bytearray(raw)
    pe = pefile.PE(data=raw, fast_load=False)

    for _kind, off, _val in _pe_stamp_offsets(pe):
        struct.pack_into("<I", data, off, EPOCH)

    for dbg in getattr(pe, "DIRECTORY_ENTRY_DEBUG", []) or []:
        entry = getattr(dbg, "entry", None)
        if entry is not None and hasattr(entry, "PdbFileName"):
            pdb_bytes = entry.PdbFileName
            if b"\\" in pdb_bytes or b"/" in pdb_bytes:
                clean_name = Path(pdb_bytes.decode("utf-8", errors="ignore").rstrip("\x00")).name
                new_pdb = clean_name.encode("utf-8") + b"\x00"
                raw_off = dbg.struct.PointerToRawData
                if raw_off > 0 and raw_off + 24 + len(pdb_bytes) <= len(data):
                    old_slice = data[raw_off + 24 : raw_off + 24 + len(pdb_bytes)]
                    if pdb_bytes.rstrip(b"\x00") in old_slice:
                        padded = new_pdb.ljust(len(pdb_bytes), b"\x00")[: len(pdb_bytes)]
                        data[raw_off + 24 : raw_off + 24 + len(pdb_bytes)] = padded

    cs_off = pe.OPTIONAL_HEADER.get_file_offset() + 64
    pe.close()

    struct.pack_into("<I", data, cs_off, 0)
    pe_recalc = pefile.PE(data=bytes(data), fast_load=True)
    new_cs = pe_recalc.generate_checksum()
    pe_recalc.close()
    struct.pack_into("<I", data, cs_off, new_cs)

    if len(data) != initial_len:
        raise RuntimeError(f"PE byte length changed ({initial_len} != {len(data)})")

    if bytes(data) != raw:
        tmp = f"{path}.scrub.tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    return True


def pe_stamp_values(path):
    pefile = _pefile()
    with open(path, "rb") as f:
        pe = pefile.PE(data=f.read(), fast_load=False)
    items = _pe_stamp_offsets(pe)
    vals = [v for _k, _o, v in items]
    pdbs_dirty = []
    for dbg in getattr(pe, "DIRECTORY_ENTRY_DEBUG", []) or []:
        pdb = getattr(getattr(dbg, "entry", None), "PdbFileName", b"")
        if pdb and (b"\\" in pdb.rstrip(b"\x00") or b"/" in pdb.rstrip(b"\x00")):
            pdbs_dirty.append(pdb.rstrip(b"\x00").decode("utf-8", "replace"))
    cs_ok = pe.OPTIONAL_HEADER.CheckSum == pe.generate_checksum()
    pe.close()
    return vals, cs_ok, pdbs_dirty


def remove_ads(path):
    if sys.platform == "win32":
        zone = f"{path}:Zone.Identifier"
        if os.path.exists(zone):
            try:
                ctypes.windll.kernel32.DeleteFileW(zone)
            except Exception:
                pass


def _filetime(epoch):
    return int((epoch + 11644473600) * 10_000_000)


def _win_set_create_time(path, epoch):
    k = ctypes.windll.kernel32
    FILE_WRITE_ATTRIBUTES = 0x0100
    FILE_SHARE_READ = 0x00000001
    FILE_SHARE_WRITE = 0x00000002
    OPEN_EXISTING = 3
    FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    ft = _filetime(epoch)
    val = wintypes.FILETIME(ft & 0xFFFFFFFF, ft >> 32)
    h = k.CreateFileW(
        str(path), FILE_WRITE_ATTRIBUTES, FILE_SHARE_READ | FILE_SHARE_WRITE,
        None, OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS, None,
    )
    if h == -1 or h == ctypes.c_void_p(-1).value:
        return False
    try:
        ref = ctypes.byref(val)
        return bool(k.SetFileTime(h, ref, ref, ref))
    finally:
        k.CloseHandle(h)


def set_file_times(path):
    remove_ads(path)
    os.utime(path, (EPOCH, EPOCH))
    if sys.platform == "win32":
        _win_set_create_time(path, EPOCH)


def _win_create_time(path):
    st = os.stat(path)
    bt = getattr(st, "st_birthtime", None)
    return int(bt if bt is not None else st.st_ctime)


def scrub_zip(path):
    with zipfile.ZipFile(path, "r") as z:
        clean_already = (
            z.comment == b""
            and all(
                i.date_time == ZIP_DT and not i.extra and not i.comment and i.create_system == 0
                for i in z.infolist()
            )
        )
        if clean_already:
            return False
        items = [(i, z.read(i.filename)) for i in z.infolist()]
    tmp = f"{path}.scrub.tmp"
    with zipfile.ZipFile(tmp, "w") as z:
        z.comment = b""
        for info, data in items:
            ni = zipfile.ZipInfo(info.filename, ZIP_DT)
            ni.compress_type = info.compress_type
            ni.external_attr = info.external_attr
            ni.internal_attr = info.internal_attr
            ni.create_system = 0
            ni.extra = b""
            ni.comment = b""
            z.writestr(ni, data)
    os.replace(tmp, path)
    return True


def walk(root):
    for dp, _, fns in os.walk(root):
        for fn in fns:
            yield os.path.join(dp, fn)


def scrub_tree(root):
    pe = zips = files = 0
    for f in walk(root):
        low = f.lower()
        if low.endswith(".zip"):
            scrub_zip(f)
            zips += 1
        if low.endswith(PE_EXT):
            scrub_pe(f)
            pe += 1
        set_file_times(f)
        files += 1
    dirs = [dp for dp, _, _ in os.walk(root)]
    for dp in reversed(dirs):
        set_file_times(dp)
    print(f"SCRUB_OK pe={pe} zip={zips} files={files} epoch={EPOCH}")


def _check_times(path, rel, bad):
    if int(os.path.getmtime(path)) != EPOCH:
        bad.append(f"{rel}: mtime={int(os.path.getmtime(path))}")
    if sys.platform == "win32" and _win_create_time(path) != EPOCH:
        bad.append(f"{rel}: birthtime={_win_create_time(path)}")


def verify_tree(root):
    bad, pe, zips, files = [], 0, 0, 0
    _check_times(root, ".", bad)
    for dp, dirs, fns in os.walk(root):
        for d in dirs:
            p = os.path.join(dp, d)
            _check_times(p, os.path.relpath(p, root), bad)
        for fn in fns:
            f = os.path.join(dp, fn)
            low = f.lower()
            rel = os.path.relpath(f, root)
            if os.path.exists(f"{f}:Zone.Identifier"):
                bad.append(f"{rel}: Zone.Identifier ADS present")
            if low.endswith(PE_EXT):
                pe += 1
                vals, cs_ok, pdbs_dirty = pe_stamp_values(f)
                bad += [f"{rel}: PE stamp={hex(v)}" for v in vals if v not in (0, EPOCH)]
                bad += [f"{rel}: dirty PDB={p}" for p in pdbs_dirty]
                if not cs_ok:
                    bad.append(f"{rel}: PE checksum не пересчитан")
            if low.endswith(".zip"):
                zips += 1
                with zipfile.ZipFile(f, "r") as z:
                    if z.comment:
                        bad.append(f"{rel}: zip archive comment present")
                    for i in z.infolist():
                        if i.date_time != ZIP_DT:
                            bad.append(f"{rel}: zip-член {i.filename} дата={i.date_time}")
                        if i.extra:
                            bad.append(f"{rel}: zip-член {i.filename} extra={len(i.extra)}")
                        if i.comment:
                            bad.append(f"{rel}: zip-член {i.filename} comment present")
                        if i.create_system != 0:
                            bad.append(f"{rel}: zip-член {i.filename} create_system={i.create_system}")
            files += 1
            _check_times(f, rel, bad)
    if files < 2:
        bad.append(f"подозрительно мало файлов: {files}")
    if bad:
        print("SCRUB_VERIFY_FAIL\n  " + "\n  ".join(bad[:40]))
        sys.exit(1)
    print(f"SCRUB_VERIFY_OK pe={pe} zip={zips} files={files} epoch={EPOCH}")


def verify_file(path, verify_times=False):
    vals, cs_ok, pdbs_dirty = pe_stamp_values(path)
    bad = [f"PE stamp={hex(v)}" for v in vals if v not in (0, EPOCH)]
    bad += [f"dirty PDB={p}" for p in pdbs_dirty]
    if not cs_ok:
        bad.append("PE checksum не пересчитан")
    if os.path.exists(f"{path}:Zone.Identifier"):
        bad.append("Zone.Identifier ADS present")
    if verify_times:
        _check_times(path, os.path.basename(path), bad)
    if bad:
        print("SCRUB_VERIFY_FAIL\n  " + "\n  ".join(bad))
        sys.exit(1)
    print(f"SCRUB_VERIFY_OK file stamps={len(vals)} epoch={EPOCH}")


def _find_real_python_exe():
    pefile = _pefile()
    for c in (getattr(sys, "_base_executable", ""), str(Path(sys.base_prefix) / "python.exe"), sys.executable):
        if c and Path(c).is_file() and Path(c).stat().st_size > 4096:
            try:
                raw = Path(c).read_bytes()
                if raw[:2] == b"MZ":
                    pefile.PE(data=raw, fast_load=True).close()
                    return Path(c)
            except Exception:
                pass
    return None


def run_selftest():
    pefile = _pefile()
    tmp = tempfile.mkdtemp(prefix="facet_scrub_selftest_")
    try:
        zpath = os.path.join(tmp, "sample.zip")
        with zipfile.ZipFile(zpath, "w") as z:
            z.comment = b"dirty"
            zi = zipfile.ZipInfo("a.txt", (2025, 6, 1, 12, 0, 0))
            zi.extra = struct.pack("<HHBI", 0x5455, 5, 1, 1700000000)
            zi.comment = b"cmt"
            zi.create_system = 3
            z.writestr(zi, b"ok")
        if not scrub_zip(zpath):
            print("SELFTEST_FAIL scrub_zip did not report changes", file=sys.stderr)
            return 1
        with zipfile.ZipFile(zpath, "r") as z:
            info = z.infolist()[0]
            if z.comment or info.date_time != ZIP_DT or info.extra or info.comment or info.create_system != 0:
                print("SELFTEST_FAIL zip still dirty after scrub", file=sys.stderr)
                return 1

        base = _find_real_python_exe()
        if base:
            overlay = b"PYI_SENTINEL_" + b"Q" * 128
            raw = bytearray(base.read_bytes()) + overlay
            pe = pefile.PE(data=bytes(raw), fast_load=False)
            fh_off = pe.FILE_HEADER.get_file_offset()
            rsrc_offs = [st.get_file_offset() for st in _iter_rsrc_structs(getattr(pe, "DIRECTORY_ENTRY_RESOURCE", None))]
            pe.close()
            struct.pack_into("<I", raw, fh_off + 4, 0x67777777)
            for ro in rsrc_offs:
                struct.pack_into("<I", raw, ro + 4, 0x67777777)
            pe_path = os.path.join(tmp, "overlay.exe")
            Path(pe_path).write_bytes(bytes(raw))
            vals_before, cs_before, _ = pe_stamp_values(pe_path)
            if all(v in (0, EPOCH) for v in vals_before) and cs_before:
                print("SELFTEST_FAIL dirty PE looked clean", file=sys.stderr)
                return 1
            scrub_pe(pe_path)
            set_file_times(pe_path)
            after = Path(pe_path).read_bytes()
            if len(after) != len(raw) or not after.endswith(overlay):
                print("SELFTEST_FAIL PE overlay corrupted", file=sys.stderr)
                return 1
            vals_after, cs_after, pdbs = pe_stamp_values(pe_path)
            if any(v not in (0, EPOCH) for v in vals_after) or not cs_after or pdbs:
                print(f"SELFTEST_FAIL cleaned PE failed verify: {vals_after} cs={cs_after} pdbs={pdbs}", file=sys.stderr)
                return 1
            if int(os.path.getmtime(pe_path)) != EPOCH or (sys.platform == "win32" and _win_create_time(pe_path) != EPOCH):
                print("SELFTEST_FAIL file times not normalized", file=sys.stderr)
                return 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("SCRUB_SELFTEST_OK")
    return 0


def main():
    args = sys.argv[1:]
    if "--selftest" in args:
        sys.exit(run_selftest())
    verify = "--verify" in args
    verify_times = "--verify-times" in args
    args = [a for a in args if a not in ("--verify", "--verify-times")]
    if "--file" in args:
        i = args.index("--file")
        path = args[i + 1]
        if verify:
            verify_file(path, verify_times=verify_times)
        else:
            scrub_pe(path)
            set_file_times(path)
            print(f"SCRUB_OK file={os.path.basename(path)} epoch={EPOCH}")
        return
    if not args:
        print("usage: scrub_metadata.py <dir> | --file <pe> | --verify [--verify-times] ... | --selftest")
        sys.exit(2)
    root = args[0]
    if verify:
        verify_tree(root)
    else:
        scrub_tree(root)


if __name__ == "__main__":
    main()
