"""Aqualisa Cloud API client."""

import asyncio
import logging
import time
from datetime import datetime, timezone

import aiohttp

from .const import (
    AUTH_ERROR_CODES,
    BASE_URL_EU,
    BASE_URL_UK,
    BASE_URL_V2_EU,
    BASE_URL_V2_UK,
    REGION_EU,
)

# Keep retries short. This helper backs config entry setup as well as the
# control calls, so a long backoff would stall setup and, worse, turn a shower
# on minutes after the user asked for it.
MAX_RETRIES = 3
RETRY_BACKOFF_BASE = 1  # seconds
MAX_RETRY_DELAY = 2  # seconds

# Bound every request. Without this the session default applies, which is
# minutes, so three attempts against a host that accepts the connection and then
# stalls would still take a quarter of an hour.
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=10)
# Control calls get one attempt, and the cloud appears to wait for the shower to
# acknowledge before answering, so allow that single attempt a little longer.
CONTROL_TIMEOUT = aiohttp.ClientTimeout(total=20)

_LOGGER = logging.getLogger(__name__)


class AqualisaApiError(Exception):
    """Aqualisa API error."""

    def __init__(
        self,
        message: str,
        errors: list | None = None,
        *,
        http_status: int | None = None,
        auth_failed: bool = False,
    ):
        super().__init__(message)
        self.errors = errors or []
        self.http_status = http_status
        self.auth_failed = auth_failed

    @property
    def message_codes(self) -> list[str]:
        """Message codes the API returned with this error."""
        return [
            e.get("messageCode", "") for e in self.errors if isinstance(e, dict)
        ]

    @property
    def is_auth_failure(self) -> bool:
        """True when the credentials are wrong, rather than the service failing."""
        return self.auth_failed or any(
            code in AUTH_ERROR_CODES for code in self.message_codes
        )


# Everything a call can raise when the request does not get through. Platforms
# catch this and re-raise as HomeAssistantError so the user sees a real message
# instead of an unhandled traceback.
API_ERRORS = (AqualisaApiError, OSError, aiohttp.ClientError)


class AqualisaApi:
    """Aqualisa Cloud API client."""

    def __init__(self, session: aiohttp.ClientSession, region: str = "uk"):
        self._session = session
        self._region = region
        self._access_token: str | None = None
        self._refresh_token: str | None = None
        self._access_token_expires_at: float = 0
        self._refresh_token_expires_at: float = 0
        self._username: str | None = None
        self._password: str | None = None
        self._token_update_callback = None
        # Setup, the poll, push registration and control calls can all find the
        # token expired at once. Without this they would each refresh it, and a
        # re-login clearing the tokens could race another caller's request.
        self._token_lock = asyncio.Lock()

    def set_relogin_credentials(self, username: str, password: str) -> None:
        """Store credentials for automatic re-login on token expiry."""
        self._username = username
        self._password = password

    def set_token_update_callback(self, callback) -> None:
        """Register a callback invoked with token_data whenever tokens change."""
        self._token_update_callback = callback

    @property
    def base_url(self) -> str:
        if self._region == REGION_EU:
            return BASE_URL_EU
        return BASE_URL_UK

    @property
    def base_url_v2(self) -> str:
        if self._region == REGION_EU:
            return BASE_URL_V2_EU
        return BASE_URL_V2_UK

    @property
    def access_token(self) -> str | None:
        return self._access_token

    @property
    def refresh_token(self) -> str | None:
        return self._refresh_token

    @property
    def token_data(self) -> dict:
        return {
            "access_token": self._access_token,
            "refresh_token": self._refresh_token,
            "access_token_expires_at": self._access_token_expires_at,
            "refresh_token_expires_at": self._refresh_token_expires_at,
        }

    def restore_tokens(self, data: dict) -> None:
        self._access_token = data.get("access_token")
        self._refresh_token = data.get("refresh_token")
        self._access_token_expires_at = data.get("access_token_expires_at", 0)
        self._refresh_token_expires_at = data.get("refresh_token_expires_at", 0)

    def clear_tokens(self) -> None:
        """Clear all stored tokens."""
        self._access_token = None
        self._refresh_token = None
        self._access_token_expires_at = 0
        self._refresh_token_expires_at = 0

    async def _send(
        self, method: str, url: str, headers: dict, body: dict | None,
        timeout: aiohttp.ClientTimeout, params: dict | None = None,
    ) -> dict:
        """Make one HTTP exchange and return the decoded success payload.

        The official app treats a call as successful only when the HTTP status
        is 200 and the body's own status field is "1", and it reads the error
        codes out of the body whatever the HTTP status was. Do the same, so a
        rejection that arrives as, say, a 401 with a JSON body keeps its codes.
        """
        kwargs: dict = {"headers": headers, "timeout": timeout}
        if params:
            kwargs["params"] = params
        if method != "GET":
            kwargs["json"] = body or {}

        async with self._session.request(method, url, **kwargs) as resp:
            status = resp.status
            try:
                data = await resp.json(content_type=None)
            except ValueError:
                # Not JSON at all, e.g. an HTML error page from a gateway.
                data = None

        if not isinstance(data, dict):
            raise AqualisaApiError(
                f"Unexpected response from Aqualisa (HTTP {status})",
                http_status=status,
            )

        if status != 200 or data.get("status") != "1":
            errors = data.get("errors")
            err = AqualisaApiError(
                "", errors if isinstance(errors, list) else [], http_status=status
            )
            err.args = (f"API error (HTTP {status}): {err.message_codes}",)
            raise err

        return data

    async def _request(
        self, method: str, path: str, role: str = "appuserrole",
        body: dict | None = None, auth: bool = True, retry: bool = True,
        *, base_url: str | None = None, params: dict | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> dict:
        """Call the API, optionally retrying transient connection failures.

        Pass retry=False for anything that physically acts on the shower. A
        retried control call can land long after the user asked for it, which
        for a shower means water starting unexpectedly.
        """
        root = base_url or self.base_url
        url = f"{root}/{role}/{path}" if role else f"{root}/{path}"
        headers = {"accept": "application/json"}
        if extra_headers:
            headers.update(extra_headers)
        if auth and self._access_token:
            headers["Authorization"] = f"Bearer {self._access_token}"
        if method != "GET":
            headers["Content-Type"] = "application/json"

        timeout = REQUEST_TIMEOUT if retry else CONTROL_TIMEOUT
        attempts = MAX_RETRIES if retry else 1
        reauthenticated = False
        last_err: Exception | None = None
        attempt = 0
        while attempt < attempts:
            try:
                return await self._send(method, url, headers, body, timeout, params=params)

            except AqualisaApiError as err:
                if not (auth and err.http_status == 401):
                    raise
                # The server no longer accepts a token that our clock still
                # considers valid. Expire it locally so the next call renews it
                # rather than repeating the same rejected token until it lapses.
                self._access_token_expires_at = 0
                if not retry or reauthenticated:
                    raise
                reauthenticated = True
                await self.ensure_token()
                headers["Authorization"] = f"Bearer {self._access_token}"
                # Renewing the token does not use up one of the attempts.
                continue

            except (OSError, aiohttp.ClientError) as err:
                last_err = err
                attempt += 1
                if attempt >= attempts:
                    break
                delay = min(RETRY_BACKOFF_BASE * (2 ** (attempt - 1)), MAX_RETRY_DELAY)
                _LOGGER.warning(
                    "Aqualisa API request failed (attempt %d/%d): %s. Retrying in %ds",
                    attempt, attempts, str(err) or type(err).__name__, delay,
                )
                await asyncio.sleep(delay)

        raise last_err

    def _store_tokens(self, details: dict) -> None:
        if not details.get("accessToken"):
            raise AqualisaApiError("Aqualisa returned no access token")
        now = time.time()
        self._access_token = details["accessToken"]
        self._access_token_expires_at = now + details.get("expiresIn", 3600)
        self._refresh_token = details.get("refreshToken", self._refresh_token)
        if details.get("refreshTokenExpiresIn"):
            self._refresh_token_expires_at = now + details["refreshTokenExpiresIn"]
        if self._token_update_callback is not None:
            try:
                self._token_update_callback(self.token_data)
            except Exception:
                _LOGGER.exception("Aqualisa token update callback failed")

    async def login(self, username: str, password: str) -> dict:
        """Login and return response details (may contain mfaDetails)."""
        try:
            data = await self._request("POST", "authmodule/login", role="publicrole", body={
                "accountType": "AppUser",
                "username": username,
                "password": password,
                "rememberMe": True,
            }, auth=False)
        except AqualisaApiError as err:
            # The login endpoint refusing outright is a credentials problem even
            # when it sends no code we recognise. Say so, or the caller would
            # keep retrying a login that can only fail and may lock the account.
            if err.http_status in (401, 403):
                err.auth_failed = True
            raise
        details = data.get("details") or {}
        if details.get("accessToken"):
            self._store_tokens(details)
        return details

    async def mfa_challenge(self, mfa_token: str, challenge_type: str) -> dict:
        """Request MFA challenge (SMS or Email)."""
        data = await self._request("POST", "authmodule/mfa/challenge", role="publicrole", body={
            "mfaToken": mfa_token,
            "challengeType": challenge_type,
        }, auth=False)
        return data.get("details") or {}

    async def mfa_login(self, mfa_token: str, mfa_code: str, challenge_type: str) -> dict:
        """Complete MFA login."""
        data = await self._request("POST", "authmodule/mfa/login", role="publicrole", body={
            "mfaToken": mfa_token,
            "mfaCode": mfa_code,
            "challengeType": challenge_type,
            "rememberMe": True,
        }, auth=False)
        details = data.get("details") or {}
        self._store_tokens(details)
        return details

    def _access_token_valid(self) -> bool:
        return time.time() < self._access_token_expires_at - 60

    async def ensure_token(self) -> None:
        """Refresh access token if expired, re-login if refresh token is also expired."""
        if self._access_token_valid():
            return

        async with self._token_lock:
            # Another caller may have renewed it while we waited for the lock.
            if self._access_token_valid():
                return

            # If refresh token is still valid, use it
            if self._refresh_token and time.time() < self._refresh_token_expires_at - 60:
                _LOGGER.debug("Refreshing Aqualisa access token")
                try:
                    data = await self._request("POST", "authmodule/refresh", role="publicrole", body={
                        "accessToken": self._access_token,
                        "refreshToken": self._refresh_token,
                    }, auth=False)
                    self._store_tokens(data.get("details") or {})
                    return
                except AqualisaApiError:
                    _LOGGER.warning("Token refresh failed, will attempt re-login")

            # Refresh token expired or refresh failed — re-login with stored credentials
            if self._username and self._password:
                _LOGGER.info("Re-logging in to Aqualisa (refresh token expired)")
                self.clear_tokens()
                await self.login(self._username, self._password)
                if not self._access_token:
                    raise AqualisaApiError(
                        "Re-login requires MFA, please reconfigure", auth_failed=True
                    )
                return

            raise AqualisaApiError("Session expired and no credentials available for re-login")

    async def list_homes(self) -> list[dict]:
        await self.ensure_token()
        data = await self._request("GET", "homesmodule/list")
        return (data.get("details") or {}).get("homes") or []

    async def list_showers(self, home_id: int) -> list[dict]:
        await self.ensure_token()
        data = await self._request("GET", f"appliancesmodule/list?id={home_id}")
        return (data.get("details") or {}).get("appliances") or []

    async def view_shower(self, shower_id: int) -> dict:
        await self.ensure_token()
        try:
            data = await self._request(
                "GET",
                "appliancesmodule/view",
                base_url=self.base_url_v2,
                params={"Id": shower_id},
                extra_headers={"Cache-Control": "no-cache"},
            )
            return data.get("details") or {}
        except AqualisaApiError as err:
            if err.http_status != 404:
                raise
            # Fall back to v1 if v2 view is unavailable for this account/region.
            data = await self._request(
                "GET",
                f"appliancesmodule/view?Id={shower_id}",
                extra_headers={"Cache-Control": "no-cache"},
            )
            return data.get("details") or {}

    async def register_controller(
        self, external_id: str, name: str = "Home Assistant",
    ) -> dict:
        """Register as an Aqualisa v2 virtual controller to get Azure IoT Hub credentials."""
        await self.ensure_token()
        data = await self._request(
            "POST",
            "controllersmodule/register",
            base_url=self.base_url_v2,
            body={"externalId": external_id, "name": name},
        )
        return data.get("details") or {}

    async def get_usage(
        self,
        shower_id: int,
        period_type: str,
        start_time: datetime,
        end_time: datetime,
    ) -> dict:
        """Fetch server-side usage aggregates and intervals from Aqualisa v2 API."""
        await self.ensure_token()
        start_str = start_time.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        end_str = end_time.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        data = await self._request(
            "GET",
            "applianceusagemodule/usage",
            base_url=self.base_url_v2,
            params={
                "AppliancesId": shower_id,
                "TimePeriodType": period_type,
                "StartTime": start_str,
                "EndTime": end_str,
            },
        )
        return data.get("details") or {}

    async def start_shower(
        self, shower_id: int, outlet_id: int, flow: int, temperature: float,
        duration: int,
    ) -> dict:
        await self.ensure_token()
        # The cloud expects UTC here, as the official app sends.
        timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        data = await self._request("POST", "appliancecontrolmodule/start", body={
            "appliancesId": shower_id,
            "outletsId": outlet_id,
            "flow": flow,
            "temperature": temperature,
            "timestamp": timestamp,
            "maximumDuration": duration,
        }, retry=False)
        return data.get("details") or {}

    async def stop_shower(self, shower_id: int) -> dict:
        await self.ensure_token()
        timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        data = await self._request("POST", "appliancecontrolmodule/stop", body={
            "appliancesId": shower_id,
            "timestamp": timestamp,
        }, retry=False)
        return data.get("details") or {}

    async def update_shower(
        self, shower_id: int, outlet_id: int, flow: int, temperature: float,
    ) -> dict:
        await self.ensure_token()
        data = await self._request("POST", "appliancecontrolmodule/edit", body={
            "appliancesId": shower_id,
            "outletsId": outlet_id,
            "flow": flow,
            "temperature": temperature,
        }, retry=False)
        return data.get("details") or {}

    async def register_push(self, installation_id: str, fcm_token: str) -> dict:
        """Register for push notifications."""
        await self.ensure_token()
        url = self.base_url.replace("v1", "notificationsmodule").rstrip("/") + "/apppushsubscriptions/register"
        headers = {
            "accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self._access_token}",
        }
        _LOGGER.debug("Push registration URL: %s", url)
        async with self._session.post(url, headers=headers, timeout=REQUEST_TIMEOUT, json={
            "installationId": installation_id,
            "pnsHandle": fcm_token,
            "platform": 4,
        }) as resp:
            if resp.status != 200:
                text = await resp.text()
                _LOGGER.warning("Push registration HTTP %d: %s", resp.status, text[:200])
                return {}
            data = await resp.json(content_type=None)
        if not isinstance(data, dict) or data.get("status") != "1":
            _LOGGER.warning(
                "Push notification registration failed: %s",
                data.get("errors") if isinstance(data, dict) else data,
            )
            return {}
        _LOGGER.info("Push notification registration successful")
        return data

    async def get_all_showers(self) -> list[dict]:
        """Get all showers across all homes with full details."""
        homes = await self.list_homes()
        showers = []
        for home in homes:
            home_id = home.get("homesId")
            if home_id is None:
                continue
            home_name = home.get("name", "Home")
            appliances = await self.list_showers(home_id)
            for app in appliances:
                appliance_id = app.get("applianceId")
                if appliance_id is None:
                    continue
                details = await self.view_shower(appliance_id)
                details["_home_id"] = home_id
                details["_home_name"] = home_name
                showers.append(details)
        return showers
