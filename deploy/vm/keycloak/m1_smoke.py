#!/usr/bin/env python3
"""Simulate a desktop browser login through the real M1 Keycloak provider.

This is a development smoke test, not a replacement for a browser UI test.
It runs the browser side of A-03's Authorization Code + PKCE flow with httpx,
then exercises ticket exchange, /me, refresh rotation and logout.

Required environment: see deploy/vm/keycloak/README.md and the ignored
apps/control-plane/.env.m1 file.
"""

from __future__ import annotations

import html
import os
import re
import sys
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit

import httpx


class LoginForm(HTMLParser):
    """Extract the Keycloak login form action and fields."""

    def __init__(self) -> None:
        super().__init__()
        self.in_form = False
        self.action: str | None = None
        self.fields: dict[str, str] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "form" and attributes.get("id") == "kc-form-login":
            self.in_form = True
            self.action = attributes.get("action")
        elif tag == "input" and self.in_form and attributes.get("name"):
            self.fields[str(attributes["name"])] = str(attributes.get("value") or "")

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self.in_form = False


def _page_text(page: str) -> str:
    text = re.sub(r"<(script|style).*?</\1>", " ", page, flags=re.S | re.I)
    return html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text)))[:500]


def _required(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"missing required environment variable: {name}")
    return value


def main() -> int:
    base = os.getenv("KYFAB_M1_API_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
    enterprise_slug = _required("KYFAB_M1_ENTERPRISE_SLUG")
    email = _required("KYFAB_M1_USER_EMAIL")
    username = os.getenv("KYFAB_M1_USER_USERNAME") or email
    password = _required("KYFAB_M1_USER_PASSWORD")
    client_state = f"m1-smoke-{os.urandom(16).hex()}"

    with httpx.Client(timeout=30, trust_env=False, follow_redirects=False) as browser:
        health = browser.get(f"{base}/health/ready")
        if health.status_code != 200:
            raise RuntimeError(f"control plane is not ready: {health.status_code} {health.text[:200]}")

        started = browser.post(
            f"{base}/api/v1/auth/oidc/start",
            json={"enterprise_slug": enterprise_slug, "client_state": client_state},
        )
        if started.status_code != 200:
            raise RuntimeError(f"OIDC start failed: {started.status_code} {started.text[:300]}")
        authorization_url = started.json()["authorization_url"]

        login_page = browser.get(authorization_url)
        if login_page.status_code != 200:
            raise RuntimeError(f"Keycloak login page failed: {login_page.status_code}")
        form = LoginForm()
        form.feed(login_page.text)
        if not form.action:
            raise RuntimeError(f"could not find Keycloak login form: {_page_text(login_page.text)}")
        form.fields["username"] = username
        form.fields["password"] = password

        submitted = browser.post(html.unescape(form.action), data=form.fields)
        if submitted.status_code not in (302, 303):
            raise RuntimeError(
                f"Keycloak login failed: {submitted.status_code} {_page_text(submitted.text)}"
            )

        callback = browser.get(submitted.headers["location"])
        if callback.status_code != 302:
            raise RuntimeError(
                f"control-plane OIDC callback failed: {callback.status_code} "
                f"{_page_text(callback.text)}"
            )
        deep_link = callback.headers["location"]
        if not deep_link.startswith("kyfab://auth/callback?"):
            raise RuntimeError(f"unexpected desktop redirect: {deep_link.split('?', 1)[0]}")
        query = parse_qs(urlsplit(deep_link).query)
        if query.get("client_state") != [client_state]:
            raise RuntimeError("deep link client_state did not match the login attempt")

        exchanged = httpx.post(
            f"{base}/api/v1/auth/session/exchange",
            json={"ticket": query["ticket"][0]},
            trust_env=False,
            timeout=30,
        )
        if exchanged.status_code != 200:
            raise RuntimeError(f"ticket exchange failed: {exchanged.status_code} {exchanged.text[:300]}")
        tokens = exchanged.json()
        access = tokens["access_token"]
        refresh = tokens["refresh_token"]

        me = httpx.get(
            f"{base}/api/v1/me",
            headers={"Authorization": f"Bearer {access}"},
            trust_env=False,
            timeout=30,
        )
        if me.status_code != 200:
            raise RuntimeError(f"/me failed: {me.status_code} {me.text[:300]}")
        profile = me.json()
        if profile["user"]["email"] != email:
            raise RuntimeError("logged-in user email does not match the expected user")
        if profile["enterprise"]["slug"] != enterprise_slug:
            raise RuntimeError("logged-in enterprise does not match the requested enterprise")

        refreshed = httpx.post(
            f"{base}/api/v1/auth/session/refresh",
            json={"refresh_token": refresh},
            trust_env=False,
            timeout=30,
        )
        if refreshed.status_code != 200:
            raise RuntimeError(
                f"session refresh failed: {refreshed.status_code} {refreshed.text[:300]}"
            )
        new_tokens = refreshed.json()
        old_access = httpx.get(
            f"{base}/api/v1/me",
            headers={"Authorization": f"Bearer {access}"},
            trust_env=False,
            timeout=30,
        )
        if old_access.status_code != 401:
            raise RuntimeError("old access token remained valid after refresh")

        me_after_refresh = httpx.get(
            f"{base}/api/v1/me",
            headers={"Authorization": f"Bearer {new_tokens['access_token']}"},
            trust_env=False,
            timeout=30,
        )
        if me_after_refresh.status_code != 200:
            raise RuntimeError(f"/me after refresh failed: {me_after_refresh.status_code}")

        logged_out = httpx.post(
            f"{base}/api/v1/auth/logout",
            headers={"Authorization": f"Bearer {new_tokens['access_token']}"},
            trust_env=False,
            timeout=30,
        )
        if logged_out.status_code != 204:
            raise RuntimeError(f"logout failed: {logged_out.status_code}")

        after_logout = httpx.get(
            f"{base}/api/v1/me",
            headers={"Authorization": f"Bearer {new_tokens['access_token']}"},
            trust_env=False,
            timeout=30,
        )
        if after_logout.status_code != 401:
            raise RuntimeError("session remained valid after logout")

        print(
            "M1 Keycloak smoke passed: "
            f"{profile['user']['email']} @ {profile['enterprise']['slug']} "
            f"({profile['user']['enterprise_role']})"
        )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"M1 Keycloak smoke failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
