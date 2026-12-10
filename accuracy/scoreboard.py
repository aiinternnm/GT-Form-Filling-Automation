"""Accuracy scoreboard: how well do Python and Gemini read the real order emails?

A folder of real sample emails / sheets (accuracy/samples/<case>/...) comes with the order a
person has CHECKED to be correct (accuracy/cases.json): the customer, the total quantity, the
total value and the number of lines, and whether the email cancels the order. One command runs
the real pipeline on all of them in a throw-away copy (nothing in inbox/, output/ or gemini/ is
touched, the form is never opened) and scores Python, Gemini and the two together:

    python accuracy/scoreboard.py                  # all cases; Gemini answers are cached
    python accuracy/scoreboard.py --no-gemini      # Python only (instant, no API quota)
    python accuracy/scoreboard.py --refresh-gemini # ask Gemini again for every case
    python accuracy/scoreboard.py --cases lakeshore,ginza
    python accuracy/scoreboard.py --add NAME FILE [FILE ...]   # add new emails (a draft case)
    python accuracy/scoreboard.py --verify NAME    # mark a draft case as checked by a person
    python accuracy/scoreboard.py --list

What the pipeline outcome means (per case):
    correct       the answer the pipeline would use is right (or the right thing was held back)
    held          Python and Gemini disagree, so nothing is filled (safe, a person decides)
    not automated no order was produced, the file goes to failed/ (safe)
    SILENTLY WRONG an answer that would be filled although it is wrong - this must stay at 0
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
ACC = ROOT / "accuracy"
SAMPLES = ACC / "samples"
CASES_FILE = ACC / "cases.json"
RESULTS = ACC / "results"
CACHE_FILE = RESULTS / "gemini_cache.json"
HISTORY_FILE = RESULTS / "history.jsonl"
BOARD_FILE = ACC / "SCOREBOARD.md"

for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


# --------------------------------------------------------------------------- cases


def load_cases() -> list[dict[str, Any]]:
    return json.loads(CASES_FILE.read_text(encoding="utf-8"))["cases"] if CASES_FILE.exists() else []


def save_cases(cases: list[dict[str, Any]]) -> None:
    CASES_FILE.write_text(
        json.dumps({"cases": cases}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def case_files(case: dict[str, Any]) -> list[Path]:
    return [SAMPLES / case["name"] / name for name in case["files"]]


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def money_close(a: float, b: float) -> bool:
    """A rupee-level difference is rounding (the form shows whole rupees); more is a difference."""
    return abs(a - b) <= max(5.0, 0.001 * abs(b))


# --------------------------------------------------------------------------- running


def _run_pipeline(files: list[Path], gemini: bool) -> tuple[Path, dict[str, Any]]:
    """Run main.py on a throw-away copy of `files`; returns (temp dir, info)."""
    tmp = Path(tempfile.mkdtemp(prefix="gt_accuracy_"))
    inbox = tmp / "in"
    inbox.mkdir()
    for file in files:
        if (inbox / file.name).exists():
            raise SystemExit(f"Two sample files share the name '{file.name}': rename one.")
        shutil.copy2(file, inbox / file.name)
    env = dict(os.environ)
    env.update(
        {
            "GT_OUTPUT_DIR": str(tmp / "out"),
            "GT_GEMINI_DIR": str(tmp / "gem"),
            "GT_ATTACHMENTS_DIR": str(tmp / "att"),
            "GT_GEMINI_KEY_STATE": str(ROOT / "gemini" / "key_state.json"),
            "PYTHONIOENCODING": "utf-8",
        }
    )
    if gemini:  # the API keys live in gemini/.env, which is not found when the gemini dir moves
        sys.path.insert(0, str(ROOT))
        from processing import gemini_extractor

        gemini_extractor.api_key_slots()  # loads gemini/.env into this process' environment
        env = {**os.environ, **{k: v for k, v in env.items() if k.startswith("GT_") or k == "PYTHONIOENCODING"}}
    command = [
        sys.executable, str(ROOT / "main.py"), "--input", str(inbox), "--orders", str(tmp / "orders"),
        "--reports", str(tmp / "rep"), "--logs", str(tmp / "logs"),
        "--no-fill", "--no-move", "--log-level", "ERROR",
    ]
    if not gemini:
        command.append("--no-gemini")
    done = subprocess.run(command, env=env, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=1800)
    return tmp, {"returncode": done.returncode, "stderr": done.stderr[-400:]}


def _order_summary(order: dict[str, Any]) -> dict[str, Any]:
    lines = [line for gt in order.get("gt_orders", []) for line in gt.get("order_lines", [])]
    return {
        "customer": order.get("customer") or "",
        "qty": float(order.get("total_quantity") or 0),
        "value": float(order.get("total_order_value") or 0),
        "lines": len(lines),
        "skus": sorted({str(line.get("SKU")) for line in lines}),
        "review": bool(order.get("validation", {}).get("requires_manual_review")),
    }


def _python_results(tmp: Path) -> dict[str, dict[str, Any]]:
    """file name -> {"orders": [...], "cancelled": sentence|None, "skipped": reason|None}"""
    by_file: dict[str, dict[str, Any]] = {}
    report = {}
    try:
        report = json.loads((tmp / "rep" / "processing_report.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    for unit in report.get("units", []):
        for name in unit.get("files", []):
            entry = by_file.setdefault(Path(name).name, {"orders": [], "cancelled": None, "skipped": None})
            entry["cancelled"] = entry["cancelled"] or unit.get("cancelled")
            entry["skipped"] = entry["skipped"] or unit.get("skipped")
    for path in sorted((tmp / "orders").glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        summary = _order_summary(data)
        names = {Path(s.get("filename") or s.get("path") or "").name for s in data.get("source_summary", {}).get("sources", [])}
        for name in names:
            by_file.setdefault(name, {"orders": [], "cancelled": None, "skipped": None})["orders"].append(summary)
    return by_file


def _gemini_results(tmp: Path) -> dict[str, dict[str, Any]]:
    """file name -> {"orders": [...], "model": ...} from the raw Gemini responses of the run."""
    by_file: dict[str, dict[str, Any]] = {}
    for path in sorted((tmp / "gem" / "raw_responses").glob("*.json")):
        record = json.loads(path.read_text(encoding="utf-8"))
        try:
            data = json.loads(record.get("response_text") or "{}")
        except ValueError:
            continue
        orders = []
        for order in data.get("orders", []):
            lines = [line for gt in order.get("gts", []) for line in gt.get("lines", [])]
            value = sum(
                (line.get("total_price") if line.get("total_price") is not None else (line.get("unit_price") or 0) * line.get("quantity", 0))
                for line in lines
            )
            if not lines:  # like the pipeline: a group without any SKU line is not an order
                continue
            orders.append(
                {
                    "customer": order.get("customer") or "",
                    "qty": float(sum(line.get("quantity", 0) for line in lines)),
                    "value": round(float(value), 2),
                    "lines": len(lines),
                    "cancelled": bool(order.get("cancelled")),
                }
            )
        names = [d if isinstance(d, str) else (d.get("name") or d.get("filename") or "") for d in record.get("documents", [])]
        for name in names:
            by_file[Path(name).name] = {"orders": orders, "model": record.get("model")}
    return by_file


def _gemini_key(case: dict[str, Any]) -> str:
    sys.path.insert(0, str(ROOT))
    from processing import gemini_extractor

    digest = hashlib.sha256()
    digest.update(gemini_extractor.PROMPT.encode("utf-8"))
    for file in case_files(case):
        digest.update(sha(file).encode())
    return digest.hexdigest()[:20]


def collect(cases: list[dict[str, Any]], use_gemini: bool, refresh: bool) -> dict[str, dict[str, Any]]:
    """Run the pipeline for the cases; returns case name -> {"python": ..., "gemini": ...}."""
    results: dict[str, dict[str, Any]] = {case["name"]: {} for case in cases}
    for case in cases:
        missing = [f for f in case_files(case) if not f.exists()]
        if missing:
            raise SystemExit(f"Case '{case['name']}': sample file missing: {missing[0]}")

    # 1. Python: every case in one run (fast, no network)
    files = [f for case in cases for f in case_files(case)]
    print(f"Python: reading {len(files)} sample file(s)...", flush=True)
    tmp, info = _run_pipeline(files, gemini=False)
    python_by_file = _python_results(tmp)
    shutil.rmtree(tmp, ignore_errors=True)
    for case in cases:
        merged = {"orders": [], "cancelled": None, "skipped": None}
        for file in case_files(case):
            got = python_by_file.get(file.name)
            if got:
                merged["orders"].extend(o for o in got["orders"] if o not in merged["orders"])
                merged["cancelled"] = merged["cancelled"] or got["cancelled"]
                merged["skipped"] = merged["skipped"] or got["skipped"]
        results[case["name"]]["python"] = merged
    if not use_gemini:
        return results

    # 2. Gemini: only the cases whose answer is not cached (sample files + prompt unchanged)
    cache = json.loads(CACHE_FILE.read_text(encoding="utf-8")) if CACHE_FILE.exists() else {}
    stale = []
    for case in cases:
        key = _gemini_key(case)
        hit = cache.get(case["name"])
        if hit and hit.get("key") == key and not refresh:
            hit["result"]["orders"] = [o for o in hit["result"]["orders"] if o.get("lines")]
            results[case["name"]]["gemini"] = hit["result"]
            results[case["name"]]["gemini_cached"] = True
        else:
            stale.append((case, key))
    if stale:
        print(f"Gemini: asking about {len(stale)} case(s) ({len(cases) - len(stale)} cached)...", flush=True)
        tmp, info = _run_pipeline([f for case, _ in stale for f in case_files(case)], gemini=True)
        gemini_by_file = _gemini_results(tmp)
        shutil.rmtree(tmp, ignore_errors=True)
        for case, key in stale:
            merged: dict[str, Any] | None = None
            for file in case_files(case):
                got = gemini_by_file.get(file.name)
                if got:
                    merged = got
                    break
            results[case["name"]]["gemini"] = merged
            if merged is not None:
                cache[case["name"]] = {"key": key, "result": merged, "time": datetime.now().isoformat(timespec="seconds")}
        RESULTS.mkdir(parents=True, exist_ok=True)
        CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return results


# --------------------------------------------------------------------------- scoring


def _match(expected: dict[str, Any], actual: list[dict[str, Any]], used: set[int]) -> int | None:
    needles = [n.lower() for n in expected.get("customer_contains", [])]
    for index, order in enumerate(actual):
        if index not in used and all(n in order["customer"].lower() for n in needles):
            return index
    return None


def score_extractor(case: dict[str, Any], result: dict[str, Any] | None, kind: str) -> dict[str, Any]:
    """Checks for one extractor on one case: [(name, ok, detail)], plus the verdict."""
    expected = case["expected"]
    checks: list[tuple[str, bool, str]] = []
    if result is None:
        return {"checks": [("answered", False, "no answer")], "ok": False, "orders": []}
    orders = result["orders"]
    if expected.get("no_order"):
        checks.append(("no_order", not orders, "" if not orders else f"found {len(orders)} order(s)"))
    else:
        used: set[int] = set()
        for want in expected["orders"]:
            label = "/".join(want["customer_contains"])
            index = _match(want, orders, used)
            if index is None:
                checks.append((f"{label}: found", False, "order missing" if not orders else f"customers: {[o['customer'] for o in orders]}"))
                continue
            used.add(index)
            got = orders[index]
            checks.append((f"{label}: customer", True, ""))
            checks.append((f"{label}: qty", got["qty"] == want["qty"], f"{got['qty']:g} != {want['qty']:g}"))
            checks.append((f"{label}: value", money_close(got["value"], want["value"]), f"{got['value']:,.2f} != {want['value']:,.2f}"))
            checks.append((f"{label}: lines", got["lines"] == want["lines"], f"{got['lines']} != {want['lines']}"))
            if kind == "python" and want.get("skus"):
                checks.append((f"{label}: skus", set(got["skus"]) == set(want["skus"]), "different SKU set"))
        extra = [o for i, o in enumerate(orders) if i not in used]
        checks.append(("no extra orders", not extra, f"extra: {[o['customer'] for o in extra]}"))
    if expected.get("cancelled"):
        if kind == "python":
            flagged = bool(result.get("cancelled"))
        else:
            flagged = any(o.get("cancelled") for o in orders)
        checks.append(("cancellation spotted", flagged, "not spotted"))
    return {"checks": checks, "ok": all(ok for _, ok, _ in checks), "orders": orders}


def _agree(python: list[dict[str, Any]], gemini: list[dict[str, Any]]) -> bool:
    if len(python) != len(gemini):
        return False
    pairs = zip(sorted(python, key=lambda o: o["qty"]), sorted(gemini, key=lambda o: o["qty"]))
    return all(p["qty"] == g["qty"] and money_close(p["value"], g["value"]) for p, g in pairs)


def pipeline_outcome(case: dict[str, Any], py: dict[str, Any], gem: dict[str, Any] | None) -> tuple[str, str]:
    """(outcome, detail): what the two extractors together would do with this case."""
    expected = case["expected"]
    p_orders = py["orders"]
    g_orders = gem["orders"] if gem else []
    if expected.get("cancelled"):
        spotted = bool(py.get("cancelled")) or any(o.get("cancelled") for o in g_orders)
        return ("correct", "cancellation spotted: not filled") if spotted else ("SILENTLY WRONG", "cancelled order would be filled")
    if expected.get("no_order"):
        if not p_orders and not g_orders:
            return "correct", "no order, as expected"
        return "SILENTLY WRONG", "an order would be filled from a file that has none"
    if not p_orders and not g_orders:
        return "not automated", "neither produced an order"
    if p_orders and g_orders and not _agree(p_orders, g_orders):
        return "held", "Python and Gemini disagree: a person decides"
    used, kind = (p_orders, "python") if p_orders else (g_orders, "gemini")
    if gem is not None and p_orders and g_orders:
        kind = "python"  # they agree: Python's order is the one used
    verdict = score_extractor({**case, "expected": {**expected, "cancelled": False}}, {"orders": used}, kind)
    if verdict["ok"]:
        return "correct", f"{kind} order is right" + (" (Gemini agrees)" if p_orders and g_orders else "")
    first = next((d for _, ok, d in verdict["checks"] if not ok), "")
    return "SILENTLY WRONG", f"{kind}: {first}"


def evaluate(cases: list[dict[str, Any]], results: dict[str, dict[str, Any]], use_gemini: bool) -> list[dict[str, Any]]:
    rows = []
    for case in cases:
        res = results[case["name"]]
        py = score_extractor(case, res["python"], "python")
        gem = score_extractor(case, res.get("gemini"), "gemini") if use_gemini else None
        outcome = pipeline_outcome(case, res["python"], res.get("gemini")) if use_gemini else None
        rows.append({"case": case, "python": py, "gemini": gem, "outcome": outcome, "cached": res.get("gemini_cached", False),
                     "model": (res.get("gemini") or {}).get("model")})
    return rows


# --------------------------------------------------------------------------- reporting

ICON = {"correct": "✅", "held": "🟡", "not automated": "⚪", "SILENTLY WRONG": "❌"}


def _cell(score: dict[str, Any] | None) -> str:
    if score is None:
        return "-"
    if score["ok"]:
        return "✅"
    first = next((f"{name}: {detail}" for name, ok, detail in score["checks"] if not ok), "")
    return f"❌ {first}"


def _field_accuracy(rows: list[dict[str, Any]], who: str) -> tuple[int, int]:
    checks = [c for row in rows if row[who] for c in row[who]["checks"]]
    return sum(1 for _, ok, _ in checks if ok), len(checks)


def render(rows: list[dict[str, Any]], use_gemini: bool) -> str:
    verified = [r for r in rows if r["case"].get("verified", True)]
    draft = [r for r in rows if not r["case"].get("verified", True)]
    out: list[str] = []
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    out.append(f"# Accuracy scoreboard ({stamp})\n")

    def table(group: list[dict[str, Any]]) -> None:
        head = "| Case | Python | " + ("Gemini | Pipeline outcome |" if use_gemini else "")
        out.append(head)
        out.append("|---|---|" + ("---|---|" if use_gemini else ""))
        for row in group:
            line = f"| {row['case']['name']} | {_cell(row['python'])} |"
            if use_gemini:
                outcome, detail = row["outcome"]
                line += f" {_cell(row['gemini'])} | {ICON[outcome]} {outcome}: {detail} |"
            out.append(line)
        out.append("")

    if verified:
        out.append(f"## Checked cases ({len(verified)})\n")
        table(verified)
        out.append("### Totals\n")
        for who in ("python", "gemini") if use_gemini else ("python",):
            ok_cases = sum(1 for r in verified if r[who]["ok"])
            ok_checks, all_checks = _field_accuracy(verified, who)
            out.append(f"- **{who.capitalize()}**: {ok_cases}/{len(verified)} cases fully right; "
                       f"{ok_checks}/{all_checks} fields right ({100 * ok_checks / max(all_checks, 1):.1f} %)")
        if use_gemini:
            counts: dict[str, int] = {}
            for r in verified:
                counts[r["outcome"][0]] = counts.get(r["outcome"][0], 0) + 1
            out.append("- **Pipeline (both together)**: " + ", ".join(f"{ICON[k]} {k}: {v}" for k, v in counts.items()))
            wrong = counts.get("SILENTLY WRONG", 0)
            out.append(f"- **Silently wrong: {wrong}** " + ("(good: nothing wrong would be filled)" if wrong == 0 else "<- these must be fixed"))
        out.append("")
    if draft:
        out.append(f"## Draft cases, not yet checked by a person ({len(draft)})\n")
        out.append("The expected values come from the extractors themselves, so a pass only means they agree.\n")
        table(draft)
    return "\n".join(out)


def save_history(rows: list[dict[str, Any]], use_gemini: bool) -> None:
    verified = [r for r in rows if r["case"].get("verified", True)]
    entry: dict[str, Any] = {"time": datetime.now().isoformat(timespec="seconds"), "cases": len(verified)}
    for who in ("python", "gemini") if use_gemini else ("python",):
        ok_checks, all_checks = _field_accuracy(verified, who)
        entry[who] = {"cases_ok": sum(1 for r in verified if r[who]["ok"]), "fields_ok": ok_checks, "fields": all_checks}
    if use_gemini:
        entry["silently_wrong"] = sum(1 for r in verified if r["outcome"][0] == "SILENTLY WRONG")
    RESULTS.mkdir(parents=True, exist_ok=True)
    with HISTORY_FILE.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


# --------------------------------------------------------------------------- adding cases


def add_case(name: str, files: list[str], use_gemini: bool) -> None:
    folder = SAMPLES / name
    folder.mkdir(parents=True, exist_ok=True)
    names = []
    for raw in files:
        source = Path(raw)
        shutil.copy2(source, folder / source.name)
        names.append(source.name)
    draft = {"name": name, "files": names, "verified": False, "note": "draft: expected values come from the extractors",
             "expected": {"orders": []}}
    results = collect([draft], use_gemini, refresh=True)[name]
    py, gem = results["python"], results.get("gemini")
    source = gem if gem and gem["orders"] else py
    orders = source["orders"] if source else []
    cases = [c for c in load_cases() if c["name"] != name]
    if not orders:
        draft["expected"] = {"no_order": True}
    else:
        draft["expected"] = {
            "orders": [
                {"customer_contains": [o["customer"].split("(")[0].strip().lower()[:24]], "qty": o["qty"], "value": o["value"], "lines": o["lines"]}
                for o in orders
            ]
        }
    if py.get("cancelled") or (gem and any(o.get("cancelled") for o in gem["orders"])):
        draft["expected"]["cancelled"] = True
    cases.append(draft)
    save_cases(cases)
    print(f"\nDraft case '{name}' written to accuracy/cases.json (verified: false).")
    for who, res in (("Python", py), ("Gemini", gem)):
        if res is None:
            continue
        print(f"  {who}: " + (", ".join(f"{o['customer']} qty {o['qty']:g} value {o['value']:,.2f} lines {o['lines']}" for o in res['orders']) or "no order"))
    print("Check these numbers against the email; fix cases.json if needed, then run: "
          f"python accuracy/scoreboard.py --verify {name}")


# --------------------------------------------------------------------------- main


def main() -> int:
    parser = argparse.ArgumentParser(description="Accuracy scoreboard for Python and Gemini order reading")
    parser.add_argument("--no-gemini", action="store_true", help="score Python only (no API calls)")
    parser.add_argument("--refresh-gemini", action="store_true", help="ask Gemini again, ignore the cache")
    parser.add_argument("--cases", help="comma separated case names (default: all)")
    parser.add_argument("--list", action="store_true", help="list the cases")
    parser.add_argument("--add", nargs="+", metavar=("NAME", "FILE"), help="add a draft case: NAME FILE [FILE ...]")
    parser.add_argument("--verify", metavar="NAME", help="mark a draft case as checked by a person")
    args = parser.parse_args()

    cases = load_cases()
    if args.list:
        for case in cases:
            flag = "checked" if case.get("verified", True) else "DRAFT  "
            print(f"{flag}  {case['name']:28} {', '.join(case['files'])[:90]}")
        return 0
    if args.verify:
        for case in cases:
            if case["name"] == args.verify:
                case["verified"] = True
                case.pop("note", None)
        save_cases(cases)
        print(f"'{args.verify}' is now a checked case.")
        return 0
    if args.add:
        if len(args.add) < 2:
            parser.error("--add needs a NAME and at least one FILE")
        add_case(args.add[0], args.add[1:], use_gemini=not args.no_gemini)
        return 0

    if args.cases:
        wanted = {name.strip() for name in args.cases.split(",")}
        cases = [c for c in cases if c["name"] in wanted]
    if not cases:
        print("No cases. Add some with: python accuracy/scoreboard.py --add NAME FILE ...")
        return 1
    use_gemini = not args.no_gemini
    results = collect(cases, use_gemini, args.refresh_gemini)
    rows = evaluate(cases, results, use_gemini)
    board = render(rows, use_gemini)
    print("\n" + board)
    if not args.cases:  # a partial run must not overwrite the full scoreboard
        BOARD_FILE.write_text(board + "\n", encoding="utf-8")
        save_history(rows, use_gemini)
        print(f"Saved to {BOARD_FILE.relative_to(ROOT)} and accuracy/results/history.jsonl")
    wrong = [r for r in rows if use_gemini and r["outcome"][0] == "SILENTLY WRONG"]
    return 2 if wrong else 0


if __name__ == "__main__":
    sys.exit(main())
