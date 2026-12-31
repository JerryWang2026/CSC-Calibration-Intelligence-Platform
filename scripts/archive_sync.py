"""Keep the SharePoint archive (OneDrive 'TM-GSGC Records Management - <year>') identical to the onsite server folder.

The server folder is the source of truth. A file missing on SharePoint is copied; a file whose size differs, or whose
content differs (same size, different time -> SHA-256), is overwritten (SharePoint keeps the old one in its version
history). Files that exist only on SharePoint are reported, never deleted. Every copy is appended to
.local/logs/archive_sync.log so it can be traced later.
"""
import hashlib
import os
import re
import shutil
from datetime import datetime
from pathlib import Path

import collectlib as L

JUNK = {".ds_store", "thumbs.db", "desktop.ini"}
AUDIT = L.ROOT / ".local" / "logs" / "archive_sync.log"


def year_roots(onedrive: Path, pattern: str) -> dict[str, Path]:
    """'2026' -> '...\\12 TM-GSGC Records Management - 2026'"""
    out = {}
    for p in onedrive.glob(pattern):
        m = re.search(r"- (\d{4})$", p.name)
        if p.is_dir() and m:
            out[m.group(1)] = p
    return out


def target_for(folder: Path, roots: dict[str, Path]) -> Path | None:
    """The archive keeps the server folder name under the year it starts with ('202612+SAE ...' -> 2026)."""
    m = re.match(r"\s*(\d{4})\d{2}", folder.name)
    root = roots.get(m.group(1)) if m else None
    return root / folder.name if root else None


def listing(d: Path) -> dict[str, os.stat_result]:
    out = {}
    if not d.is_dir():
        return out
    for dp, _, fs in os.walk(d):
        for f in fs:
            if f.startswith("~$") or f.lower() in JUNK:
                continue
            p = Path(dp) / f
            try:
                out[str(p.relative_to(d))] = p.stat()
            except OSError:
                pass
    return out


def sha(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


OOXML = (".docx", ".docm", ".xlsx", ".xlsm", ".pptx", ".pptm")
# SharePoint rewrites these parts of Office files on upload (columns, content type, recycle bin); they are not content
SP_PARTS = re.compile(r"^(customXml/|docProps/|\[trash\]/|_rels/\.rels$)")


def same_content(a: Path, b: Path) -> bool:
    if a.suffix.lower() in OOXML:
        import zipfile
        try:
            with zipfile.ZipFile(a) as za, zipfile.ZipFile(b) as zb:
                na = {n for n in za.namelist() if not SP_PARTS.match(n)}
                nb = {n for n in zb.namelist() if not SP_PARTS.match(n)}
                return na == nb and all(za.read(n) == zb.read(n) for n in na)
        except (zipfile.BadZipFile, OSError):
            pass
    return sha(a) == sha(b)


def plan(src: Path, dst: Path) -> dict:
    """{'copy': [(rel, 'new'|'changed')], 'extra': [rel on SharePoint only]}
    Same modification time = unchanged (SharePoint keeps it, but its metadata changes the size of Office files);
    otherwise the content decides."""
    a, b = listing(src), listing(dst)
    lower_b = {k.lower(): k for k in b}
    copy = []
    for rel, st in sorted(a.items()):
        brel = rel if rel in b else lower_b.get(rel.lower())
        if brel is None:
            copy.append((rel, "new"))
        elif abs(b[brel].st_mtime - st.st_mtime) > 2:
            try:
                if not same_content(src / rel, dst / brel):
                    copy.append((rel, "changed"))
            except OSError:
                copy.append((rel, "changed"))
    lower_a = {k.lower() for k in a}
    extra = sorted(k for k in b if k.lower() not in lower_a)
    return {"copy": copy, "extra": extra}


def apply(src: Path, dst: Path, todo: list[tuple[str, str]], oss: str) -> tuple[list, list]:
    done, errors = [], []
    for rel, why in todo:
        s, t = src / rel, dst / rel
        try:
            t.parent.mkdir(parents=True, exist_ok=True)
            L.copy_open_file(s, t, attempts=2, wait=2)
            shutil.copystat(s, t)  # same mtime on both sides: the next run sees the file as unchanged
            done.append((rel, why))
        except OSError as e:
            errors.append((rel, str(e)))
    if done or errors:
        AUDIT.parent.mkdir(parents=True, exist_ok=True)
        now = f"{datetime.now():%Y-%m-%d %H:%M:%S}"
        with AUDIT.open("a", encoding="utf-8") as f:
            for rel, why in done:
                f.write(f"{now}\t{oss}\t{'overwrite' if why == 'changed' else 'copy'}\t{dst / rel}\n")
            for rel, err in errors:
                f.write(f"{now}\t{oss}\tERROR\t{dst / rel}\t{err}\n")
    return done, errors


def sync(src: Path, dst: Path, oss: str, dry: bool = False) -> dict:
    p = plan(src, dst)
    if dry:
        return {**p, "done": [], "errors": [], "dry": True}
    done, errors = apply(src, dst, p["copy"], oss)
    return {**p, "done": done, "errors": errors, "dry": False}
