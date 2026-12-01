#!/usr/bin/env python3
"""Send a bounded inference burst and optionally sample vLLM queue gauges."""

import argparse
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from http.client import HTTPException
import re
from threading import Event
from time import monotonic

from osac_inference_client import (
    add_inference_auth,
    endpoint,
    gateway_request,
    https_option,
    inference_access_token,
    json_response,
    request,
)


PROMPTS = (
    "Compare two policies for scheduling short and long jobs. Use a worked example.",
    "Design a dashboard that distinguishes timeouts, rejections and cancellations.",
    "Explain how prefill, decode and queueing each affect time to first token.",
    "Explain how to estimate capacity during an inference provider outage.",
    "Give a worked example of Simpson's paradox using inference latency.",
    "Design a rollout that verifies recovery with workload and capacity checks.",
)
QUEUE_GAUGE = re.compile(r"^vllm:num_requests_(running|waiting)(?:\{[^}]*\})?\s+(\d+(?:\.\d+)?)\s*(?:$|\s)")


def queue_sample(args):
    try:
        status, body = request("GET", args.metrics_url, ca=args.metrics_ca,
                               timeout=2, allow_loopback=True)
        if status != 200:
            return None
        values = {}
        for line in body.decode().splitlines():
            match = QUEUE_GAUGE.match(line)
            if match:
                name, value = match.groups()
                values[name] = values.get(name, 0) + float(value)
        if values.keys() == {"running", "waiting"}:
            return values
    except (OSError, HTTPException, RuntimeError, ValueError):
        pass
    return None


def completion(number, args, token, start):
    topic = PROMPTS[(number - 1) % len(PROMPTS)]
    payload = {
        "model": args.model,
        "messages": [{"role": "user", "content": f"Exercise {number}. {topic}"}],
        "max_tokens": args.max_tokens,
        "stream": False,
    }
    if args.min_tokens is not None:
        payload["min_tokens"] = args.min_tokens
    start.wait()
    started = monotonic()
    try:
        status, body = gateway_request(args, token, "/chat/completions", payload,
                                       local=args.local_port is not None, timeout=args.timeout)
        if status != 200:
            return number, f"HTTP {status}", 0, 0, monotonic() - started
        data = json_response("Chat completion", status, body)
        if not data["choices"]:
            raise RuntimeError("No completion choice")
        usage = data.get("usage") or {}
        return number, "HTTP 200", usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0), monotonic() - started
    except (OSError, HTTPException, RuntimeError, ValueError, KeyError, TypeError) as error:
        return number, type(error).__name__, 0, 0, monotonic() - started


def run_burst(args, token):
    peak = None
    successes = input_tokens = output_tokens = 0
    start = Event()
    with ThreadPoolExecutor(max_workers=args.requests) as pool:
        pending = {pool.submit(completion, n, args, token, start) for n in range(1, args.requests + 1)}
        print(f"{datetime.now(timezone.utc).isoformat(timespec='seconds')}  "
              f"Sending {args.requests} requests to {args.model}, "
              f"up to {args.max_tokens} completion tokens each.", flush=True)
        start.set()
        sample_after = monotonic() + 1
        while pending:
            finished, pending = wait(pending, timeout=1, return_when=FIRST_COMPLETED)
            for future in finished:
                number, status, sent, received, elapsed = future.result()
                print(f"#{number:02d}  {status}  {elapsed:5.1f}s  tokens in={sent} out={received}", flush=True)
                if status == "HTTP 200":
                    successes += 1
                    input_tokens += sent
                    output_tokens += received
            if pending and args.metrics_url and monotonic() >= sample_after:
                sample = queue_sample(args)
                sample_after = monotonic() + 1
                if sample:
                    peak = sample if peak is None else {name: max(peak[name], value) for name, value in sample.items()}
                    print(f"vLLM running={sample['running']:g} waiting={sample['waiting']:g}", flush=True)
    print(f"{successes}/{args.requests} HTTP 200; {input_tokens} input and {output_tokens} output tokens.")
    if peak:
        print(f"Sampled vLLM peaks: running={peak['running']:g} waiting={peak['waiting']:g}.")
    elif args.metrics_url:
        print("No vLLM queue samples were read during the burst.")
    return int(successes != args.requests)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--base-url", type=https_option, help="Inference API base, typically ending in /v1")
    target.add_argument("--local-port", type=int, help="Port of an existing loopback port-forward")
    parser.add_argument("--gateway-ca")
    parser.add_argument("--model", required=True, help="Advertised model ID")
    parser.add_argument("--requests", type=int, default=12, help="Concurrent requests, up to 40")
    parser.add_argument("--max-tokens", type=int, default=256, help="Maximum output per request")
    parser.add_argument("--min-tokens", type=int, help="Optional vLLM minimum output per request")
    parser.add_argument("--timeout", type=int, default=120, help="Per-request timeout in seconds")
    parser.add_argument("--metrics-url", help="Optional, separately reachable vLLM metrics URL")
    parser.add_argument("--metrics-ca", help="CA PEM for an HTTPS metrics endpoint")
    add_inference_auth(parser)
    args = parser.parse_args()
    if not (1 <= args.requests <= 40 and 1 <= args.max_tokens <= 4096 and 1 <= args.timeout <= 300):
        parser.error("Use 1–40 requests, 1–4096 output tokens and a 1–300 second timeout")
    if args.min_tokens is not None and not 0 <= args.min_tokens <= args.max_tokens:
        parser.error("--min-tokens must be between zero and --max-tokens")
    local = args.local_port is not None
    if local:
        if not 1 <= args.local_port <= 65535:
            parser.error("--local-port must be between 1 and 65535")
        origin = f"http://127.0.0.1:{args.local_port}"
        args.base_url = origin + "/v1"
        args.metrics_url = args.metrics_url or origin + "/metrics"
    if args.metrics_url:
        endpoint(args.metrics_url, allow_loopback=True)
    token = inference_access_token(args, parser, local=local)
    models = json_response("Model preflight", *gateway_request(args, token, "/models", local=local, timeout=10))
    if args.model not in {entry["id"] for entry in models["data"]}:
        parser.exit(1, "The requested model is absent from the model list. No burst sent.\n")
    return run_burst(args, token)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, HTTPException, RuntimeError, ValueError, KeyError, TypeError) as error:
        message = str(error) if isinstance(error, RuntimeError) else type(error).__name__
        raise SystemExit(f"Inference burst failed: {message}") from None
