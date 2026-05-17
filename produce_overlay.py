#!/usr/bin/env python3
"""Fetch a Speedhive session, build session_combined.csv, render the overlay video.

One command takes a MyLaps Speedhive session ID and produces a 4K chroma-key
overlay video, ready to drop into Premiere on a magenta background.

The pipeline runs three stages:

    1. Fetch  - GET /sessions/{id}/alllaptimes, /v2/sessions/{id}/lapchart, and
                /v2/sessions/{id}/classification from api2.mylaps.com (public,
                no auth). Saves laps.json, lap_chart.json, results.json.
    2. Combine - joins the three JSONs into a 30-column session_combined.csv
                 (one row per lap-crossing).
    3. Render  - hands the CSV off to render_overlay.py (sibling script) which
                 writes overlay.mov.

All outputs land in ~/speedhive/<session_id>/ by default.

Examples:
    # Full pipeline (fetch + combine + render):
    produce_overlay.py 12079425

    # Use cached JSONs already on disk (offline replay):
    produce_overlay.py 12079425 --skip-fetch

    # Just build the CSV, don't render the video:
    produce_overlay.py 12079425 --skip-render

    # Forward extra args to render_overlay.py (preview + still frame):
    produce_overlay.py 12079425 -- --end 60 --still 900
"""

from __future__ import annotations

import argparse
import csv
import json
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

API_BASE = "https://api2.mylaps.com"
ENDPOINTS = {
    "laps.json": "/sessions/{id}/alllaptimes",
    "lap_chart.json": "/v2/sessions/{id}/lapchart",
    "results.json": "/v2/sessions/{id}/classification",
}
USER_AGENT = "speedhive-overlay/1.0"
HTTP_TIMEOUT = 30.0

CSV_COLUMNS = [
    "time_of_day_ms", "race_elapsed_s", "start_number", "driver_name",
    "lap_number", "lap_time", "speed", "position_after_lap", "in_pit",
    "lead_lap", "diff_last_lap", "diff_best_lap", "lap_status",
    "section_times", "grid_position", "final_position",
    "final_position_in_class", "result_class", "best_lap", "best_time",
    "best_speed", "total_time", "laps_completed", "laps_behind_leader",
    "gap_to_leader", "result_status", "is_qualified", "session_id",
    "event_id", "org_id",
]


def fetch_json(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            body = resp.read()
    except urllib.error.HTTPError as e:
        excerpt = e.read()[:500].decode("utf-8", errors="replace")
        sys.exit(f"HTTP {e.code} from {url}\n  body: {excerpt}")
    except urllib.error.URLError as e:
        sys.exit(f"Network error fetching {url}: {e.reason}")
    return json.loads(body)


def fetch_all(session_id: int, out_dir: Path) -> None:
    for filename, path_tmpl in ENDPOINTS.items():
        url = API_BASE + path_tmpl.format(id=session_id)
        print(f"  GET {url}")
        data = fetch_json(url)
        (out_dir / filename).write_text(json.dumps(data, indent=2))


def normalize_laps(raw) -> list[dict]:
    """Return flat list of lap dicts. Each lap has driver-final `position` propagated
    from the competitor wrapper when the API returns the nested shape.
    """
    if isinstance(raw, dict):
        data = raw.get("rows", raw.get("laps", []))
    else:
        data = raw
    if not data:
        return []
    if isinstance(data[0], dict) and "laps" in data[0]:
        flat = []
        for comp in data:
            pos = comp.get("position")
            cid = comp.get("competitorId") or comp.get("id")
            sn = comp.get("startNumber")
            for lap in comp.get("laps", []):
                merged = dict(lap)
                merged.setdefault("position", pos)
                merged.setdefault("competitorId", cid)
                if sn is not None:
                    merged.setdefault("startNumber", sn)
                flat.append(merged)
        return flat
    return list(data)


def build_csv_rows(session_id: int, laps_raw, lap_chart, results) -> list[list[str]]:
    results_list = results.get("results", results) if isinstance(results, dict) else results

    by_sn: dict[int, dict] = {}
    by_final_pos: dict[int, int] = {}
    for r in results_list:
        sn = r.get("startNumber")
        if sn is None:
            continue
        sn_int = int(sn)
        by_sn[sn_int] = r
        final_pos = r.get("position")
        if final_pos is not None:
            by_final_pos[final_pos] = sn_int

    grid_map: dict[int, int] = {}
    for i, entry in enumerate(lap_chart.get("startPositions") or [], start=1):
        grid_map[int(entry["startNumber"])] = i

    pos_map: dict[tuple[int, int], int] = {}
    for slot_rows in lap_chart.get("positionRows") or []:
        for lap_idx, entry in enumerate(slot_rows):
            if lap_idx == 0:
                continue  # pre-race grid snapshot
            sn_int = int(entry["startNumber"])
            pos_map[(sn_int, lap_idx)] = entry["position"]

    laps = normalize_laps(laps_raw)
    tods = [l["timeOfDay"] for l in laps if l.get("timeOfDay")]
    if not tods:
        raise ValueError("laps payload has no timeOfDay entries")
    t0 = min(tods)
    if t0 <= 0:
        raise ValueError(f"t0_ms must be positive, got {t0}")

    event_id = lap_chart.get("eventId", "")

    rows: list[list[str]] = []
    for lap in laps:
        sn_raw = lap.get("startNumber")
        if sn_raw is not None:
            sn = int(sn_raw)
        else:
            final_pos = lap.get("position")
            sn = by_final_pos.get(final_pos)
            if sn is None:
                raise ValueError(
                    f"cannot resolve start_number for lap (position={final_pos}): {lap}"
                )
        if sn not in by_sn:
            raise ValueError(f"start_number {sn} not present in results")

        lap_num = lap["lapNumber"]
        if (sn, lap_num) not in pos_map:
            raise ValueError(
                f"(start_number={sn}, lap={lap_num}) missing from lap chart"
            )

        r = by_sn[sn]
        diff = r.get("difference") or {}
        tod = lap["timeOfDay"]
        elapsed = round((tod - t0) / 1000.0, 3)
        rows.append([
            str(tod),
            str(elapsed),
            str(sn),
            r.get("name", "") or "",
            str(lap_num),
            lap.get("lapTime", "") or "",
            str(lap.get("speed", "")),
            str(pos_map[(sn, lap_num)]),
            str(bool(lap.get("inPit"))),
            str(lap.get("leadLap", "")),
            lap.get("differenceWithLastLap", "") or "",
            lap.get("differenceWithBestLap", "") or "",
            "|".join(lap.get("status") or []),
            ";".join(lap.get("sectionTimes") or []),
            str(grid_map.get(sn, "")),
            str(r.get("position", "")),
            str(r.get("positionInClass", "")),
            r.get("resultClass", "") or "",
            str(r.get("bestLap", "")),
            r.get("bestTime", "") or "",
            str(r.get("bestSpeed", "")),
            r.get("totalTime", "") or "",
            str(r.get("numberOfLaps", "")),
            str(diff.get("lapsBehind", "")),
            diff.get("timeDifference", "") or "",
            r.get("status", "") or "",
            str(bool(r.get("isQualified"))),
            str(session_id),
            str(event_id),
            "",
        ])

    rows.sort(key=lambda row: (float(row[1]), int(row[2])))
    return rows


def write_csv(rows: list[list[str]], path: Path) -> None:
    with path.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(CSV_COLUMNS)
        w.writerows(rows)


def parse_args(argv: list[str]) -> argparse.Namespace:
    if "--" in argv:
        idx = argv.index("--")
        own_args, forwarded = argv[:idx], argv[idx + 1:]
    else:
        own_args, forwarded = argv, []
    ap = argparse.ArgumentParser(
        prog="produce_overlay.py",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Anything after a literal '--' is forwarded verbatim to "
            "render_overlay.py.\n"
            "Common forwarded flags: --start, --end, --fps, --resolution, "
            "--still, --class-colors, --bg-color, --font.\n"
            "Run `render_overlay.py --help` to see them all."
        ),
    )
    ap.add_argument(
        "session_id",
        type=int,
        metavar="SESSION_ID",
        help=("MyLaps Speedhive session ID (integer). Find it in the Speedhive "
              "session URL, e.g. speedhive.mylaps.com/sessions/12079425 -> "
              "12079425."),
    )
    ap.add_argument(
        "--out-dir",
        default=None,
        metavar="DIR",
        help=("Directory to write all artifacts into (laps.json, lap_chart.json, "
              "results.json, session_combined.csv, overlay.mov). Created if "
              "missing. Default: ~/speedhive/<SESSION_ID>/"),
    )
    ap.add_argument(
        "--skip-fetch",
        action="store_true",
        help=("Skip the API fetch stage and reuse laps.json/lap_chart.json/"
              "results.json already present in the output directory. Errors out "
              "if any of the three are missing."),
    )
    ap.add_argument(
        "--skip-render",
        action="store_true",
        help=("Stop after writing session_combined.csv. Useful for inspecting "
              "the combined data or for iterating on render settings without "
              "re-fetching."),
    )
    ns = ap.parse_args(own_args)
    ns.render_args = forwarded
    return ns


def main() -> None:
    args = parse_args(sys.argv[1:])
    out_dir = Path(args.out_dir).expanduser() if args.out_dir else \
        Path.home() / "speedhive" / str(args.session_id)
    out_dir.mkdir(parents=True, exist_ok=True)

    if args.skip_fetch:
        for filename in ENDPOINTS:
            if not (out_dir / filename).exists():
                sys.exit(f"--skip-fetch but {out_dir / filename} missing")
    else:
        print(f"Fetching session {args.session_id} → {out_dir}")
        fetch_all(args.session_id, out_dir)

    laps_raw = json.loads((out_dir / "laps.json").read_text())
    lap_chart = json.loads((out_dir / "lap_chart.json").read_text())
    results = json.loads((out_dir / "results.json").read_text())

    rows = build_csv_rows(args.session_id, laps_raw, lap_chart, results)
    csv_path = out_dir / "session_combined.csv"
    write_csv(rows, csv_path)
    print(f"Wrote {csv_path} ({len(rows)} rows)")

    if args.skip_render:
        return

    render = Path(__file__).resolve().parent / "render_overlay.py"
    if not render.exists():
        sys.exit(f"render_overlay.py not found at {render}")
    mov_path = out_dir / "overlay.mov"
    cmd = [sys.executable, str(render), str(csv_path), str(mov_path), *args.render_args]
    print("Running:", " ".join(cmd))
    subprocess.run(cmd, check=True)


if __name__ == "__main__":
    main()
