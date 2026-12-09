"""Config flow for Aqualisa integration."""

import logging

import aiohttp
import voluptuous as vol

from homeassistant import config_entries
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import AqualisaApi, AqualisaApiError
from .const import CONF_MFA_TYPE, CONF_REGION, DOMAIN, REGION_EU, REGION_UK

_LOGGER = logging.getLogger(__name__)

# The network or the Aqualisa cloud being unreachable, as opposed to the API
# answering with an error.
CONNECTION_ERRORS = (OSError, aiohttp.ClientError)


class AqualisaConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Aqualisa."""

    VERSION = 1

    def __init__(self):
        self._username: str = ""
        self._password: str = ""
        self._region: str = REGION_UK
        self._mfa_token: str = ""
        self._mfa_type: str = ""
        self._mfa_types: list[str] = []
        self._token_data: dict = {}
        self._reauth_entry: config_entries.ConfigEntry | None = None

    def _api(self) -> AqualisaApi:
        """An API client on Home Assistant's shared session."""
        return AqualisaApi(async_get_clientsession(self.hass), self._region)

    @staticmethod
    def _login_error(err: AqualisaApiError) -> str:
        """Map a failed login to the error shown on the form."""
        if "account_locked" in err.message_codes:
            return "account_locked"
        if err.is_auth_failure:
            return "invalid_auth"
        _LOGGER.error("Aqualisa login failed: %s", err)
        return "cannot_connect"

    async def _async_login(self):
        """Log in, then finish or move on to MFA. Raises on failure."""
        api = self._api()
        details = await api.login(self._username, self._password)
        self._token_data = api.token_data

        mfa_details = details.get("mfaDetails") or {}
        if mfa_details.get("bEnabled"):
            self._mfa_token = mfa_details.get("mfaToken", "")
            self._mfa_types = mfa_details.get("enabledMfaChallengeTypes") or []
            self._token_data = {}  # Not authenticated yet

            if len(self._mfa_types) == 1:
                self._mfa_type = self._mfa_types[0]
                # Auto-request challenge
                await api.mfa_challenge(self._mfa_token, self._mfa_type)
                return await self.async_step_mfa_code()

            return await self.async_step_mfa_select()

        # No MFA, login complete
        return self._finish_entry()

    async def async_step_user(self, user_input=None):
        """Handle the initial login step."""
        errors = {}

        if user_input is not None:
            self._username = user_input[CONF_USERNAME]
            self._password = user_input[CONF_PASSWORD]
            self._region = user_input.get(CONF_REGION, REGION_UK)

            # Claim the account before doing any network work. Adding it twice
            # would collide the entities' unique ids and start a second push
            # client. This sits outside the try below on purpose: the abort it
            # raises must not be caught by the broad handlers there.
            await self.async_set_unique_id(self._username.strip().lower())
            self._abort_if_unique_id_configured()

            try:
                return await self._async_login()
            except AqualisaApiError as err:
                errors["base"] = self._login_error(err)
            except CONNECTION_ERRORS as err:
                _LOGGER.warning("Could not reach Aqualisa: %s", str(err) or type(err).__name__)
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected error during login")
                errors["base"] = "cannot_connect"

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema({
                vol.Required(CONF_USERNAME): str,
                vol.Required(CONF_PASSWORD): str,
                vol.Optional(CONF_REGION, default=REGION_UK): vol.In({
                    REGION_UK: "United Kingdom",
                    REGION_EU: "Europe",
                }),
            }),
            errors=errors,
        )

    async def async_step_mfa_select(self, user_input=None):
        """Select MFA challenge type."""
        errors = {}

        if user_input is not None:
            self._mfa_type = user_input[CONF_MFA_TYPE]
            try:
                await self._api().mfa_challenge(self._mfa_token, self._mfa_type)
                return await self.async_step_mfa_code()
            except AqualisaApiError:
                errors["base"] = "mfa_failed"
            except CONNECTION_ERRORS:
                errors["base"] = "cannot_connect"

        options = {t: t for t in self._mfa_types}
        return self.async_show_form(
            step_id="mfa_select",
            data_schema=vol.Schema({
                vol.Required(CONF_MFA_TYPE): vol.In(options),
            }),
            errors=errors,
        )

    async def async_step_mfa_code(self, user_input=None):
        """Enter MFA code."""
        errors = {}

        if user_input is not None:
            mfa_code = user_input["mfa_code"]
            try:
                api = self._api()
                await api.mfa_login(self._mfa_token, mfa_code, self._mfa_type)
                self._token_data = api.token_data
                return self._finish_entry()
            except AqualisaApiError as err:
                if "mfa_code_invalid" in err.message_codes:
                    errors["base"] = "invalid_mfa"
                else:
                    errors["base"] = "mfa_failed"
            except CONNECTION_ERRORS:
                errors["base"] = "cannot_connect"

        return self.async_show_form(
            step_id="mfa_code",
            data_schema=vol.Schema({
                vol.Required("mfa_code"): str,
            }),
            errors=errors,
            description_placeholders={"mfa_type": self._mfa_type},
        )

    async def async_step_reauth(self, entry_data: dict | None = None):
        """Handle re-authentication when tokens expire."""
        self._reauth_entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
        if self._reauth_entry:
            self._username = self._reauth_entry.data.get(CONF_USERNAME, "")
            self._region = self._reauth_entry.data.get(CONF_REGION, REGION_UK)
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input=None):
        """Confirm re-authentication with password (and MFA if needed)."""
        errors = {}

        if user_input is not None:
            self._password = user_input[CONF_PASSWORD]
            try:
                return await self._async_login()
            except AqualisaApiError as err:
                errors["base"] = self._login_error(err)
            except CONNECTION_ERRORS as err:
                _LOGGER.warning("Could not reach Aqualisa: %s", str(err) or type(err).__name__)
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected error during re-auth")
                errors["base"] = "cannot_connect"

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({
                vol.Required(CONF_PASSWORD): str,
            }),
            errors=errors,
            description_placeholders={"username": self._username},
        )

    def _finish_entry(self):
        """Create the config entry, or update the one being reauthenticated."""
        data = {
            CONF_USERNAME: self._username,
            CONF_PASSWORD: self._password,
            CONF_REGION: self._region,
            "token_data": self._token_data,
        }
        if self._reauth_entry:
            self.hass.config_entries.async_update_entry(self._reauth_entry, data=data)
            self.hass.async_create_task(
                self.hass.config_entries.async_reload(self._reauth_entry.entry_id)
            )
            return self.async_abort(reason="reauth_successful")
        return self.async_create_entry(title=self._username, data=data)
