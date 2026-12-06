"""Turn a zip into AI Toolkit dataset folders.

AI Toolkit layout:
  <root>/<name>/             targets (scanned recursively) + <stem>.txt captions + optional default.txt
  <root>/<name>_control/     control images matched to targets by exact stem (flat)
  <root>/<name>_control_N/   one folder per control slot for multi-control models
  <root>/<name>_mask/        masks matched by stem

Edit datasets are recognised from, in order of precedence per file:
  metadata   a .jsonl/.csv/.json table with target + control (+ caption) columns
  names      pair folders (pair1/input.png, pair1/output.png), suffixes (001_control.png)
             or prefixes (control_001.png)
  folders    role directories (control/001.png, target/001.png, control_2/001.png, foo_control/001.png)
  shared     a single reference (ref.jpg, reference/face.png) used by every target; it is
             hardlinked under each target's stem because the toolkit pairs controls by stem
A file with no role whose key matches a group that has only one side fills the other side.

Captions come in two variants: plain (<stem>.txt) and edit (<stem>_edit.txt, <stem>_instruction.txt,
<stem>.edit.txt, edit_prompt columns). The chosen variant is written to <stem>.txt and the other is
kept as <stem>.<variant>.txt, selectable in the job with Caption Extension "<variant>.txt".
"""

import contextlib
import csv
import io
import json
import os
import re
import secrets
import shutil
import sqlite3
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

IMAGE_EXT = (".jpg", ".jpeg", ".png", ".webp")
VIDEO_EXT = (".mp4", ".avi", ".mov", ".webm", ".mkv", ".wmv", ".m4v", ".flv")
AUDIO_EXT = (".mp3", ".wav", ".flac", ".aac", ".ogg", ".m4a")
UNSUPPORTED_IMAGE_EXT = (".bmp", ".gif", ".tif", ".tiff", ".heic", ".heif", ".avif", ".jxl")
CAPTION_EXT = (".txt", ".caption")
METADATA_EXT = (".jsonl", ".csv", ".json")
JUNK_NAMES = {"thumbs.db", "desktop.ini"}
CHUNK = 1024 * 1024
UI_CONTROL_SLOTS = 3
MAX_SHARED_REFS = 8
CAPTION_VARIANTS = ("plain", "edit")

TARGET_WORDS = {"target", "output", "edited", "after", "result", "gt", "end"}
CONTROL_WORDS = {
    "control", "ctrl", "input", "source", "src", "original", "orig", "before",
    "reference", "ref", "cond", "condition", "conditioning", "start", "identity",
}
SHARED_REF_WORDS = {"control", "ctrl", "reference", "ref", "cond", "condition", "conditioning", "identity"}
MASK_WORDS = {"mask"}
CAPTION_WORDS = {"caption", "prompt", "text", "description"}
EDIT_CAPTION_SUFFIXES = ("edit_instruction", "edit_prompt", "edit_caption", "instruction", "edit")
EDIT_CAPTION_DIR_WORDS = ("edit_instructions", "edit_prompts", "edit_captions", "instructions",
                          "edit_instruction", "edit_prompt", "edit_caption", "instruction")
MEDIA_SUFFIXES = ("images", "image", "imgs", "img", "pics", "frames")


def _plural(words) -> set[str]:
    return set(words) | {w + "s" for w in words}


STEM_ROLES = {w: "target" for w in TARGET_WORDS}
STEM_ROLES.update({w: "control" for w in CONTROL_WORDS})
STEM_ROLES.update({w: "mask" for w in MASK_WORDS})
CAPTION_STEM_ROLES = dict(STEM_ROLES)
CAPTION_STEM_ROLES.update({w: "caption" for w in _plural(CAPTION_WORDS)})

DIR_AFFIX_ROLES = {w: "target" for w in _plural(TARGET_WORDS)}
DIR_AFFIX_ROLES.update({w: "control" for w in _plural(CONTROL_WORDS)})
DIR_AFFIX_ROLES.update({w: "mask" for w in _plural(MASK_WORDS)})
DIR_AFFIX_ROLES.update({w: "caption" for w in _plural(CAPTION_WORDS) | set(EDIT_CAPTION_DIR_WORDS)})

DIR_ROLES = dict(DIR_AFFIX_ROLES)
DIR_ROLES.update({w: "target" for w in {"images", "image", "img", "imgs", "ground_truth"}})
DIR_ROLES.update({w: "caption" for w in {"txt", "labels"}})
for _role, _words in (("target", TARGET_WORDS), ("control", CONTROL_WORDS), ("mask", MASK_WORDS)):
    for _w in _words:
        for _s in MEDIA_SUFFIXES:
            DIR_ROLES[f"{_w}_{_s}"] = _role

EDIT_DIR_RE = re.compile(r"(?:^|[ _\-.])(" + "|".join(EDIT_CAPTION_DIR_WORDS) + r")$")

META_TARGET_COLS = [
    "target", "target_image", "output", "output_image", "edited", "edited_image", "edit_image",
    "after", "after_image", "result", "result_image", "image", "file_name", "filename", "file", "path", "img",
]
META_CAPTION_COLS = {
    "plain": ["caption", "prompt", "text", "description"],
    "edit": ["edit_prompt", "edit_instruction", "instruction", "edit_caption"],
}
META_CONTROL_RE = re.compile(
    r"^(control|input|source|src|original|before|reference|ref|conditioning|cond|identity)"
    r"(?:_?(?:image|img|path|file))?s?(?:_?(\d{1,2}))?$"
)
SEPARATORS = " _-."


class ImportCancelled(Exception):
    pass


# ------------------------------------------------------------------ helpers


def datasets_root() -> Path:
    """Same resolution as the toolkit UI: DATASETS_FOLDER setting, else <toolkit>/datasets."""
    override = os.environ.get("DATASETS_ROOT", "").strip()
    if override and override.lower() not in {"none", "null", "unset", "default", "<unset>", "<optional>", "<none>"}:
        return Path(override).resolve()
    toolkit = Path(os.environ.get("AITK_DIR", "/app/ai-toolkit"))
    db = toolkit / "aitk_db.db"
    if db.exists():
        try:
            with contextlib.closing(sqlite3.connect(f"file:{db.resolve()}?mode=ro", uri=True, timeout=5)) as conn:
                row = conn.execute("SELECT value FROM Settings WHERE key = 'DATASETS_FOLDER'").fetchone()
            if row and row[0] and row[0].strip():
                return Path(row[0].strip()).resolve()
        except sqlite3.Error:
            pass
    return (toolkit / "datasets").resolve()


def sanitize_dataset_name(name: str) -> str:
    """Matches the toolkit UI's dataset create route."""
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


def sanitize_stem(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text).strip("._-") or "item"


def kind_of(ext: str) -> str | None:
    if ext in IMAGE_EXT:
        return "image"
    if ext in VIDEO_EXT:
        return "video"
    if ext in AUDIO_EXT:
        return "audio"
    if ext in CAPTION_EXT:
        return "caption"
    if ext in METADATA_EXT:
        return "metadata"
    return None


def role_of_token(token: str, table: dict[str, str]) -> tuple[str, int | None] | None:
    token = token.lower().replace("-", "_").replace(" ", "_")
    role = table.get(token)
    if role:
        return role, None
    match = re.fullmatch(r"(.+?)_?(\d{1,2})", token)
    if match:
        role = table.get(match.group(1))
        if role == "control":
            return role, int(match.group(2))
    return None


def parse_stem(stem: str, table: dict[str, str]) -> tuple[str, int | None, str | None] | None:
    """(role, control index, base) from a stem; base is None when the stem is the role word itself."""
    exact = role_of_token(stem, table)
    if exact:
        return exact[0], exact[1], None
    segments = re.split(f"([{re.escape(SEPARATORS)}])", stem)
    # segments alternate word, sep, word, ...; try one- and two-word role tokens at the end, then the start
    for words in (1, 2):
        span = words * 2 - 1
        if len(segments) <= span:
            continue
        found = role_of_token("".join(segments[-span:]), table)
        base = "".join(segments[: -span - 1])
        if found and base:
            return found[0], found[1], base
    for words in (1, 2):
        span = words * 2 - 1
        if len(segments) <= span:
            continue
        found = role_of_token("".join(segments[:span]), table)
        base = "".join(segments[span + 1:])
        if found and base:
            return found[0], found[1], base
    return None


def dir_role(directory: str) -> tuple[str, int | None, str | None] | None:
    """(role, index, base) for a directory; base is the non-role part of names like foo_control."""
    exact = role_of_token(directory, DIR_ROLES)
    if exact:
        return exact[0], exact[1], None
    parsed = parse_stem(directory, DIR_AFFIX_ROLES)
    if parsed and parsed[2]:
        return parsed
    return None


def split_caption_variant(stem: str) -> tuple[str, str | None]:
    """('001', 'edit') for 001_edit / 001.edit / 001_instruction; ('', 'edit') for a bare edit.txt."""
    low = stem.lower()
    for variant, suffixes in (("edit", EDIT_CAPTION_SUFFIXES), ("plain", ("plain",))):
        for suffix in suffixes:
            if low == suffix:
                return "", variant
            if len(low) > len(suffix) + 1 and low.endswith(suffix) and low[-len(suffix) - 1] in SEPARATORS:
                return stem[: -len(suffix) - 1], variant
    return stem, None


@dataclass
class Entry:
    member: str
    kind: str
    dirs: list[str]
    stem: str
    ext: str
    size: int
    crc: int

    def location(self) -> tuple[list[str], tuple[str, int | None] | None, bool]:
        """(key dirs, nearest directory role, inside an edit-caption directory)."""
        key_dirs: list[str] = []
        nearest = None
        edit_dir = False
        for directory in self.dirs:
            found = dir_role(directory)
            if found:
                nearest = (found[0], found[1])
                if found[2]:
                    key_dirs.append(found[2])
            else:
                key_dirs.append(directory)
            if EDIT_DIR_RE.search(directory.lower()):
                edit_dir = True
        return key_dirs, nearest, edit_dir


@dataclass
class Caption:
    rank: int
    member: str | None = None
    text: str | None = None


@dataclass
class Group:
    key: str
    target: Entry | None = None
    controls: dict[int, Entry] = field(default_factory=dict)  # -1 = unnumbered control
    mask: Entry | None = None
    unassigned: list[Entry] = field(default_factory=list)
    captions: dict[str, Caption] = field(default_factory=dict)
    how: set[str] = field(default_factory=set)


@dataclass
class Plan:
    source: Path
    name: str
    mode: str
    layout: str
    folders: dict[str, list[tuple[str, str | None, str | None]]]  # folder -> [(dest name, member, text)]
    samples: list[dict]
    notes: list[str]
    errors: list[str]
    total_bytes: int
    control_folders: list[str]
    mask_folder: str | None
    shared_refs: list[str] = field(default_factory=list)
    caption_variant: str | None = None
    alt_caption_variant: str | None = None

    @property
    def file_count(self) -> int:
        return sum(len(v) for v in self.folders.values())


# ------------------------------------------------------------------ captions


@dataclass
class CaptionChoice:
    preferred: str
    strict: bool
    used: dict[str, int] = field(default_factory=dict)
    fallback: int = 0
    missing: int = 0
    alt: dict[str, int] = field(default_factory=dict)


def caption_choice(pref: str, mode: str, present: set[str]) -> CaptionChoice:
    if pref in CAPTION_VARIANTS:
        return CaptionChoice(pref, True)
    if mode == "edit" and "edit" in present:
        return CaptionChoice("edit", False)
    return CaptionChoice("plain" if "plain" in present or not present else "edit", False)


def emit_captions(out: list, stem: str, group: Group, choice: CaptionChoice) -> str:
    """Append caption files for one item; returns a short description of the caption source."""
    primary_variant = choice.preferred if choice.preferred in group.captions else None
    if primary_variant is None and not choice.strict and group.captions:
        primary_variant = next(v for v in CAPTION_VARIANTS if v in group.captions)
        choice.fallback += 1
    if primary_variant is None:
        choice.missing += 1
    described = ""
    for variant in CAPTION_VARIANTS:
        caption = group.captions.get(variant)
        if caption is None:
            continue
        dest = f"{stem}.txt" if variant == primary_variant else f"{stem}.{variant}.txt"
        out.append((dest, caption.member, caption.text))
        if variant == primary_variant:
            choice.used[variant] = choice.used.get(variant, 0) + 1
            described = f"{variant}: {caption.member or 'metadata'}"
        else:
            choice.alt[variant] = choice.alt.get(variant, 0) + 1
    return described


def caption_notes(choice: CaptionChoice, items: int, notes: list[str]) -> tuple[str | None, str | None]:
    if choice.used:
        notes.append(
            f"Captions: {', '.join(f'{n} {v}' for v, n in sorted(choice.used.items()))} written as <stem>.txt"
            f" ({'requested' if choice.strict else 'auto-selected'}: {choice.preferred})."
        )
    if choice.fallback:
        notes.append(f"{choice.fallback} item(s) had no {choice.preferred} caption and used the other variant.")
    if choice.missing and choice.strict:
        notes.append(f"{choice.missing} item(s) have no {choice.preferred} caption, so no <stem>.txt.")
    elif choice.missing:
        notes.append(f"{choice.missing} of {items} item(s) have no caption.")
    alt_variant = None
    for variant, count in sorted(choice.alt.items()):
        alt_variant = variant
        notes.append(
            f"{count} {variant} caption(s) kept as <stem>.{variant}.txt; set Caption Extension to '{variant}.txt' in the job to train on them."
        )
    primary = max(choice.used, key=choice.used.get) if choice.used else None
    return primary, alt_variant


# ------------------------------------------------------------------ metadata


def _read_records(zf: zipfile.ZipFile, entry: Entry) -> list[dict]:
    raw = zf.read(entry.member).decode("utf-8-sig", errors="replace")
    records: list = []
    if entry.ext == ".jsonl":
        for line in raw.splitlines():
            line = line.strip()
            if line:
                try:
                    records.append(json.loads(line))
                except json.JSONDecodeError:
                    return []
    elif entry.ext == ".json":
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return []
        if isinstance(data, dict):
            data = next((v for k, v in data.items() if k in ("data", "rows", "items", "records") and isinstance(v, list)), [])
        records = data if isinstance(data, list) else []
    else:
        records = list(csv.DictReader(io.StringIO(raw)))
    return [{str(k).strip().lower(): v for k, v in r.items()} for r in records if isinstance(r, dict)]


def _meta_value(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, dict):
        value = value.get("path") or value.get("file_name") or value.get("filename")
    if isinstance(value, list):
        out = []
        for item in value:
            out += _meta_value(item)
        return out
    text = str(value).strip()
    return [text] if text else []


class MemberIndex:
    def __init__(self, entries: list[Entry]):
        self.by_path = {e.member: e for e in entries}
        self.by_name: dict[str, list[Entry]] = {}
        for e in entries:
            self.by_name.setdefault(PurePosixPath(e.member).name, []).append(e)

    def resolve(self, value: str, base_dir: str) -> Entry | None:
        value = value.replace("\\", "/")
        while value.startswith("./"):
            value = value[2:]
        value = value.lstrip("/")
        for candidate in (f"{base_dir}/{value}" if base_dir else value, value):
            normalized = os.path.normpath(candidate).replace("\\", "/")
            if normalized in self.by_path:
                return self.by_path[normalized]
        matches = self.by_name.get(PurePosixPath(value).name, [])
        return matches[0] if len(matches) == 1 else None


@dataclass
class MetaRow:
    target: Entry
    controls: list[tuple[int, Entry]]
    captions: dict[str, str]


def load_metadata(zf: zipfile.ZipFile, meta_entries: list[Entry], index: MemberIndex, notes: list[str]) -> tuple[str, list[MetaRow]] | None:
    best: tuple[str, list[MetaRow]] | None = None
    for entry in meta_entries:
        records = _read_records(zf, entry)
        if not records:
            continue
        columns = set().union(*(r.keys() for r in records))
        target_col = next((c for c in META_TARGET_COLS if c in columns), None)
        if not target_col:
            continue
        caption_cols = {v: next((c for c in cols if c in columns), None) for v, cols in META_CAPTION_COLS.items()}
        control_cols = []
        for col in columns:
            match = META_CONTROL_RE.match(col)
            if match and col != target_col:
                control_cols.append((int(match.group(2)) if match.group(2) else -1, col))
        control_cols.sort()
        base_dir = "/".join(entry.dirs)
        rows: list[MetaRow] = []
        unresolved = 0
        resolved_by_col: dict[str, int] = {col: 0 for _slot, col in control_cols}
        missing_by_col: dict[str, int] = {col: 0 for _slot, col in control_cols}
        for record in records:
            targets = _meta_value(record.get(target_col))
            target = index.resolve(targets[0], base_dir) if targets else None
            if target is None:
                unresolved += 1
                continue
            controls: list[tuple[int, Entry]] = []
            for slot, col in control_cols:
                values = _meta_value(record.get(col))
                for offset, value in enumerate(values):
                    found = index.resolve(value, base_dir)
                    if found is None:
                        missing_by_col[col] += 1
                        continue
                    resolved_by_col[col] += 1
                    controls.append((slot if len(values) == 1 else slot * 100 + offset, found))
            captions = {}
            for variant, col in caption_cols.items():
                values = _meta_value(record.get(col)) if col else []
                if values:
                    captions[variant] = values[0]
            rows.append(MetaRow(target, controls, captions))
        if unresolved:
            notes.append(f"{entry.member}: {unresolved} row(s) whose '{target_col}' file is not in the zip skipped (embedded image bytes are not supported).")
        for col in sorted(resolved_by_col):
            if resolved_by_col[col] == 0 and missing_by_col[col]:
                notes.append(f"{entry.member}: column '{col}' names no file in the zip, so it is not used as a control.")
            elif missing_by_col[col]:
                notes.append(f"{entry.member}: {missing_by_col[col]} '{col}' file(s) not in the zip.")
        if rows and (best is None or len(rows) > len(best[1])):
            best = (entry.member, rows)
    return best


# ------------------------------------------------------------------ analysis


def _summarize_list(label: str, items: list[str]) -> str:
    return f"{len(items)} {label} (e.g. {', '.join(items[:3])})"


def _list_entries(zf: zipfile.ZipFile) -> tuple[list[Entry], dict[str, list[str]]]:
    entries: list[Entry] = []
    ignored: dict[str, list[str]] = {}
    for info in zf.infolist():
        if info.is_dir():
            continue
        path = PurePosixPath(info.filename.replace("\\", "/"))
        parts = [p for p in path.parts if p not in ("", ".")]
        if not parts or ".." in parts:
            continue
        if any(p.startswith(".") or p == "__MACOSX" or p == "_controls" for p in parts) or parts[-1].lower() in JUNK_NAMES:
            continue
        name = parts[-1]
        stem, ext = os.path.splitext(name)
        ext = ext.lower()
        kind = kind_of(ext)
        if kind is None:
            label = "unsupported image format" if ext in UNSUPPORTED_IMAGE_EXT else (ext or "no extension")
            ignored.setdefault(label, []).append(info.filename)
            continue
        entries.append(Entry(info.filename, kind, parts[:-1], stem, ext, info.file_size, info.CRC))
    return entries, ignored


def _dedupe_media(media: list[Entry], captions: list[Entry], notes: list[str]) -> list[Entry]:
    """Drop repeated copies of the same file (same name and content), e.g. hardlinked category views."""
    captioned = {("/".join(c.dirs), split_caption_variant(c.stem)[0]) for c in captions}
    by_identity: dict[tuple, list[Entry]] = {}
    for entry in media:
        by_identity.setdefault((entry.stem.lower() + entry.ext, entry.crc, entry.size), []).append(entry)
    kept, dropped = [], []
    for copies in by_identity.values():
        copies.sort(key=lambda e: (("/".join(e.dirs), e.stem) not in captioned, len(e.dirs), e.member))
        kept.append(copies[0])
        dropped += [c.member for c in copies[1:]]
    if dropped:
        notes.append(_summarize_list("duplicate cop(ies) of files with the same name and content skipped", sorted(dropped)))
    keep = {e.member for e in kept}
    return [e for e in media if e.member in keep]


def _caption_key(entry: Entry, explicit_plain: set[tuple[str, str]]) -> tuple[str, str, int, str]:
    """(key, variant, rank, last key part); lower rank wins. Target-side captions beat control-side ones.

    A bare <stem>.txt next to <stem>.plain.txt is the edit variant (the importer's own output layout).
    """
    key_dirs, nearest, edit_dir = entry.location()
    base_stem, variant = split_caption_variant(entry.stem)
    if variant is None and ("/".join(entry.dirs), entry.stem) in explicit_plain:
        variant = "edit"
    variant = variant or ("edit" if edit_dir else "plain")
    rank_by_role = {"target": 0, "caption": 1, None: 2, "mask": 3, "control": 4}
    if base_stem == "":
        role, parts = "caption", key_dirs
        last = key_dirs[-1] if key_dirs else ""
    else:
        parsed = parse_stem(base_stem, CAPTION_STEM_ROLES)
        if parsed:
            role, _idx, base = parsed
            parts = key_dirs + ([base] if base else [])
            last = base if base else (key_dirs[-1] if key_dirs else "")
        else:
            role = nearest[0] if nearest else None
            parts = key_dirs + [base_stem]
            last = base_stem
    return "/".join(parts), variant, rank_by_role.get(role, 2), last


def _match_captions(groups: dict[str, Group], captions: list[Entry], notes: list[str]):
    by_last: dict[str, list[Group]] = {}
    for key, group in groups.items():
        by_last.setdefault(key.rsplit("/", 1)[-1], []).append(group)
    unmatched, dupes = [], []
    explicit_plain = set()
    for entry in captions:
        base, variant = split_caption_variant(entry.stem)
        if variant == "plain" and base:
            explicit_plain.add(("/".join(entry.dirs), base))
    for entry in captions:
        key, variant, rank, last = _caption_key(entry, explicit_plain)
        group = groups.get(key)
        if group is None:
            candidates = by_last.get(last, [])
            group = candidates[0] if len(candidates) == 1 else None
        if group is None:
            unmatched.append(entry.member)
            continue
        current = group.captions.get(variant)
        if current is None or rank < current.rank:
            group.captions[variant] = Caption(rank, member=entry.member)
        elif rank == current.rank:
            dupes.append(entry.member)
    if unmatched:
        notes.append(_summarize_list("caption file(s) matched no image, skipped", unmatched))
    if dupes:
        notes.append(_summarize_list("extra caption file(s) for already-captioned items ignored", dupes))


def _edit_groups(media: list[Entry], notes: list[str]) -> dict[str, Group]:
    groups: dict[str, Group] = {}
    for entry in media:
        key_dirs, nearest, _ = entry.location()
        parsed = parse_stem(entry.stem, STEM_ROLES)
        if parsed:
            role, idx, base = parsed
            if role == "control" and idx is None and nearest and nearest[0] == "control":
                idx = nearest[1]
            parts = key_dirs + ([base] if base else [])
            how = "pair folders" if base is None else "file names"
        elif nearest and nearest[0] in ("target", "control", "mask"):
            role, idx = nearest
            parts = key_dirs + [entry.stem]
            how = "role folders"
        else:
            role, idx, how = None, None, None
            parts = key_dirs + [entry.stem]
        key = "/".join(parts)
        group = groups.setdefault(key, Group(key))
        if how:
            group.how.add(how)
        _place(group, entry, role, idx, notes)
    return groups


def _place(group: Group, entry: Entry, role: str | None, idx: int | None, notes: list[str]):
    label = group.key or "(root)"
    if role == "target":
        if group.target is None:
            group.target = entry
        else:
            notes.append(f"duplicate target for '{label}': {entry.member} ignored")
    elif role == "control":
        slot = -1 if idx is None else idx
        if slot not in group.controls:
            group.controls[slot] = entry
        else:
            notes.append(f"duplicate control for '{label}': {entry.member} ignored")
    elif role == "mask":
        if group.mask is None:
            group.mask = entry
        else:
            notes.append(f"duplicate mask for '{label}': {entry.member} ignored")
    else:
        group.unassigned.append(entry)


def _resolve_unassigned(groups: dict[str, Group]):
    for group in groups.values():
        if not group.unassigned:
            continue
        if group.target is None and (group.controls or group.mask):
            group.target = group.unassigned.pop(0)
            group.how.add("unlabelled file paired by name")
        elif group.target is not None and not group.controls and len(group.unassigned) == 1:
            group.controls[-1] = group.unassigned.pop(0)
            group.how.add("unlabelled file paired by name")


def _is_shared_ref_candidate(entry: Entry) -> bool:
    if entry.kind not in ("image", "video"):
        return False
    _key_dirs, nearest, _ = entry.location()
    if nearest and nearest[0] == "control":
        return True
    tokens = [re.sub(r"\d+$", "", t) for t in re.split(f"[{re.escape(SEPARATORS)}]", entry.stem.lower())]
    return any(t in SHARED_REF_WORDS for t in tokens)


def _shared_references(groups: dict[str, Group]) -> list[Entry] | None:
    """Reference files that belong to no target, in a dataset with no per-item pairs."""
    if any(g.target is not None and g.controls for g in groups.values()):
        return None
    candidates = [g for g in groups.values() if not g.controls and (g.target is not None or g.unassigned)]
    orphans = [g for g in groups.values() if g.target is None and g.controls and not g.unassigned and g.mask is None]
    refs = [(slot, e) for g in orphans for slot, e in g.controls.items()]
    if not candidates or not refs or len(refs) > MAX_SHARED_REFS:
        return None
    if not all(_is_shared_ref_candidate(e) for _slot, e in refs):
        return None
    refs.sort(key=lambda se: (se[0] if se[0] >= 0 else 0, se[1].member))
    return [e for _slot, e in refs]


def _apply_shared_references(groups: dict[str, Group], refs: list[Entry]) -> dict[str, Group]:
    ref_members = {r.member for r in refs}
    shared: dict[str, Group] = {}
    for key, g in groups.items():
        if any(e.member in ref_members for e in g.controls.values()):
            continue
        if g.target is None:
            if not g.unassigned:
                continue
            g.target = g.unassigned.pop(0)
        g.controls = {i: ref for i, ref in enumerate(refs, start=1)}
        g.how.add("shared reference")
        shared[key] = g
    return shared


def _assign_stems(keys: list[str], taken: set[str]) -> dict[str, str]:
    parts_by_key = {k: [sanitize_stem(p) for p in k.split("/") if p] or ["item"] for k in keys}
    last_counts: dict[str, int] = {}
    for parts in parts_by_key.values():
        last_counts[parts[-1].lower()] = last_counts.get(parts[-1].lower(), 0) + 1
    used = {t.lower() for t in taken}
    out = {}
    for key in keys:
        parts = parts_by_key[key]
        base = parts[-1] if last_counts[parts[-1].lower()] == 1 else "_".join(parts)
        stem, n = base, 2
        while stem.lower() in used:
            stem = f"{base}_{n}"
            n += 1
        used.add(stem.lower())
        out[key] = stem
    return out


def _existing_stems(folder: Path) -> set[str]:
    stems = set()
    if folder.is_dir():
        for _root, _dirs, files in os.walk(folder):
            stems.update(f.split(".", 1)[0] for f in files)
    return stems


def analyze(
    zip_path: Path,
    name: str,
    mode: str = "auto",
    swap: bool = False,
    keep_unpaired: bool = False,
    merge: bool = False,
    captions: str = "auto",
    root: Path | None = None,
) -> Plan:
    root = root or datasets_root()
    notes: list[str] = []
    errors: list[str] = []
    name = sanitize_dataset_name(name)
    if mode not in ("auto", "standard", "edit"):
        raise ValueError(f"unknown mode {mode!r}")
    if captions not in ("auto",) + CAPTION_VARIANTS:
        raise ValueError(f"unknown caption variant {captions!r}")

    empty = Plan(zip_path, name, mode, "-", {}, [], notes, errors, 0, [], None)
    if not name:
        errors.append("Dataset name is empty after sanitizing (letters, digits and _ only).")
    try:
        zf = zipfile.ZipFile(zip_path)
    except (zipfile.BadZipFile, OSError) as exc:
        errors.append(f"Cannot open zip: {exc}")
        return empty

    with zf:
        entries, ignored = _list_entries(zf)
        for label, members in sorted(ignored.items()):
            if label == "unsupported image format":
                notes.append(_summarize_list("file(s) in a format ai-toolkit cannot load (convert to png/jpg/webp)", members))
            else:
                notes.append(_summarize_list(f"'{label}' file(s) ignored", members))
        caption_entries = [e for e in entries if e.kind == "caption"]
        media = _dedupe_media([e for e in entries if e.kind in ("image", "video", "audio")], caption_entries, notes)
        metas = [e for e in entries if e.kind == "metadata"]
        sizes = {e.member: e.size for e in entries}
        if not media:
            errors.append("No images, videos or audio found in the zip.")
            return empty

        index = MemberIndex(media)
        meta = load_metadata(zf, metas, index, notes) if metas else None
        meta_has_controls = bool(meta and any(r.controls for r in meta[1]))

        defaults: dict[str, list[Entry]] = {}
        rest = []
        plain_default_dirs = {"/".join(c.dirs) for c in caption_entries if split_caption_variant(c.stem) == ("default", "plain")}
        for c in caption_entries:
            base, variant = split_caption_variant(c.stem)
            _kd, nearest, edit_dir = c.location()
            if base.lower() == "default" and not (nearest and nearest[0] == "control"):
                if variant is None and "/".join(c.dirs) in plain_default_dirs:
                    variant = "edit"
                defaults.setdefault(variant or ("edit" if edit_dir else "plain"), []).append(c)
            else:
                rest.append(c)
        caption_entries = rest
        default_captions = {v: sorted(cs, key=lambda c: len(c.dirs))[0] for v, cs in defaults.items()}

        shared_refs: list[Entry] = []
        if meta_has_controls and mode != "standard":
            groups: dict[str, Group] = {}
            referenced = set()
            for row in meta[1]:
                key_dirs, _, _ = row.target.location()
                key = "/".join(key_dirs + [row.target.stem])
                group = groups.setdefault(key, Group(key))
                group.how.add(f"metadata ({meta[0]})")
                _place(group, row.target, "target", None, notes)
                referenced.add(row.target.member)
                for slot, entry in row.controls:
                    _place(group, entry, "control", slot, notes)
                    referenced.add(entry.member)
                for variant, text in row.captions.items():
                    group.captions[variant] = Caption(-1, text=text)
            stray = [e.member for e in media if e.member not in referenced]
            if stray:
                notes.append(_summarize_list("media file(s) not referenced by the metadata, skipped", stray))
            resolved_mode = "edit"
        else:
            probe = _edit_groups(media, [])
            _resolve_unassigned(probe)
            detected_pairs = any(g.controls and g.target is not None for g in probe.values())
            detected_refs = _shared_references(probe) or []
            resolved_mode = mode if mode != "auto" else ("edit" if detected_pairs or detected_refs else "standard")
            if resolved_mode == "edit":
                groups = _edit_groups(media, notes)
                _resolve_unassigned(groups)
                shared_refs = _shared_references(groups) or []
                if shared_refs:
                    groups = _apply_shared_references(groups, shared_refs)
            else:
                groups = {}
                if detected_refs:
                    ref_members = {r.member for r in detected_refs}
                    media = [e for e in media if e.member not in ref_members]
                    notes.append(_summarize_list("shared reference file(s) left out of the standard dataset", sorted(ref_members)))

        if resolved_mode == "edit":
            plan = _plan_edit(zip_path, name, groups, caption_entries, swap, keep_unpaired, merge, captions, root, notes, errors, media, shared_refs)
        else:
            if swap:
                errors.append("Swap only applies to edit datasets.")
            meta_captions = {row.target.member: row.captions for row in meta[1]} if meta else {}
            plan = _plan_standard(zip_path, name, media, caption_entries, meta_captions, merge, captions, root, notes, errors)
        plan.mode = resolved_mode

        if default_captions:
            folder = plan.folders.setdefault(name, [])
            primary = plan.caption_variant or caption_choice(captions, resolved_mode, set(default_captions)).preferred
            for variant, entry in sorted(default_captions.items()):
                dest = "default.txt" if variant == primary else f"default.{variant}.txt"
                if merge and (root / name / dest).exists():
                    notes.append(f"{dest} already exists in the dataset and was kept.")
                    continue
                folder.append((dest, entry.member, None))
                notes.append(f"{entry.member} used as {dest} (folder default caption).")

        members = {m for entries_ in plan.folders.values() for _d, m, _t in entries_ if m}
        texts = sum(len((t or "").encode()) for entries_ in plan.folders.values() for _d, m, t in entries_ if not m)
        plan.total_bytes = sum(sizes.get(m, 0) for m in members) + texts

    for folder in plan.folders:
        dest = root / folder
        if dest.exists() and not dest.is_dir():
            errors.append(f"{dest} exists and is not a folder.")
        elif dest.is_dir() and any(dest.iterdir()) and not merge:
            errors.append(f"Dataset folder '{folder}' already exists and is not empty. Choose another name or enable merge.")
    try:
        root.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(root).free
        if plan.total_bytes > free:
            errors.append(f"Not enough space: need {plan.total_bytes} bytes, {free} free in {root}.")
    except OSError as exc:
        errors.append(f"Datasets folder {root} is not usable: {exc}")
    return plan


def _plan_standard(zip_path, name, media, caption_entries, meta_captions, merge, captions, root, notes, errors) -> Plan:
    keyed: list[tuple[str, Entry]] = []
    groups: dict[str, Group] = {}
    for entry in sorted(media, key=lambda e: e.member):
        key_dirs, _, _ = entry.location()
        key = "/".join(key_dirs + [entry.stem])
        keyed.append((key, entry))
        group = groups.setdefault(key, Group(key))
        for variant, text in meta_captions.get(entry.member, {}).items():
            group.captions[variant] = Caption(-1, text=text)
    _match_captions(groups, caption_entries, notes)
    present = {v for g in groups.values() for v in g.captions}
    choice = caption_choice(captions, "standard", present)

    taken = _existing_stems(root / name) if merge else set()
    unique_keys = []
    seen_counts: dict[str, int] = {}
    for key, _entry in keyed:
        seen_counts[key] = seen_counts.get(key, 0) + 1
        unique_keys.append(key if seen_counts[key] == 1 else f"{key}_{seen_counts[key]}")
    stems = _assign_stems(unique_keys, taken)

    folder: list[tuple[str, str | None, str | None]] = []
    samples = []
    kinds: dict[str, int] = {}
    captioned_keys = set()
    for (key, entry), unique_key in zip(keyed, unique_keys):
        stem = stems[unique_key]
        folder.append((stem + entry.ext, entry.member, None))
        kinds[entry.kind] = kinds.get(entry.kind, 0) + 1
        described = ""
        if key not in captioned_keys:
            captioned_keys.add(key)
            described = emit_captions(folder, stem, groups[key], choice)
        else:
            choice.missing += 1
        if len(samples) < 12:
            samples.append({"stem": stem, "target": entry.member, "controls": [], "caption": described})

    notes.insert(0, f"{len(keyed)} media file(s) ({', '.join(f'{v} {k}' for k, v in sorted(kinds.items()))}).")
    primary, alt = caption_notes(choice, len(keyed), notes)
    plan = Plan(zip_path, name, "standard", "flat media + captions", {name: folder}, samples, notes, errors, 0, [], None)
    plan.caption_variant, plan.alt_caption_variant = primary or choice.preferred, alt
    return plan


def _plan_edit(zip_path, name, groups, caption_entries, swap, keep_unpaired, merge, captions, root, notes, errors, media, shared_refs) -> Plan:
    _match_captions(groups, caption_entries, notes)

    # An unnumbered control takes the lowest slot number its group leaves free.
    numbered = sorted({s for g in groups.values() for s in g.controls if s != -1})
    if numbered:
        start = min(numbered[0], 1)
        for g in groups.values():
            if -1 in g.controls:
                entry = g.controls.pop(-1)
                slot = start
                while slot in g.controls:
                    slot += 1
                g.controls[slot] = entry

    slots = sorted({s for g in groups.values() for s in g.controls})
    slot_map = {s: i + 1 for i, s in enumerate(slots)}
    multi = len(slots) > 1
    control_folders = [f"{name}_control_{i}" for i in range(1, len(slots) + 1)] if multi else ([f"{name}_control"] if slots else [])
    has_masks = any(g.mask for g in groups.values())
    mask_folder = f"{name}_mask" if has_masks else None

    if swap:
        if shared_refs:
            errors.append("Swap is not possible with a shared reference.")
        elif multi:
            errors.append("Swap is only possible with a single control per item.")
        else:
            for g in groups.values():
                if g.target is not None and g.controls:
                    slot = next(iter(g.controls))
                    g.target, g.controls[slot] = g.controls[slot], g.target

    paired, unpaired, orphans, partial, leftovers = [], [], [], [], []
    for key in sorted(groups):
        g = groups[key]
        leftovers += [e.member for e in g.unassigned]
        if g.target is None:
            orphans += [e.member for e in g.controls.values()] + ([g.mask.member] if g.mask else [])
            continue
        if g.controls:
            paired.append(g)
            if multi and len(g.controls) < len(slots):
                partial.append(g.target.member)
        else:
            unpaired.append(g)

    selected = paired + (unpaired if keep_unpaired else [])
    if not paired:
        errors.append("No target/control pairs found. Check the layout below, or import as a standard dataset.")
    present = {v for g in selected for v in g.captions}
    choice = caption_choice(captions, "edit", present)

    taken: set[str] = set()
    if merge:
        for folder in [name] + control_folders + ([mask_folder] if mask_folder else []):
            taken |= _existing_stems(root / folder)
    stems = _assign_stems([g.key for g in selected], taken)

    folders: dict[str, list[tuple[str, str | None, str | None]]] = {name: []}
    for folder in control_folders:
        folders[folder] = []
    if mask_folder:
        folders[mask_folder] = []

    video_controls = 0
    samples = []
    for g in selected:
        stem = stems[g.key]
        folders[name].append((stem + g.target.ext, g.target.member, None))
        control_members = []
        for slot, entry in sorted(g.controls.items()):
            folder = control_folders[slot_map[slot] - 1]
            folders[folder].append((stem + entry.ext, entry.member, None))
            control_members.append(entry.member)
            if entry.kind == "video":
                video_controls += 1
        if g.mask is not None and mask_folder:
            folders[mask_folder].append((stem + g.mask.ext, g.mask.member, None))
        described = emit_captions(folders[name], stem, g, choice)
        if len(samples) < 12:
            samples.append({"stem": stem, "target": g.target.member, "controls": control_members, "caption": described})

    how = sorted({h for g in paired for h in g.how})
    layout = ", ".join(how) if how else "-"
    if shared_refs:
        notes.insert(0, (
            f"{len(paired)} target(s) sharing {len(shared_refs)} reference(s) ({', '.join(r.member for r in shared_refs)}); "
            f"each reference is hardlinked as <stem>{shared_refs[0].ext} in the control folder"
            f"{'s' if multi else ''} so ai-toolkit can pair it with every target."
        ))
    else:
        notes.insert(0, f"{len(paired)} target/control pair(s); {len(slots)} control slot(s){' + masks' if mask_folder else ''}.")
    if unpaired:
        verb = "kept as target-only items" if keep_unpaired else "skipped (enable 'keep unpaired' to include them)"
        notes.append(_summarize_list(f"target(s) without a control {verb}", [g.target.member for g in unpaired]))
    if orphans:
        notes.append(_summarize_list("control/mask file(s) without a target skipped", orphans))
    if leftovers:
        notes.append(_summarize_list("unlabelled file(s) that could not be paired skipped", leftovers))
    if partial:
        notes.append(_summarize_list("target(s) missing some control slots (trained with the controls they have)", partial))
    if len(slots) > UI_CONTROL_SLOTS:
        notes.append(f"{len(slots)} control slots: the job UI offers {UI_CONTROL_SLOTS}; extra slots need control_path set as a list in the YAML.")
    if video_controls:
        notes.append(f"{video_controls} control video(s): only used by models that support video controls.")
    audio = [e.member for e in media if e.kind == "audio"]
    if audio:
        notes.append(_summarize_list("audio file(s) ignored in an edit dataset", audio))
    primary, alt = caption_notes(choice, len(selected), notes)

    plan = Plan(zip_path, name, "edit", layout, folders, samples, notes, errors, 0, control_folders, mask_folder)
    plan.shared_refs = [r.member for r in shared_refs]
    plan.caption_variant, plan.alt_caption_variant = primary or choice.preferred, alt
    return plan


# ------------------------------------------------------------------ execution


def _link_or_copy(src: Path, dest: Path):
    try:
        os.link(src, dest)
    except OSError:
        shutil.copyfile(src, dest)


def execute(plan: Plan, root: Path, log, cancelled) -> None:
    """Extract into a staging folder inside the datasets root, then move into place.

    A zip member used more than once (a shared reference) is extracted once and hardlinked.
    """
    if plan.errors:
        raise ValueError("plan has errors")
    staging = root / f".import-{secrets.token_hex(4)}"
    total = plan.file_count
    done = 0
    extracted: dict[str, Path] = {}
    try:
        with zipfile.ZipFile(plan.source) as zf:
            for folder, entries in plan.folders.items():
                out_dir = staging / folder
                out_dir.mkdir(parents=True, exist_ok=True)
                for dest_name, member, text in entries:
                    if cancelled():
                        raise ImportCancelled()
                    dest = out_dir / dest_name
                    if member is not None and member in extracted:
                        _link_or_copy(extracted[member], dest)
                    elif member is not None:
                        with zf.open(member) as src, open(dest, "wb") as out:
                            shutil.copyfileobj(src, out, CHUNK)
                        extracted[member] = dest
                    else:
                        dest.write_text(text or "", encoding="utf-8")
                    done += 1
                    if done % 250 == 0 or done == total:
                        log(f"extracted {done}/{total}")
        for folder in plan.folders:
            src_dir, final = staging / folder, root / folder
            if not final.exists():
                src_dir.rename(final)
                log(f"created {final}")
                continue
            moved = skipped = 0
            for item in src_dir.iterdir():
                target = final / item.name
                if target.exists():
                    skipped += 1
                    continue
                item.rename(target)
                moved += 1
            log(f"merged {moved} file(s) into {final}" + (f", {skipped} existing name(s) kept" if skipped else ""))
    finally:
        shutil.rmtree(staging, ignore_errors=True)
