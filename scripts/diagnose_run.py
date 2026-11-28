"""Local harness diagnosis report.

Parses a runs/<run_dir> tree (results.json, trial logs, serve logs and the
audit JSONL) and prints a compact per-run attribution table: elapsed time,
turn counts, tool distribution, cache hits, length-truncation attempts and
deliverable drift. Run as: python scripts/diagnose_run.py runs/<run_dir>
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path


def _read_json(path: Path) -> dict | object | None:
    try:
        return json.loads(path.read_text(encoding="utf-8", errors="ignore"))
    except Exception:
        return None


def _find(root: Path, name: str) -> list[Path]:
    return sorted(root.rglob(name))


def diagnose(run_dir: Path) -> str:
    lines: list[str] = [f"Run: {run_dir}"]
    results = _read_json(run_dir / "results.json")
    if results is not None:
        lines.append(f"results.json: {json.dumps(results, ensure_ascii=False)[:1000]}")
    for result_file in _find(run_dir, "result.json")[:5]:
        payload = _read_json(result_file)
        preview = json.dumps(payload, ensure_ascii=False)[:1200]
        lines.append(f"{result_file.relative_to(run_dir)}: {preview}")
    tool_counts: Counter[str] = Counter()
    length_hits = 0
    cache_read = 0
    cache_total = 0
    for audit_file in _find(run_dir, "*.jsonl")[:20]:
        for line in audit_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            try:
                record = json.loads(line)
            except Exception:
                continue
            event = str(record.get("event", ""))
            data = record.get("data", {}) if isinstance(record.get("data"), dict) else {}
            if event == "tool.call":
                tool_counts[str(data.get("call", {}).get("name", "unknown"))] += 1
            if event == "model.response":
                resp = data.get("response", {})
                if isinstance(resp, dict) and resp.get("finish_reason") in {"length", "max_tokens"}:
                    length_hits += 1
                usage = resp.get("usage", {}) if isinstance(resp, dict) else {}
                if isinstance(usage, dict):
                    cache_read += int(usage.get("cache_read_tokens") or 0)
                    cache_total += int(usage.get("input_tokens") or 0)
            if "finish_reason" in str(data) and "length" in str(data):
                length_hits += 1
    lines.append(f"tool_calls: {dict(tool_counts.most_common(20)) or '{}'}")
    lines.append(f"length_truncations: {length_hits}")
    if cache_total:
        ratio = cache_read / max(1, cache_total)
        lines.append(f"cache_hit_ratio: {ratio:.2%} ({cache_read}/{cache_total})")
    for log_file in _find(run_dir, "*.log")[:5]:
        size = log_file.stat().st_size
        lines.append(f"log: {log_file.relative_to(run_dir)} ({size} bytes)")
    return "\n".join(lines)


def main() -> None:
    if len(sys.argv) < 2:
        print("usage: python scripts/diagnose_run.py runs/<run_dir>", file=sys.stderr)
        raise SystemExit(2)
    run_dir = Path(sys.argv[1])
    if not run_dir.is_dir():
        print(f"not a directory: {run_dir}", file=sys.stderr)
        raise SystemExit(2)
    print(diagnose(run_dir))


if __name__ == "__main__":
    main()
