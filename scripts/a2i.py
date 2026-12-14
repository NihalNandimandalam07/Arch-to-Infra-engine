#!/usr/bin/env python3
"""a2i: command-line client for the engine API (DESIGN.md §5).

Every request is signed (SigV4) with your AWS credentials, so the API knows who you are.

    export A2I_API_URL=$(terraform -chdir=infra output -raw api_url)
    uv run scripts/a2i.py submit diagram.png --env dev --prefix shop --owner platform-team --wait
    uv run scripts/a2i.py status <job_id>
    uv run scripts/a2i.py wait <job_id>
    uv run scripts/a2i.py ir <job_id> -o ir.json --diagram diagram.png
    uv run scripts/a2i.py review <job_id> --accept --ir ir.json --answer q_id="answer"
    uv run scripts/a2i.py review <job_id> --reject --reason "why"

Credentials come from the usual AWS sources. With `aws login` (SSO) sessions, export them first:
    eval "$(aws configure export-credentials --format env)"; unset AWS_PROFILE
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

import boto3
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest

FINAL = {"AWAITING_REVIEW", "REVIEWED", "REJECTED", "FAILED"}
FILENAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._()-]{0,199}$")


class ApiError(Exception):
    def __init__(self, status: int, body: dict[str, Any]):
        self.status, self.body = status, body
        super().__init__(f"{status} {body.get('error', '')}: {body.get('message', '')}")


class Client:
    def __init__(self, api_url: str, region: str):
        self.api = api_url.rstrip("/")
        self.region = region
        creds = boto3.Session(region_name=region).get_credentials()
        if creds is None:
            sys.exit(
                "No AWS credentials. Run:\n"
                '  eval "$(aws configure export-credentials --format env)"; unset AWS_PROFILE'
            )
        self.creds = creds.get_frozen_credentials()

    def call(self, method: str, path: str, body: Any = None) -> dict[str, Any]:
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"} if data else {}
        req = AWSRequest(method=method, url=self.api + path, data=data, headers=headers)
        SigV4Auth(self.creds, "execute-api", self.region).add_auth(req)
        status, text = _http(method, self.api + path, data, dict(req.headers))
        try:
            out = json.loads(text) if text else {}
        except json.JSONDecodeError:
            out = {"error": "bad_response", "message": text[:300]}
        if status >= 400:
            raise ApiError(status, out)
        return out


def _http(method: str, url: str, data: bytes | None, headers: dict[str, str]) -> tuple[int, str]:
    if not url.startswith("https://"):
        raise SystemExit(f"refusing non-HTTPS URL: {url}")
    req = urllib.request.Request(url, data=data, method=method, headers=headers)  # noqa: S310
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:  # noqa: S310 (https only)
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


def _download(url: str) -> tuple[int, bytes]:
    if not url.startswith("https://"):
        raise SystemExit(f"refusing non-HTTPS URL: {url}")
    try:
        with urllib.request.urlopen(url, timeout=60) as resp:  # noqa: S310 (https only)
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, b""


def _upload(upload: dict[str, Any], path: Path) -> None:
    """Send the presigned S3 POST form: every field, then the file last."""
    boundary = uuid.uuid4().hex
    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
        for k, v in upload["fields"].items()
    ]
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="diagram"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n".encode()
        + path.read_bytes()
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode())
    status, text = _http(
        "POST",
        upload["url"],
        b"".join(parts),
        {"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    if status != 204:
        raise SystemExit(f"upload failed: HTTP {status}\n{text[:500]}")


# --- output ---------------------------------------------------------------------------------


def _print_job(job: dict[str, Any]) -> None:
    print(f"job        {job['job_id']}")
    print(f"status     {job['status']}  (updated {job.get('updated_at', '?')})")
    d = job.get("deployment", {})
    print(f"deployment {d.get('name_prefix')}/{d.get('environment')} in {d.get('region')}")
    if job.get("failure"):
        f = job["failure"]
        print(f"failure    {f.get('stage')}: {f.get('code')} - {f.get('message')}")
    if job.get("extraction"):
        e = job["extraction"]
        print(
            f"extraction {e.get('resources')} resources, {e.get('links')} links, "
            f"{e.get('questions')} questions ({e.get('blocking_questions')} blocking), "
            f"{e.get('attempts')} attempt(s), {round(e.get('duration_ms', 0) / 1000)} s"
        )
    if job.get("review_request"):
        r = job["review_request"]
        sent = r.get("notified_at") or "not yet"
        print(
            f"review     requested {r.get('requested_at')}, email {sent}, due {r.get('expires_at')}"
        )
    if job.get("review"):
        r = job["review"]
        who = r.get("reviewed_by", "")
        print(
            f"decision   {r.get('decision')} {('by ' + who) if who else ''} "
            f"at {r.get('reviewed_at')}"
        )
        if r.get("reason"):
            print(f"reason     {r['reason']}")


def _print_questions(questions: list[dict[str, Any]]) -> None:
    for q in sorted(questions, key=lambda q: q["severity"] != "blocking"):
        print(f"  [{q['severity']}] {q['id']}: {q['text']}")
        if q.get("related_ids"):
            print(f"      about: {', '.join(q['related_ids'])}")


def _print_api_error(exc: ApiError) -> None:
    print(f"error: {exc}", file=sys.stderr)
    for d in exc.body.get("details", [])[:50]:
        code = f" [{d['code']}]" if d.get("code") else ""
        print(f"  {d.get('path', '')}{code}: {d.get('message', '')}", file=sys.stderr)


# --- commands -------------------------------------------------------------------------------


def cmd_submit(c: Client, a: argparse.Namespace) -> None:
    path = Path(a.file)
    if not path.is_file():
        raise SystemExit(f"no such file: {path}")
    name = path.name if FILENAME.match(path.name) else f"diagram{path.suffix.lower()}"
    tags = dict(t.split("=", 1) for t in a.tag)
    deployment = {
        "region": a.region,
        "environment": a.env,
        "name_prefix": a.prefix,
        "owner": a.owner,
        "tags": tags,
    }
    job = c.call("POST", "/jobs", {"filename": name, "deployment": deployment})
    _upload(job["upload"], path)
    print(f"submitted {path} as job {job['job_id']}")
    if a.wait:
        cmd_wait(c, argparse.Namespace(job_id=job["job_id"], timeout=a.timeout))


def cmd_status(c: Client, a: argparse.Namespace) -> None:
    job = c.call("GET", f"/jobs/{a.job_id}")
    if a.json:
        print(json.dumps(job, indent=2))
    else:
        _print_job(job)


def cmd_wait(c: Client, a: argparse.Namespace) -> None:
    deadline, last = time.time() + a.timeout, None
    while True:
        job = c.call("GET", f"/jobs/{a.job_id}")
        if job["status"] != last:
            print(f"{time.strftime('%H:%M:%S')} {job['status']}", flush=True)
            last = job["status"]
        if job["status"] in FINAL or time.time() > deadline:
            break
        time.sleep(5)
    print()
    _print_job(job)


def cmd_ir(c: Client, a: argparse.Namespace) -> None:
    out = c.call("GET", f"/jobs/{a.job_id}/ir?stage={a.stage}")
    target = Path(a.output or f"ir-{a.job_id[:8]}-{a.stage}.json")
    target.write_text(json.dumps(out["ir"], indent=2) + "\n")
    ir = out["ir"]
    print(f"wrote {target}: {a.stage} IR of job {a.job_id} ({out['status']})")
    print(
        f"  {len(ir['resources'])} resources, {len(ir['links'])} links, "
        f"{len(ir['groups'])} groups, {len(ir['questions'])} questions"
    )
    if out.get("open_questions"):
        print("open questions:")
        _print_questions(out["open_questions"])
    if a.diagram and out.get("diagram"):
        status, data = _download(out["diagram"]["url"])
        if status != 200:
            raise SystemExit(f"diagram download failed: HTTP {status}")
        Path(a.diagram).write_bytes(data)
        print(f"wrote {a.diagram} (the image the model read)")


def cmd_review(c: Client, a: argparse.Namespace) -> None:
    if a.accept == a.reject:
        raise SystemExit("choose exactly one of --accept or --reject")
    if a.reject:
        if not a.reason:
            raise SystemExit("--reject needs --reason")
        body: dict[str, Any] = {"decision": "reject", "reason": a.reason}
    else:
        if not a.ir:
            raise SystemExit("--accept needs --ir FILE (the edited IR)")
        answers = {}
        for item in a.answer:
            qid, sep, text = item.partition("=")
            if not sep or not text.strip():
                raise SystemExit(f"--answer must be QUESTION_ID=TEXT, got {item!r}")
            answers[qid.strip()] = text.strip()
        body = {"decision": "accept", "ir": json.loads(Path(a.ir).read_text())}
        if answers:
            body["answers"] = answers
    if a.notes:
        body["notes"] = a.notes

    out = c.call("POST", f"/jobs/{a.job_id}/review", body)
    print(out["message"])
    if out.get("changes"):
        for kind, ids in out["changes"].items():
            if ids:
                print(f"  {kind}: {', '.join(ids)}")
    for w in out.get("warnings", []):
        print(f"  warning [{w['code']}] {w['path']}: {w['message']}")


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="a2i", description=__doc__.split("\n")[0])
    p.add_argument("--api", default=os.environ.get("A2I_API_URL"), help="API base URL")
    p.add_argument("--aws-region", default=os.environ.get("AWS_REGION", "us-east-1"))
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("submit", help="create a job and upload a diagram")
    s.add_argument("file")
    s.add_argument("--env", required=True, choices=["dev", "test", "prod"])
    s.add_argument("--prefix", required=True, help="name_prefix for generated resources")
    s.add_argument("--owner", required=True)
    s.add_argument("--region", default="us-east-1", help="deployment region")
    s.add_argument("--tag", action="append", default=[], metavar="KEY=VALUE")
    s.add_argument("--wait", action="store_true", help="wait until review is needed or it fails")
    s.add_argument("--timeout", type=int, default=900)
    s.set_defaults(func=cmd_submit)

    s = sub.add_parser("status", help="show a job")
    s.add_argument("job_id")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("wait", help="wait until a job needs review, is reviewed, or fails")
    s.add_argument("job_id")
    s.add_argument("--timeout", type=int, default=900)
    s.set_defaults(func=cmd_wait)

    s = sub.add_parser("ir", help="download a job's IR (and optionally the diagram)")
    s.add_argument("job_id")
    s.add_argument("-o", "--output", help="where to write the IR (default ir-<job>-<stage>.json)")
    s.add_argument("--stage", choices=["extracted", "reviewed"], default="extracted")
    s.add_argument("--diagram", metavar="FILE", help="also save the normalised diagram PNG")
    s.set_defaults(func=cmd_ir)

    s = sub.add_parser("review", help="accept or reject a job's extracted IR")
    s.add_argument("job_id")
    s.add_argument("--accept", action="store_true")
    s.add_argument("--reject", action="store_true")
    s.add_argument("--ir", help="the edited IR file (with --accept)")
    s.add_argument(
        "--answer", action="append", default=[], metavar="QUESTION_ID=TEXT", help="repeatable"
    )
    s.add_argument("--reason", help="why (with --reject)")
    s.add_argument("--notes", help="free-text notes stored with the review")
    s.set_defaults(func=cmd_review)

    a = p.parse_args(argv)
    if not a.api:
        raise SystemExit("set A2I_API_URL (terraform -chdir=infra output -raw api_url) or --api")
    try:
        a.func(Client(a.api, a.aws_region), a)
    except ApiError as exc:
        _print_api_error(exc)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
