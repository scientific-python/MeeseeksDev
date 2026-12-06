"""Webhook signature verification, unit and through the HTTP handler."""

import hmac

import pytest
import tornado.web
from tornado.httpclient import AsyncHTTPClient, HTTPResponse

from ..meeseeksbox.core import Authenticator, Config, WebHookHandler, verify_signature

SECRET = "s3cret"


def sign(body: bytes, secret: str = SECRET) -> str:
    return "sha1=" + hmac.new(secret.encode(), body, "sha1").hexdigest()


def test_valid_signature():
    body = b'{"zen": "Keep it logically awesome."}'
    assert verify_signature(body, sign(body), SECRET)


def test_wrong_secret():
    body = b"{}"
    assert not verify_signature(body, sign(body, "other"), SECRET)


def test_tampered_body():
    assert not verify_signature(b'{"a": 2}', sign(b'{"a": 1}'), SECRET)


def test_missing_algorithm_prefix():
    body = b"{}"
    assert not verify_signature(body, sign(body).removeprefix("sha1="), SECRET)


def test_sha256_signature_not_accepted_yet():
    # GitHub also sends X-Hub-Signature-256; only the SHA-1 header is
    # checked today. This pins the current behaviour until that changes.
    body = b"{}"
    sig256 = "sha256=" + hmac.new(SECRET.encode(), body, "sha256").hexdigest()
    assert not verify_signature(body, sig256, SECRET)


config = Config(
    integration_id=100,
    key=None,
    botname="meeseeksdev",
    personal_account_token="foo",
    personal_account_name="bar",
    forward_staging_url="",
    webhook_secret=SECRET,
)


@pytest.fixture
def app():
    auth = Authenticator(100, None, "foo", "bar")
    return tornado.web.Application(
        [(r"/webhook", WebHookHandler, {"actions": {}, "config": config, "auth": auth})]
    )


async def post(client: AsyncHTTPClient, body: bytes, headers: dict) -> HTTPResponse:
    return await client.fetch(
        "/webhook", method="POST", body=body, headers=headers, raise_error=False
    )


async def test_handler_rejects_missing_signature(http_server_client):
    response = await post(http_server_client, b"{}", {})
    assert response.code == 500
    assert b"WebHook not configured with secret" in response.body


async def test_handler_rejects_wrong_signature(http_server_client):
    response = await post(http_server_client, b"{}", {"X-Hub-Signature": sign(b"{}", "nope")})
    assert response.code == 500
    assert b"Cannot validate GitHub payload" in response.body


async def test_handler_accepts_valid_signature(http_server_client):
    body = b'{"zen": "Design for failure."}'
    response = await post(http_server_client, body, {"X-Hub-Signature": sign(body)})
    assert response.code == 200


async def test_get_webhook_is_alive(http_server_client):
    response = await http_server_client.fetch("/webhook")
    assert response.code == 200
    assert response.body == b"Webhook alive and listening"
