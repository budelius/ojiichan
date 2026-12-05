from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from ojiichan import cli
from ojiichan.testflight import (
    AppStoreConnectClient,
    AppStoreConnectConfig,
    CrashSubmission,
    build_envelope,
    build_sentry_event,
    event_id_for,
    forward_crashes,
    parse_crash_log,
    parse_dsn,
    parse_since,
)

FIXTURE = (Path(__file__).parent / "fixtures" / "testflight_dead10cc.ips").read_text(
    encoding="utf-8"
)


def _private_key_pem() -> str:
    key = ec.generate_private_key(ec.SECP256R1())
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


def _config() -> AppStoreConnectConfig:
    return AppStoreConnectConfig(
        key_id="KEY123", issuer_id="issuer-uuid", private_key=_private_key_pem()
    )


def _submission(**overrides: Any) -> CrashSubmission:
    values: dict[str, Any] = {
        "id": "SUBMISSION1",
        "created_date": "2026-12-05T11:55:40.53Z",
        "comment": "It closed",
        "device_model": "iPhone15_3",
        "os_version": "26.6.1",
        "app_platform": "IOS",
        "device_family": "IPHONE",
        "architecture": "arm64e",
        "connection_type": "MOBILE_DATA",
        "battery_percentage": 90,
        "app_uptime_ms": None,
        "locale": "en-BH",
        "build_bundle_id": "com.example.app",
    }
    values.update(overrides)
    return CrashSubmission(**values)


# --- crash log parsing -------------------------------------------------------


def test_parse_crash_log_header_and_exception() -> None:
    crash = parse_crash_log(FIXTURE)
    assert crash.process == "Example App"
    assert crash.bundle_id == "com.example.app"
    assert crash.app_version == "1.5.10"
    assert crash.build == "2044"
    assert crash.os_version == "iPhone OS 26.6.1 (23G83)"
    assert crash.hardware_model == "iPhone15,3"
    assert crash.exception_type == "EXC_CRASH (SIGKILL)"
    assert crash.termination_reason == "RUNNINGBOARD 0xdead10cc"
    assert crash.triggered_thread == 0
    assert crash.crashed_at == datetime(2026, 12, 5, 11, 54, 43, 390100, tzinfo=UTC)


def test_parse_crash_log_threads_and_frames() -> None:
    crash = parse_crash_log(FIXTURE)
    assert sorted(crash.threads) == [0, 1, 2]
    crashed = crash.threads[0]
    assert crashed.crashed is True
    assert [f.module for f in crashed.frames] == [
        "AttributeGraph",
        "SwiftUICore",
        "Example App",
        "dyld",
    ]
    app_frame = crashed.frames[2]
    assert app_frame.symbol == "main"
    assert app_frame.offset == 64
    assert app_frame.filename == "ExampleApp.swift"
    assert app_frame.lineno == 12
    assert app_frame.address == "0x00000001050f2edc"
    # "(:-1)" carries no source location.
    assert crashed.frames[0].filename is None
    assert crash.threads[2].name == "com.example.worker"
    # The register dump after the threads must not be parsed as a thread.
    assert len(crash.threads[1].frames) == 2


def test_parse_crash_log_tolerates_garbage() -> None:
    crash = parse_crash_log("not a crash log\n")
    assert crash.threads == {}
    assert crash.exception_type is None


# --- Sentry event ------------------------------------------------------------


def test_runningboard_kill_groups_by_reason_not_stack() -> None:
    crash = parse_crash_log(FIXTURE)
    event = build_sentry_event(_submission(), crash, FIXTURE)
    other_stack = FIXTURE.replace("AG::LayoutDescriptor::Compare::Enum::~Enum()", "mach_msg2_trap")
    other = build_sentry_event(
        _submission(id="SUBMISSION2"), parse_crash_log(other_stack), other_stack
    )
    assert event["fingerprint"] == other["fingerprint"]
    assert "0xdead10cc" in event["fingerprint"]
    value = event["exception"]["values"][0]["value"]
    assert "shared (App Group) container" in value


def test_ordinary_crash_groups_by_crashed_frames() -> None:
    log = FIXTURE.replace("RUNNINGBOARD 0xdead10cc", "").replace(
        "EXC_CRASH (SIGKILL)", "EXC_BAD_ACCESS (SIGSEGV)"
    )
    a = build_sentry_event(_submission(), parse_crash_log(log), log)
    changed = log.replace("AG::LayoutDescriptor::Compare::Enum::~Enum()", "objc_release")
    b = build_sentry_event(_submission(), parse_crash_log(changed), changed)
    assert a["fingerprint"] != b["fingerprint"]


def test_event_shape_and_privacy() -> None:
    crash = parse_crash_log(FIXTURE)
    event = build_sentry_event(_submission(), crash, FIXTURE)
    assert event["event_id"] == event_id_for("SUBMISSION1")
    assert event["level"] == "fatal"
    assert event["environment"] == "testflight"
    assert event["release"] == "com.example.app@1.5.10+2044"
    assert event["dist"] == "2044"
    assert event["timestamp"] == "2026-12-05T11:54:43.390100Z"
    assert event["tags"]["testflight.submission"] == "SUBMISSION1"
    assert event["tags"]["termination_reason"] == "RUNNINGBOARD 0xdead10cc"
    assert event["contexts"]["os"]["version"] == "26.6.1"
    assert event["extra"]["tester_comment"] == "It closed"

    exception = event["exception"]["values"][0]
    frames = exception["stacktrace"]["frames"]
    # Sentry frames run oldest-first: the crashing frame is last.
    assert frames[-1]["function"] == "AG::LayoutDescriptor::Compare::Enum::~Enum()"
    assert [f["in_app"] for f in frames] == [False, True, False, False]
    assert exception["mechanism"] == {"type": "testflight", "handled": False}
    assert len(event["threads"]["values"]) == 3
    # Tester email and other identity never leave App Store Connect.
    assert "user" not in event
    assert "email" not in json.dumps(event)


def test_event_id_is_stable() -> None:
    assert event_id_for("abc") == event_id_for("abc")
    assert event_id_for("abc") != event_id_for("abd")
    assert len(event_id_for("abc")) == 32


def test_build_envelope_carries_event_and_log_attachment() -> None:
    crash = parse_crash_log(FIXTURE)
    event = build_sentry_event(_submission(), crash, FIXTURE)
    body = build_envelope(event, FIXTURE, filename="crash.ips")
    lines = body.split(b"\n")
    header = json.loads(lines[0])
    assert header["event_id"] == event["event_id"]
    item = json.loads(lines[1])
    payload = lines[2]
    assert item == {"type": "event", "length": len(payload), "content_type": "application/json"}
    assert json.loads(payload)["event_id"] == event["event_id"]
    attachment = json.loads(lines[3])
    assert attachment["type"] == "attachment"
    assert attachment["filename"] == "crash.ips"
    log_bytes = FIXTURE.encode("utf-8")
    assert attachment["length"] == len(log_bytes)
    assert body.endswith(log_bytes + b"\n")


def test_parse_dsn() -> None:
    dsn = parse_dsn("https://publickey@ingest.example.com/2")
    assert dsn.envelope_url == "https://ingest.example.com/api/2/envelope/"
    assert dsn.public_key == "publickey"
    with pytest.raises(ValueError):
        parse_dsn("https://ingest.example.com/2")


def test_parse_since() -> None:
    now = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
    assert parse_since("2d", now=now) == datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
    assert parse_since("6h", now=now) == datetime(2026, 12, 5, 6, 0, tzinfo=UTC)
    assert parse_since("2026-11-01", now=now) == datetime(2026, 11, 1, tzinfo=UTC)
    assert parse_since(None, now=now) is None
    with pytest.raises(ValueError):
        parse_since("soon", now=now)


# --- App Store Connect client -----------------------------------------------


def _asc_handler(calls: list[httpx.Request]) -> Any:
    submissions = [
        {
            "id": "NEW",
            "attributes": {
                "createdDate": "2026-12-05T11:55:40.53Z",
                "comment": "C",
                "email": "tester@example.com",
                "deviceModel": "iPhone15_3",
                "osVersion": "26.6.1",
                "appPlatform": "IOS",
                "buildBundleId": "com.example.app",
            },
        },
        {
            "id": "OLD",
            "attributes": {"createdDate": "2026-06-25T08:33:20.823Z", "osVersion": "26.5"},
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        path = request.url.path
        if path == "/v1/apps":
            assert request.url.params["filter[bundleId]"] == "com.example.app"
            return httpx.Response(
                200, json={"data": [{"id": "APP1", "attributes": {"bundleId": "com.example.app"}}]}
            )
        if path == "/v1/apps/APP1/betaFeedbackCrashSubmissions":
            return httpx.Response(200, json={"data": submissions, "links": {}})
        if path == "/v1/betaFeedbackCrashSubmissions/NEW/crashLog":
            return httpx.Response(200, json={"data": {"attributes": {"logText": FIXTURE}}})
        if path == "/v1/betaFeedbackCrashSubmissions/OLD/crashLog":
            return httpx.Response(404, json={"errors": [{"status": "404"}]})
        return httpx.Response(500)

    return handler


def test_client_signs_es256_token() -> None:
    config = _config()
    calls: list[httpx.Request] = []
    client = AppStoreConnectClient(config, transport=httpx.MockTransport(_asc_handler(calls)))
    assert client.app_id("com.example.app") == "APP1"
    token = calls[0].headers["Authorization"].removeprefix("Bearer ")
    header = jwt.get_unverified_header(token)
    assert header["alg"] == "ES256"
    assert header["kid"] == "KEY123"
    claims = jwt.decode(token, options={"verify_signature": False})
    assert claims["iss"] == "issuer-uuid"
    assert claims["aud"] == "appstoreconnect-v1"
    assert claims["exp"] - claims["iat"] <= 20 * 60


def test_client_lists_submissions_without_email_and_filters_since() -> None:
    calls: list[httpx.Request] = []
    client = AppStoreConnectClient(_config(), transport=httpx.MockTransport(_asc_handler(calls)))
    all_items = client.crash_submissions("APP1")
    assert [s.id for s in all_items] == ["NEW", "OLD"]
    assert not hasattr(all_items[0], "email")
    recent = client.crash_submissions("APP1", since=datetime(2026, 12, 1, tzinfo=UTC))
    assert [s.id for s in recent] == ["NEW"]


def test_app_id_requires_exact_bundle_match() -> None:
    # App Store Connect's bundleId filter also returns com.example.app.demo.
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": [
                    {"id": "DEMO", "attributes": {"bundleId": "com.example.app.demo"}},
                    {"id": "REAL", "attributes": {"bundleId": "com.example.app"}},
                ]
            },
        )

    client = AppStoreConnectClient(_config(), transport=httpx.MockTransport(handler))
    assert client.app_id("com.example.app") == "REAL"
    with pytest.raises(LookupError):
        client.app_id("com.example.other")


def test_client_crash_log_missing_returns_none() -> None:
    client = AppStoreConnectClient(_config(), transport=httpx.MockTransport(_asc_handler([])))
    assert client.crash_log("NEW") == FIXTURE
    assert client.crash_log("OLD") is None


def test_config_requires_all_parts() -> None:
    with pytest.raises(RuntimeError, match="APP_STORE_CONNECT_KEY_ID"):
        AppStoreConnectClient(AppStoreConnectConfig(key_id=None, issuer_id="i", private_key="k"))


# --- forwarding --------------------------------------------------------------


def test_forward_posts_envelopes_and_skips_expired_logs() -> None:
    sent: list[httpx.Request] = []

    def rustrak(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"id": "x"})

    asc = AppStoreConnectClient(_config(), transport=httpx.MockTransport(_asc_handler([])))
    result = forward_crashes(
        asc,
        bundle_id="com.example.app",
        dsn="https://pk@ingest.example.com/2",
        transport=httpx.MockTransport(rustrak),
    )
    assert [(r["id"], r["status"]) for r in result] == [("NEW", "sent"), ("OLD", "no_log")]
    assert len(sent) == 1
    request = sent[0]
    assert str(request.url) == "https://ingest.example.com/api/2/envelope/"
    assert "sentry_key=pk" in request.headers["X-Sentry-Auth"]
    assert b"tester@example.com" not in request.content


def test_forward_dry_run_sends_nothing() -> None:
    asc = AppStoreConnectClient(_config(), transport=httpx.MockTransport(_asc_handler([])))
    result = forward_crashes(
        asc,
        bundle_id="com.example.app",
        dsn="https://pk@ingest.example.com/2",
        dry_run=True,
        transport=httpx.MockTransport(lambda r: pytest.fail("network call in dry run")),
    )
    assert result[0]["status"] == "dry_run"
    assert result[0]["fingerprint"]


# --- CLI ---------------------------------------------------------------------


def test_cli_crashes_saves_logs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    calls: list[httpx.Request] = []
    transport = httpx.MockTransport(_asc_handler(calls))
    monkeypatch.setattr(
        cli, "AppStoreConnectClient", lambda: AppStoreConnectClient(_config(), transport=transport)
    )
    code = cli.main(
        [
            "testflight",
            "crashes",
            "--bundle-id",
            "com.example.app",
            "--save-dir",
            str(tmp_path),
            "--json",
        ]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["app_id"] == "APP1"
    assert payload["crashes"][0]["termination_reason"] == "RUNNINGBOARD 0xdead10cc"
    assert payload["crashes"][1]["log"] is None
    assert (tmp_path / "NEW.ips").read_text(encoding="utf-8") == FIXTURE
    assert not (tmp_path / "OLD.ips").exists()
