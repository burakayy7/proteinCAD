"""Signing in to the hosted deployment, from a process with no browser.

The website signs people in with the authorization-code flow and PKCE, which
needs a browser and a registered callback URL. A laptop running the agent has
neither, but it does not need them: the *refresh* token grant is a plain form
POST to the same token endpoint, needs no secret, and the user pool client is
public by design.

So the handshake is:

    once      sign in on the website, copy the refresh token to this machine
    then      this file trades it for an id token whenever one is needed

Cognito's defaults make that a good deal: an id token lasts 8 hours and a
refresh token 30 days (deploy/aws/cdk/proteincad_stack.py sets both), so one
paste buys a month of unattended runs.

WHAT IS SECRET AND WHAT IS NOT
------------------------------
The domain and the client id are public identifiers -- they are in
web/config.json, which is served to every visitor. The refresh token is a
credential and is treated like one: read from a file by preference, never
logged, never returned to the browser, and never written into the repository.
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

TIMEOUT = 30
# Asked for again this long before it actually expires, so a token is never
# sent at the moment it turns stale.
SLACK = 120.0


class CognitoError(RuntimeError):
    """A sign-in that cannot be completed, with a message for a person."""


class Session:
    """A refresh token, and whatever id token it last bought.

    One per process. Thread-safe because the job queue and the agent loop can
    both want a token at the same moment, and two simultaneous refreshes would
    spend two round trips to be told the same thing.
    """

    def __init__(self, domain: str, client_id: str, refresh_token: str = ""):
        self.domain = str(domain or "").rstrip("/")
        self.client_id = str(client_id or "")
        self._refresh = str(refresh_token or "").strip()
        self._token = ""
        self._expires = 0.0
        self._who = ""
        self.last_error = ""
        self.lock = threading.Lock()

    @property
    def configured(self) -> bool:
        return bool(self.domain and self.client_id and self._refresh)

    def why_not(self) -> str:
        if not self.domain or not self.client_id:
            return ("this deployment has no sign-in configured. web/config.json is where "
                    "the hosted API and its user pool are named.")
        if not self._refresh:
            return ("no sign-in token yet. Sign in on the website, copy the token for the "
                    "local agent, and paste it here.")
        return ""

    def set_refresh(self, token: str) -> None:
        with self.lock:
            self._refresh = str(token or "").strip()
            self._token = ""
            self._expires = 0.0
            self.last_error = ""

    def forget(self) -> None:
        self.set_refresh("")

    def token(self) -> str:
        """An id token, refreshed if the one in hand is stale.

        The id token rather than the access token, because that is what the
        browser sends and therefore what the API Gateway authorizer is
        configured to accept. Sending the other one is a 401 that looks like a
        bad password.
        """
        with self.lock:
            if self._token and time.time() < self._expires - SLACK:
                return self._token
            if not self.configured:
                raise CognitoError(self.why_not())
            payload = self._exchange({"grant_type": "refresh_token",
                                      "refresh_token": self._refresh})
            self._token = str(payload.get("id_token") or "")
            if not self._token:
                raise CognitoError("the token endpoint returned no id token")
            self._expires = time.time() + float(payload.get("expires_in") or 3600)
            self._who = _email(self._token)
            self.last_error = ""
            return self._token

    def check(self) -> dict:
        """Does this token still work, and whose is it?"""
        if not self.configured:
            return {"signed_in": False, "why": self.why_not()}
        try:
            self.token()
        except CognitoError as error:
            return {"signed_in": False, "why": str(error)}
        return {"signed_in": True, "who": self._who,
                "expires_in": max(0, round(self._expires - time.time()))}

    def public(self) -> dict:
        """What the panel may know. Never the refresh token."""
        return {
            "configured": bool(self.domain and self.client_id),
            "signed_in": bool(self._refresh),
            "who": self._who,
            "expires_in": max(0, round(self._expires - time.time())) if self._token else 0,
            "error": self.last_error,
        }

    def _exchange(self, fields: dict) -> dict:
        body = urllib.parse.urlencode({"client_id": self.client_id, **fields}).encode()
        request = urllib.request.Request(
            f"{self.domain}/oauth2/token", data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded",
                     "User-Agent": "proteinCAD"},
            method="POST")
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
                return json.loads(response.read().decode())
        except urllib.error.HTTPError as error:
            detail = ""
            try:
                problem = json.loads(error.read().decode())
                detail = str(problem.get("error_description") or problem.get("error") or "")
            except Exception:
                pass
            if error.code in (400, 401):
                # Cognito says `invalid_grant` for both an expired token and a
                # revoked one, and the fix is the same either way.
                self.last_error = (
                    "that sign-in has expired or been revoked. Sign in on the website again "
                    "and paste a new token." + (f" ({detail})" if detail else ""))
            else:
                self.last_error = detail or f"the token endpoint returned {error.code}"
            raise CognitoError(self.last_error) from error
        except urllib.error.URLError as error:
            self.last_error = f"cannot reach {self.domain}: {getattr(error, 'reason', error)}"
            raise CognitoError(self.last_error) from error


def _email(id_token: str) -> str:
    """The signed-in address, read from the token's own claims.

    Not verified here, and it does not need to be: this is a label for the
    panel, and the only thing that acts on the token is the API Gateway
    authorizer, which does verify it.
    """
    try:
        body = id_token.split(".")[1]
        body += "=" * (-len(body) % 4)
        import base64
        claims = json.loads(base64.urlsafe_b64decode(body).decode())
    except Exception:
        return ""
    return str(claims.get("email") or claims.get("cognito:username") or "")


# ------------------------------------------------------------------ discovery


def from_config(config) -> Session:
    """Build a Session from configuration, falling back to web/config.json.

    The deployment's own address and user pool are already written down, once,
    in the file the website is served with -- and they are public values. So
    the default is to read them from there rather than to make somebody retype
    an API Gateway hostname into an environment variable.
    """
    domain = str(getattr(config, "cloud_auth_domain", "") or "")
    client_id = str(getattr(config, "cloud_client_id", "") or "")
    if not (domain and client_id):
        found = read_web_config(config.web_dir)
        domain = domain or found.get("domain", "")
        client_id = client_id or found.get("clientId", "")
    return Session(domain, client_id, read_refresh_token(config))


def read_web_config(web_dir) -> dict:
    """`api`, `domain` and `clientId` out of web/config.json, if there is one."""
    try:
        loaded = json.loads((Path(web_dir) / "config.json").read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    auth = loaded.get("auth") or {}
    return {
        "api": str(loaded.get("api") or "").rstrip("/"),
        "domain": str(auth.get("domain") or "").rstrip("/"),
        "clientId": str(auth.get("clientId") or ""),
    }


def read_refresh_token(config) -> str:
    """The token, from a file by preference.

    A file, because this is a credential that outlives a shell: the documented
    place is outside the repository, and `.gitignore` refuses it anywhere
    inside one. Configuration first, then whatever the panel last saved, so
    pasting a token once is enough and restarting does not undo it.
    """
    path = str(getattr(config, "cloud_token_file", "") or "")
    if path:
        try:
            return Path(path).expanduser().read_text().strip()
        except OSError:
            return ""
    asked = str(getattr(config, "cloud_token", "") or "").strip()
    if asked:
        return asked
    try:
        return token_store(config).read_text().strip()
    except OSError:
        return ""


def token_store(config) -> Path:
    """Where a token pasted into the panel is kept.

    Under the data directory rather than beside the code, with the same
    reasoning as the campaigns: it is this machine's state, not the project's.
    """
    return Path(config.data_dir) / "cloud-token"


def save_refresh_token(config, token: str) -> Path:
    path = token_store(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(token or "").strip())
    try:
        path.chmod(0o600)
    except OSError:
        # Windows, or a filesystem without modes. The token is still only as
        # reachable as the data directory.
        pass
    return path
