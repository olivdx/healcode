"""GitHub App manifest flow helpers."""

import re

import httpx

from healcode.config import Settings
from healcode.github_app.config import AppConfig
from healcode.gitops.provider import ProviderError

_API = "https://api.github.com"
_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{1,100}$")
_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,99}$")


def build_manifest(settings: Settings) -> dict:
    base = settings.public_base_url
    return {
        "name": f"HealCode {settings.allowed_github_org}"[:34],
        "url": base,
        # No hook_attributes: HealCode doesn't consume webhooks yet, and GitHub rejects
        # any hook URL it can't reach (e.g. http://localhost) even when inactive.
        "redirect_url": f"{base}/setup/github/callback",
        "callback_urls": [f"{base}/auth/github/callback"],
        "setup_url": f"{base}/github/installed",
        "setup_on_update": True,
        "public": False,
        "default_permissions": {
            "contents": "write",
            "pull_requests": "write",
            "issues": "write",
            "metadata": "read",
            "members": "read",
        },
        "default_events": [],
    }


async def convert_manifest_code(
    http: httpx.AsyncClient, code: str
) -> tuple[AppConfig, str | None]:
    if not _CODE_RE.match(code):
        raise ProviderError(None, "invalid manifest code")
    try:
        resp = await http.post(
            f"{_API}/app-manifests/{code}/conversions",
            headers={
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
    except httpx.HTTPError:
        raise ProviderError(None, "manifest conversion request failed") from None
    if not resp.is_success:
        raise ProviderError(resp.status_code, "manifest conversion failed")
    try:
        data = resp.json()
        owner = data["owner"]["login"]
        slug = data["slug"]
        client_id = data["client_id"]
        client_secret = data["client_secret"]
        pem = data["pem"]
        webhook_secret = data.get("webhook_secret")
        app_id = int(data["id"])
    except (ValueError, KeyError, TypeError, AttributeError):
        raise ProviderError(resp.status_code, "malformed manifest conversion response") from None
    if not (
        isinstance(slug, str)
        and _SLUG_RE.match(slug)
        and isinstance(owner, str)
        and owner
        and all(isinstance(v, str) and v for v in (client_id, client_secret, pem))
        and (webhook_secret is None or isinstance(webhook_secret, str))
    ):
        raise ProviderError(resp.status_code, "malformed manifest conversion response")
    cfg = AppConfig(
        app_id=app_id,
        slug=slug,
        owner_login=owner,
        client_id=client_id,
        client_secret=client_secret,
        private_key_pem=pem,
    )
    return cfg, webhook_secret
