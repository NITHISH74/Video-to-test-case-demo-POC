"""Azure AI Video Indexer client: authentication, indexing, and insight parsing.

Why this file exists
--------------------
VI is split into two planes that use **different credentials**:

* **Control plane** (ARM) - "give me an access token". Authenticated with **Microsoft
  Entra ID** (``az login`` locally, managed identity in Azure).
* **Data plane** (``api.videoindexer.ai``) - upload, poll, fetch insights. Authenticated
  with a **VI access token** that the control plane hands out, valid for **1 hour**.

There is no subscription key for an ARM-based resource. The old
``Ocp-Apim-Subscription-Key`` flow belongs to classic accounts, which were retired on
2024-06-30. Calling the developer-portal auth endpoint against an ARM account fails with::

    {"ErrorType": "ARM_ACCOUNT_MUST_BE_MANAGED_BY_ARM",
     "Message": "You can only use the ARM management API for management calls on accounts
                 created on ARM."}

Consequences for a developer without portal access
--------------------------------------------------
``Get-AzAccessToken`` / ``DefaultAzureCredential`` are *user* credentials - they carry
whatever RBAC the signed-in identity has. If that identity has no role on the VI resource,
every call returns 403 and **no client-side trick changes that**. The only credential that
can bypass RBAC is supplied by whoever owns the resource: a pre-generated token, or an
app registration with ``Azure Video Indexer`` data-plane permissions.

References
----------
* Use the VI APIs            https://learn.microsoft.com/azure/azure-video-indexer/video-indexer-use-apis
* Generate access token REST https://learn.microsoft.com/rest/api/videoindexer/generate/access-token
* Account types              https://learn.microsoft.com/azure/azure-video-indexer/accounts-overview
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import requests

ARM_SCOPE = "https://management.azure.com/.default"
VI_API_BASE = "https://api.videoindexer.ai"
ARM_API_VERSION = "2025-04-01"

# Indexing states that mean "keep waiting".
PENDING_STATES = frozenset({"Uploaded", "Processing", "Indexing"})
DONE_STATES = frozenset({"Processed"})
FAILED_STATES = frozenset({"Failed", "Canceled"})

# Data-plane request limits, from the VI FAQ: 10 uploads/second and 120/minute.
UPLOAD_MAX_PER_MINUTE = 120


class VideoIndexerError(RuntimeError):
    """Any VI failure that the caller should see, with a remedy attached."""


class VideoIndexerAuthError(VideoIndexerError):
    """Authentication or authorisation failed. Message always explains the fix."""


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

@dataclass(slots=True)
class VideoIndexerConfig:
    """Everything needed to talk to one VI account.

    ``account_id`` is the **VI account GUID**, which is *not* the ARM resource name.
    For an ARM-based account, read it from the resource's Overview blade. It is also
    derivable from the portal URL::

        .../Microsoft.VideoIndexer/accounts/my-vi-resource   -> resource name
        Overview blade -> "Account ID" -> 00000000-f324-4385-b142-f77dacb0a368

    ``location`` is the region *without* spaces, lower-case: ``eastus``, ``westus2``,
    ``westeurope`` - not "East US". Trial accounts use ``trial``.
    """

    account_id: str
    location: str
    subscription_id: str = ""
    resource_group: str = ""
    account_name: str = ""
    resource_group_name: str = ""

    # Credential source, in priority order.
    static_token: str | None = None
    static_token_expires_at: float = 0.0
    subscription_key: str | None = None

    _cached_token: str = field(default="", repr=False)
    _cached_until: float = field(default=0.0, repr=False)

    @property
    def resource_group_resolved(self) -> str:
        return self.resource_group or self.resource_group_name

    @classmethod
    def from_env(cls) -> VideoIndexerConfig:
        """Build from environment variables. Never raises - validation is separate."""

        def env(*names: str) -> str:
            for n in names:
                v = os.environ.get(n, "").strip()
                if v:
                    return v
            return ""

        return cls(
            account_id=env("AZURE_VI_ACCOUNT_ID"),
            location=env("AZURE_VI_LOCATION").lower().replace(" ", ""),
            subscription_id=env("AZURE_SUBSCRIPTION_ID"),
            resource_group=env("AZURE_VI_RESOURCE_GROUP"),
            account_name=env("AZURE_VI_ACCOUNT_NAME"),
            static_token=env("AZURE_VI_ACCESS_TOKEN") or None,
            subscription_key=env("AZURE_VI_SUBSCRIPTION_KEY") or None,
        )

    def missing_for_arm(self) -> list[str]:
        """Fields required for the ARM token-exchange path."""

        missing = []
        if not self.account_id:
            missing.append("AZURE_VI_ACCOUNT_ID")
        if not self.location:
            missing.append("AZURE_VI_LOCATION")
        if not self.subscription_id:
            missing.append("AZURE_SUBSCRIPTION_ID")
        if not self.resource_group_resolved:
            missing.append("AZURE_VI_RESOURCE_GROUP")
        if not self.account_name:
            missing.append("AZURE_VI_ACCOUNT_NAME")
        return missing


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------

def _expiry_from_jwt(token: str, default_seconds: float = 3000.0) -> float:
    """Best-effort expiry for a VI access token (1 hour), with a safety margin.

    The token is a JWT but we deliberately avoid verifying it - it is opaque to us.
    Missing an ``exp`` claim just falls back to a slightly-under-an-hour default.
    """

    try:
        import base64
        import json

        payload_b64 = token.split(".")[1]
        payload_b64 += "=" * (-len(payload_b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(payload_b64))
        exp = float(payload.get("exp", 0))
        if exp:
            return exp - 60.0  # refresh a minute early
    except Exception:  # noqa: BLE001 - malformed token should not break the request
        pass
    return time.time() + default_seconds


def get_access_token(config: VideoIndexerConfig, *, allow_edit: bool = True) -> str:
    """Return a valid VI access token, using the first credential that is configured.

    Order of precedence:
    1. ``AZURE_VI_ACCESS_TOKEN``  - a token someone else generated (works without RBAC).
    2. ``AZURE_VI_SUBSCRIPTION_KEY`` - classic accounts only; retired, kept for parity.
    3. ARM token exchange via ``DefaultAzureCredential`` - ARM accounts, needs RBAC.
    """

    now = time.time()

    # 1. Pre-generated token.
    if config.static_token:
        if config.static_token_expires_at and now >= config.static_token_expires_at:
            raise VideoIndexerAuthError(
                "AZURE_VI_ACCESS_TOKEN has expired. VI tokens last 1 hour - request a fresh "
                "one from whoever owns the resource (portal > resource > Management API > "
                "Generate), or use the ARM path with a role assignment."
            )
        return config.static_token

    # 2. Legacy subscription key (classic accounts only).
    if config.subscription_key:
        return _token_from_subscription_key(config)

    # 3. ARM.
    if config._cached_token and now < config._cached_until:
        return config._cached_token
    token = _token_from_arm(config, allow_edit=allow_edit)
    config._cached_token = token
    config._cached_until = _expiry_from_jwt(token)
    return token


def _token_from_subscription_key(config: VideoIndexerConfig) -> str:
    """Classic-account flow. Kept because trial/classic keys still resolve for some."""

    url = f"{VI_API_BASE}/auth/{config.location}/Accounts/{config.account_id}/AccessToken"
    try:
        resp = requests.get(
            url,
            params={"allowEdit": str(allow_edit_bool(True)).lower()},
            headers={"Ocp-Apim-Subscription-Key": config.subscription_key or ""},
            timeout=30,
        )
    except requests.RequestException as exc:
        raise VideoIndexerAuthError(f"Could not reach Video Indexer: {exc}") from exc

    if resp.status_code == 401:
        raise VideoIndexerAuthError(
            "The subscription key was rejected. Note: subscription keys only work for "
            "classic accounts, which retired 2024-06-30. An ARM-based resource must use the "
            "ARM token exchange or a pre-generated token."
        )
    if resp.status_code >= 400:
        raise VideoIndexerAuthError(_auth_error_message(resp))
    return _strip_quotes(resp.text)


def allow_edit_bool(value: bool) -> bool:
    return bool(value)


def _token_from_arm(config: VideoIndexerConfig, *, allow_edit: bool) -> str:
    """ARM control-plane exchange: Entra token -> VI access token."""

    missing = config.missing_for_arm()
    if missing:
        raise VideoIndexerAuthError(
            "Missing settings for the ARM token exchange: "
            + ", ".join(missing)
            + ". Either set them, or set AZURE_VI_ACCESS_TOKEN to a token generated in the "
            "Azure portal (resource > Management API tab > Generate)."
        )

    try:
        from azure.identity import DefaultAzureCredential
    except ImportError as exc:  # pragma: no cover - dependency is declared
        raise VideoIndexerAuthError(
            "azure-identity is not installed. Run: pip install azure-identity"
        ) from exc

    try:
        credential = DefaultAzureCredential(exclude_interactive_browser_credential=False)
        arm_token = credential.get_token(ARM_SCOPE).token
    except Exception as exc:  # noqa: BLE001 - surface the real reason
        raise VideoIndexerAuthError(
            "Could not get a Microsoft Entra token. Locally this needs `az login` (install "
            "the Azure CLI, sign in with the account your manager added). Underlying error: "
            f"{type(exc).__name__}: {exc}"
        ) from exc

    url = (
        "https://management.azure.com/subscriptions/"
        f"{config.subscription_id}/resourceGroups/{config.resource_group_resolved}"
        f"/providers/Microsoft.VideoIndexer/accounts/{config.account_name}"
        f"/generateAccessToken?api-version={ARM_API_VERSION}"
    )
    body = {
        "permissionType": "Contributor" if allow_edit else "Reader",
        "scope": "Account",
    }
    try:
        resp = requests.post(
            url,
            json=body,
            headers={"Authorization": f"Bearer {arm_token}"},
            timeout=60,
        )
    except requests.RequestException as exc:
        raise VideoIndexerAuthError(f"Could not reach ARM: {exc}") from exc

    if resp.status_code in (401, 403):
        raise VideoIndexerAuthError(
            "ARM refused the token request (HTTP "
            f"{resp.status_code}). Your Entra identity has no role on the Video Indexer "
            "resource, so no local workaround exists - `az login` authenticates *you*, and "
            "RBAC decides what you may do. Ask for one of:\n"
            "  - Reader (or Contributor) role on the Video Indexer resource, or\n"
            "  - a pre-generated AZURE_VI_ACCESS_TOKEN, or\n"
            "  - an app registration with Video Indexer API permission (client credentials)."
        )
    if resp.status_code >= 400:
        raise VideoIndexerAuthError(_auth_error_message(resp))

    payload = resp.json()
    token = payload.get("accessToken") or ""
    if not token:
        raise VideoIndexerAuthError(f"ARM returned no accessToken: {payload}")
    return token


def _auth_error_message(resp: requests.Response) -> str:
    """Turn a VI error body into something actionable."""

    try:
        body = resp.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        err = body.get("ErrorType") or body.get("error", {}).get("code") or resp.status_code
        msg = body.get("Message") or body.get("error", {}).get("message") or resp.text[:300]
        hint = ""
        if err == "ARM_ACCOUNT_MUST_BE_MANAGED_BY_ARM":
            hint = (
                " This resource was created through the Azure portal, so it is ARM-managed. "
                "Use the ARM token exchange (subscription id + resource group + account name) "
                "or a pre-generated access token - never the subscription key."
            )
        elif err == "USER_NOT_ALLOWED":
            hint = (
                " The signed-in identity has no permission on this VI account. That is an "
                "RBAC matter on the resource, not something code can resolve."
            )
        return f"Video Indexer error {err}: {msg}.{hint}"
    return f"Video Indexer returned HTTP {resp.status_code}: {resp.text[:300]}"


def _strip_quotes(text: str) -> str:
    t = (text or "").strip()
    if len(t) >= 2 and t[0] == '"' and t[-1] == '"':
        return t[1:-1]
    return t


# ---------------------------------------------------------------------------
# Data plane
# ---------------------------------------------------------------------------

@dataclass(slots=True)
class IndexedVideo:
    video_id: str
    state: str
    name: str = ""
    duration_seconds: float = 0.0
    raw: dict[str, Any] = field(default_factory=dict)


class VideoIndexerClient:
    """Thin wrapper over the VI data plane.

    Deliberately plain ``requests`` rather than the Azure SDK: the data plane is a normal
    REST API and adding an SDK does not remove the auth problem. ``close()`` or context
    manager use is recommended so the session is released.
    """

    def __init__(self, config: VideoIndexerConfig, *, session: requests.Session | None = None):
        self.config = config
        self.session = session or requests.Session()

    def __enter__(self) -> VideoIndexerClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self.session.close()

    # -- helpers ----------------------------------------------------------

    @property
    def _account_url(self) -> str:
        return f"{VI_API_BASE}/{self.config.location}/Accounts/{self.config.account_id}"

    def _params(self, allow_edit: bool = True, **extra: Any) -> dict[str, Any]:
        params = {"accessToken": get_access_token(self.config, allow_edit=allow_edit)}
        params.update({k: v for k, v in extra.items() if v is not None})
        return params

    def _get(self, path: str, *, allow_edit: bool = True, **extra: Any) -> Any:
        resp = self.session.get(
            f"{self._account_url}{path}",
            params=self._params(allow_edit=allow_edit, **extra),
            timeout=120,
        )
        return self._handle(resp)

    def _post(self, path: str, *, json_body: Any = None, **extra: Any) -> Any:
        resp = self.session.post(
            f"{self._account_url}{path}",
            params=self._params(**extra),
            json=json_body,
            timeout=300,
        )
        return self._handle(resp)

    @staticmethod
    def _handle(resp: requests.Response) -> Any:
        if resp.status_code >= 400:
            raise VideoIndexerError(_auth_error_message(resp))
        if not resp.content:
            return None
        try:
            return resp.json()
        except ValueError:
            return resp.text

    # -- operations -------------------------------------------------------

    def upload_from_url(
        self,
        video_url: str,
        *,
        name: str = "",
        language: str = "en-US",
        indexing_preset: str = "standardVideo",
        indexing_preset_audio: str | None = None,
    ) -> IndexedVideo:
        """Index a video already reachable over HTTP(S).

        VI must be able to download the URL. A public URL, or an Azure Blob **SAS** URL,
        works; a private URL behind a firewall does not unless the account's managed
        identity is explicitly granted access.
        """

        extra: dict[str, Any] = {
            "videoUrl": video_url,
            "name": name or None,
            "language": language,
            "indexingPreset": indexing_preset,
        }
        if indexing_preset_audio:
            extra["streamingPreset"] = "NoStreaming"
            extra["indexingPresetAudio"] = indexing_preset_audio
        payload = self._post("/Videos", **extra)
        return _to_indexed_video(payload)

    def upload_file(
        self,
        path: Path | str,
        *,
        name: str = "",
        language: str = "en-US",
        indexing_preset: str = "standardVideo",
    ) -> IndexedVideo:
        """Upload raw bytes. Simpler than URL upload - no blob storage or SAS needed."""

        p = Path(path)
        files = {"file": (p.name, p.open("rb"), "video/mp4")}
        try:
            resp = self.session.post(
                f"{self._account_url}/Videos",
                params=self._params(
                    name=name or p.stem,
                    language=language,
                    indexingPreset=indexing_preset,
                ),
                files=files,
                timeout=900,
            )
        finally:
            for f in files.values():
                f[1].close()  # type: ignore[union-attr]
        return _to_indexed_video(self._handle(resp))

    def wait_until_indexed(
        self,
        video_id: str,
        *,
        poll_seconds: float = 15.0,
        timeout_seconds: float = 3600.0,
        on_progress: Any = None,
    ) -> IndexedVideo:
        """Poll until indexing finishes.

        VI returns ``Uploaded`` -> ``Processing`` -> ``Processed`` (or ``Failed``).
        Indexing roughly tracks video length but is not bounded by it, hence a wall-clock
        timeout rather than a calculated one.
        """

        started = time.monotonic()
        while True:
            data = self._get(f"/Videos/{video_id}/Index")
            video = _to_indexed_video(data)
            if on_progress:
                on_progress(video.state)
            if video.state in DONE_STATES:
                return video
            if video.state in FAILED_STATES:
                raise VideoIndexerError(
                    f"Indexing failed for video {video_id} (state {video.state}). "
                    "Check the video's Insights JSON for a failure reason."
                )
            if time.monotonic() - started > timeout_seconds:
                raise VideoIndexerError(
                    f"Indexing did not finish within {timeout_seconds:.0f}s "
                    f"(last state {video.state})."
                )
            time.sleep(poll_seconds)

    def get_insights(self, video_id: str) -> dict[str, Any]:
        """Full insights document for a processed video."""

        return self._get(f"/Videos/{video_id}/Index")

    def list_videos(self, *, page_size: int = 25) -> Any:
        return self._get("/Videos", pageSize=page_size)


def _to_indexed_video(payload: Any) -> IndexedVideo:
    if not isinstance(payload, dict):
        return IndexedVideo(video_id="", state="Unknown")
    return IndexedVideo(
        video_id=str(payload.get("id", "")),
        state=str(payload.get("state", "Unknown")),
        name=str(payload.get("name", "")),
        duration_seconds=_parse_timespan(payload.get("durationInSeconds")),
        raw=payload,
    )


def _parse_timespan(value: Any) -> float:
    """VI returns durations as ``"PT1M32.4S"`` or a float, depending on the endpoint."""

    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str) or not value.startswith("PT"):
        return 0.0
    import re

    match = re.match(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:([\d.]+)S)?", value)
    if not match:
        return 0.0
    hours = float(match.group(1) or 0)
    minutes = float(match.group(2) or 0)
    seconds = float(match.group(3) or 0)
    return hours * 3600 + minutes * 60 + seconds
