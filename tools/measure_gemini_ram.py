"""
measure_gemini_ram.py — Measures the memory footprint of the google.genai
client during extended use to detect possible memory leaks.

Usage:
    python tools/measure_gemini_ram.py

Requires: psutil
    pip install psutil   (if not already installed)

Behavior:
  1. Measures process RSS before any google.genai import
  2. Imports google.genai + creates Client → measures RSS (delta = client footprint)
  3. Makes 50 real calls to gemini-2.5-flash with a prompt similar to the one
     the bot uses in classifier.py (management-message classification).
  4. Measures RSS every 10 calls. Reports total and per-call delta.
  5. Final diagnosis:
       <5MB total growth               → STABLE (no detectable leak)
       5-20MB                          → MODERATE GROWTH (monitor)
       >20MB                           → POSSIBLE LEAK (investigate)

Cost of the test: 50 Gemini Flash calls. At the bot's typical 30 calls/day,
this consumes ~1.5 days of your quota. Free tier 1500 RPD = plenty.

The script does NOT touch MT5 or Telegram. It only imports config to read the API key.
"""

import gc
import os
import sys
from pathlib import Path

# Allow importing config from the project root
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    import psutil
except ImportError:
    print("ERROR: psutil not installed.")
    print("Install with:  pip install psutil")
    sys.exit(1)


def get_rss_mb(proc: psutil.Process) -> float:
    """RSS = Resident Set Size in MB. Physical memory used by the process."""
    return proc.memory_info().rss / 1024 / 1024


def main() -> int:
    proc = psutil.Process(os.getpid())

    print("=" * 60)
    print("  Memory footprint measurement: google.genai")
    print("=" * 60)

    # Baseline: only Python + stdlib + psutil + sys.path setup
    rss_baseline = get_rss_mb(proc)
    print(f"\n[1/4] RSS baseline (without importing genai): {rss_baseline:6.1f} MB")

    # Import config (lightweight, only reads .env)
    import config
    rss_after_config = get_rss_mb(proc)
    print(f"[2/4] RSS after 'import config':          {rss_after_config:6.1f} MB "
          f"(+{rss_after_config - rss_baseline:.1f})")

    if not getattr(config, "GOOGLE_API_KEY", None):
        print("\nERROR: config.GOOGLE_API_KEY not configured in .env")
        return 1

    # Import google.genai and create client (this loads the heavy deps:
    # httpx, pydantic, google-auth, anyio, websockets, tenacity, ...).
    from google import genai
    rss_after_import = get_rss_mb(proc)
    print(f"[3/4] RSS after 'from google import genai': {rss_after_import:6.1f} MB "
          f"(+{rss_after_import - rss_after_config:.1f})")

    client = genai.Client(api_key=config.GOOGLE_API_KEY)
    rss_after_client = get_rss_mb(proc)
    print(f"[4/4] RSS after genai.Client():           {rss_after_client:6.1f} MB "
          f"(+{rss_after_client - rss_after_import:.1f})")

    # Realistic prompt (similar to the classifier's legacy _PROMPT_TEMPLATE).
    # We use a message the local regex does NOT capture to force a Gemini call
    # (in production this would be a fallback; here we call it directly).
    prompt = (
        "You are a trading signal classifier for a gold (XAUUSD) Telegram channel. "
        "The message MAY contain MULTIPLE actions. Return a JSON ARRAY of every "
        "action present. Respond ONLY with valid JSON, no extra text or markdown.\n\n"
        "Message: \"Gold is reacting nicely from our zone, secure profits if you "
        "are satisfied with the move\"\n\n"
        "Available actions:\n"
        "- CLOSE_ALL: close all positions\n"
        "- CLOSE_FIRST: close first/oldest entries\n"
        "- CLOSE_AT_TP: close at specific TP (1..5)\n"
        "- MOVE_SL_TO_BE: move stop loss to breakeven\n"
        "- MOVE_SL_TO_PRICE: move stop loss to specific price\n"
        "- INFORMATIONAL: no action needed (status, commentary)\n\n"
        "JSON format: [{\"action\": \"X\", \"price\": null_or_number, "
        "\"confidence\": 0.0_to_1.0}]\n\n"
        "If purely informational, return [{\"action\": \"INFORMATIONAL\", "
        "\"price\": null, \"confidence\": 1.0}].\n"
        "If you cannot understand, return []."
    )

    n_total = 50
    batch_size = 10
    n_batches = n_total // batch_size

    print(f"\n{'=' * 60}")
    print(f"  Launching {n_total} calls to gemini-2.5-flash in {n_batches} "
          f"batches of {batch_size}")
    print(f"{'=' * 60}\n")

    rss_after_warmup = rss_after_client
    measurements: list[tuple[int, float]] = [(0, rss_after_warmup)]
    errors = 0

    for b in range(n_batches):
        for i in range(batch_size):
            n = b * batch_size + i + 1
            try:
                resp = client.models.generate_content(
                    model="gemini-2.5-flash",
                    contents=prompt,
                )
                _ = resp.text  # force deserialization
            except Exception as e:
                errors += 1
                if errors <= 3:
                    print(f"  Call #{n} ERROR: {type(e).__name__}: {e}")
                elif errors == 4:
                    print(f"  ... (suppressing further errors, total at the end)")

        # Force GC so measurements are fair (do not inflate with garbage
        # that would be collected anyway).
        gc.collect()
        rss = get_rss_mb(proc)
        n_calls = (b + 1) * batch_size
        measurements.append((n_calls, rss))

        delta_total = rss - rss_after_warmup
        delta_per_call = delta_total / n_calls if n_calls else 0
        print(f"  Batch {b + 1}/{n_batches} ({n_calls:>3} calls): "
              f"RSS={rss:6.1f} MB  "
              f"(+{delta_total:+5.1f} total, {delta_per_call:+0.3f} MB/call)")

    print(f"\n{'=' * 60}")
    print(f"  Summary")
    print(f"{'=' * 60}")
    print(f"\n  RSS baseline (Python only):        {rss_baseline:6.1f} MB")
    print(f"  RSS with genai imported + Client:  {rss_after_client:6.1f} MB  "
          f"(+{rss_after_client - rss_baseline:.1f})")

    final_rss = measurements[-1][1]
    growth = final_rss - rss_after_warmup
    growth_per_call = growth / n_total if n_total else 0
    growth_per_1k = growth_per_call * 1000

    print(f"  RSS after {n_total} calls:           {final_rss:6.1f} MB  "
          f"(+{growth:+.1f} since post-Client)")
    print(f"\n  Growth rate: {growth_per_call:+.3f} MB/call  →  "
          f"{growth_per_1k:+.1f} MB / 1000 calls")

    if errors > 0:
        print(f"\n  Gemini errors: {errors}/{n_total} ({errors / n_total * 100:.0f}%)")

    print(f"\n{'=' * 60}")
    print(f"  Diagnosis")
    print(f"{'=' * 60}")

    if growth < 5:
        print("\n  ✓ STABLE — growth <5MB after 50 calls.")
        print("    No detectable leak. A global Gemini client is safe in")
        print("    continuous production. OK to proceed to Step 1.")
        return 0
    elif growth < 20:
        print(f"\n  ⚠ MODERATE GROWTH — {growth:.1f}MB in 50 calls.")
        print(f"    Production estimate (30 calls/day): "
              f"{growth_per_call * 30:.1f}MB/day → "
              f"{growth_per_call * 30 * 30:.0f}MB/month.")
        print("    Does not block Step 1, but monitor in production. If it grows to")
        print("    >500MB after several weeks, close and recreate the client periodically.")
        return 0
    else:
        print(f"\n  ✗ POSSIBLE LEAK — {growth:.1f}MB in 50 calls.")
        print(f"    Production estimate (30 calls/day): "
              f"{growth_per_call * 30:.1f}MB/day → "
              f"{growth_per_call * 30 * 30:.0f}MB/month.")
        print(f"    Would exhaust the VM's 4GB in {3000 / growth_per_call / 30:.0f} days.")
        print("\n    STOP before Step 1. Report this output to the assistant.")
        print("    Possible causes: httpx connection pool not released, retained")
        print("    response objects, dependencies caching responses.")
        return 1


if __name__ == "__main__":
    sys.exit(main())
