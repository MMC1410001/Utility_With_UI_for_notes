"""Measure whether a smaller model writes lecture notes as well as the main one.

For a sample of lectures, spread across transcript lengths, notes are written
by both models and the main model judges each pair blind, against the
transcript. The report gives, per length band, how often the light model's
notes were better, equal or worse, and suggests the largest `light_max_words`
at which it never lost. Nothing in the course's own notes or manifest changes:
everything goes to a separate folder.
"""

from __future__ import annotations

import json
import random
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import engine, prompts, quality
from .discover import STATUS_OK, Section
from .glossary import Glossary
from .manifest import Manifest

BANDS = [limit for limit, _ in quality.LENGTH_FLOORS]
CRITERIA = ("accuracy", "coverage", "cheat_sheet", "recall", "code", "overall")

JUDGE_SYSTEM = (
    "You review revision notes written from a lecture transcript. You are "
    "strict, specific and impartial. You reply with JSON only."
)

JUDGE_TEMPLATE = """\
Two sets of revision notes were written from the same lecture transcript.
Judge which serves a learner better, using only the transcript as the truth.

For each criterion answer "A", "B" or "equal". Say "equal" when the
difference would not matter to a learner revising from these notes.

- accuracy: no statements the transcript does not support, no errors
- coverage: every concept, step and caveat the instructor taught is captured
- cheat_sheet: the syntax, commands and gotchas worth revisiting are there and correct
- recall: the questions test understanding, and the answers are right
- code: the code walkthrough matches what the instructor narrated
- overall: which you would rather revise from

Reply with exactly one JSON object:
{{"accuracy": "...", "coverage": "...", "cheat_sheet": "...", "recall": "...",
  "code": "...", "overall": "...", "reason": "one sentence"}}

TRANSCRIPT:
---
{transcript}
---

NOTES A:
---
{a}
---

NOTES B:
---
{b}
---
"""


def band_of(words: int) -> int:
    return next(limit for limit in BANDS if words < limit)


def sample(sections: list[Section], n: int, seed: int = 7) -> list[tuple[Section, int]]:
    """Up to n lectures, spread over the length bands, shortest bands first.

    Shorter lectures get any spare places, because they are the ones a light
    model would be given.
    """
    rng = random.Random(seed)
    by_band: dict[int, list[tuple[Section, int]]] = {b: [] for b in BANDS}
    for section in sections:
        for pos, lec in enumerate(section.lectures, start=1):
            if lec.status == STATUS_OK:
                by_band[band_of(lec.words)].append((section, pos))
    for items in by_band.values():
        rng.shuffle(items)

    chosen: list[tuple[Section, int]] = []
    quota = max(1, n // len(BANDS))
    for b in BANDS:
        chosen += by_band[b][:quota]
    spare = [x for b in BANDS for x in by_band[b][quota:]]
    chosen += spare[: max(0, n - len(chosen))]
    return chosen[:n]


def _verdict(text: str) -> dict:
    """The judge's verdicts. Read key by key, so a reason with stray quotes or
    a reply cut short after the verdicts still counts."""
    data = {}
    for key in CRITERIA:
        m = re.search(rf'"{key}"\s*:\s*"(A|B|equal)"', text, re.I)
        if not m:
            raise ValueError(f"judge gave no verdict for {key}: {text[:200]}")
        data[key] = m.group(1)
    m = re.search(r'"reason"\s*:\s*"(.*?)"\s*}', text, re.S)
    data["reason"] = m.group(1) if m else ""
    return data

def run(
    course: str,
    sections: list[Section],
    md_root: Path,
    manifest: Manifest,
    out_dir: Path,
    *,
    light: str,
    strong: str,
    n: int = 24,
    workers: int = 3,
    seed: int = 7,
) -> dict:
    glossary = Glossary.load(None)
    out_dir.mkdir(parents=True, exist_ok=True)
    picked = sample(sections, n, seed)
    print(f"  comparing {light} with {strong} on {len(picked)} lectures")

    def one(item):
        section, pos = item
        lec = section.lectures[pos - 1]
        transcript, _ = glossary.apply(lec.body)
        prompt = prompts.lecture_prompt(
            course, section, lec, pos, len(section.lectures), transcript
        )
        cost = 0.0

        # Reuse the main model's notes when they are already written and current.
        existing = md_root / lec.path.parent.name / f"{lec.path.stem}.md"
        entry = manifest.entries.get(lec.slug, {})
        if (existing.exists() and manifest.is_current(lec.slug, lec.body_hash())
                and entry.get("model", strong) == strong):
            strong_text = existing.read_text(encoding="utf-8").split("\n### ", 1)
            strong_text = "### " + strong_text[1] if len(strong_text) == 2 else ""
        else:
            strong_text = ""
        if not strong_text:
            r = engine.call(prompt, model=strong)
            strong_text, cost = r.text, cost + r.cost_usd

        r = engine.call(prompt, model=light)
        light_text, cost = r.text, cost + r.cost_usd
        problems = quality.check(light_text, lec.words, transcript)

        # Blind: the judge never knows which model wrote which.
        light_is_a = random.Random(f"{seed}:{lec.slug}").random() < 0.5
        a, b = (light_text, strong_text) if light_is_a else (strong_text, light_text)
        r = engine.call(
            JUDGE_TEMPLATE.format(transcript=transcript, a=a, b=b),
            model=strong, system=JUDGE_SYSTEM,
        )
        cost += r.cost_usd
        raw = _verdict(r.text)
        light_label = "A" if light_is_a else "B"

        def outcome(v: str) -> str:
            v = v.strip().upper()
            return "equal" if v == "EQUAL" else ("light" if v == light_label else "strong")

        verdict = {k: outcome(raw[k]) for k in CRITERIA}
        folder = out_dir / lec.slug.replace("/", "__")
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{light}.md").write_text(light_text, encoding="utf-8")
        (folder / f"{strong}.md").write_text(strong_text, encoding="utf-8")
        row = {
            "lecture": lec.slug, "words": lec.words, "band": band_of(lec.words),
            "gate_problems": problems, "verdict": verdict,
            "reason": raw.get("reason", ""), "cost_usd": round(cost, 4),
        }
        (folder / "verdict.json").write_text(json.dumps(row, indent=2), encoding="utf-8")
        print(f"  {lec.label[:60]:<60} {lec.words:>5}w  overall: {verdict['overall']:<6}"
              f" gate: {'pass' if not problems else 'fail'}")
        return row

    rows, failures = [], []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for item, fut in [(i, pool.submit(one, i)) for i in picked]:
            try:
                rows.append(fut.result())
            except Exception as exc:  # noqa: BLE001 - report, do not hide
                lec = item[0].lectures[item[1] - 1]
                failures.append({"lecture": lec.slug, "error": str(exc)})
                print(f"  FAILED {lec.slug}: {exc}")

    report = summarise(rows, light=light, strong=strong)
    report["failures"] = failures
    (out_dir / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def summarise(rows: list[dict], *, light: str, strong: str) -> dict:
    """Per band results, and the largest safe light_max_words.

    A light result that fails the gate is rewritten by the main model in a real
    run, so only results that pass the gate count as wins or losses. A band is
    safe when it has at least two such results and the light model lost none of
    them overall. The suggestion is the top of the last band, counting up from
    the shortest, that is safe with every shorter band also safe.
    """
    bands = []
    for limit in BANDS:
        mine = [r for r in rows if r["band"] == limit]
        passed = [r for r in mine if not r["gate_problems"]]
        count = {k: sum(r["verdict"]["overall"] == k for r in passed)
                 for k in ("light", "equal", "strong")}
        bands.append({
            "below_words": limit, "sampled": len(mine), "gate_passed": len(passed),
            "light_better": count["light"], "equal": count["equal"],
            "strong_better": count["strong"],
            "safe": len(passed) >= 2 and count["strong"] == 0,
        })

    suggested = 0
    for band in bands:
        if not band["sampled"]:
            continue
        if not band["safe"]:
            break
        suggested = band["below_words"] - 1
    return {
        "light": light, "strong": strong, "bands": bands,
        "suggested_light_max_words": suggested,
        "cost_usd": round(sum(r["cost_usd"] for r in rows), 2),
        "lectures": rows,
    }


def show(report: dict) -> None:
    print(f"\n  {report['light']} vs {report['strong']}, judged blind by {report['strong']}")
    print(f"  {'words below':>12} {'sampled':>8} {'gate ok':>8} {'light+':>7} "
          f"{'equal':>6} {'main+':>6}  safe")
    for b in report["bands"]:
        top = "any" if b["below_words"] >= BANDS[-1] else f"{b['below_words']:,}"
        print(f"  {top:>12} {b['sampled']:>8} {b['gate_passed']:>8} "
              f"{b['light_better']:>7} {b['equal']:>6} {b['strong_better']:>6}  "
              f"{'yes' if b['safe'] else 'no'}")
    s = report["suggested_light_max_words"]
    print(f"\n  suggested NOTESGEN_LIGHT_MAX_WORDS={s}"
          + ("  (light model lost in the shortest band: keep it off)" if not s else ""))
    if report.get("failures"):
        print(f"  {len(report['failures'])} lecture(s) failed to compare; see report.json")
