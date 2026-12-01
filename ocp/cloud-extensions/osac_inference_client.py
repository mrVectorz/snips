#!/usr/bin/env python3
"""Discover an inference endpoint in OSAC or make an OpenAI-compatible call."""

import argparse
import getpass
from http.client import HTTPConnection, HTTPException, HTTPSConnection
import json
import logging
import os
from pathlib import Path
import re
import ssl
import subprocess
import sys
from time import monotonic
from urllib.parse import urlencode, urlsplit
import warnings


MAX_RESPONSE = 2 * 1024 * 1024
LOG = logging.getLogger(__name__)


def endpoint(value, allow_loopback=False):
    url = urlsplit(value)
    port = url.port
    secure = url.scheme == "https"
    local = allow_loopback and url.scheme == "http" and url.hostname in {"127.0.0.1", "::1"}
    if (not (secure or local) or not url.hostname or url.username is not None or port == 0
            or any(c in value for c in "?#\\") or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value)):
        raise ValueError("Use an HTTPS URL without embedded credentials, a query or a fragment")
    return url


def https_option(value):
    try:
        endpoint(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from None
    return value


def read_credential(path):
    with path.open() as stream:
        value = stream.read(65537).strip()
    if not value or len(value) > 65536 or "\n" in value or "\r" in value:
        raise RuntimeError("Expected one non-empty credential in the supplied file")
    return value


def request(method, url, *, ca=None, token=None, data=None, content_type=None,
            timeout=30, allow_loopback=False):
    target = endpoint(url, allow_loopback)
    if token and target.scheme != "https":
        raise RuntimeError("An access token requires HTTPS")
    headers = {}
    if token:
        headers["Authorization"] = "Bearer " + token
    if content_type:
        headers["Content-Type"] = content_type
    if target.scheme == "https":
        port = target.port or 443
        LOG.info("Opening HTTPS connection to %s:%d (CA trust: %s)", target.hostname, port,
              ca or "system trust")
        connection = HTTPSConnection(target.hostname, port, timeout=timeout,
                                     context=ssl.create_default_context(cafile=ca))
    else:
        connection = HTTPConnection(target.hostname, target.port or 80, timeout=timeout)
    try:
        connection.connect()
        if target.scheme == "https":
            LOG.info("TLS verified (%s)", connection.sock.version())
        LOG.info("%s %s", method, url)
        if token:
            LOG.info("Authorization: Bearer [redacted]")
        if content_type:
            LOG.info("Content-Type: %s", content_type)
        started = monotonic()
        connection.request(method, target.path or "/", body=data, headers=headers)
        response = connection.getresponse()
        LOG.info("HTTP %d in %.2fs", response.status, monotonic() - started)
        body = response.read(MAX_RESPONSE + 1)
        if len(body) > MAX_RESPONSE:
            raise RuntimeError("Response exceeded the size limit")
        return response.status, body
    finally:
        connection.close()


def json_response(operation, status, body):
    if status != 200:
        raise RuntimeError(f"{operation} returned HTTP {status}")
    return json.loads(body)


def add_inference_auth(parser):
    parser.add_argument("--token-url", type=https_option, help="OAuth token URL")
    parser.add_argument("--token-ca", type=Path, help="CA PEM for the token endpoint")
    parser.add_argument("--client-id", help="OAuth client ID")
    parser.add_argument("--scope", help="Space-separated OAuth scope")
    credential = parser.add_mutually_exclusive_group()
    credential.add_argument("--secret-file", type=Path, help="Read the client secret from a private file")
    credential.add_argument("--prompt-secret", action="store_true", help="Read the client secret from the terminal")
    credential.add_argument("--bearer-file", type=Path, help="Read an existing access token")


def inference_access_token(args, parser, *, local=False):
    has_oauth = any((args.token_url, args.token_ca, args.client_id, args.scope,
                     args.secret_file, args.prompt_secret))
    if local:
        if args.bearer_file or has_oauth:
            parser.error("The local tunnel mode takes no OAuth options")
        return None
    if args.bearer_file:
        if has_oauth:
            parser.error("Use either --bearer-file or the OAuth login options")
        token = read_credential(args.bearer_file)
    else:
        if not (args.token_url and args.client_id and (args.secret_file or args.prompt_secret)):
            parser.error("Supply --bearer-file or --token-url, --client-id and a client secret source")
        if args.secret_file:
            LOG.info("Reading the client secret from a supplied file")
            secret = read_credential(args.secret_file)
        else:
            with open("/dev/tty", "w") as terminal, warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                secret = getpass.getpass("OAuth client secret: ", stream=terminal)
            if not secret:
                raise RuntimeError("An empty client secret was supplied")
        form = {"grant_type": "client_credentials", "client_id": args.client_id,
                "client_secret": secret}
        if args.scope:
            form["scope"] = args.scope
        LOG.info("OAuth client-credentials login for %s (client secret redacted)", args.client_id)
        status, body = request("POST", args.token_url, ca=args.token_ca,
                               data=urlencode(form).encode(),
                               content_type="application/x-www-form-urlencoded")
        response = json_response("OAuth token request", status, body)
        token = response["access_token"]
        LOG.info("Access token received (lifetime: %s seconds)", response.get("expires_in", "unspecified"))
    if not token or any(char.isspace() for char in token):
        raise RuntimeError("Invalid access token")
    return token


def discover(args):
    origin = args.fulfillment_url.rstrip("/")
    url = endpoint(origin)
    if url.path:
        raise RuntimeError("Fulfillment URL must be an HTTPS origin without a path")
    target = url.netloc if url.port is not None else f"{url.netloc}:443"
    expression = json.dumps({"filter": f"this.id == {json.dumps(args.tenant)}"})
    command = [args.grpcurl, "-protoset", str(args.protoset), "-expand-headers", "-max-time", "15"]
    if args.fulfillment_ca:
        command.extend(["-cacert", str(args.fulfillment_ca)])
    command.extend(["-H", "authorization: Bearer ${OSAC_ACCESS_TOKEN}", "-d", expression, target,
                    "osac.public.v1.Tenants/List"])
    LOG.info("POST %s/osac.public.v1.Tenants/List (gRPC over TLS)", origin)
    LOG.info("Authorization: Bearer [redacted]")
    LOG.info("Request %s", expression)
    token = read_credential(args.bearer_file)
    if any(char.isspace() for char in token):
        raise RuntimeError("Invalid access token")
    start = monotonic()
    result = subprocess.run(command, env=dict(os.environ, OSAC_ACCESS_TOKEN=token),
                            capture_output=True, text=True, timeout=20)
    if result.returncode:
        match = re.search(r"^\s*Code: (\w+)", result.stderr, flags=re.MULTILINE)
        suffix = f" (gRPC {match[1]})" if match else ""
        raise RuntimeError(f"OSAC tenant discovery failed{suffix}")
    rows = json.loads(result.stdout).get("items", [])
    LOG.info("gRPC OK in %.2fs (%d tenant records)", monotonic() - start, len(rows))
    if len(rows) != 1 or rows[0].get("id") != args.tenant:
        raise RuntimeError("Requested tenant was not uniquely visible")
    attributes = rows[0]["metadata"].get("annotations", {})
    base_url = attributes.get(args.url_annotation)
    model = attributes.get(args.model_annotation)
    if not base_url or not model:
        raise RuntimeError("The tenant record has no inference URL or model annotation")
    endpoint(base_url)
    if args.expected_base_url and base_url.rstrip("/") != args.expected_base_url.rstrip("/"):
        raise RuntimeError("Discovered URL differs from the approved inference endpoint")
    print(json.dumps({"tenant": args.tenant, "base_url": base_url, "model": model}))


def gateway_request(args, token, path, payload=None, *, local=False, timeout=30):
    url = args.base_url.rstrip("/") + path
    if payload is None:
        return request("GET", url, ca=args.gateway_ca, token=token, allow_loopback=local, timeout=timeout)
    LOG.info("Chat body includes model %s, max_tokens=%d and user message [redacted]",
          payload["model"], payload["max_tokens"])
    return request("POST", url, ca=args.gateway_ca, token=token, allow_loopback=local, timeout=timeout,
                   data=json.dumps(payload).encode(), content_type="application/json")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    discovery = commands.add_parser("discover", help="Read one tenant from the public OSAC API")
    discovery.add_argument("--tenant", required=True)
    discovery.add_argument("--fulfillment-url", type=https_option, required=True)
    discovery.add_argument("--fulfillment-ca", type=Path)
    discovery.add_argument("--protoset", type=Path, required=True)
    discovery.add_argument("--grpcurl", default="grpcurl")
    discovery.add_argument("--bearer-file", type=Path, required=True, help="Read the OSAC CLI access token")
    discovery.add_argument("--url-annotation", default="inference.example.org/base-url")
    discovery.add_argument("--model-annotation", default="inference.example.org/model")
    discovery.add_argument("--expected-base-url", type=https_option)
    models = commands.add_parser("models", help="List model IDs at the inference endpoint")
    chat = commands.add_parser("chat", help="Submit a single chat completion")
    for command in (discovery, models, chat):
        command.add_argument("--quiet", action="store_true", help="Suppress the request trace")
    for command in (models, chat):
        command.add_argument("--base-url", required=True, type=https_option, help="Inference API base, typically ending in /v1")
        command.add_argument("--gateway-ca", type=Path)
        add_inference_auth(command)
    chat.add_argument("--model", required=True, help="Model ID reported by the gateway")
    chat.add_argument("--max-tokens", type=int, default=128)
    chat.add_argument("--stdin", action="store_true", help="Read the prompt from standard input")
    chat.add_argument("--thinking", action=argparse.BooleanOptionalAction,
                      help="Set the optional vLLM chat template thinking flag")
    args = parser.parse_args()
    if not args.quiet:
        logging.basicConfig(level=logging.INFO, format="[inference] %(message)s")
    if args.command == "discover":
        discover(args)
        return
    if args.command == "models":
        token = inference_access_token(args, models)
        result = json_response("Model list", *gateway_request(args, token, "/models"))
        print("\n".join(item["id"] for item in result["data"]))
        return
    if args.max_tokens < 1:
        chat.error("--max-tokens must be positive")
    prompt = sys.stdin.read(8193) if args.stdin else "Reply with a brief greeting."
    if not prompt.strip() or len(prompt) > 8192:
        chat.error("The prompt must contain 1 to 8192 characters")
    token = inference_access_token(args, chat)
    payload = {"model": args.model, "messages": [{"role": "user", "content": prompt}],
               "max_tokens": args.max_tokens}
    if args.thinking is not None:
        payload["chat_template_kwargs"] = {"enable_thinking": args.thinking}
    result = json_response("Chat completion", *gateway_request(args, token, "/chat/completions", payload))
    choice = result["choices"][0]
    LOG.info("Completion finish reason: %s", choice.get("finish_reason"))
    usage = result.get("usage")
    if usage:
        LOG.info("Token usage: %s prompt, %s completion", usage.get("prompt_tokens"), usage.get("completion_tokens"))
    print(choice["message"]["content"])


if __name__ == "__main__":
    try:
        main()
    except (OSError, HTTPException, RuntimeError, ValueError, subprocess.SubprocessError,
            KeyError, IndexError, TypeError, getpass.GetPassWarning) as error:
        message = str(error) if isinstance(error, RuntimeError) else type(error).__name__
        raise SystemExit(f"Inference request failed: {message}") from None
