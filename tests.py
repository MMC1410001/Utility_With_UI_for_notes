"""Tests for the pieces the web UI and the Chrome extension depend on.

Run: python3 tests.py

The load-bearing one is `write_tree`. Two very different callers now produce
the course directory that `discover.py` reads - the Playwright fetch and the
extension's upload - and if they ever disagree by a single character, the
transcript hash changes and every note already generated for that course is
silently invalidated.
"""

import json
import tempfile
import zipfile
from pathlib import Path

from notesgen import coursetree, ingest, outputs as outputs_mod
from notesgen.discover import STATUS_NO_TRANSCRIPT, discover, flatten
from notesgen.server.importer import ImportError_, import_course

FAILURES = []


def check(label, condition, detail=""):
    if condition:
        print(f"  ok    {label}")
    else:
        FAILURES.append(label)
        print(f"  FAIL  {label}  {detail}")


def tmpdir():
    return Path(tempfile.mkdtemp())


CURRICULUM = [
    {"_class": "chapter", "title": "Getting Started"},
    {"_class": "lecture", "title": "Welcome!", "body": "one"},
    {"_class": "quiz", "title": "Quiz 1"},
    {"_class": "lecture", "title": "Set/up: paths", "body": "two"},
    {"_class": "chapter", "title": "Deeper"},
    {"_class": "lecture", "title": "Silent", "body": None},
]


def test_write_tree():
    print("\ncoursetree.write_tree")
    root, written, missing = coursetree.write_tree(
        "My Course", CURRICULUM, tmpdir(), lambda item: item.get("body")
    )

    check("counts transcripts", (written, missing) == (2, 1), f"got {written},{missing}")

    # A quiz between two lectures must not consume a lecture number.
    # "Set/up: paths" loses the / and : entirely - it does not become a space.
    second = root / "01-Getting Started" / "02-Setup paths.txt"
    check("skips non-lectures when numbering", second.exists(),
          f"missing {second.name}; got {[p.name for p in second.parent.iterdir()]}")
    check("strips path characters from names", "/" not in second.name)

    # Numbering restarts inside each chapter.
    check("restarts numbering per chapter",
          (root / "02-Deeper" / "01-Silent.txt").exists())

    body = (root / "01-Getting Started" / "01-Welcome!.txt").read_text()
    check("writes the header block",
          body.startswith("Course: My Course\nChapter: Getting Started\nLecture: Welcome!\n"))
    check("header ends with a rule", "-" * 40 in body.split("\n")[3])
    check("body follows the header", body.rstrip().endswith("one"))

    silent = (root / "02-Deeper" / "01-Silent.txt").read_text()
    check("marks a missing transcript", coursetree.NO_TRANSCRIPT in silent)
    check("writes the combined file", (root / "_full-transcript.txt").exists())


def test_write_tree_edges():
    print("\ncoursetree.write_tree edge cases")
    # Lectures before any chapter header get a synthetic section.
    root, _, _ = coursetree.write_tree(
        "Loose", [{"_class": "lecture", "title": "First", "body": "x"}],
        tmpdir(), lambda i: i.get("body"))
    check("invents a section for orphan lectures",
          (root / "01-Course Content" / "01-First.txt").exists())

    # An untitled lecture still gets a usable filename.
    root, _, _ = coursetree.write_tree(
        "Blank", [{"_class": "lecture", "title": "", "body": "x"}],
        tmpdir(), lambda i: i.get("body"))
    names = [p.name for p in (root / "01-Course Content").iterdir()]
    check("falls back to a lecture number", names == ["01-Lecture 1.txt"], names)

    check("safe() never returns empty", coursetree.safe('///') == "untitled")
    check("safe() collapses whitespace", coursetree.safe("a   b") == "a b")
    check("course_slug parses a URL",
          coursetree.course_slug("https://www.udemy.com/course/abc-def/?x=1") == "abc-def")


def test_importer():
    print("\nserver.importer")
    vtt = ("WEBVTT\n\n00:00:01.000 --> 00:00:04.000\n"
           + "Agents route tool calls carefully. " * 80 + "\n")
    payload = {
        "title": "Imported Course",
        "slug": "imported-course",
        "format": "vtt",
        "items": [
            {"_class": "chapter", "title": "Alpha"},
            {"_class": "lecture", "title": "Real", "vtt": vtt},
            {"_class": "lecture", "title": "Empty", "vtt": None},
        ],
    }
    result = import_course(payload, tmpdir())
    check("reports what it wrote",
          (result.lectures, result.missing, result.sections) == (1, 1, 1),
          f"{result.lectures},{result.missing},{result.sections}")
    check("records the source slug",
          (result.course_dir / ".source").read_text().strip() == "imported-course")

    # The whole point of sending raw VTT: cue timings must be gone.
    text = (result.course_dir / "01-Alpha" / "01-Real.txt").read_text()
    check("converts VTT to prose", "-->" not in text and "WEBVTT" not in text)

    # discover must read an imported tree exactly like a fetched one.
    lectures = {l.slug: l for l in flatten(discover(result.course_dir))}
    real = lectures["01-Alpha/01-Real"]
    check("discover sees a usable transcript", real.status == "ok", real.status)
    check("discover stubs the silent lecture",
          lectures["01-Alpha/02-Empty"].status == STATUS_NO_TRANSCRIPT)

    for label, bad in [
        ("rejects a missing title", {"items": payload["items"]}),
        ("rejects an empty curriculum", {"title": "X", "items": []}),
        ("rejects a lecture-free payload",
         {"title": "X", "items": [{"_class": "chapter", "title": "a"}]}),
        ("rejects an implausible slug",
         {"title": "X", "slug": "../etc", "items": payload["items"]}),
        ("rejects an unknown format",
         {"title": "X", "format": "docx", "items": payload["items"]}),
    ]:
        try:
            import_course(bad, tmpdir())
            check(label, False, "no error raised")
        except ImportError_:
            check(label, True)


def test_outputs_dependencies():
    print("\noutputs.parse dependency expansion")
    cases = [
        ("gdoc", {"notes", "docx", "gdoc"}),
        ("pdf", {"notes", "html", "pdf"}),
        ("drive-pdf", {"notes", "html", "pdf", "drive-pdf"}),
        ("drive-html", {"notes", "html", "drive-html"}),
    ]
    for value, needed in cases:
        got = set(outputs_mod.parse(value))
        check(f"{value} pulls in {sorted(needed - {value})}",
              needed <= got, f"got {sorted(got)}")
    check("notes is always present", "notes" in outputs_mod.parse("txt"))
    try:
        outputs_mod.parse("nonsense")
        check("rejects an unknown output", False)
    except outputs_mod.OutputError:
        check("rejects an unknown output", True)


def test_zip_traversal():
    print("\ningest.extract_zip")
    work = tmpdir()
    archive = work / "evil.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("../escaped.txt", "x")
    try:
        ingest.extract_zip(archive, work / "dest")
        check("refuses ../ traversal", False, "extraction succeeded")
    except ingest.IngestError:
        check("refuses ../ traversal", True)


def test_safe_file():
    print("\nserver.files.safe_file")
    from fastapi import HTTPException

    from notesgen.server import files as files_mod

    out = tmpdir()
    course = out / "Course"
    (course / "html").mkdir(parents=True)
    (course / "html" / "page.html").write_text("<p>hi</p>")
    (out / "secret.txt").write_text("nope")
    # A sibling whose name merely starts the same must not be reachable.
    (out / "Course-evil").mkdir()
    (out / "Course-evil" / "leak.txt").write_text("nope")

    good = files_mod.safe_file(out, "Course", "html/page.html")
    check("serves a real artifact", good.read_text() == "<p>hi</p>")

    for label, course_name, rel in [
        ("blocks ../ escape", "Course", "../secret.txt"),
        ("blocks a nested course name", "../..", "etc/passwd"),
        ("blocks a prefix sibling", "Course", "../Course-evil/leak.txt"),
    ]:
        try:
            files_mod.safe_file(out, course_name, rel)
            check(label, False, "returned a path")
        except HTTPException:
            check(label, True)

    (course / "html" / "notes.exe").write_text("x")
    try:
        files_mod.safe_file(out, "Course", "html/notes.exe")
        check("blocks a non-artifact suffix", False)
    except HTTPException:
        check("blocks a non-artifact suffix", True)


def test_job_queue():
    print("\nserver.jobs.JobQueue")
    import time

    from notesgen.server.jobs import JobQueue

    q = JobQueue()
    job = q.submit("test", lambda j: {"n": 41 + 1})
    for _ in range(100):
        if job.state in ("done", "failed"):
            break
        time.sleep(0.05)
    check("runs a job", job.state == "done" and job.result == {"n": 42},
          f"{job.state} {job.result}")

    def explode(job):
        raise RuntimeError("nope")

    boom = q.submit("test", explode)
    for _ in range(100):
        if boom.state in ("done", "failed"):
            break
        time.sleep(0.05)
    check("records a failure", boom.state == "failed" and "nope" in (boom.error or ""),
          f"{boom.state} {boom.error}")

    # A job cancelled before it starts must never run its body.
    ran = []
    slow = q.submit("test", lambda j: (time.sleep(0.4), {"ok": True})[1])
    queued = q.submit("test", lambda j: ran.append(1))
    q.cancel(queued.id)
    for _ in range(100):
        if slow.state in ("done", "failed"):
            break
        time.sleep(0.05)
    time.sleep(0.2)
    check("cancelling a queued job skips it",
          queued.state == "cancelled" and not ran, f"{queued.state} ran={ran}")

    events = q.submit("test", lambda j: [j.emit({"type": "unit", "n": i}) for i in range(3)])
    for _ in range(100):
        if events.state in ("done", "failed"):
            break
        time.sleep(0.05)
    seqs = [e["seq"] for e in events.events]
    check("event sequence numbers increase", seqs == sorted(seqs) and len(set(seqs)) == len(seqs))
    check("replays only newer events",
          all(e["seq"] > 2 for e in events.since(2)))


def test_drive_preflight():
    print("\npipeline.check_drive_auth")
    from notesgen import pipeline

    empty = tmpdir()   # no google-credentials.json in here
    try:
        pipeline.check_drive_auth(("notes", "gdoc"), empty)
        check("refuses a Drive run with no credentials", False, "no error")
    except pipeline.PipelineError:
        check("refuses a Drive run with no credentials", True)

    try:
        pipeline.check_drive_auth(("notes", "html", "pdf"), empty)
        check("allows a local PDF without Google", True)
    except pipeline.PipelineError as exc:
        check("allows a local PDF without Google", False, str(exc))


GOOD_NOTES = """### Summary
**Objective:** loops.
""" + "word " * 400 + """
### Cheat-sheet
```python
for i in range(3):
    print(i)
```
### Recall
""" + "".join(f"**Q:** q{i}\n**A:** a{i}\n\n" for i in range(6)) + """
### Code walkthrough
Step one prints `i`.
"""


def test_quality_gate():
    print("\nquality.check")
    from notesgen import quality

    transcript = "we talk about loops " * 150   # 600 words, no code
    check("passes complete notes", quality.check(GOOD_NOTES, 600, transcript) == [],
          str(quality.check(GOOD_NOTES, 600, transcript)))

    missing = GOOD_NOTES.replace("### Recall", "### Questions")
    check("fails a renamed heading", quality.check(missing, 600, transcript))
    extra = GOOD_NOTES.replace("### Code walkthrough", "### Extra\n\n### Code walkthrough")
    check("fails an extra heading", quality.check(extra, 600, transcript))
    check("ignores # comments inside code",
          quality.check(GOOD_NOTES.replace("print(i)", "# comment\n    print(i)"),
                        600, transcript) == [])
    few = GOOD_NOTES.replace("**Q:** q5", "q5")
    check("fails too few recall questions", quality.check(few, 600, transcript))
    check("fails notes too short for the transcript",
          quality.check(GOOD_NOTES, 4000, "word " * 4000))

    codey = "def print import return " * 150
    no_code = GOOD_NOTES.replace("Step one prints `i`.", "_No code in this lecture._")
    check("fails 'no code' on a code heavy transcript", quality.check(no_code, 600, codey))
    check("allows 'no code' on a talk", quality.check(no_code, 600, transcript) == [])


def test_routing():
    print("\ngenerate.write_lecture")
    from notesgen import engine, generate, quality
    from notesgen.providers import Result

    off = quality.Routing("opus")
    check("off by default", off.pick(100) == "opus")
    on = quality.Routing("opus", "sonnet", 1500)
    check("short lecture goes light", on.pick(1500) == "sonnet")
    check("long lecture stays on main", on.pick(1501) == "opus")

    calls = []
    real = engine.call

    def fake(replies):
        def call(prompt, *, model=None, **_):
            calls.append(model)
            return Result(text=replies[model], cost_usd=0.5, duration_ms=10)
        return call

    transcript = "we talk about loops " * 150
    try:
        engine.call = fake({"sonnet": GOOD_NOTES, "opus": "opus notes"})
        calls.clear()
        result, used, escalated = generate.write_lecture("p", 600, transcript, on)
        check("keeps light notes that pass", (used, escalated, calls) == ("sonnet", False, ["sonnet"]),
              f"{used} {escalated} {calls}")

        engine.call = fake({"sonnet": "### Summary\nshort", "opus": GOOD_NOTES})
        calls.clear()
        result, used, escalated = generate.write_lecture("p", 600, transcript, on)
        check("rewrites with the main model when light falls short",
              (used, escalated, calls, result.text) == ("opus", True, ["sonnet", "opus"], GOOD_NOTES),
              f"{used} {escalated} {calls}")
        check("reports the cost of both calls", result.cost_usd == 1.0, str(result.cost_usd))

        calls.clear()
        result, used, escalated = generate.write_lecture("p", 3000, transcript, on)
        check("never checks main model notes", (used, escalated, calls) == ("opus", False, ["opus"]))
    finally:
        engine.call = real


def test_compare_summary():
    print("\ncompare.summarise")
    from notesgen import compare

    def row(words, overall, gate=()):
        return {"band": compare.band_of(words), "gate_problems": list(gate),
                "verdict": {"overall": overall}, "cost_usd": 0.1}

    rows = [row(500, "equal"), row(600, "light"),
            row(1000, "equal"), row(1200, "equal"), row(1300, "strong", ["short"]),
            row(2000, "strong"), row(2100, "equal")]
    report = compare.summarise(rows, light="sonnet", strong="opus")
    check("a loss after a failed gate does not count",
          report["bands"][1]["strong_better"] == 0)
    check("stops at the first band with a loss",
          report["suggested_light_max_words"] == 1499, str(report["suggested_light_max_words"]))
    lost = compare.summarise([row(500, "strong"), row(600, "equal")], light="s", strong="o")
    check("suggests 0 when the shortest band loses", lost["suggested_light_max_words"] == 0)

    cut = '{"accuracy": "equal", "coverage": "A", "cheat_sheet": "A", "recall": "a", ' \
          '"code": "B", "overall": "A", "reason": "A slips on `x` where the "instructor'
    v = compare._verdict(cut)
    check("reads verdicts from a reply cut short", (v["recall"], v["code"]) == ("a", "B"), str(v))


def test_server_uses_env_model():
    print("\nserver model defaults")
    try:
        from fastapi.testclient import TestClient
    except Exception:  # noqa: BLE001 - httpx is optional
        print("  skip  fastapi TestClient needs httpx")
        return
    import os
    import time

    from notesgen import pipeline
    from notesgen.server.app import create_app

    seen = {}
    real_resolve, real_run = pipeline.resolve, pipeline.run

    class Course:
        course_dir = Path("x")
        name = "x"

    def run(course, opts, **_):
        seen["opts"] = opts
        raise RuntimeError("stop here")

    saved = {k: os.environ.get(k) for k in
             ("NOTESGEN_MODEL", "NOTESGEN_MODEL_LIGHT", "NOTESGEN_LIGHT_MAX_WORDS")}
    try:
        pipeline.resolve = lambda *a, **k: Course()
        pipeline.run = run
        os.environ.update(NOTESGEN_MODEL="opus", NOTESGEN_MODEL_LIGHT="sonnet",
                          NOTESGEN_LIGHT_MAX_WORDS="1500")
        d = tmpdir()
        client = TestClient(create_app(output_dir=d, input_dir=d, config_dir=d, token="t"))
        r = client.post("/api/jobs", json={"source": "x", "outputs": ["html"]},
                        headers={"X-Notesgen-Token": "t"})
        check("job accepted", r.status_code == 200, r.text)
        for _ in range(100):
            if "opts" in seen:
                break
            time.sleep(0.05)
        o = seen.get("opts")
        check("uses NOTESGEN_MODEL, not sonnet",
              o is not None and (o.model, o.light_model, o.light_max_words) == ("opus", "sonnet", 1500),
              str(o and (o.model, o.light_model, o.light_max_words)))
    finally:
        pipeline.resolve, pipeline.run = real_resolve, real_run
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_resources():
    print("\nresources")
    import io

    from notesgen import assemble, coursetree, resources
    from notesgen.manifest import Manifest
    from notesgen.server.importer import _clean_resources

    clean = _clean_resources([
        {"kind": "file", "title": "Slides.pdf", "filename": "Slides.pdf", "size": 5,
         "url": "https://att-c.udemycdn.com/a?Signature=x"},
        {"kind": "file", "title": "Gone.zip", "url": "file:///etc/passwd"},
        {"kind": "link", "title": "Repl", "url": "https://replit.com/@x"},
        {"kind": "link", "title": "Bad", "url": "javascript:alert(1)"},
        "junk",
    ])
    check("keeps https files and web links only",
          [(r["kind"], r["url"]) for r in clean] == [
              ("file", "https://att-c.udemycdn.com/a?Signature=x"), ("file", ""),
              ("link", "https://replit.com/@x")], str(clean))

    items = [
        {"_class": "chapter", "title": "Day 1"},
        {"_class": "lecture", "id": 11, "title": "Intro", "body": "hello " * 60,
         "resources": clean},
        {"_class": "lecture", "id": 12, "title": "Plain", "body": "hello " * 60},
    ]
    work = tmpdir()
    root, _, _ = coursetree.write_tree("Course", items, work, lambda i: i.get("body"))
    coursetree.mark_source(root, "my-course")
    data = resources.load(root)
    check("writes resources by lecture slug",
          list(data) == ["01-Day 1/01-Intro"] and data["01-Day 1/01-Intro"]["lecture_id"] == 11,
          str(list(data)))
    check("discover ignores the resources file",
          [l.slug for l in flatten(discover(root))] == ["01-Day 1/01-Intro", "01-Day 1/02-Plain"])

    out = tmpdir()
    manifest = Manifest(out / "manifest.json")
    sections = discover(root)
    calls = []

    def opener(url, timeout):
        calls.append(url)
        return io.BytesIO(b"%PDF-1")

    stats = resources.download(data, sections, out, manifest, opener=opener)
    check("downloads files with a link, skips the rest",
          (stats["downloaded"], stats["failed"]) == (1, 1), str(stats))
    again = resources.download(data, sections, out, manifest, opener=opener)
    check("never downloads twice", again["present"] == 1 and len(calls) == 1, str(again))

    md_root = out / "md"
    lec = sections[0].lectures[0]
    note = md_root / lec.path.parent.name / f"{lec.path.stem}.md"
    note.parent.mkdir(parents=True)
    note.write_text("# 1.1 Intro\n\n### Summary\nnotes\n")
    resources.write_sidecars(data, sections, md_root, out, root, manifest)
    text = assemble.section_parts(md_root, sections[0])[0]
    check("lecture gains a Resources block", "### Resources" in text, text)
    check("downloaded file links to the local copy",
          "[Slides.pdf](../resources/01-Day%201/01-Intro/Slides.pdf)" in text, text)
    check("missing file points to the lecture on Udemy",
          "https://www.udemy.com/course/my-course/learn/lecture/11" in text, text)
    check("external link is listed as is", "[Repl](https://replit.com/@x)" in text, text)

    manifest.record("__resource__/01-Day 1/01-Intro/Slides.pdf", url="https://drive.google.com/file/d/9/view")
    resources.write_sidecars(data, sections, md_root, out, root, manifest)
    text = assemble.section_parts(md_root, sections[0])[0]
    check("uploaded file links to Drive", "https://drive.google.com/file/d/9/view" in text, text)
    check("no Resources block for a lecture without any",
          not (md_root / "01-Day 1" / "02-Plain.resources.md").exists())


def main():
    print("notesgen tests")
    for fn in (
        test_write_tree,
        test_write_tree_edges,
        test_importer,
        test_outputs_dependencies,
        test_zip_traversal,
        test_safe_file,
        test_job_queue,
        test_drive_preflight,
        test_quality_gate,
        test_routing,
        test_compare_summary,
        test_server_uses_env_model,
        test_resources,
    ):
        fn()

    print()
    if FAILURES:
        print(f"{len(FAILURES)} failure(s):")
        for f in FAILURES:
            print(f"  - {f}")
        return 1
    print("all tests passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
