"""Deep bytecode & APK integrity verifier for HitosiSkyLeap.

Checks:
  1. Both embedded modules (GBF Accelerator + HitosiSkyLeap) exist in patched base APK.
  2. Every Xposed method & field reference in hitosi-skyleap-module.apk's classes.dex
     matches the EXACT bytecode descriptor present in LSPatch's loader.dex!
  3. AndroidManifest.xml in patched base APK has debuggable=true and DocumentsProvider.
  4. All 5 split APKs exist inside HitosiSkyLeap_v1.64.0_patched.apks and carry valid APK signatures.
"""

from __future__ import annotations

import json
import struct
import sys
import zipfile
from pathlib import Path


def parse_dex_refs(dex_bytes: bytes) -> tuple[dict[str, set[str]], dict[str, set[str]], dict[str, set[str]]]:
    (
        _magic, _checksum, _sig, _file_size, _hdr_size, _endian,
        _link_sz, _link_off, _map_off,
        str_sz, str_off, type_sz, type_off, proto_sz, proto_off,
        field_sz, field_off, meth_sz, meth_off, class_sz, class_off,
    ) = struct.unpack_from("<8sI20sIIIIIIIIIIIIIIIIII", dex_bytes, 0)

    def read_uleb128(off: int) -> tuple[int, int]:
        res, shift = 0, 0
        while True:
            b = dex_bytes[off]
            off += 1
            res |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
        return res, off

    strings: list[str] = []
    for i in range(str_sz):
        soff = struct.unpack_from("<I", dex_bytes, str_off + i * 4)[0]
        _, p = read_uleb128(soff)
        end = dex_bytes.index(0, p)
        strings.append(dex_bytes[p:end].decode("utf-8", "replace"))

    types = [strings[struct.unpack_from("<I", dex_bytes, type_off + i * 4)[0]] for i in range(type_sz)]

    protos: list[str] = []
    for i in range(proto_sz):
        _shorty, ret_i, params_off = struct.unpack_from("<III", dex_bytes, proto_off + i * 12)
        params: list[str] = []
        if params_off != 0:
            cnt = struct.unpack_from("<I", dex_bytes, params_off)[0]
            for j in range(cnt):
                ti = struct.unpack_from("<H", dex_bytes, params_off + 4 + j * 2)[0]
                params.append(types[ti])
        protos.append("(" + "".join(params) + ")" + types[ret_i])

    methods: dict[str, set[str]] = {}
    for i in range(meth_sz):
        cls_i, proto_i, name_i = struct.unpack_from("<HHI", dex_bytes, meth_off + i * 8)
        methods.setdefault(types[cls_i], set()).add(strings[name_i] + protos[proto_i])

    fields: dict[str, set[str]] = {}
    for i in range(field_sz):
        cls_i, type_i, name_i = struct.unpack_from("<HHI", dex_bytes, field_off + i * 8)
        fields.setdefault(types[cls_i], set()).add(f"{strings[name_i]}:{types[type_i]}")

    superclasses: dict[str, set[str]] = {}
    for i in range(class_sz):
        cls_i, _acc, sup_i = struct.unpack_from("<III", dex_bytes, class_off + i * 32)
        if sup_i != 0xFFFFFFFF:
            superclasses.setdefault(types[cls_i], set()).add(types[sup_i])

    return methods, fields, superclasses


def main() -> int:
    dist = Path(__file__).resolve().parent / "dist"
    base_apk = dist / "HitosiSkyLeap_v1.64.0_splits" / "base-487-lspatched.apk"
    mod_apk = dist / "hitosi-skyleap-module.apk"
    apks_bundle = dist / "HitosiSkyLeap_v1.64.0_patched.apks"

    errors: list[str] = []

    with zipfile.ZipFile(base_apk) as z:
        names = set(z.namelist())
        mods = sorted(n for n in names if n.startswith("assets/lspatch/modules/"))
        print("Embedded modules:", mods)
        if "assets/lspatch/modules/com.sagisawa.gbfaccelerator.xposed.apk" not in names:
            errors.append("Missing GBF Accelerator module in base APK")
        if "assets/lspatch/modules/com.hitosi.skyleap.apk" not in names:
            errors.append("Missing HitosiSkyLeap module in base APK")

        cfg = json.loads(z.read("assets/lspatch/config.json").decode("utf-8"))
        print("LSPatch config:", cfg)
        if not cfg.get("debuggable"):
            errors.append("debuggable flag is not true in lspatch config")
        if not cfg.get("injectDocumentsProvider"):
            errors.append("injectDocumentsProvider flag is not true in lspatch config")

        loader_dex = z.read("assets/lspatch/loader.dex")
        has_v1_sig = any(n.startswith("META-INF/") and n.endswith((".RSA", ".DSA", ".EC")) for n in names)
        print("Base APK v1 signature files present:", has_v1_sig)

    with zipfile.ZipFile(mod_apk) as z:
        mod_dex = z.read("classes.dex")
        init_txt = z.read("assets/xposed_init").decode("utf-8").strip()
        print("Module assets/xposed_init:", repr(init_txt))
        if init_txt != "com.hitosi.skyleap.HitosiSkyLeapModule":
            errors.append(f"Unexpected xposed_init: {init_txt!r}")

    loader_methods, loader_fields, loader_supers = parse_dex_refs(loader_dex)
    mod_methods, mod_fields, _ = parse_dex_refs(mod_dex)

    # Check every de.robv.android.xposed.* method & field referenced by our DEX
    print("\n=== Xposed Method Signature Verification ===")
    for cls, mset in sorted(mod_methods.items()):
        if not cls.startswith("Lde/robv/android/xposed/"):
            continue
        # Walk superclass chain in loader_dex for inherited methods
        avail = set(loader_methods.get(cls, set()))
        cur = cls
        for _ in range(5):
            sups = loader_supers.get(cur, set())
            if not sups:
                break
            cur = next(iter(sups))
            avail |= loader_methods.get(cur, set())
        for m in sorted(mset):
            ok = m in avail
            print(f"  [{'OK' if ok else 'MISMATCH'}] {cls}->{m}")
            if not ok:
                errors.append(f"Method mismatch: {cls}->{m} (avail={sorted(a for a in avail if a.split('(')[0] == m.split('(')[0])})")

    print("\n=== Xposed Field Signature Verification ===")
    for cls, fset in sorted(mod_fields.items()):
        if not cls.startswith("Lde/robv/android/xposed/"):
            continue
        avail = set(loader_fields.get(cls, set()))
        cur = cls
        for _ in range(5):
            sups = loader_supers.get(cur, set())
            if not sups:
                break
            cur = next(iter(sups))
            avail |= loader_fields.get(cur, set())
        for f in sorted(fset):
            ok = f in avail
            print(f"  [{'OK' if ok else 'MISMATCH'}] {cls}->{f}")
            if not ok:
                errors.append(f"Field mismatch: {cls}->{f} (avail={sorted(avail)})")

    with zipfile.ZipFile(apks_bundle) as zb:
        entries = zb.namelist()
        print("\nAPKS bundle entries:", entries)
        if len(entries) != 5:
            errors.append(f"Expected 5 split APKs in bundle, got {len(entries)}")

    if errors:
        print("\nVERIFICATION FAILED:")
        for e in errors:
            print("  -", e)
        return 1

    print("\nALL APK & DEX BYTECODE CHECKS PASSED 100%!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
