"""Translate scoped Envoy OTLP logs into OpenMeter CloudEvents."""
import hashlib
import json
import logging
import os
import re
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ASSIGNMENTS = json.loads(Path("/etc/usage/assignments.json").read_text())
OPENMETER = os.environ["OPENMETER_URL"].rstrip("/")
SOURCE = os.environ["CLOUDEVENT_SOURCE"]
MAX_BYTES = 1024 * 1024
MODEL = os.environ["MAAS_MODEL"]
EVENT_TYPE = "maas.inference.completed.v1"

def events(batch):
    for resource in batch.get("resourceLogs", []):
        for scope in resource.get("scopeLogs", []):
            for record in scope.get("logRecords", []):
                yield record

def event_for(record):
    attrs = {item["key"]: item["value"].get("stringValue", "")
             for item in record.get("attributes", [])}
    binding = ASSIGNMENTS.get(attrs.get("subscription"))
    if not binding or attrs.get("response_code") != "200":
        return None

    usage_id = attrs.get("completion_id", "")
    if not re.fullmatch(r"[A-Za-z0-9._:-]{8,200}", usage_id):
        raise ValueError("missing or invalid completion id")
    values = [attrs.get(k, "") for k in ("tokens_prompt", "tokens_completion", "tokens_total")]
    if not all(re.fullmatch(r"[0-9]{1,12}", value) for value in values):
        raise ValueError("missing token counts")
    prompt, completion, total = map(int, values)
    if total != prompt + completion or total == 0:
        raise ValueError("invalid token sum")
    nanos = int(record["timeUnixNano"])
    timestamp = datetime.fromtimestamp(nanos // 1_000_000_000, tz=timezone.utc)
    event_id = hashlib.sha256(
        f"{binding['tenant_id']}\n{binding['project_id']}\n{MODEL}\n{usage_id}".encode()
    ).hexdigest()
    return {
        "specversion": "1.0", "type": EVENT_TYPE, "source": SOURCE, "id": event_id,
        "subject": binding["tenant_id"], "time": timestamp.isoformat(),
        "datacontenttype": "application/json",
        "data": {"project_id": binding["project_id"], "model": MODEL,
                 "input_tokens": prompt, "output_tokens": completion, "total_tokens": total},
    }

def send_batch(batch):
    payload = json.dumps(batch).encode()
    request = Request(f"{OPENMETER}/api/v1/events", data=payload, method="POST",
                      headers={"Content-Type": "application/cloudevents-batch+json"})
    with urlopen(request, timeout=10) as response:
        if response.status not in (200, 202, 204):
            raise ValueError("unexpected OpenMeter ingest status")

class Receiver(BaseHTTPRequestHandler):
    def log_message(self, _format, *args):
        pass

    def reply(self, status, body=None):
        data = json.dumps(body or {}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.reply(200 if self.path == "/healthz" else 404)

    def do_POST(self):
        if self.path != "/v1/logs":
            self.reply(404)
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= MAX_BYTES:
                self.reply(413)
                return
            rows = list(events(json.loads(self.rfile.read(size))))
        except (ValueError, TypeError, AttributeError):
            self.reply(400)
            return

        batch = []
        for row in rows:
            try:
                event = event_for(row)
                if event:
                    batch.append(event)
            except (KeyError, TypeError, ValueError, OverflowError) as err:
                logging.warning("Rejected usage record (%s)", type(err).__name__)
        try:
            if batch:
                send_batch(batch)
                logging.info("Accepted %d completion event(s)", len(batch))
        except (HTTPError, URLError, TimeoutError, ValueError) as err:
            logging.error("OpenMeter ingest failed (%s)", type(err).__name__)
            self.reply(503)
            return
        self.reply(200)

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ThreadingHTTPServer(("127.0.0.1", 8080), Receiver).serve_forever()
