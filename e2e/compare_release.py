"""Pre-release e2e: run the same images through two appetiser builds and compare.

Builds a Docker image for each git ref, starts both containers, POSTs every input
image to /convert (ingest) on each, then compares outputs (sha256, then pixels if
bytes differ), response dimensions, success/failure and timing.

    uv run python e2e/compare_release.py --before 3.0.0 --after feature/package_update

Needs Docker and the Kakadu tarball in local_data/kdu_src (see README).
Verdict: GO, REVIEW (outputs changed beyond tolerance; look at them) or NO-GO (exit 1).
Writes report.md, timings.csv and results.jsonl to the --out directory.
"""

import argparse
import csv
import hashlib
import json
import shutil
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
LABELS = ("before", "after")
PORTS = {"before": 8101, "after": 8102}
# mean absolute pixel difference (0-255 scale) above which a changed output counts as a regression
PIXEL_MEAN_TOLERANCE = 1.0


def run(cmd, **kw):
    print("$", " ".join(map(str, cmd)), flush=True)
    return subprocess.run(cmd, check=True, **kw)


def build_image(ref: str, label: str, work: Path) -> str:
    tag = f"appetiser-e2e:{label}"
    src = work / f"src-{label}"
    if src.exists():
        run(["git", "-C", REPO, "worktree", "remove", "--force", src])
    run(["git", "-C", REPO, "worktree", "add", "--detach", src, ref])
    try:
        run(["docker", "build", "-t", tag, src])
    finally:
        run(["git", "-C", REPO, "worktree", "remove", "--force", src])
    return tag


def start_container(label: str, tag: str, kdu_src: Path, inputs: list[Path], out: Path):
    name = f"appetiser-e2e-{label}"
    subprocess.run(["docker", "rm", "-f", name], capture_output=True)
    mounts = [f"type=bind,src={kdu_src},dst=/kdu_src", f"type=bind,src={out},dst=/e2e_out"]
    mounts += [f"type=bind,src={d},dst=/e2e_in/{i}" for i, d in enumerate(inputs)]
    cmd = ["docker", "run", "-d", "--name", name, "-p", f"{PORTS[label]}:8000"]
    for m in mounts:
        cmd += ["--mount", m]
    run(cmd + [tag], capture_output=True)
    url = f"http://localhost:{PORTS[label]}"
    deadline = time.time() + 300
    while time.time() < deadline:
        try:
            urllib.request.urlopen(f"{url}/ping", timeout=5)
            return url
        except OSError:
            time.sleep(2)
    subprocess.run(["docker", "logs", name])
    raise RuntimeError(f"{name} did not answer /ping within 5 minutes")


def stop_containers():
    for label in LABELS:
        subprocess.run(["docker", "rm", "-f", f"appetiser-e2e-{label}"], capture_output=True)


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def convert(url: str, source: str, out_dir: str, sizes: list[str], optimisation: str, job: str):
    body = {
        "jobId": job, "imageId": job, "origin": "e2e",
        "source": source, "destination": f"{out_dir}/out.jp2", "thumbDir": out_dir,
        "operation": "ingest", "optimisation": optimisation, "thumbIIIFSizes": sizes,
    }
    req = urllib.request.Request(
        f"{url}/convert", data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}
    )
    start = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=1800) as resp:
            status, payload = resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        status, payload = e.code, e.read().decode(errors="replace")[:500]
    except OSError as e:
        status, payload = 0, repr(e)
    return status, payload, time.perf_counter() - start


def shape(payload):
    """The parts of a response that should match between builds (paths stripped to file names)."""
    if not isinstance(payload, dict):
        return None
    return {
        "width": payload.get("width"), "height": payload.get("height"),
        "jp2": Path(payload.get("jp2") or "").name,
        "thumbs": sorted((Path(t["path"]).name, t["width"], t["height"]) for t in payload.get("thumbs", [])),
    }


def pixel_diff(a: Path, b: Path) -> dict:
    from PIL import Image, ImageChops, ImageStat  # only needed when bytes differ

    Image.MAX_IMAGE_PIXELS = None
    try:
        with Image.open(a) as ia, Image.open(b) as ib:
            if ia.size != ib.size or ia.mode != ib.mode:
                return {"error": f"size/mode {ia.size}/{ia.mode} vs {ib.size}/{ib.mode}"}
            bands = ImageChops.difference(ia, ib).split()
    except Exception as e:  # unreadable/unsupported mode: surface it rather than crash the report
        return {"error": repr(e)}
    worst = bands[0]
    for band in bands[1:]:
        worst = ImageChops.lighter(worst, band)  # per-pixel max delta over channels
    hist = worst.histogram()
    return {
        "max_delta": max(i for i, c in enumerate(hist) if c),
        "mean_delta": round(statistics.fmean(ImageStat.Stat(band).mean[0] for band in bands), 4),
        "pixels_changed": round(1 - hist[0] / sum(hist), 6),
    }


def compare(records: list[dict]) -> dict:
    """Group records by input file and judge each. Pure apart from reading rep-1 output files."""
    by_file: dict[str, dict] = {}
    for r in records:
        by_file.setdefault(r["file"], {"before": [], "after": []})[r["label"]].append(r)

    rows, problems, review, notes = [], [], [], []
    for file, runs in by_file.items():
        b, a = runs["before"], runs["after"]
        b_ok = all(r["status"] == 200 for r in b)
        a_ok = all(r["status"] == 200 for r in a)
        row = {
            "file": file,
            "before_status": "/".join(sorted({str(r["status"]) for r in b})),
            "after_status": "/".join(sorted({str(r["status"]) for r in a})),
            "before_median_s": round(statistics.median(r["seconds"] for r in b), 3),
            "after_median_s": round(statistics.median(r["seconds"] for r in a), 3),
            "outputs": "",
        }
        rows.append(row)
        if b_ok and not a_ok:
            problems.append(f"`{file}`: succeeded before, failed after ({row['after_status']}): {a[0]['payload']}")
            continue
        if a_ok and not b_ok:
            notes.append(f"`{file}`: failed before ({row['before_status']}), succeeds after")
            continue
        if not a_ok:
            row["outputs"] = "both failed"
            continue
        if shape(b[0]["payload"]) != shape(a[0]["payload"]):
            problems.append(f"`{file}`: response differs: {shape(b[0]['payload'])} vs {shape(a[0]['payload'])}")
        for label, rs in runs.items():
            if any(r["hashes"] != rs[0]["hashes"] for r in rs):
                notes.append(f"`{file}`: {label} output not deterministic across repeats")
        hb, ha = b[0]["hashes"], a[0]["hashes"]
        if set(hb) != set(ha):
            problems.append(f"`{file}`: output file sets differ: {sorted(hb)} vs {sorted(ha)}")
        differing = sorted(n for n in set(hb) & set(ha) if hb[n] != ha[n])
        row["outputs"] = "identical" if not differing and set(hb) == set(ha) else f"{len(differing)} differ"
        for name in differing:
            d = pixel_diff(b[0]["out_dir"] / name, a[0]["out_dir"] / name)
            line = f"`{file}` -> `{name}`: {d}"
            if "error" in d:
                problems.append(line)
            elif d["mean_delta"] > PIXEL_MEAN_TOLERANCE:
                review.append(line)
            else:
                notes.append(line)

    tb = sum(r["before_median_s"] for r in rows)
    ta = sum(r["after_median_s"] for r in rows)
    # REVIEW: everything processed, but some pixels moved more than tolerance; a human should look
    verdict = "NO-GO" if problems else "REVIEW" if review else "GO"
    return {"rows": rows, "problems": problems, "review": review, "notes": notes, "verdict": verdict,
            "total_before_s": tb, "total_after_s": ta}


def write_report(result: dict, args, out: Path):
    rows = result["rows"]
    with (out / "timings.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)

    by_ext: dict[str, list] = {}
    for r in rows:
        by_ext.setdefault(Path(r["file"]).suffix.lower() or "(none)", []).append(r)
    tb, ta = result["total_before_s"], result["total_after_s"]
    identical = sum(r["outputs"] == "identical" for r in rows)
    slow = sorted(rows, key=lambda r: r["after_median_s"] - r["before_median_s"])

    lines = [
        f"# appetiser pre-release e2e: {args.before} -> {args.after}",
        "",
        f"**Verdict: {result['verdict']}**",
        "",
        f"- Inputs: {len(rows)} files from {', '.join(map(str, args.inputs))}; {args.repeats} interleaved repeats",
        f"- Request: ingest, `{args.optimisation}`, thumbs {args.sizes}",
        f"- Outputs byte-identical: {identical}/{len(rows)} "
        f"(both failed: {sum(r['outputs'] == 'both failed' for r in rows)})",
        f"- Total of per-file median times: before {tb:.1f}s, after {ta:.1f}s "
        f"({(ta / tb - 1) * 100:+.1f}%)",
        "",
        "## Problems (failures, changed dimensions, unreadable outputs)",
        *([f"- {p}" for p in result["problems"]] or ["None."]),
        "",
        f"## Needs review (mean pixel delta > {PIXEL_MEAN_TOLERANCE})",
        *([f"- {p}" for p in result["review"]] or ["None."]),
        "",
        "## Notes (non-blocking differences)",
        *([f"- {n}" for n in result["notes"]] or ["None."]),
        "",
        "## Timing by extension (sum of medians)",
        "| ext | files | before s | after s | change |",
        "|---|---|---|---|---|",
    ]
    for ext, rs in sorted(by_ext.items()):
        b = sum(r["before_median_s"] for r in rs)
        a = sum(r["after_median_s"] for r in rs)
        lines.append(f"| {ext} | {len(rs)} | {b:.1f} | {a:.1f} | {(a / b - 1) * 100:+.1f}% |")
    lines += ["", "## Biggest per-file changes", "| file | before s | after s |", "|---|---|---|"]
    for r in slow[:5] + slow[-5:]:
        lines.append(f"| {r['file']} | {r['before_median_s']} | {r['after_median_s']} |")
    (out / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--before", required=True, help="git ref for the baseline, e.g. 3.0.0")
    p.add_argument("--after", required=True, help="git ref for the candidate")
    p.add_argument("--inputs", nargs="+", type=Path, default=[REPO / "tests/fixtures", REPO / "samples"])
    p.add_argument("--sizes", nargs="+", default=["!1024,1024", "!400,400", "!200,200", "!100,100"])
    p.add_argument("--optimisation", default="kdu_max")
    p.add_argument("--repeats", type=int, default=3)
    p.add_argument("--kdu-src", type=Path, default=REPO / "local_data/kdu_src")
    p.add_argument("--out", type=Path, default=REPO / "e2e/results" / datetime.now().strftime("%Y%m%d-%H%M%S"))
    p.add_argument("--skip-build", action="store_true", help="reuse existing appetiser-e2e:before/after images")
    args = p.parse_args()

    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    inputs = [d.resolve() for d in args.inputs]
    files = [
        (i, f.relative_to(d)) for i, d in enumerate(inputs)
        for f in sorted(d.rglob("*"))
        # shortcut: raw_* are appetiser's own intermediates (see tests/fixtures/.gitignore); a real input with that prefix is skipped
        if f.is_file() and not f.name.startswith((".", "raw_"))
    ]
    print(f"{len(files)} input files", flush=True)

    tags = {
        label: f"appetiser-e2e:{label}" if args.skip_build else build_image(ref, label, out)
        for label, ref in zip(LABELS, (args.before, args.after))
    }
    records = []
    try:
        urls = {}
        for label in LABELS:
            # appetiser writes raw_*.tiff beside the source, so each build gets its own writable copy
            staged = [out / f"input-{label}" / str(i) for i in range(len(inputs))]
            for (i, rel) in files:
                (staged[i] / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(inputs[i] / rel, staged[i] / rel)
            (out / label).mkdir(exist_ok=True)
            urls[label] = start_container(label, tags[label], args.kdu_src.resolve(), staged, out / label)
        with (out / "results.jsonl").open("w", encoding="utf-8") as log:
            for rep in range(1, args.repeats + 1):
                for n, (i, rel) in enumerate(files):
                    # alternate which build goes first so caching/thermal effects don't favour one side
                    order = LABELS if (n + rep) % 2 else LABELS[::-1]
                    for label in order:
                        out_dir = out / label / f"rep{rep}" / f"{n:04d}"
                        out_dir.mkdir(parents=True, exist_ok=True)
                        status, payload, secs = convert(
                            urls[label], f"/e2e_in/{i}/{rel.as_posix()}", f"/e2e_out/rep{rep}/{n:04d}",
                            args.sizes, args.optimisation, f"e2e-{label}-{rep}-{n}",
                        )
                        hashes = {f.name: sha256(f) for f in sorted(out_dir.iterdir())}
                        if rep > 1:  # keep only rep 1 outputs for pixel diffs, to save disk
                            shutil.rmtree(out_dir)
                        rec = {"label": label, "rep": rep, "file": f"{inputs[i].name}/{rel.as_posix()}",
                               "status": status, "seconds": secs, "payload": payload, "hashes": hashes,
                               "out_dir": out / label / "rep1" / f"{n:04d}"}
                        records.append(rec)
                        log.write(json.dumps(rec, default=str) + "\n")
                        log.flush()
                        print(f"rep{rep} {n + 1}/{len(files)} {label:6} {status} {secs:7.2f}s {rec['file']}", flush=True)
    finally:
        stop_containers()
        for label in LABELS:
            shutil.rmtree(out / f"input-{label}", ignore_errors=True)

    result = compare(records)
    write_report(result, args, out)
    print(f"\nReport: {out / 'report.md'}")
    sys.exit(1 if result["verdict"] == "NO-GO" else 0)


def _self_check():
    ok = {"width": 10, "height": 5, "jp2": "/e2e_out/rep1/0000/out.jp2", "thumbs": []}
    def rec(label, file, status, hashes, payload=ok):
        return {"label": label, "file": file, "status": status, "seconds": 1.0,
                "payload": payload, "hashes": hashes, "out_dir": Path(".")}
    same = [rec("before", "a.jpg", 200, {"out.jp2": "x"}), rec("after", "a.jpg", 200, {"out.jp2": "x"})]
    assert compare(same)["verdict"] == "GO"
    broke = [rec("before", "b.jpg", 200, {}), rec("after", "b.jpg", 500, {}, "boom")]
    assert compare(broke)["verdict"] == "NO-GO"
    both = [rec("before", "c.tif", 500, {}, "x"), rec("after", "c.tif", 422, {}, "y")]
    assert compare(both)["rows"][0]["outputs"] == "both failed"
    resized = [rec("before", "d.png", 200, {}), rec("after", "d.png", 200, {}, {**ok, "width": 11})]
    assert compare(resized)["verdict"] == "NO-GO"
    print("self-check ok")


if __name__ == "__main__":
    _self_check() if sys.argv[1:] == ["--self-check"] else main()
