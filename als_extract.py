#!/usr/bin/env python3
"""als_extract.py — recover synth patches from Ableton Live .als project files.

Your preset was never lost.

When Live saves a project, every VST2 instrument's *complete* patch state is
serialized into the .als (a gzipped XML file). So if the plugin later goes
missing, the sound is still sitting inside the project — you just can't open
it to hear it. This tool reaches in and pulls it back out, offline, with
nothing but the Python 3 standard library.

------------------------------------------------------------------------------
WHY THIS HAPPENS (the common case this was built for)
------------------------------------------------------------------------------
A large back catalogue of projects was originally produced on **Windows 10**
using **VST2** plugins (Serum, Sylenth1, and Native Instruments gear hosted
through Komplete Kontrol). You can see the origin right in the file: the NI
preset blobs still contain the original Windows install paths, e.g.

    C:\\Program Files\\Common Files\\Native Instruments\\Super 8 R2\\Presets\\Gamey.nksf
    D:\\Users\\you\\Native Instruments\\Studio Drummer\\Snapshots\\...
    F:\\Users\\you\\Native Instruments\\Battery 4 Factory Library\\Kits\\...

Moving that catalogue to a **VST3-only Mac** orphaned every VST2: NI dropped
the Komplete Kontrol *VST2* after the 2.x line (modern KK is VST3/AU only),
and Serum/Sylenth were installed as VST3. Live opens the project, finds no
VST2 to load, and the track is silent — even though the patch data is intact
in the file. `inspect` surfaces that Windows/VST2 origin; `fxp` rebuilds the
patches.

------------------------------------------------------------------------------
TWO RECOVERY PATHS
------------------------------------------------------------------------------
1. Opaque-state synths (Serum, Sylenth1):
   the saved chunk *is* the patch. Wrap it in a standard VST2 .fxp header and
   the VST3 build loads it for backward compatibility. The patch is rebuilt
   even if the original .fxp preset file no longer exists anywhere on disk.

2. Native Instruments / Komplete Kontrol:
   the state is opaque, but the blob stores the hosted plugin + preset NAME +
   library + original file path as plaintext (UTF-16LE). You can't auto-load
   it, but you get the exact name to reload by hand in KK VST3.

------------------------------------------------------------------------------
USAGE
------------------------------------------------------------------------------
    als_extract.py inspect  "My Song.als"
    als_extract.py fxp      "My Song.als" [-o OUTPUT_DIR]

`fxp` writes one .fxp per recoverable Serum/Sylenth1 track (default: next to
the project). Load it in the VST3 plugin's preset browser. It only ever reads
the file you point it at and writes .fxp files; it never touches your project.
"""

import argparse
import gzip
import os
import re
import struct
import sys
import xml.etree.ElementTree as ET

# VST2 unique-IDs seen in the wild. Used for identity + the .fxp fxID field.
SERUM_ID = 1483109208
SYLENTH_ID = 1937337393
KK_ID = 1315523403  # Komplete Kontrol VST2 (host wrapper)

VST2_NAMES = {
    SERUM_ID: "Serum",
    SYLENTH_ID: "Sylenth1",
    KK_ID: "Komplete Kontrol",
    1315513412: "Kontakt (via KK)",
    1312973108: "Battery 4",
}

# NI preset file extensions, longest first so the regex prefers the real leaf.
NI_EXTS = ("nksn", "nksf", "nbkt", "nmsv", "rkplr", "nabs", "nki", "ens")
WIN_PATH_RE = re.compile(
    r"[A-Za-z]:\\[\w\\ .\-()&']+\.(?:%s|wav|aif|fxp)" % "|".join(NI_EXTS)
)
NI_PRESET_RE = re.compile(r"[\w \-.()&']+\.(?:%s)" % "|".join(NI_EXTS))


def load_als(path):
    """Return the parsed XML root of a gzipped .als file."""
    with gzip.open(path, "rb") as fh:
        return ET.fromstring(fh.read())


def device_blob(dev):
    """Concatenate the raw bytes of a plugin device's serialized state."""
    out = b""
    for el in dev.iter():
        if el.text and el.tag in ("ProcessorState", "Buffer", "PluginState"):
            try:
                out += bytes.fromhex("".join(el.text.split()))
            except ValueError:
                pass
    return out


def device_identity(dev):
    """(name, vst2_id) for a plugin device, from VST2 or VST3 metadata."""
    uid_el = dev.find(".//VstPluginInfo/UniqueId")
    uid = int(uid_el.get("Value")) if uid_el is not None else None
    for path in (".//VstPluginInfo/PlugName", ".//Vst3PluginInfo/Name"):
        el = dev.find(path)
        if el is not None and el.get("Value"):
            return el.get("Value"), uid
    if uid in VST2_NAMES:
        return VST2_NAMES[uid], uid
    return "(unknown)", uid


def track_name(track):
    el = track.find(".//Name/EffectiveName")
    return el.get("Value") if el is not None else ""


def fpch_wrap(chunk, fx_id, preset_name):
    """Wrap an opaque VST2 state chunk in a loadable FPCh-format .fxp.

    All header fields are uint32 BIG-ENDIAN. Layout:
        'CcnK' | byteSize | 'FPCh' | version | fxID | fxVersion | numPrograms
              | prgName(28 bytes) | chunkSize | chunk
    """
    name = preset_name.encode("latin-1", "replace")[:28].ljust(28, b"\x00")
    body = (
        struct.pack(">4siiii", b"FPCh", 1, fx_id, 1, 1)
        + name
        + struct.pack(">i", len(chunk))
        + chunk
    )
    return struct.pack(">4si", b"CcnK", len(body)) + body


def carve_chunk(blob, name, uid):
    """Return (fx_id, chunk) for an opaque synth, or None if not supported.

    Sylenth1: Live's buffer has a wrapper preamble; the real chunk starts at
      the 'syl1'-reversed magic '1lys' and runs to the end. Sylenth's own
      setChunk expects it STILL prefixed and zlib-compressed -- do NOT inflate.
    Serum: the whole buffer is the chunk (a single zlib stream at offset 0).
      Wrap it verbatim; Serum inflates it itself.
    """
    is_sylenth = uid == SYLENTH_ID or name == "Sylenth1" or b"1lys" in blob
    if is_sylenth:
        i = blob.find(b"1lys")
        if i >= 0:
            return SYLENTH_ID, blob[i:]
    is_serum = uid == SERUM_ID or name == "Serum"
    if is_serum and blob[:2] == b"\x78\x01":
        return SERUM_ID, blob
    return None


def ni_preset_names(blob):
    """Recover NI/KK preset names + libraries from the (UTF-16LE) blob."""
    text = blob.decode("utf-16-le", "ignore")
    names = []
    for win in WIN_PATH_RE.findall(text):
        parts = re.split(r"[\\/]", win)
        leaf = parts[-1]
        # library = first NI-relative folder if we can spot one
        lib = next((p for p in parts if p in ("Native Instruments",)), None)
        lib_name = parts[parts.index(lib) + 1] if lib and lib in parts else ""
        names.append((leaf, lib_name))
    if not names:  # no full Windows path, but a bare preset filename may exist
        for leaf in NI_PRESET_RE.findall(text):
            names.append((leaf, ""))
    # de-dup, preserve order
    seen, out = set(), []
    for leaf, lib in names:
        if leaf not in seen:
            seen.add(leaf)
            out.append((leaf, lib))
    return out


def windows_origin(root):
    """Collect distinct Windows drive paths embedded across all plugin blobs."""
    drives = set()
    for dev in root.iter("PluginDevice"):
        text = device_blob(dev).decode("utf-16-le", "ignore")
        for win in WIN_PATH_RE.findall(text):
            drives.add(win[:3])  # e.g. 'C:\'
    return sorted(drives)


def iter_devices(root):
    """Yield (track_name, PluginDevice) for every plugin in the set."""
    for track in root.iter():
        if track.tag not in ("MidiTrack", "AudioTrack"):
            continue
        name = track_name(track)
        for dev in track.iter("PluginDevice"):
            yield name, dev


def cmd_inspect(args):
    root = load_als(args.als)
    creator = ""
    with gzip.open(args.als, "rb") as fh:
        m = re.search(rb'Creator="([^"]+)"', fh.read(4096))
        if m:
            creator = m.group(1).decode()
    print("Project : %s" % os.path.basename(args.als))
    print("Saved by: %s" % (creator or "?"))
    drives = windows_origin(root)
    if drives:
        print("Origin  : Windows VST2 project (drive paths in blobs: %s)"
              % ", ".join(drives))
    print()
    for tname, dev in iter_devices(root):
        name, uid = device_identity(dev)
        blob = device_blob(dev)
        label = "  [%s] %s" % (tname or "?", name)
        carve = carve_chunk(blob, name, uid)
        if carve:
            print(label + "  -> recoverable as .fxp (run: fxp)")
        elif name == "Komplete Kontrol" or uid == KK_ID:
            presets = ni_preset_names(blob)
            shown = ", ".join("%s%s" % (p, " (%s)" % lib if lib else "")
                              for p, lib in presets[:3]) or "(name not found)"
            print(label + "  -> NI/KK: reload by name: %s" % shown)
        else:
            print(label + "  -> effect or unsupported (no patch to recover)")


def cmd_fxp(args):
    root = load_als(args.als)
    outdir = args.output or os.path.dirname(os.path.abspath(args.als))
    os.makedirs(outdir, exist_ok=True)
    stem = os.path.splitext(os.path.basename(args.als))[0]
    written = 0
    for tname, dev in iter_devices(root):
        name, uid = device_identity(dev)
        carve = carve_chunk(device_blob(dev), name, uid)
        if not carve:
            continue
        fx_id, chunk = carve
        safe = re.sub(r"[^\w .\-()]", "_", tname).strip() or name
        out = os.path.join(outdir, "%s — %s.fxp" % (stem, safe))
        with open(out, "wb") as fh:
            fh.write(fpch_wrap(chunk, fx_id, safe[:28]))
        print("wrote %s  (%s, %d-byte chunk)" % (out, name, len(chunk)))
        written += 1
    if not written:
        print("No opaque Serum/Sylenth1 patches found to reconstruct.")
        print("Run `inspect` to see NI/KK presets you can reload by name.")


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0],
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    pi = sub.add_parser("inspect", help="list plugins + recoverable patches")
    pi.add_argument("als")
    pi.set_defaults(func=cmd_inspect)
    pf = sub.add_parser("fxp", help="reconstruct .fxp files for Serum/Sylenth1")
    pf.add_argument("als")
    pf.add_argument("-o", "--output", help="output dir (default: project dir)")
    pf.set_defaults(func=cmd_fxp)
    args = p.parse_args(argv)
    if not os.path.exists(args.als):
        sys.exit("not found: %s" % args.als)
    args.func(args)


if __name__ == "__main__":
    main()
