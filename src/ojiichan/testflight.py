"""TestFlight crash feedback from App Store Connect, forwarded to Rustrak.

When a TestFlight tester's app crashes, iOS offers to send the crash report to
the developer. Apple keeps that report in App Store Connect; it never reaches
the app's own Sentry/Rustrak SDK, because a crash such as a RunningBoard kill
(``0xdead10cc``, ``0x8badf00d``) terminates the process before the SDK can
record anything. This module reads those reports through the App Store Connect
API (``betaFeedbackCrashSubmissions``) and turns each one into a Sentry event
that any Sentry-compatible backend accepts.

Authentication uses an App Store Connect API key: an ES256 JWT signed with the
team key's ``.p8`` private key. Credentials resolve like every other ojiichan
secret (``config.env``): ``OJIICHAN_``-prefixed env, conventional env, then the
project-scoped vault path ``ojiichan/projects/<project>/appstoreconnect/*``.

Privacy: the tester's email address is never read into a model, so it cannot be
forwarded. The tester's free-text comment is forwarded as ``extra``.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import time
import uuid
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
import jwt

from .config import env

ASC_API_DEFAULT = "https://api.appstoreconnect.apple.com"
# Apple rejects tokens that live longer than 20 minutes.
_TOKEN_TTL = 15 * 60
_EVENT_NAMESPACE = uuid.UUID("5d0d3f0e-3a51-4c1b-9a47-1f3c2b7e0a11")

# RunningBoard / watchdog termination codes. For these the crashed thread is
# only where the main thread happened to be when the system killed the process,
# so grouping by stack would split one bug into many issues.
TERMINATION_CODES: dict[str, str] = {
    "0xdead10cc": (
        "the app held a file or SQLite lock in a shared (App Group) container "
        "while it was being suspended"
    ),
    "0x8badf00d": "watchdog: the main thread did not respond in time",
    "0xc00010ff": "the system terminated the app for thermal reasons",
    "0xbaadca11": "a VoIP push was not reported to CallKit",
    "0xbad22222": "a VoIP app was resumed too often",
    "0xdeadfa11": "the user force quit the app",
}


# --- configuration -----------------------------------------------------------


def _decode_private_key(value: str | None) -> str | None:
    """Accept PEM text or base64 of PEM (fastlane's ``..._KEY`` convention)."""
    if not value:
        return None
    text = value.strip()
    if "BEGIN" in text:
        return text.replace("\\n", "\n") + "\n"
    try:
        decoded = base64.b64decode(text, validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return text
    return decoded if "BEGIN" in decoded else text


@dataclass(frozen=True)
class AppStoreConnectConfig:
    key_id: str | None
    issuer_id: str | None
    private_key: str | None
    base_url: str = ASC_API_DEFAULT
    timeout: float = 30

    @classmethod
    def from_env(cls) -> AppStoreConnectConfig:
        # fastlane's variable names are accepted so CI that already uploads
        # builds needs no new secrets.
        key = env("APP_STORE_CONNECT_PRIVATE_KEY") or env("APP_STORE_CONNECT_API_KEY_KEY")
        path = env("APP_STORE_CONNECT_PRIVATE_KEY_PATH") or env(
            "APP_STORE_CONNECT_API_KEY_KEY_FILEPATH"
        )
        if not key and path:
            key = Path(path).expanduser().read_text(encoding="utf-8")
        return cls(
            key_id=env("APP_STORE_CONNECT_KEY_ID") or env("APP_STORE_CONNECT_API_KEY_KEY_ID"),
            issuer_id=env("APP_STORE_CONNECT_ISSUER_ID")
            or env("APP_STORE_CONNECT_API_KEY_ISSUER_ID"),
            private_key=_decode_private_key(key),
            base_url=(env("APP_STORE_CONNECT_BASE_URL", ASC_API_DEFAULT) or ASC_API_DEFAULT).rstrip(
                "/"
            ),
            timeout=float(env("APP_STORE_CONNECT_TIMEOUT", "30") or "30"),
        )


# --- App Store Connect -------------------------------------------------------


@dataclass(frozen=True)
class CrashSubmission:
    """One TestFlight crash report, without the tester's identity."""

    id: str
    created_date: str | None
    comment: str | None
    device_model: str | None
    os_version: str | None
    app_platform: str | None
    device_family: str | None
    architecture: str | None
    connection_type: str | None
    battery_percentage: int | None
    app_uptime_ms: int | None
    locale: str | None
    build_bundle_id: str | None

    @classmethod
    def from_api(cls, item: dict[str, Any]) -> CrashSubmission:
        a = item.get("attributes") or {}
        return cls(
            id=str(item["id"]),
            created_date=a.get("createdDate"),
            comment=a.get("comment"),
            device_model=a.get("deviceModel"),
            os_version=a.get("osVersion"),
            app_platform=a.get("appPlatform"),
            device_family=a.get("deviceFamily"),
            architecture=a.get("architecture"),
            connection_type=a.get("connectionType"),
            battery_percentage=a.get("batteryPercentage"),
            app_uptime_ms=a.get("appUptimeInMilliseconds"),
            locale=a.get("locale"),
            build_bundle_id=a.get("buildBundleId"),
        )

    @property
    def created_at(self) -> datetime | None:
        return _parse_iso(self.created_date)


class AppStoreConnectClient:
    """Read TestFlight crash submissions and their crash logs."""

    def __init__(
        self,
        config: AppStoreConnectConfig | None = None,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.config = config or AppStoreConnectConfig.from_env()
        missing = [
            name
            for name, value in (
                ("APP_STORE_CONNECT_KEY_ID", self.config.key_id),
                ("APP_STORE_CONNECT_ISSUER_ID", self.config.issuer_id),
                ("APP_STORE_CONNECT_PRIVATE_KEY", self.config.private_key),
            )
            if not value
        ]
        if missing:
            raise RuntimeError(
                "App Store Connect API key is incomplete; set "
                + ", ".join(missing)
                + " (env or vault appstoreconnect/key-id|issuer-id|private-key)"
            )
        self._http = httpx.Client(
            base_url=self.config.base_url, timeout=self.config.timeout, transport=transport
        )
        self._token: str | None = None
        self._token_expires = 0.0

    def _bearer(self) -> str:
        now = time.time()
        if self._token and now < self._token_expires - 60:
            return self._token
        issued = int(now)
        self._token = jwt.encode(
            {
                "iss": self.config.issuer_id,
                "iat": issued,
                "exp": issued + _TOKEN_TTL,
                "aud": "appstoreconnect-v1",
            },
            self.config.private_key,
            algorithm="ES256",
            headers={"kid": self.config.key_id, "typ": "JWT"},
        )
        self._token_expires = issued + _TOKEN_TTL
        return self._token

    def _get(self, path: str, params: dict[str, Any] | None = None) -> httpx.Response:
        return self._http.get(
            path, params=params, headers={"Authorization": f"Bearer {self._bearer()}"}
        )

    def app_id(self, bundle_id: str) -> str:
        # The filter is not exact: it also returns e.g. ``<bundle_id>.demo``.
        response = self._get(
            "/v1/apps",
            {"filter[bundleId]": bundle_id, "fields[apps]": "bundleId", "limit": 50},
        )
        response.raise_for_status()
        for item in response.json().get("data") or []:
            if (item.get("attributes") or {}).get("bundleId") == bundle_id:
                return str(item["id"])
        raise LookupError(f"no App Store Connect app with bundle id {bundle_id}")

    def _submission_pages(self, app_id: str, page_size: int) -> Iterator[dict[str, Any]]:
        path: str | None = f"/v1/apps/{app_id}/betaFeedbackCrashSubmissions"
        params: dict[str, Any] | None = {"limit": page_size, "sort": "-createdDate"}
        while path:
            response = self._get(path, params)
            response.raise_for_status()
            payload = response.json()
            yield from payload.get("data") or []
            next_url = (payload.get("links") or {}).get("next")
            path, params = (next_url, None) if next_url else (None, None)

    def crash_submissions(
        self, app_id: str, *, limit: int = 50, since: datetime | None = None
    ) -> list[CrashSubmission]:
        """Newest-first crash submissions, at most ``limit``, none older than ``since``."""
        out: list[CrashSubmission] = []
        for item in self._submission_pages(app_id, min(max(limit, 1), 200)):
            submission = CrashSubmission.from_api(item)
            created = submission.created_at
            if since and created and created < since:
                break
            out.append(submission)
            if len(out) >= limit:
                break
        return out

    def crash_log(self, submission_id: str) -> str | None:
        """The ``.ips`` text, or ``None`` once Apple no longer has the log."""
        response = self._get(f"/v1/betaFeedbackCrashSubmissions/{submission_id}/crashLog")
        if response.status_code == 404:
            return None
        response.raise_for_status()
        attributes = (response.json().get("data") or {}).get("attributes") or {}
        return attributes.get("logText")


# --- crash log parsing -------------------------------------------------------


@dataclass(frozen=True)
class Frame:
    index: int
    module: str
    address: str
    symbol: str
    offset: int | None = None
    filename: str | None = None
    lineno: int | None = None


@dataclass
class Thread:
    number: int
    name: str | None = None
    crashed: bool = False
    frames: list[Frame] = field(default_factory=list)


@dataclass
class ParsedCrash:
    header: dict[str, str]
    threads: dict[int, Thread]
    triggered_thread: int | None

    def _h(self, key: str) -> str | None:
        value = self.header.get(key)
        return value.strip() or None if value is not None else None

    @property
    def process(self) -> str | None:
        value = self._h("Process")
        return re.sub(r"\s*\[\d+\]$", "", value) if value else None

    @property
    def bundle_id(self) -> str | None:
        return self._h("Identifier")

    @property
    def app_version(self) -> str | None:
        value = self._h("Version")
        return value.split(" (")[0] if value else None

    @property
    def build(self) -> str | None:
        match = re.search(r"\(([^)]+)\)", self._h("Version") or "")
        return match.group(1) if match else None

    @property
    def os_version(self) -> str | None:
        return self._h("OS Version")

    @property
    def hardware_model(self) -> str | None:
        return self._h("Hardware Model")

    @property
    def exception_type(self) -> str | None:
        return self._h("Exception Type")

    @property
    def termination_reason(self) -> str | None:
        return self._h("Termination Reason")

    @property
    def termination_code(self) -> str | None:
        match = re.search(r"0x[0-9a-fA-F]{8}\b", self.termination_reason or "")
        return match.group(0).lower() if match else None

    @property
    def crashed_at(self) -> datetime | None:
        value = self._h("Date/Time")
        if not value:
            return None
        try:
            return datetime.strptime(value, "%Y-%m-%d %H:%M:%S.%f %z").astimezone(UTC)
        except ValueError:
            return None

    @property
    def crashed_thread(self) -> Thread | None:
        if self.triggered_thread is not None and self.triggered_thread in self.threads:
            return self.threads[self.triggered_thread]
        return next((t for t in self.threads.values() if t.crashed), None)


_HEADER_RE = re.compile(r"^([A-Za-z][A-Za-z /]*?):\s+(.*)$")
_THREAD_RE = re.compile(r"^Thread (\d+)( Crashed)?:\s*$")
_THREAD_NAME_RE = re.compile(r"^Thread (\d+) name:\s*(.*)$")
_FRAME_RE = re.compile(r"^(\d+)\s+(.+?)\s+(0x[0-9a-fA-F]+)\s+(.*)$")
_SYMBOL_RE = re.compile(r"^(.*?)(?: \+ (\d+))?(?: \(([^()]*)\))?$")


def _parse_frame(match: re.Match[str]) -> Frame:
    index, module, address, rest = match.groups()
    symbol_match = _SYMBOL_RE.match(rest.strip())
    symbol, offset, location = symbol_match.groups() if symbol_match else (rest, None, None)
    filename: str | None = None
    lineno: int | None = None
    if location and ":" in location:
        name, _, line = location.rpartition(":")
        if name:
            filename = name
            try:
                lineno = int(line) if int(line) > 0 else None
            except ValueError:
                lineno = None
    return Frame(
        index=int(index),
        module=module.strip(),
        address=address,
        symbol=(symbol or rest).strip(),
        offset=int(offset) if offset else None,
        filename=filename,
        lineno=lineno,
    )


def parse_crash_log(text: str) -> ParsedCrash:
    """Parse Apple's text crash report (``.ips`` legacy text form)."""
    header: dict[str, str] = {}
    threads: dict[int, Thread] = {}
    names: dict[int, str] = {}
    triggered: int | None = None
    current: Thread | None = None
    in_header = True

    for raw in text.splitlines():
        line = raw.rstrip()
        if name_match := _THREAD_NAME_RE.match(line):
            in_header = False
            if name_match.group(2).strip():
                names[int(name_match.group(1))] = name_match.group(2).strip()
            current = None
            continue
        if thread_match := _THREAD_RE.match(line):
            in_header = False
            number = int(thread_match.group(1))
            current = Thread(number=number, crashed=bool(thread_match.group(2)))
            threads[number] = current
            continue
        if not line.strip():
            current = None
            continue
        if current is not None:
            if frame_match := _FRAME_RE.match(line):
                current.frames.append(_parse_frame(frame_match))
            continue
        if in_header and (header_match := _HEADER_RE.match(line)):
            key, value = header_match.groups()
            if key == "Triggered by Thread":
                try:
                    triggered = int(value.strip())
                except ValueError:
                    triggered = None
            else:
                header.setdefault(key, value)

    for number, name in names.items():
        if number in threads:
            threads[number].name = name
    return ParsedCrash(header=header, threads=threads, triggered_thread=triggered)


# --- Sentry event --------------------------------------------------------------


def event_id_for(submission_id: str) -> str:
    """Stable event id per submission, so re-forwarding is idempotent."""
    return uuid.uuid5(_EVENT_NAMESPACE, f"testflight:{submission_id}").hex


def _sentry_frames(thread: Thread, process: str | None) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    for frame in reversed(thread.frames):
        entry: dict[str, Any] = {
            "function": frame.symbol,
            "package": frame.module,
            "instruction_addr": frame.address,
            "in_app": bool(process) and frame.module == process,
        }
        if frame.filename:
            entry["filename"] = frame.filename
        if frame.lineno:
            entry["lineno"] = frame.lineno
        frames.append(entry)
    return frames


def _fingerprint(crash: ParsedCrash, bundle: str | None) -> list[str]:
    code = crash.termination_code
    if code in TERMINATION_CODES:
        return ["testflight", bundle or "unknown", code]
    thread = crash.crashed_thread
    top = [f"{f.module}:{f.symbol}" for f in (thread.frames[:3] if thread else [])]
    return ["testflight", bundle or "unknown", crash.exception_type or "unknown", *top]


def _short_os(version: str | None) -> str | None:
    match = re.search(r"(\d+(?:\.\d+)+)", version or "")
    return match.group(1) if match else version


def _iso_z(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def build_sentry_event(
    submission: CrashSubmission, crash: ParsedCrash, log_text: str
) -> dict[str, Any]:
    """Map one TestFlight crash to a Sentry event (no tester identity)."""
    bundle = crash.bundle_id or submission.build_bundle_id
    code = crash.termination_code
    reason = crash.termination_reason
    meaning = TERMINATION_CODES.get(code or "")
    value = reason or crash.exception_type or "TestFlight crash"
    if meaning:
        value = f"{value}: {meaning}"
    thread = crash.crashed_thread
    exception: dict[str, Any] = {
        "type": crash.exception_type or "TestFlightCrash",
        "value": value,
        "mechanism": {"type": "testflight", "handled": False},
    }
    if thread is not None:
        exception["thread_id"] = thread.number
        exception["stacktrace"] = {"frames": _sentry_frames(thread, crash.process)}

    when = crash.crashed_at or submission.created_at or datetime.now(UTC)
    tags = {
        "testflight.submission": submission.id,
        "device.model": submission.device_model or crash.hardware_model,
        "os.version": submission.os_version or _short_os(crash.os_version),
        "termination_reason": reason,
        "exception_type": crash.exception_type,
        "connection_type": submission.connection_type,
    }
    event: dict[str, Any] = {
        "event_id": event_id_for(submission.id),
        "timestamp": _iso_z(when),
        "platform": "cocoa",
        "level": "fatal",
        "logger": "testflight",
        "environment": "testflight",
        "message": f"{value} ({crash.process or bundle})",
        "exception": {"values": [exception]},
        "threads": {
            "values": [
                {
                    "id": t.number,
                    "name": t.name,
                    "crashed": t.crashed,
                    "current": t.crashed,
                    "stacktrace": {"frames": _sentry_frames(t, crash.process)},
                }
                for t in sorted(crash.threads.values(), key=lambda t: t.number)
            ]
        },
        "fingerprint": _fingerprint(crash, bundle),
        "tags": {k: v for k, v in tags.items() if v},
        "contexts": {
            "device": {
                "model": submission.device_model or crash.hardware_model,
                "family": submission.device_family,
                "arch": submission.architecture,
                "battery_level": submission.battery_percentage,
            },
            "os": {
                "name": submission.app_platform or "iOS",
                "version": submission.os_version or _short_os(crash.os_version),
                "build": crash.os_version,
            },
            "app": {
                "app_identifier": bundle,
                "app_name": crash.process,
                "app_version": crash.app_version,
                "app_build": crash.build,
            },
        },
        "extra": {
            "tester_comment": submission.comment,
            "submitted_at": submission.created_date,
            "locale": submission.locale,
            "app_uptime_ms": submission.app_uptime_ms,
            "incident_identifier": crash.header.get("Incident Identifier"),
            "crash_log_bytes": len(log_text.encode("utf-8")),
        },
        "sdk": {"name": "ojiichan.testflight", "version": "1"},
    }
    if bundle and crash.app_version:
        event["release"] = f"{bundle}@{crash.app_version}" + (
            f"+{crash.build}" if crash.build else ""
        )
    if crash.build:
        event["dist"] = crash.build
    for context in event["contexts"].values():
        for key in [k for k, v in context.items() if v is None]:
            del context[key]
    event["extra"] = {k: v for k, v in event["extra"].items() if v is not None}
    return event


# --- Sentry envelope transport -----------------------------------------------


@dataclass(frozen=True)
class Dsn:
    raw: str
    public_key: str
    envelope_url: str


def parse_dsn(dsn: str) -> Dsn:
    parsed = urlparse(dsn)
    project = parsed.path.strip("/").rsplit("/", 1)[-1]
    if not parsed.username or not parsed.hostname or not project:
        raise ValueError("DSN must look like https://<public-key>@<host>/<project-id>")
    netloc = parsed.hostname + (f":{parsed.port}" if parsed.port else "")
    prefix = parsed.path.strip("/").rsplit("/", 1)[0] if "/" in parsed.path.strip("/") else ""
    base = f"{parsed.scheme}://{netloc}" + (f"/{prefix}" if prefix else "")
    return Dsn(raw=dsn, public_key=parsed.username, envelope_url=f"{base}/api/{project}/envelope/")


def build_envelope(event: dict[str, Any], log_text: str | None, *, filename: str) -> bytes:
    """A Sentry envelope: header, the event, and the full log as an attachment."""
    payload = json.dumps(event, separators=(",", ":")).encode("utf-8")
    parts = [
        json.dumps({"event_id": event["event_id"], "sent_at": _iso_z(datetime.now(UTC))}).encode(),
        json.dumps(
            {"type": "event", "length": len(payload), "content_type": "application/json"}
        ).encode(),
        payload,
    ]
    if log_text:
        data = log_text.encode("utf-8")
        parts += [
            json.dumps(
                {
                    "type": "attachment",
                    "length": len(data),
                    "filename": filename,
                    "content_type": "text/plain",
                    "attachment_type": "event.attachment",
                }
            ).encode(),
            data,
        ]
    return b"\n".join(parts) + b"\n"


def send_envelope(
    dsn: str, body: bytes, *, timeout: float = 30, transport: httpx.BaseTransport | None = None
) -> httpx.Response:
    target = parse_dsn(dsn)
    auth = (
        f"Sentry sentry_version=7, sentry_key={target.public_key}, "
        "sentry_client=ojiichan-testflight/1"
    )
    with httpx.Client(timeout=timeout, transport=transport) as client:
        response = client.post(
            target.envelope_url,
            content=body,
            headers={"Content-Type": "application/x-sentry-envelope", "X-Sentry-Auth": auth},
        )
    response.raise_for_status()
    return response


# --- high-level operations -----------------------------------------------------


def parse_since(value: str | None, *, now: datetime | None = None) -> datetime | None:
    """``7d`` / ``12h`` / ``30m`` relative windows, or an ISO date/datetime."""
    if not value:
        return None
    now = now or datetime.now(UTC)
    match = re.fullmatch(r"(\d+)([dhm])", value.strip())
    if match:
        amount, unit = int(match.group(1)), match.group(2)
        delta = {"d": timedelta(days=amount), "h": timedelta(hours=amount)}.get(
            unit, timedelta(minutes=amount)
        )
        return now - delta
    parsed = _parse_iso(value.strip())
    if parsed is None:
        raise ValueError(f"cannot parse --since {value!r}; use e.g. 7d, 12h or 2026-11-01")
    return parsed


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def summarize(submission: CrashSubmission, log_text: str | None) -> dict[str, Any]:
    row: dict[str, Any] = asdict(submission)
    if log_text:
        crash = parse_crash_log(log_text)
        thread = crash.crashed_thread
        row.update(
            app_version=crash.app_version,
            build=crash.build,
            exception_type=crash.exception_type,
            termination_reason=crash.termination_reason,
            termination_meaning=TERMINATION_CODES.get(crash.termination_code or ""),
            crashed_thread=thread.number if thread else None,
            top_frames=[f"{f.module} {f.symbol}" for f in (thread.frames[:5] if thread else [])],
        )
    return row


def forward_crashes(
    asc: AppStoreConnectClient,
    *,
    bundle_id: str,
    dsn: str,
    since: datetime | None = None,
    limit: int = 50,
    dry_run: bool = False,
    transport: httpx.BaseTransport | None = None,
) -> list[dict[str, Any]]:
    """Send each submission's crash to the DSN. Safe to re-run: event ids are stable."""
    parse_dsn(dsn)
    app_id = asc.app_id(bundle_id)
    results: list[dict[str, Any]] = []
    for submission in asc.crash_submissions(app_id, limit=limit, since=since):
        row: dict[str, Any] = {"id": submission.id, "created_date": submission.created_date}
        log_text = asc.crash_log(submission.id)
        if not log_text:
            results.append({**row, "status": "no_log"})
            continue
        event = build_sentry_event(submission, parse_crash_log(log_text), log_text)
        row.update(event_id=event["event_id"], fingerprint=event["fingerprint"])
        if dry_run:
            results.append({**row, "status": "dry_run"})
            continue
        body = build_envelope(event, log_text, filename=f"testflight-{submission.id}.ips")
        try:
            send_envelope(dsn, body, transport=transport)
        except httpx.HTTPError as exc:
            results.append({**row, "status": "error", "error": str(exc)})
            continue
        results.append({**row, "status": "sent"})
    return results
