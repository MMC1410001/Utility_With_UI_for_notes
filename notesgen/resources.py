"""The files and links an instructor attaches to lectures.

Capture writes them to `<course>/_resources.json`, keyed by lecture slug:

    {"01-Day 1/02-Intro": {"lecture_id": 123, "resources": [
        {"kind": "file", "title": "Slides.pdf", "filename": "Slides.pdf",
         "size": 73574, "url": "https://att-c.udemycdn.com/...signed..."},
        {"kind": "link", "title": "Repl", "url": "https://replit.com/..."}]}}

Files are downloaded at the start of a run, because Udemy's signed links
expire after a few hours and note writing can take longer than that. They are
uploaded to a private Drive folder when the run publishes to Drive. External
links are listed as they are and never downloaded.

Each lecture then gets a `<lecture>.resources.md` beside its notes, which
`assemble` appends to the lecture in every format. It is rewritten on every
run and is not part of what the model wrote, so links can change without
regenerating notes.
"""

from __future__ import annotations

import json
import mimetypes
import ssl
import urllib.parse
import urllib.request
from pathlib import Path

from . import coursetree, gdocs
from .discover import Lecture, Section

RESOURCES_FILE = coursetree.RESOURCES_FILE
KEY_PREFIX = "__resource__/"
SUBDIR = "resources"
CHUNK = 1024 * 1024


def load(course_dir: Path) -> dict:
    path = course_dir / RESOURCES_FILE
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def sidecar_path(md_root: Path, lecture: Lecture) -> Path:
    return md_root / lecture.path.parent.name / f"{lecture.path.stem}.resources.md"


def local_path(root: Path, slug: str, filename: str) -> Path:
    return root / SUBDIR / slug / coursetree.safe(filename)


def _key(slug: str, filename: str) -> str:
    return f"{KEY_PREFIX}{slug}/{coursetree.safe(filename)}"


def _merge(manifest, key: str, **fields) -> dict:
    entry = dict(manifest.entries.get(key, {}))
    entry.update(fields)
    manifest.record(key, **entry)
    return entry


def _files(data: dict, sections: list[Section]):
    """(lecture, resource) for every attached file, in course order."""
    for section in sections:
        for lec in section.lectures:
            for res in (data.get(lec.slug) or {}).get("resources", []):
                if res.get("kind") == "file":
                    yield lec, res


def _ssl_context() -> ssl.SSLContext:
    """Verify downloads against certifi's CA bundle when it is installed.

    The python.org builds for macOS ship without CA certificates until their
    "Install Certificates" step is run, and then every HTTPS download fails
    with CERTIFICATE_VERIFY_FAILED. certifi carries its own bundle.
    """
    try:
        import certifi
    except ImportError:
        return ssl.create_default_context()
    return ssl.create_default_context(cafile=certifi.where())


def _urlopen(url: str, timeout: float):
    return urllib.request.urlopen(url, timeout=timeout, context=_ssl_context())


def download(data: dict, sections: list[Section], root: Path, manifest,
             *, opener=_urlopen) -> dict:
    """Fetch every attached file not already on disk. Never raises per file."""
    stats = {"downloaded": 0, "present": 0, "failed": 0}
    for lec, res in _files(data, sections):
        name = res.get("filename") or res.get("title") or "file"
        dest = local_path(root, lec.slug, name)
        key = _key(lec.slug, name)
        if dest.exists() and dest.stat().st_size > 0:
            stats["present"] += 1
            continue
        url = res.get("url") or ""
        if not url.startswith("https://"):
            _merge(manifest, key, status="failed", error="no download link")
            stats["failed"] += 1
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + ".part")
        try:
            with opener(url, timeout=120) as response, open(part, "wb") as fh:
                while chunk := response.read(CHUNK):
                    fh.write(chunk)
            part.replace(dest)
        except Exception as exc:  # noqa: BLE001 - one bad file must not stop the run
            part.unlink(missing_ok=True)
            _merge(manifest, key, status="failed",
                   error=f"{type(exc).__name__}: {exc}"[:300])
            stats["failed"] += 1
            print(f"  could not download {name}: {exc}")
            continue
        _merge(manifest, key, status="ok", error=None,
               output=str(dest.relative_to(root)), size=dest.stat().st_size)
        stats["downloaded"] += 1
        print(f"  downloaded {lec.label[:50]} / {name}")
    return stats


def upload(data: dict, sections: list[Section], root: Path, manifest,
           course: str, config_dir: Path) -> dict:
    """Put each downloaded file in the course's private Drive folder, once."""
    stats = {"uploaded": 0, "present": 0, "failed": 0}
    folder = f"{course} - resources"
    for lec, res in _files(data, sections):
        name = res.get("filename") or res.get("title") or "file"
        dest = local_path(root, lec.slug, name)
        key = _key(lec.slug, name)
        entry = manifest.entries.get(key, {})
        if not dest.exists():
            continue
        if entry.get("url") and entry.get("size") == dest.stat().st_size:
            stats["present"] += 1
            continue
        mime = mimetypes.guess_type(dest.name)[0] or "application/octet-stream"
        try:
            url = gdocs.push_file(
                dest, f"{lec.label} - {dest.name}", config_dir, manifest,
                mime=mime, convert=False, folder_name=folder, key=key,
                resumable=True,
            )
        except gdocs.GDocsError:
            raise  # not connected: every file would fail the same way
        except Exception as exc:  # noqa: BLE001
            _merge(manifest, key, upload_error=f"{type(exc).__name__}: {exc}"[:300])
            stats["failed"] += 1
            print(f"  could not upload {dest.name}: {exc}")
            continue
        # push_file wrote its own fields under this key; put ours back.
        _merge(manifest, key, status="ok", output=str(dest.relative_to(root)),
               size=dest.stat().st_size, url=url, upload_error=None)
        stats["uploaded"] += 1
        print(f"  uploaded {dest.name}")
    return stats


def lecture_url(course_dir: Path, lecture_id) -> str | None:
    marker = course_dir / coursetree.SOURCE_MARKER
    if not lecture_id or not marker.exists():
        return None
    source = marker.read_text(encoding="utf-8").strip()
    slug = coursetree.course_slug(source) or source
    if not slug or "/" in slug:
        return None
    return f"https://www.udemy.com/course/{slug}/learn/lecture/{lecture_id}"


def markdown(entry: dict, lec: Lecture, root: Path, course_dir: Path, manifest) -> str:
    """The Resources block for one lecture.

    A file links to its Drive copy when there is one, else to the local copy
    (relative to the output's html/ and docx/ folders), else to the lecture on
    Udemy, where the file can still be downloaded by hand.
    """
    lines = []
    fallback = lecture_url(course_dir, entry.get("lecture_id"))
    for res in entry.get("resources", []):
        title = (res.get("title") or res.get("filename") or "resource").replace("]", ")")
        if res.get("kind") == "link":
            url = res.get("url") or ""
            if url.startswith(("https://", "http://")):
                lines.append(f"- [{title}]({url})")
            continue
        name = res.get("filename") or res.get("title") or "file"
        dest = local_path(root, lec.slug, name)
        drive = manifest.entries.get(_key(lec.slug, name), {}).get("url")
        if drive:
            lines.append(f"- [{title}]({drive}) (file)")
        elif dest.exists():
            rel = "../" + urllib.parse.quote(dest.relative_to(root).as_posix())
            lines.append(f"- [{title}]({rel}) (file)")
        elif fallback:
            lines.append(f"- {title}: not downloaded, get it from [the lecture on Udemy]({fallback})")
        else:
            lines.append(f"- {title}: not downloaded")
    if not lines:
        return ""
    return "### Resources\n\n" + "\n".join(lines) + "\n"


def write_sidecars(data: dict, sections: list[Section], md_root: Path,
                   root: Path, course_dir: Path, manifest) -> int:
    written = 0
    for section in sections:
        for lec in section.lectures:
            path = sidecar_path(md_root, lec)
            text = markdown(data.get(lec.slug) or {}, lec, root, course_dir, manifest)
            if text:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
                written += 1
            else:
                path.unlink(missing_ok=True)
    return written
