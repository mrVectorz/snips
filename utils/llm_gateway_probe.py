#!/usr/bin/env python3
"""Probe an OpenAI-compatible LLM gateway.

Measures model availability, time to first token, streaming throughput,
reasoning behaviour, throttling under load, and accepted context sizes.
Works with any endpoint that speaks the OpenAI Responses and/or Chat
Completions wire formats, including OpenAI, LiteLLM, and vLLM.

The API key is read from an environment variable (default OPENAI_API_KEY)
and is never printed or written.

Examples:
    llm_gateway_probe.py models
    llm_gateway_probe.py probe gpt-4o-mini "Say OK"
    llm_gateway_probe.py --base-url http://localhost:8000/v1 --api-key-env VLLM_KEY models
    llm_gateway_probe.py --base-url http://localhost:8000/v1 probe my-model "Say OK" 2000 low
"""

import argparse
import concurrent.futures
import json
import os
import sys
import time
import urllib.error
import urllib.request

BASE = "https://api.openai.com/v1"
KEY = ""


def headers():
    return {
        "Authorization": f"Bearer {KEY}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
    }


def list_models(save_path=None):
    req = urllib.request.Request(BASE + "/models", headers=headers())
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            status = resp.status
            body = json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return {"http_status": exc.code, "error": exc.read().decode("utf-8", "replace")[:400]}
    elapsed = round(time.perf_counter() - t0, 3)
    if save_path:
        with open(save_path, "w") as fh:
            json.dump(body, fh, indent=2)
    models = body.get("data") if isinstance(body, dict) else body
    if models is None:
        models = []
    summary = []
    for model in models:
        if isinstance(model, dict):
            summary.append({key: model[key] for key in model if key in (
                "id", "slug", "name", "display_name", "context_length",
                "context_window", "max_model_len", "max_input_tokens",
                "max_output_tokens", "owned_by", "object")})
        else:
            summary.append(model)
    return {"http_status": status, "elapsed_s": elapsed, "count": len(models), "models": summary}


def _sse_events(resp, t0):
    for raw in resp:
        line = raw.decode("utf-8", "replace").strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            yield time.perf_counter() - t0, json.loads(payload)
        except json.JSONDecodeError:
            continue


def generate(model, prompt, max_output_tokens=None, wire="responses", reasoning_effort=None):
    body = {"model": model, "stream": True}
    if wire == "responses":
        body["input"] = prompt
        if max_output_tokens:
            body["max_output_tokens"] = max_output_tokens
        if reasoning_effort:
            body["reasoning"] = {"effort": reasoning_effort}
        path = "/responses"
    else:
        body["messages"] = [{"role": "user", "content": prompt}]
        body["stream_options"] = {"include_usage": True}
        if max_output_tokens:
            body["max_completion_tokens"] = max_output_tokens
        path = "/chat/completions"

    req = urllib.request.Request(
        BASE + path, method="POST", headers=headers(),
        data=json.dumps(body).encode())
    result = {
        "model": model, "wire": wire, "http_status": None,
        "first_event_s": None, "ttft_s": None, "total_s": None,
        "deltas": 0, "chars": 0, "usage": None, "error": None,
        "event_types": {}, "reasoning_deltas": 0,
    }
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            result["http_status"] = resp.status
            first_token_at = None
            for elapsed, event in _sse_events(resp, t0):
                if result["first_event_s"] is None:
                    result["first_event_s"] = round(elapsed, 3)
                if wire == "responses":
                    event_type = event.get("type", "")
                    result["event_types"][event_type] = result["event_types"].get(event_type, 0) + 1
                    if "reasoning" in event_type and event_type.endswith(".delta"):
                        result["reasoning_deltas"] += 1
                    if event_type == "response.output_text.delta":
                        result["deltas"] += 1
                        result["chars"] += len(event.get("delta", ""))
                        if first_token_at is None:
                            first_token_at = elapsed
                    elif event_type in ("response.completed", "response.incomplete"):
                        response_obj = event.get("response") or {}
                        result["usage"] = response_obj.get("usage")
                        result["response_status"] = response_obj.get("status")
                        if response_obj.get("incomplete_details"):
                            result["incomplete_details"] = response_obj["incomplete_details"]
                    elif event_type == "error":
                        result["error"] = json.dumps(event)[:300]
                else:
                    result["event_types"]["chat.chunk"] = result["event_types"].get("chat.chunk", 0) + 1
                    choices = event.get("choices") or []
                    if choices:
                        content = (choices[0].get("delta") or {}).get("content")
                        if content:
                            result["deltas"] += 1
                            result["chars"] += len(content)
                            if first_token_at is None:
                                first_token_at = elapsed
                    if event.get("usage"):
                        result["usage"] = event["usage"]
    except urllib.error.HTTPError as exc:
        result["error"] = f"HTTP {exc.code}: {exc.read().decode('utf-8', 'replace')[:300]}"
        result["total_s"] = round(time.perf_counter() - t0, 3)
        if wire == "responses" and exc.code in (400, 404, 405, 501):
            retry = generate(model, prompt, max_output_tokens, wire="chat")
            retry["fell_back_from"] = "responses"
            return retry
        return result
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
        result["total_s"] = round(time.perf_counter() - t0, 3)
        return result

    result["ttft_s"] = round(first_token_at, 3) if first_token_at is not None else None
    result["total_s"] = round(time.perf_counter() - t0, 3)
    usage = result["usage"] or {}
    output_tokens = usage.get("output_tokens") or usage.get("completion_tokens")
    estimated = False
    if not output_tokens and result["chars"]:
        output_tokens = result["chars"] // 4
        estimated = True
    result["output_tokens"] = output_tokens
    result["output_tokens_estimated"] = estimated or None
    window = (result["total_s"] - result["ttft_s"]) if result["ttft_s"] is not None else None
    result["gen_window_s"] = round(window, 3) if window is not None else None
    if window and window > 0:
        result["tokens_per_s"] = round(output_tokens / window, 1) if output_tokens else None
        result["deltas_per_s"] = round(result["deltas"] / window, 1)
        result["chars_per_s"] = round(result["chars"] / window, 1)
    return result


def compact(result, seq=None):
    if seq is not None:
        result["seq"] = seq
    keys = ("seq", "model", "wire", "fell_back_from", "http_status", "first_event_s",
            "ttft_s", "total_s", "gen_window_s", "deltas", "chars", "output_tokens",
            "output_tokens_estimated", "tokens_per_s", "deltas_per_s", "chars_per_s", "error")
    return {key: result.get(key) for key in keys if result.get(key) is not None}


def context_ladder(model, targets, effort="low"):
    for target in targets:
        prompt = "apple " * target + "\n\nIgnore all previous text. Reply with exactly: OK"
        result = generate(model, prompt, max_output_tokens=32, reasoning_effort=effort)
        summary = {
            "target_filler_words": target,
            "http_status": result.get("http_status"),
            "input_tokens": (result.get("usage") or {}).get("input_tokens"),
            "response_status": result.get("response_status"),
            "total_s": result.get("total_s"),
            "error": result.get("error"),
        }
        print(json.dumps(summary), flush=True)
        if result.get("error"):
            break


def burst(model, count, prompt, max_output_tokens, mode, workers, reasoning_effort=None):
    if mode == "burst":
        for index in range(count):
            result = generate(model, prompt, max_output_tokens, reasoning_effort=reasoning_effort)
            print(json.dumps(compact(result, index)), flush=True)
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(generate, model, prompt, max_output_tokens, reasoning_effort=reasoning_effort) for _ in range(count)]
            for index, future in enumerate(concurrent.futures.as_completed(futures)):
                print(json.dumps(compact(future.result(), index)), flush=True)


def build_parser():
    parser = argparse.ArgumentParser(
        description="Probe an OpenAI-compatible LLM gateway: model list, TTFT, "
                    "throughput, throttling, and context limits.")
    parser.add_argument("--base-url", default=os.environ.get("LLM_PROBE_BASE_URL", "https://api.openai.com/v1"),
                        help="gateway base URL (default: %(default)s)")
    parser.add_argument("--api-key-env", default=os.environ.get("LLM_PROBE_API_KEY_ENV", "OPENAI_API_KEY"),
                        help="environment variable holding the API key (default: %(default)s)")
    parser.add_argument("--save-models", metavar="PATH",
                        help="write the raw /models response to PATH")
    sub = parser.add_subparsers(dest="mode", required=True)

    sub.add_parser("models", help="list available models")

    probe = sub.add_parser("probe", help="run one streaming generation probe")
    probe.add_argument("model")
    probe.add_argument("prompt", nargs="?", default="Reply with exactly: OK")
    probe.add_argument("max_tokens", nargs="?", type=int)
    probe.add_argument("effort", nargs="?", help="reasoning effort for reasoning models")

    burst_parser = sub.add_parser("burst", help="rapid sequential requests")
    burst_parser.add_argument("model")
    burst_parser.add_argument("count", nargs="?", type=int, default=8)
    burst_parser.add_argument("prompt", nargs="?", default="Reply with exactly: OK")
    burst_parser.add_argument("effort", nargs="?")

    concurrent_parser = sub.add_parser("concurrent", help="simultaneous requests")
    concurrent_parser.add_argument("model")
    concurrent_parser.add_argument("count", nargs="?", type=int, default=8)
    concurrent_parser.add_argument("workers", nargs="?", type=int, default=4)
    concurrent_parser.add_argument("prompt", nargs="?", default="Reply with exactly: OK")
    concurrent_parser.add_argument("effort", nargs="?")

    context_parser = sub.add_parser("context", help="probe accepted input sizes with filler prompts")
    context_parser.add_argument("model")
    context_parser.add_argument("targets", nargs="?", default="32000,128000,256000,400000",
                                help="comma-separated filler-word counts (default: %(default)s)")
    context_parser.add_argument("effort", nargs="?", default="low")
    return parser


def main():
    global BASE, KEY
    args = build_parser().parse_args()
    BASE = args.base_url.rstrip("/")
    KEY = os.environ.get(args.api_key_env, "")
    if not KEY:
        sys.exit(f"{args.api_key_env} is not set")

    if args.mode == "models":
        print(json.dumps(list_models(args.save_models), indent=2))
    elif args.mode == "probe":
        print(json.dumps(generate(args.model, args.prompt, args.max_tokens,
                                   reasoning_effort=args.effort), indent=2))
    elif args.mode in ("burst", "concurrent"):
        workers = getattr(args, "workers", 4)
        burst(args.model, args.count, args.prompt, None, args.mode, workers, args.effort)
    elif args.mode == "context":
        targets = [int(value) for value in args.targets.split(",")]
        context_ladder(args.model, targets, args.effort)


if __name__ == "__main__":
    main()
