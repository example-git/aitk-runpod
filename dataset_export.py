"""Export an AI Toolkit dataset as a flat, portable zip.

Layout (round-trips through dataset_import):
  <stem>.<ext>             targets
  <stem>.txt               plain caption
  <stem>_edit.txt          edit caption
  default.txt / default_edit.txt
  ref.<ext> / ref_N.<ext>  a control slot whose file is identical for every target (shared reference)
  control/ / control_N/    per-target controls, named by target stem
  mask/                    masks, named by target stem

Which variant <stem>.txt holds is inferred from its siblings: <stem>.plain.txt beside it means
<stem>.txt is the edit caption; otherwise it is the plain caption and <stem>.edit.txt is the edit one.
"""

import hashlib
import os
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from dataset_import import ImportCancelled

IMAGE_EXT = (".jpg", ".jpeg", ".png", ".webp")
VIDEO_EXT = (".mp4", ".avi", ".mov", ".webm", ".mkv", ".wmv", ".m4v", ".flv")
AUDIO_EXT = (".mp3", ".wav", ".flac", ".aac", ".ogg", ".m4a")
MEDIA_EXT = IMAGE_EXT + VIDEO_EXT + AUDIO_EXT
CONTROL_EXT = IMAGE_EXT + VIDEO_EXT
CHUNK = 1024 * 1024
STORED_EXT = MEDIA_EXT


@dataclass
class ExportPlan:
    name: str
    entries: list[tuple[str, Path | None, str | None]] = field(default_factory=list)  # (arcname, file, text)
    notes: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    shared: list[str] = field(default_factory=list)
    total_bytes: int = 0


def list_datasets(root: Path) -> list[str]:
    if not root.is_dir():
        return []
    return sorted(d.name for d in root.iterdir() if d.is_dir() and not d.name.startswith("."))


def _natural(name: str):
    return [int(p) if p.isdigit() else p for p in re.split(r"(\d+)", name)]


def companions(root: Path, name: str) -> tuple[list[str], str | None]:
    """Sibling control folders (<name>_control, <name>_control_N) in slot order, and <name>_mask."""
    names = set(list_datasets(root))
    controls = [n for n in names if n == f"{name}_control" or re.fullmatch(re.escape(name) + r"_control_\d+", n)]
    controls.sort(key=_natural)
    mask = f"{name}_mask" if f"{name}_mask" in names else None
    return controls, mask


def _media(folder: Path) -> list[Path]:
    found = []
    for dirpath, dirnames, filenames in os.walk(folder):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and d != "_controls")
        for f in sorted(filenames):
            if not f.startswith(".") and f.lower().endswith(MEDIA_EXT):
                found.append(Path(dirpath) / f)
    return found


def _find_by_stem(folder: Path, stem: str, exts) -> Path | None:
    for ext in exts:
        candidate = folder / (stem + ext)
        if candidate.is_file():
            return candidate
    return None


def _same_file(paths: list[Path]) -> bool:
    first = paths[0].stat()
    if all((p.stat().st_dev, p.stat().st_ino) == (first.st_dev, first.st_ino) for p in paths):
        return True
    if any(p.stat().st_size != first.st_size for p in paths):
        return False
    digests = set()
    for p in paths:
        h = hashlib.sha1()
        with open(p, "rb") as f:
            for chunk in iter(lambda: f.read(CHUNK), b""):
                h.update(chunk)
        digests.add(h.digest())
        if len(digests) > 1:
            return False
    return True


def _captions(target: Path) -> dict[str, Path]:
    base = target.with_suffix("")
    txt, plain, edit = Path(f"{base}.txt"), Path(f"{base}.plain.txt"), Path(f"{base}.edit.txt")
    out = {}
    if plain.is_file():
        out["plain"] = plain
        if txt.is_file():
            out["edit"] = txt
    else:
        if txt.is_file():
            out["plain"] = txt
        if edit.is_file():
            out["edit"] = edit
    return out


def plan_export(root: Path, name: str, control_names: list[str], mask_name: str | None) -> ExportPlan:
    plan = ExportPlan(name)
    available = set(list_datasets(root))
    for folder in [name] + control_names + ([mask_name] if mask_name else []):
        if folder not in available:
            plan.errors.append(f"Dataset folder '{folder}' not found in {root}.")
    if plan.errors:
        return plan
    target_dir = root / name
    targets = _media(target_dir)
    if not targets:
        plan.errors.append(f"No media found in {target_dir}.")
        return plan

    used: set[str] = set()
    stems: list[tuple[Path, str]] = []
    for t in targets:
        rel_dir = t.parent.relative_to(target_dir)
        stem = t.stem
        if stem.lower() in used:
            stem = re.sub(r"[^A-Za-z0-9._-]+", "_", "_".join(rel_dir.parts + (t.stem,)))
        n = 2
        base = stem
        while stem.lower() in used:
            stem = f"{base}_{n}"
            n += 1
        used.add(stem.lower())
        stems.append((t, stem))
    renamed = sum(1 for t, s in stems if s != t.stem)
    if renamed:
        plan.notes.append(f"{renamed} target(s) in subfolders renamed to avoid duplicate names in the flat zip.")

    caption_counts = {"plain": 0, "edit": 0}
    for t, stem in stems:
        plan.entries.append((stem + t.suffix.lower(), t, None))
        for variant, path in _captions(t).items():
            plan.entries.append((f"{stem}.txt" if variant == "plain" else f"{stem}_edit.txt", path, None))
            caption_counts[variant] += 1
    for variant, path in _captions(target_dir / "default.png").items():
        plan.entries.append(("default.txt" if variant == "plain" else "default_edit.txt", path, None))
    plan.notes.insert(0, f"{len(stems)} target(s); {caption_counts['plain']} plain caption(s) as <stem>.txt, "
                         f"{caption_counts['edit']} edit caption(s) as <stem>_edit.txt.")

    slots: list[list[Path | None]] = []
    for folder in control_names:
        slots.append([_find_by_stem(root / folder, t.stem, CONTROL_EXT) for t, _ in stems])
    shared_slots = [all(p is not None for p in slot) and _same_file(slot) for slot in slots]
    multi = len(slots) > 1
    target_stems = {s.lower() for _t, s in stems}
    if slots and all(shared_slots):
        for i, slot in enumerate(slots, start=1):
            ref_stem = f"ref_{i}" if multi else "ref"
            while ref_stem.lower() in target_stems:
                ref_stem = "shared_" + ref_stem
            plan.entries.append((ref_stem + slot[0].suffix.lower(), slot[0], None))
            plan.shared.append(f"{control_names[i - 1]} -> {ref_stem}{slot[0].suffix.lower()}")
        plan.notes.append(f"Every target uses the same control in {'each slot' if multi else 'the control folder'}: exported once as {', '.join(plan.shared)}.")
    elif slots:
        for i, slot in enumerate(slots, start=1):
            folder = f"control_{i}" if multi else "control"
            missing = 0
            for (t, stem), path in zip(stems, slot):
                if path is None:
                    missing += 1
                    continue
                plan.entries.append((f"{folder}/{stem}{path.suffix.lower()}", path, None))
            if missing:
                plan.notes.append(f"{missing} target(s) have no control in {control_names[i - 1]}.")
        plan.notes.append(f"Controls exported per target under {', '.join('control_%d/' % i for i in range(1, len(slots) + 1)) if multi else 'control/'}.")
    if mask_name:
        missing = 0
        for t, stem in stems:
            path = _find_by_stem(root / mask_name, t.stem, IMAGE_EXT)
            if path is None:
                missing += 1
                continue
            plan.entries.append((f"mask/{stem}{path.suffix.lower()}", path, None))
        if missing:
            plan.notes.append(f"{missing} target(s) have no mask in {mask_name}.")

    plan.total_bytes = sum(p.stat().st_size for _a, p, _t in plan.entries if p is not None)
    return plan


def write_zip(plan: ExportPlan, fileobj, cancelled=lambda: False, log=None) -> None:
    """Write the export zip to a path or a write-only stream (zip64, media stored, text deflated)."""
    with zipfile.ZipFile(fileobj, "w", allowZip64=True) as zf:
        for i, (arcname, path, text) in enumerate(plan.entries, start=1):
            if cancelled():
                raise ImportCancelled()
            if path is not None:
                compress = zipfile.ZIP_STORED if path.suffix.lower() in STORED_EXT else zipfile.ZIP_DEFLATED
                zf.write(path, arcname, compress_type=compress)
            else:
                zf.writestr(arcname, text or "", compress_type=zipfile.ZIP_DEFLATED)
            if log and (i % 250 == 0 or i == len(plan.entries)):
                log(f"zipped {i}/{len(plan.entries)}")
