"""Generate the Convertarr encoder patch payload from a master diff.

The patch list has one source of truth: patches.json. This tool
derives it from two encoder masters and renders the matching
PowerShell patch block into the PS fallback updater, so the EXE
payload and Update-to-v<version>.ps1 can never drift apart.

Regenerate the 10.4.0 payload (once Encode-Automation-v10.4.0.ps1
exists):

    python updater_app/make_patches.py \\
        Encode-Automation-v10.3.0.ps1 Encode-Automation-v10.4.0.ps1 \\
        --ps-fallback Update-to-v10.4.0.ps1

That rewrites updater_app/patches.json with
payload_state="complete" and replaces the generated region of the
fallback script (between the BEGIN/END GENERATED PATCHES
markers). Verification is built in: the generated patches are
applied to the old master and must reproduce the new master
exactly, or nothing is written.

Patch shape (same as every release since 10.1.0): exact-match
old/new text blocks; every old block must occur exactly once in
the old master. Change blocks separated by a few unchanged lines
merge into one patch; anchors grow context lines until unique.
"""
from __future__ import annotations

import argparse
import difflib
import json
import re
import sys
from pathlib import Path

PS_BEGIN = "# === BEGIN GENERATED PATCHES (make_patches.py) ==="
PS_END = "# === END GENERATED PATCHES ==="
MERGE_GAP_LINES = 3


class GeneratorError(RuntimeError):
    pass


def detect_version(text: str) -> str | None:
    m = re.search(r'\$ScriptVersion\s*=\s*"([^"]+)"', text)
    return m.group(1) if m else None


def apply_patches(text: str, patches: list[dict]) -> str:
    """Mirror of updater.apply_patches (kept standalone)."""
    for patch in patches:
        count = text.count(patch["old"])
        if count != 1:
            raise GeneratorError(
                f"{patch['name']}: anchor found {count} times (expected 1)")
        text = text.replace(patch["old"], patch["new"])
    return text


def _change_blocks(old_lines, new_lines):
    """(old_start, old_end, new_start, new_end) per change, merging
    changes separated by <= MERGE_GAP_LINES unchanged lines."""
    matcher = difflib.SequenceMatcher(a=old_lines, b=new_lines,
                                      autojunk=False)
    blocks = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        if blocks and i1 - blocks[-1][1] <= MERGE_GAP_LINES:
            p = blocks[-1]
            blocks[-1] = (p[0], i2, p[2], j2)
        else:
            blocks.append((i1, i2, j1, j2))
    return blocks


def _unique_anchor(old_text, old_lines, start, end):
    """Grow (start, end) with context lines until the block text
    occurs exactly once in old_text. A pure insertion (start==end)
    anchors on the surrounding lines."""
    lo, hi = start, end
    if lo == hi:  # insertion: seed with one line each side when present
        if lo > 0:
            lo -= 1
        if hi < len(old_lines):
            hi += 1
    while True:
        block = "".join(old_lines[lo:hi])
        # Uniqueness must hold for the block as applied: patch
        # application strips the trailing newline, and a block
        # ending "}\n" can be unique while its stripped form
        # " }" also matches a sibling "} else {" (10.4.0
        # overnight audit: the two prune functions).
        if block and old_text.count(block.rstrip("\n")) == 1:
            return lo, hi
        grew = False
        if lo > 0:
            lo -= 1
            grew = True
        if old_text.count("".join(old_lines[lo:hi]).rstrip("\n")) == 1:
            return lo, hi
        if hi < len(old_lines):
            hi += 1
            grew = True
        if not grew:
            raise GeneratorError(
                f"cannot build a unique anchor for lines {start}-{end}")


def _label(new_lines, j1, j2, old_lines, i1, i2) -> str:
    for lines, a, b in ((new_lines, j1, j2), (old_lines, i1, i2)):
        for line in lines[a:b]:
            text = line.strip().lstrip("#").strip()
            if text:
                return text[:64]
    return "encoder change"


def diff_patches(old_text: str, new_text: str) -> list[dict]:
    """Exact-match patches turning old_text into new_text."""
    old_lines = old_text.splitlines(keepends=True)
    new_lines = new_text.splitlines(keepends=True)
    patches = []
    for index, (i1, i2, j1, j2) in enumerate(
            _change_blocks(old_lines, new_lines), start=1):
        lo, hi = _unique_anchor(old_text, old_lines, i1, i2)
        # The new-side block covers the same context span: context
        # lines before i1 map to the lines before j1, likewise after.
        new_lo = j1 - (i1 - lo)
        new_hi = j2 + (hi - i2)
        old_block = "".join(old_lines[lo:hi])
        new_block = "".join(new_lines[new_lo:new_hi])
        # Patch application replaces text without the trailing
        # newline of the block's last line (the file keeps it).
        # A pure deletion is the exception: the old block is
        # removed exactly as it stands, trailing newlines
        # included — they belong to the deleted lines.
        # Stripping them to one left a stray blank line behind
        # whenever the deleted region ended with a blank line
        # (found regenerating the 10.12.0 payload after a
        # dead-code removal).
        if new_block == "" and old_block:
            new_block = ""
        else:
            old_block = old_block.rstrip("\n")
            new_block = new_block.rstrip("\n")
        patches.append({
            "name": f"P{index} {_label(new_lines, j1, j2, old_lines, i1, i2)}",
            "old": old_block,
            "new": new_block,
        })
    return patches


def build_payload(old_text: str, new_text: str) -> dict:
    patches = diff_patches(old_text, new_text)
    if apply_patches(old_text, patches) != new_text:
        raise GeneratorError(
            "generated patches do not reproduce the new master")
    return {
        "from_version": detect_version(old_text),
        "to_version": detect_version(new_text),
        "payload_state": "complete",
        "patches": patches,
    }


def _ps_here_string(text: str, name: str) -> str:
    for line in text.split("\n"):
        if line.startswith("'@"):
            raise GeneratorError(
                f"{name}: patch text contains a here-string terminator line")
    return "@'\n" + text + "\n'@"


def _ps_single_quoted(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def render_ps_block(payload: dict) -> str:
    """The generated region of the PS fallback: payload state plus
    the patch array in the established hashtable shape."""
    lines = [
        PS_BEGIN,
        f'$PayloadState = "{payload.get("payload_state", "complete")}"',
        "$patches = @(",
    ]
    patches = payload["patches"]
    for index, patch in enumerate(patches):
        comma = "," if index < len(patches) - 1 else ""
        lines.append("    @{")
        lines.append(f"        Name = {_ps_single_quoted(patch['name'])}")
        lines.append("        Old  = " + _ps_here_string(patch["old"], patch["name"]))
        lines.append("        New  = " + _ps_here_string(patch["new"], patch["name"]))
        lines.append("    }" + comma)
    lines.append(")")
    lines.append(PS_END)
    return "\n".join(lines)


def rewrite_ps_fallback(path: Path, payload: dict) -> None:
    text = path.read_text(encoding="utf-8")
    begin = text.index(PS_BEGIN)
    end = text.index(PS_END) + len(PS_END)
    path.write_text(text[:begin] + render_ps_block(payload) + text[end:],
                    encoding="utf-8")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("old_master")
    parser.add_argument("new_master")
    parser.add_argument("--patches-json", default=str(
        Path(__file__).resolve().parent / "patches.json"))
    parser.add_argument("--ps-fallback", default=None,
                        help="fallback .ps1 whose generated region is rewritten")
    args = parser.parse_args(argv)

    old_text = Path(args.old_master).read_text(encoding="utf-8-sig")
    new_text = Path(args.new_master).read_text(encoding="utf-8-sig")
    payload = build_payload(old_text, new_text)
    Path(args.patches_json).write_text(
        json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {args.patches_json}: {len(payload['patches'])} patches, "
          f"{payload['from_version']} -> {payload['to_version']} "
          "(verified: patches reproduce the new master)")
    if args.ps_fallback:
        rewrite_ps_fallback(Path(args.ps_fallback), payload)
        print(f"rewrote generated patch region in {args.ps_fallback}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
