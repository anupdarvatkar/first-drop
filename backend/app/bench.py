"""Gemini latency benchmark (SPEC Phase 1 AC).

    python -m app.bench --list
    python -m app.bench --models gemini-2.5-flash <other-model> --runs 10

Measures time to first token and total time per reply, using the same client settings
(temperature, token cap, thinking budget) and prompt as live calls. Each model gets one
unmeasured warm-up call first.
"""

import argparse
import asyncio
import statistics
import time

from google import genai
from google.genai import types

from app.agents.base import load_prompt
from app.config import get_settings
from app.llm.gemini import GeminiClient, describe_backend, make_genai_client

UTTERANCES = [
    "Hi, can you hear me?",
    "Driver seven, stop fourteen, nobody home.",
    "What options do I have if the parcel needs a signature?",
    "Okay thanks, what should I do now?",
]


def _pct(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(q * (len(ordered) - 1)))]


async def bench_model(
    genai_client: genai.Client, model: str, runs: int, thinking_budget: int
) -> dict[str, float]:
    client = GeminiClient(genai_client, model, thinking_budget=thinking_budget)
    system = load_prompt("echo")
    # Warm-up call (not measured): connection setup and credential fetch would otherwise
    # inflate the first sample, and only for whichever model happens to run first.
    warmup = [types.Content(role="user", parts=[types.Part(text=UTTERANCES[0])])]
    async for _ in client.stream(system, warmup):
        pass
    ttft: list[float] = []
    total: list[float] = []
    for i in range(runs):
        text = UTTERANCES[i % len(UTTERANCES)]
        history = [types.Content(role="user", parts=[types.Part(text=text)])]
        start = time.perf_counter()
        first: float | None = None
        async for _ in client.stream(system, history):
            first = first or time.perf_counter()
        end = time.perf_counter()
        ttft.append(((first or end) - start) * 1000)
        total.append((end - start) * 1000)
    return {
        "ttft_p50": statistics.median(ttft),
        "ttft_p95": _pct(ttft, 0.95),
        "total_p50": statistics.median(total),
        "total_p95": _pct(total, 0.95),
    }


async def list_models(client: genai.Client, vertex: bool) -> None:
    # Vertex lists tuned models by default; query_base=True lists Google's publisher models,
    # which don't report supported_actions, so filter on the name only there.
    config = types.ListModelsConfig(query_base=True) if vertex else None
    async for model in await client.aio.models.list(config=config):
        name = model.name or ""
        actions = model.supported_actions or []
        if "gemini" in name and (vertex or "generateContent" in actions):
            print(name)


async def main() -> None:
    parser = argparse.ArgumentParser(description="Benchmark Gemini first-token latency")
    parser.add_argument("--list", action="store_true", help="list Gemini models you can use")
    parser.add_argument("--models", nargs="+", default=[])
    parser.add_argument("--runs", type=int, default=10)
    parser.add_argument("--thinking-budget", type=int, default=None)
    args = parser.parse_args()
    settings = get_settings()
    error = settings.gemini_config_error()
    if error:
        raise SystemExit(f"Gemini is not configured in .env: {error}")
    client = make_genai_client(settings)
    backend = describe_backend(settings)

    if args.list:
        await list_models(client, vertex=settings.google_genai_use_vertexai)
        return

    budget = (
        settings.gemini_thinking_budget if args.thinking_budget is None else args.thinking_budget
    )
    print(" ".join(f"{k}={v}" for k, v in backend.items()), f"runs={args.runs}", end=" ")
    print(f"thinking_budget={budget}")
    print(f"{'model':40} {'ttft p50':>9} {'ttft p95':>9} {'total p50':>10} {'total p95':>10}")
    for model in args.models:
        r = await bench_model(client, model, args.runs, budget)
        print(
            f"{model:40} {r['ttft_p50']:9.0f} {r['ttft_p95']:9.0f} "
            f"{r['total_p50']:10.0f} {r['total_p95']:10.0f}"
        )


if __name__ == "__main__":
    asyncio.run(main())
