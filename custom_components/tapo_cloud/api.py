"""Async client for the TP-Link cloud V2 API (Kasa and Tapo clouds).

TP-Link runs two parallel cloud services for the same account:

  Kasa: https://n-wap.tplinkcloud.com     (appType Kasa_Android_Mix)
  Tapo: https://n-wap.i.tplinkcloud.com   (appType TP-Link_Tapo_Android)

Account requests are signed with HMAC-SHA1
using an app-level AccessKey/SecretKey pair, and device commands are
relayed to the device over its own cloud connection ("passthrough").

Because commands travel device->cloud, control keeps working even when
the device's local API is unreachable — e.g. after a firmware update
switched the device to the (still unsupported) TPAP local protocol.

Protocol details derived from the GPL-3.0 project
https://github.com/piekstra/tplink-cloud-api
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import math
import re
import ssl
import uuid
from copy import copy
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

import aiohttp

from .const import LIGHT_DEVICE_TYPES, SWITCH_DEVICE_TYPES
from .hub import is_kh100
from .regional import (
    IOT_SERVICE,
    SMART_TYPES,
    account_origin,
    matched_route,
    regional_origin,
    valid_thing_id,
)

_LOGGER = logging.getLogger(__name__)

KASA_HOST = "https://n-wap.tplinkcloud.com"
TAPO_HOST = "https://n-wap.i.tplinkcloud.com"

KASA_APP_TYPE = "Kasa_Android_Mix"
TAPO_APP_TYPE = "TP-Link_Tapo_Android"
APP_VER = "3.4.451"

# App-level signing keys from the official Android apps. These identify
# the client application, not the user account.
KASA_ACCESS_KEY = "e37525375f8845999bcc56d5e6faa76d"
KASA_SECRET_KEY = "314bc6700b3140ca80bc655e527cb062"
TAPO_ACCESS_KEY = "4d11b6b9d5ea4d19a829adbb9714b057"
TAPO_SECRET_KEY = "6ed7d97f3e73467f8a5bab90b577ba4c"

# Both official apps sign with this fixed timestamp.
SIGNING_TIMESTAMP = "9999999999"

PATH_ACCOUNT_STATUS = "/api/v2/account/getAccountStatusAndUrl"
PATH_LOGIN = "/api/v2/account/login"
PATH_REFRESH = "/api/v2/account/refreshToken"
PATH_MFA_LOGIN = "/api/v2/account/checkMFACodeAndLogin"
PATH_TAPO_PASSTHROUGH = "/api/v2/common/passthrough"
PATH_SERVICE_URL = "/api/v2/common/getAppServiceUrl"
PATH_LIST_PAGE = "/api/v2/common/getDeviceListByPage"
_PAGE_SIZE = 20
_LIST_TYPES = sorted(LIGHT_DEVICE_TYPES | SWITCH_DEVICE_TYPES | {
    "SMART.IPCAMERA", "SMART.TAPOHUB", "SMART.KASAHUB", "SMART.TAPOSENSOR",
    "SMART.TAPOROBOVAC",
})
_CLOUD_PATHS = {
    "/",
    PATH_ACCOUNT_STATUS,
    PATH_LOGIN,
    PATH_REFRESH,
    PATH_MFA_LOGIN,
    PATH_SERVICE_URL,
    PATH_LIST_PAGE,
    PATH_TAPO_PASSTHROUGH,
}

ERR_MFA_REQUIRED = -20677
ERR_TOKEN_EXPIRED = -20651
ERR_REFRESH_TOKEN_EXPIRED = -20655
ERR_WRONG_CREDENTIALS = -20601
ERR_ACCOUNT_LOCKED = -20675

_CA_CHAIN = Path(__file__).parent / "certs" / "tplink-ca-chain.pem"

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=30)


class TPLinkCloudError(Exception):
    """Base error for cloud API failures."""

    def __init__(self, message: str, error_code: int | None = None) -> None:
        super().__init__(message)
        self.error_code = error_code if type(error_code) is int else None


def _retry_delay(value: str | None) -> int:
    """Read Retry-After seconds or a GMT date, bounded to one day."""
    if not isinstance(value, str) or not value:
        return 60
    value = value.strip()
    try:
        if value.isascii() and value.isdecimal():
            seconds = int(value.lstrip("0")[:6] or "0")
        else:
            target = parsedate_to_datetime(value)
            seconds = math.ceil((target - datetime.now(UTC)).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return 60
    return max(1, min(86400, seconds))


class TPLinkRateLimited(TPLinkCloudError):
    """No requests should reach this cloud until its cooldown expires."""

    def __init__(self, retry_after: int) -> None:
        super().__init__("TP-Link cloud rate limit reached", error_code=429)
        self.retry_after = retry_after


class TPLinkAuthError(TPLinkCloudError):
    """Wrong credentials or locked account."""


class TPLinkMFARequiredError(TPLinkCloudError):
    """Login requires a multi-factor verification code."""

    def __init__(self, message: str, mfa_type: str | None = None) -> None:
        super().__init__(message, error_code=ERR_MFA_REQUIRED)
        self.mfa_type = mfa_type


class TPLinkTokenExpiredError(TPLinkCloudError):
    """Auth or refresh token has expired."""


def wap_origin(url: object) -> str | None:
    """Accept only HTTPS origins for TP-Link's global and regional WAP servers."""
    if isinstance(url, str) and re.fullmatch(
        r"https://(?:n-)?(?:(?:[a-z]{2,4}[0-9]{1,2}|eu|us|ap)-)?"
        r"wap(?:-gw)?(?:[.]i)?[.]tplinkcloud[.]com/?",
        url,
    ):
        return url.removesuffix("/")
    return None


def build_ssl_context() -> ssl.SSLContext:
    """Build an SSL context trusting both public CAs and TP-Link's private CA.

    The n-*.tplinkcloud.com V2 endpoints present certificates issued by
    TP-Link's own CA, which is not in the system trust store. Blocking —
    call from an executor.
    """
    context = ssl.create_default_context()
    context.load_verify_locations(cafile=str(_CA_CHAIN))
    return context


def _signing_headers(
    body_json: str, url_path: str, access_key: str, secret_key: str
) -> dict[str, str]:
    """Compute Content-MD5 and X-Authorization headers for a V2 request."""
    content_md5 = base64.b64encode(hashlib.md5(body_json.encode()).digest()).decode()
    nonce = str(uuid.uuid4())
    sig_string = f"{content_md5}\n{SIGNING_TIMESTAMP}\n{nonce}\n{url_path}"
    signature = hmac.new(
        secret_key.encode(), sig_string.encode(), hashlib.sha1
    ).hexdigest()
    return {
        "Content-MD5": content_md5,
        "X-Authorization": (
            f"Timestamp={SIGNING_TIMESTAMP}, Nonce={nonce}, "
            f"AccessKey={access_key}, Signature={signature}"
        ),
    }


def thing_server(device: dict[str, Any]) -> str | None:
    """Only send Tapo credentials to a regional TP-Link IoT app server."""
    if not valid_thing_id(device.get("deviceId")):
        return None
    return regional_origin(device.get("appServerUrlV2")) or regional_origin(
        device.get("appServerUrl")
    )


def _check_write_status(*sections: dict[str, Any]) -> None:
    """A rejection at any layer overrides a nested success."""
    for section in sections:
        for key in ("err_code", "error_code"):
            code = section.get(key, 0)
            if type(code) is not int:
                raise TPLinkCloudError("Invalid write acknowledgement")
            if code != 0:
                raise TPLinkCloudError("Device rejected command", code)


def _check_relay_result(
    envelope: dict[str, Any], response: dict[str, Any] | None
) -> None:
    """A successful cloud relay does not guarantee the device accepted the write."""
    if response is None:
        raise TPLinkCloudError("Missing relay response")
    system = response.get("system")
    ack = system.get("set_relay_state") if isinstance(system, dict) else None
    if not isinstance(ack, dict) or "err_code" not in ack:
        raise TPLinkCloudError("Missing relay acknowledgement")
    _check_write_status(envelope, envelope["result"], response, system, ack)


def _thing_result(envelope: Any, method: str | None = None) -> dict[str, Any]:
    """Unwrap services-sync without including response contents in errors."""
    if isinstance(envelope, dict) and envelope.get("code") == 401:
        raise TPLinkTokenExpiredError("IoT session expired", 401)
    try:
        if envelope.get("code", 0) != 0 or envelope.get("error_code", 0) != 0:
            raise TPLinkCloudError(
                "IoT service rejected request", envelope.get("code") or envelope.get("error_code")
            )
        data = envelope["outputParams"]["responseData"]
        if isinstance(data, str):
            data = json.loads(data)
        if data.get("error_code", 0) != 0:
            raise TPLinkCloudError("IoT passthrough failed", data["error_code"])
        results = data["result"]["responses"]
        if not isinstance(results, list) or len(results) != 1:
            raise TPLinkCloudError("Expected one IoT response")
        result = results[0]
        if method is not None and result.get("method", method) != method:
            raise TPLinkCloudError("Unexpected SMART response method")
        if type(result.get("error_code")) is not int or result["error_code"] != 0:
            raise TPLinkCloudError("SMART device rejected request", result.get("error_code"))
        payload = result.get("result", {})
        if isinstance(payload, dict):
            if method == "set_device_info":
                _check_write_status(
                    envelope, envelope["outputParams"], data, data["result"], result, payload
                )
                if type(envelope.get("code", 0)) is not int:
                    raise TPLinkCloudError("Invalid IoT service status")
            return payload
    except (AttributeError, KeyError, TypeError, ValueError):
        pass
    raise TPLinkCloudError("Invalid IoT service response")


class TPLinkCloud:
    """Client for one of the two TP-Link clouds ("kasa" or "tapo")."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        ssl_context: ssl.SSLContext,
        cloud_type: str,
        term_id: str,
    ) -> None:
        self._session = session
        self._ssl = ssl_context
        self.cloud_type = cloud_type
        self._term_id = term_id
        self.retry_deadlines: dict[str, float] = {}
        self._use_paged_list = False

        if cloud_type == "tapo":
            self._access_key = TAPO_ACCESS_KEY
            self._secret_key = TAPO_SECRET_KEY
            self._app_type = TAPO_APP_TYPE
            self.host = TAPO_HOST
        else:
            self._access_key = KASA_ACCESS_KEY
            self._secret_key = KASA_SECRET_KEY
            self._app_type = KASA_APP_TYPE
            self.host = KASA_HOST

        self.token: str | None = None
        self.refresh_token: str | None = None

        self._query_params = {
            "appName": self._app_type,
            "appVer": APP_VER,
            "netType": "wifi",
            "termID": term_id,
            "ospf": "Android 14",
            "brand": "TPLINK",
            "locale": "en_US",
            "model": "Pixel",
            "termName": "Pixel",
            "termMeta": "Pixel",
        }
        self._headers = {
            "User-Agent": "Dalvik/2.1.0 (Linux; U; Android 14; Pixel Build/UP1A)",
            "Content-Type": "application/json;charset=UTF-8",
        }

    def _check_cooldown(self, response: aiohttp.ClientResponse | None = None) -> None:
        """Gate every transport and retain the longest concurrent HTTP 429 limit."""
        if response is not None and response.status != 429:
            return
        now = asyncio.get_running_loop().time()
        until = self.retry_deadlines.get(self.cloud_type, 0.0)
        if response is not None:
            delay = _retry_delay(response.headers.get("Retry-After"))
            until = max(until, now + delay)
            self.retry_deadlines[self.cloud_type] = until
        if until > now:
            raise TPLinkRateLimited(math.ceil(until - now))

    async def _post(
        self,
        base_url: str,
        url_path: str,
        body: dict[str, Any],
        with_token: bool = True,
    ) -> dict[str, Any]:
        """POST a signed request and return the parsed JSON envelope."""
        origin = wap_origin(base_url)
        # A device may list an IoT server. Never send account credentials,
        # refresh tokens or inventory requests to that endpoint.
        if origin is None and with_token and (
            url_path == PATH_TAPO_PASSTHROUGH
            or (url_path == "/" and body.get("method") == "passthrough")
        ):
            origin = regional_origin(base_url)
        if origin is None or url_path not in _CLOUD_PATHS:
            raise TPLinkCloudError("Invalid cloud endpoint")
        body_json = json.dumps(body)
        params = dict(self._query_params)
        if with_token and self.token:
            params["token"] = self.token
        headers = {
            **self._headers,
            **_signing_headers(body_json, url_path, self._access_key, self._secret_key),
        }
        url = origin if url_path == "/" else f"{origin}{url_path}"
        try:
            self._check_cooldown()
            async with self._session.post(
                url,
                data=body_json,
                params=params,
                headers=headers,
                ssl=self._ssl,
                timeout=REQUEST_TIMEOUT,
                allow_redirects=False,
            ) as response:
                self._check_cooldown(response)
                if response.status != 200:
                    raise TPLinkCloudError("Cloud HTTP request failed", response.status)
                envelope = await response.json(content_type=None)
        except (TimeoutError, aiohttp.ClientError, ValueError):
            # Transport exceptions may include the request URL and its token.
            raise TPLinkCloudError("Cloud request failed") from None
        if not isinstance(envelope, dict) or type(envelope.get("error_code")) is not int:
            raise TPLinkCloudError("Invalid cloud response")
        return envelope

    async def _get_regional_url(self, username: str) -> str:
        body = {"appType": self._app_type, "cloudUserName": username}
        envelope = await self._post(self.host, PATH_ACCOUNT_STATUS, body, with_token=False)
        if envelope.get("error_code") == 0:
            result = envelope.get("result")
            if self.cloud_type == "tapo" and isinstance(result, dict):
                tapo_origin = wap_origin(result.get("appServerUrlV2"))
                if tapo_origin and tapo_origin.endswith(".i.tplinkcloud.com"):
                    return tapo_origin
            if isinstance(result, dict) and "appServerUrl" in result:
                origin = wap_origin(result["appServerUrl"])
                if origin is None:
                    raise TPLinkCloudError("Invalid regional account server")
                return origin
        return self.host

    async def async_login(self, username: str, password: str) -> None:
        """Log in with account credentials.

        Raises TPLinkMFARequiredError when the account needs a
        verification code; complete the login with async_verify_mfa().
        """
        self.host = await self._get_regional_url(username)
        body = {
            "appType": self._app_type,
            "appVersion": APP_VER,
            "cloudPassword": password,
            "cloudUserName": username,
            "platform": "Android",
            "refreshTokenNeeded": True,
            "supportBindAccount": False,
            "terminalUUID": self._term_id,
            "terminalName": "Home Assistant",
            "terminalMeta": "Home Assistant",
        }
        envelope = await self._post(self.host, PATH_LOGIN, body, with_token=False)
        self._handle_login_result(envelope)

    async def async_verify_mfa(self, username: str, password: str, code: str) -> None:
        """Complete a login challenged with MFA."""
        body = {
            "appType": self._app_type,
            "cloudPassword": password,
            "cloudUserName": username,
            "code": code,
            "terminalUUID": self._term_id,
        }
        envelope = await self._post(self.host, PATH_MFA_LOGIN, body, with_token=False)
        error_code = envelope.get("error_code")
        if error_code != 0:
            raise TPLinkAuthError("MFA verification failed", error_code)
        self._store_tokens(envelope.get("result") or {})

    def _handle_login_result(self, envelope: dict[str, Any]) -> None:
        error_code = envelope.get("error_code")
        if error_code == 0:
            self._store_tokens(envelope.get("result") or {})
            return
        if error_code == ERR_MFA_REQUIRED:
            raise TPLinkMFARequiredError("MFA verification required")
        if error_code in (ERR_WRONG_CREDENTIALS, ERR_ACCOUNT_LOCKED):
            raise TPLinkAuthError("Authentication failed", error_code)
        raise TPLinkCloudError("Login failed", error_code)

    def _store_tokens(self, result: dict[str, Any]) -> None:
        if not isinstance(result, dict):
            raise TPLinkCloudError("Invalid login response")
        token = result.get("token")
        refresh_token = result.get("refreshToken") or self.refresh_token
        if not isinstance(token, str) or not token or (
            refresh_token is not None and not isinstance(refresh_token, str)
        ):
            raise TPLinkCloudError("Invalid login tokens")
        self.token = token
        self.refresh_token = refresh_token

    async def async_refresh_login(self) -> None:
        """Get a fresh auth token using the stored refresh token."""
        if not self.refresh_token:
            raise TPLinkTokenExpiredError("No refresh token available")
        body = {
            "appType": self._app_type,
            "refreshToken": self.refresh_token,
            "terminalUUID": self._term_id,
        }
        envelope = await self._post(self.host, PATH_REFRESH, body, with_token=False)
        error_code = envelope.get("error_code")
        if error_code == 0:
            self._store_tokens(envelope.get("result") or {})
            return
        if error_code == ERR_REFRESH_TOKEN_EXPIRED:
            self.refresh_token = None
            raise TPLinkTokenExpiredError(
                "Refresh token expired", error_code=error_code
            )
        raise TPLinkCloudError("Token refresh failed", error_code)

    async def async_get_device_list(self) -> list[dict[str, Any]]:
        """Use paged inventory when the cloud rejects the legacy list method."""
        if self._use_paged_list:
            return await self._async_paged_list()
        envelope = await self._post(self.host, "/", {"method": "getDeviceList"})
        if envelope.get("error_code") in (-20103, -20104):
            devices = await self._async_paged_list()
            self._use_paged_list = True
            return devices
        return self._list_records(envelope)

    @staticmethod
    def _list_records(envelope: dict[str, Any]) -> list[dict[str, Any]]:
        error_code = envelope.get("error_code")
        if error_code == 0:
            result = envelope.get("result")
            devices = result.get("deviceList") if isinstance(result, dict) else None
            if not isinstance(devices, list):
                raise TPLinkCloudError("Invalid device list")
            valid = [
                device for device in devices
                if isinstance(device, dict)
                and isinstance(device.get("deviceId"), str)
                and device["deviceId"]
            ]
            if devices and not valid:
                raise TPLinkCloudError("No usable records in device list")
            return valid
        if error_code == ERR_TOKEN_EXPIRED:
            raise TPLinkTokenExpiredError("Auth token expired", error_code=error_code)
        raise TPLinkCloudError("Device list request failed", error_code)

    async def _async_paged_list(self) -> list[dict[str, Any]]:
        """Never replace the inventory with only the first page of an account."""
        devices: dict[str, dict[str, Any]] = {}
        index = 0
        expected_total: int | None = None
        for _ in range(50):
            reply = await self._post(
                self.host,
                PATH_LIST_PAGE,
                {"deviceTypeList": _LIST_TYPES, "index": index, "limit": _PAGE_SIZE},
            )
            records = self._list_records(reply)
            result = reply["result"]
            count = len(result["deviceList"])
            total = result.get("totalNum", result.get("total"))
            offset = result.get("index", index)
            if type(offset) is not int or offset != index:
                raise TPLinkCloudError("Unexpected inventory page")
            if index == 0:
                expected_total = total
            if total != expected_total or (
                total is not None and (type(total) is not int or total < index + count)
            ):
                raise TPLinkCloudError("Inconsistent inventory size")
            devices.update((d["deviceId"], d) for d in records)
            index += count
            if len(devices) != index or count > _PAGE_SIZE:
                raise TPLinkCloudError("Invalid or repeated inventory records")
            if total is not None:
                if index == total:
                    return list(devices.values())
                if not count:
                    raise TPLinkCloudError("Incomplete device list")
            elif count < _PAGE_SIZE:
                return list(devices.values())
        raise TPLinkCloudError("Device list exceeded page limit")

    def _iot_headers(self) -> dict[str, str]:
        """IoT endpoints use the Tapo session, separate from the Kasa login."""
        if not self.token:
            raise TPLinkTokenExpiredError("Missing Tapo session")
        return {
            "Authorization": f"ut|{self.token}",
            "app-cid": f"app:{self._app_type}:{self._term_id}",
            "x-app-name": self._app_type,
            "x-app-version": APP_VER,
            "x-term-id": self._term_id,
            "x-ospf": "Android 14",
            "x-net-type": "wifi",
            "x-strict": "0",
            "x-locale": "en_US",
        }

    async def async_resolve_routes(self, wanted: set[str]) -> dict[str, str]:
        """Look up missing regional routes for this account without adding new devices."""
        reply = await self._post(self.host, PATH_SERVICE_URL, {"serviceIds": [IOT_SERVICE]})
        code = reply.get("error_code")
        if code == ERR_TOKEN_EXPIRED:
            raise TPLinkTokenExpiredError("Directory session expired", code)
        server = account_origin(reply)
        if type(code) is not int or code != 0 or not server:
            raise TPLinkCloudError("IoT directory unavailable", code if code else None)

        routes: dict[str, str] = {}
        for page in range(10):
            try:
                self._check_cooldown()
                async with self._session.get(
                    f"{server}/v2/things",
                    params={"page": page, "pageSize": 100},
                    headers=self._iot_headers(),
                    ssl=self._ssl,
                    timeout=aiohttp.ClientTimeout(total=6),
                    allow_redirects=False,
                ) as response:
                    self._check_cooldown(response)
                    if response.status == 401:
                        raise TPLinkTokenExpiredError("IoT session expired", 401)
                    if response.status != 200:
                        raise TPLinkCloudError("IoT inventory unavailable", response.status)
                    body = await response.json(content_type=None)
            except (TimeoutError, aiohttp.ClientError, ValueError):
                raise TPLinkCloudError("IoT inventory request failed") from None
            if not isinstance(body, dict) or not isinstance(body.get("data"), list):
                raise TPLinkCloudError("Invalid IoT inventory")
            if body.get("error_code", 0) != 0 or body.get("code", 0) != 0:
                raise TPLinkCloudError("IoT inventory rejected")
            records = body["data"]
            for record in records:
                if match := matched_route(record, server, wanted):
                    key, origin = match
                    routes[key] = origin
            total = body.get("total")
            if len(routes) == len(wanted) or not records:
                break
            if type(total) is int:
                if page * 100 + len(records) >= total:
                    break
            elif len(records) < 100:
                break
        return routes

    async def async_thing_service(
        self, server: str, device_id: str, command: dict[str, Any]
    ) -> dict[str, Any]:
        """Run a single SMART method through the regional IoT service."""
        if not self.token:
            raise TPLinkTokenExpiredError("Missing Tapo session")
        if not valid_thing_id(device_id) or not (server := regional_origin(server)):
            raise TPLinkCloudError("Invalid IoT destination")
        url = f"{server}/v1/things/{device_id}/services-sync"
        headers = self._iot_headers()
        request = {"method": "multipleRequest", "params": {"requests": [command]}}
        body = {"serviceId": "passthrough", "inputParams": {"requestData": request}}
        try:
            self._check_cooldown()
            async with self._session.post(
                url, json=body, headers=headers, ssl=self._ssl,
                timeout=REQUEST_TIMEOUT, allow_redirects=False,
            ) as response:
                self._check_cooldown(response)
                if response.status == 401:
                    raise TPLinkTokenExpiredError("IoT session expired", 401)
                if response.status != 200:
                    raise TPLinkCloudError("IoT HTTP request failed", response.status)
                envelope = await response.json(content_type=None)
        except (TimeoutError, aiohttp.ClientError, ValueError):
            raise TPLinkCloudError("IoT service request failed") from None
        payload = _thing_result(envelope, command.get("method"))
        if payload.get("device_id", device_id) != device_id:
            raise TPLinkCloudError("Unexpected SMART response device")
        return payload

    async def async_passthrough(
        self, app_server_url: str, device_id: str, request_data: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Relay a command to a device over its cloud connection."""
        if self.cloud_type == "tapo":
            body: dict[str, Any] = {
                "deviceId": device_id,
                "requestData": json.dumps(request_data),
            }
            envelope = await self._post(app_server_url, PATH_TAPO_PASSTHROUGH, body)
        else:
            body = {
                "method": "passthrough",
                "params": {
                    "deviceId": device_id,
                    "requestData": json.dumps(request_data),
                },
            }
            envelope = await self._post(app_server_url, "/", body)

        error_code = envelope.get("error_code")
        if type(error_code) is not int:
            raise TPLinkCloudError("Invalid passthrough status")
        if error_code == ERR_TOKEN_EXPIRED:
            raise TPLinkTokenExpiredError("Auth token expired", error_code=error_code)
        if error_code != 0:
            raise TPLinkCloudError("Passthrough failed", error_code)
        result = envelope.get("result")
        response_data = result.get("responseData") if isinstance(result, dict) else None
        if isinstance(response_data, str):
            try:
                response_data = json.loads(response_data)
            except ValueError:
                raise TPLinkCloudError("Invalid passthrough response") from None
        if response_data is not None and not isinstance(response_data, dict):
            raise TPLinkCloudError("Invalid passthrough response")
        if "set_relay_state" in request_data.get("system", {}):
            _check_relay_result(envelope, response_data)
        return response_data


class TPLinkCloudBridge:
    """Manages both clouds for one TP-Link account."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        ssl_context: ssl.SSLContext,
        username: str,
        password: str,
        term_id: str,
    ) -> None:
        self.username = username
        self._password = password
        self.kasa = TPLinkCloud(session, ssl_context, "kasa", term_id)
        self.tapo = TPLinkCloud(session, ssl_context, "tapo", term_id)
        self._login_locks = {self.kasa: asyncio.Lock(), self.tapo: asyncio.Lock()}
        self._login_errors: dict[TPLinkCloud, TPLinkCloudError] = {}
        self._rejections: dict[TPLinkCloud, int] = {}
        self._retry_login_at: dict[TPLinkCloud, float] = {}
        self._routes: dict[str, str] = {}
        self._routes_expire = 0.0
        self._retry_routes = 0.0
        self._route_error: str | None = None
        self._route_code: int | None = None

    def cloud_for(self, cloud_type: str) -> TPLinkCloud:
        return self.tapo if cloud_type == "tapo" else self.kasa

    async def _async_ensure_login(self, cloud: TPLinkCloud) -> None:
        """Share one login attempt and its outcome across this poll's devices."""
        async with self._login_locks[cloud]:
            if cloud.token:
                return
            if error := self._login_errors.get(cloud):
                # Keep each caller's traceback separate.
                raise copy(error)
            try:
                await self._async_login(cloud)
                if not cloud.token:
                    raise TPLinkCloudError("Cloud login returned no token")
                self._rejections.pop(cloud, None)
                self._retry_login_at.pop(cloud, None)
            except TPLinkRateLimited:
                # The transport tracks expiry independently of the poll.
                raise
            except TPLinkCloudError as err:
                self._login_errors[cloud] = copy(err)
                if isinstance(err, (TPLinkAuthError, TPLinkMFARequiredError)):
                    # Allow one recovery poll, then avoid repeated MFA or
                    # password prompts while the other cloud is still usable.
                    count = min(4, self._rejections.get(cloud, 0) + 1)
                    self._rejections[cloud] = count
                    delay = (0, 900, 1800, 3600)[count - 1]
                    if err.error_code == ERR_ACCOUNT_LOCKED:
                        delay = 3600
                    self._retry_login_at[cloud] = asyncio.get_running_loop().time() + delay
                raise

    async def _async_login(self, cloud: TPLinkCloud) -> None:
        """Try the refresh token before falling back to password login."""
        if cloud.refresh_token:
            try:
                await cloud.async_refresh_login()
                return
            except TPLinkTokenExpiredError:
                _LOGGER.debug(
                    "%s refresh token expired, falling back to password login",
                    cloud.cloud_type,
                )
        await cloud.async_login(self.username, self._password)

    async def _async_call(self, cloud: TPLinkCloud, coro_factory, *, retry=True):
        """Retry at most once, and only on explicit session expiry."""
        for attempt in range(2):
            await self._async_ensure_login(cloud)
            token = cloud.token
            try:
                return await coro_factory()
            except TPLinkTokenExpiredError as err:
                # A late rejection must not discard another caller's new token.
                if cloud.token == token:
                    cloud.token = None
                    if attempt:
                        self._login_errors[cloud] = copy(err)
                if attempt or not retry:
                    raise

    async def async_get_devices(self) -> list[dict[str, Any]]:
        """Merged device list from both clouds.

        Each device dict gains a "cloud_type" key. Devices present in both
        clouds keep the Kasa entry (V1 passthrough is the older, most
        battle-tested path).
        """
        now = asyncio.get_running_loop().time()
        for cloud in tuple(self._login_errors):
            if now >= self._retry_login_at.get(cloud, 0):
                del self._login_errors[cloud]
        devices: dict[str, dict[str, Any]] = {}
        failures: list[TPLinkCloudError] = []
        for name, cloud in (("kasa", self.kasa), ("tapo", self.tapo)):
            try:
                listed = await self._async_call(cloud, cloud.async_get_device_list)
            except TPLinkCloudError as err:
                failures.append(err)
                level = (
                    logging.DEBUG
                    if isinstance(err, (TPLinkAuthError, TPLinkMFARequiredError))
                    else logging.WARNING
                )
                _LOGGER.log(level, "%s device list failed (%s)", name, type(err).__name__)
                continue

            for device in listed:
                device_id = device["deviceId"]
                if device_id not in devices:
                    devices[device_id] = {**device, "cloud_type": name}
                    devices[device_id].pop("_route_error", None)
                    devices[device_id].pop("_route_code", None)
                elif server := thing_server(device):
                    # Keep the Kasa route, but retain a regional Tapo fallback.
                    devices[device_id]["appServerUrlV2"] = server

        if not devices and failures:
            delays = [e.retry_after for e in failures if isinstance(e, TPLinkRateLimited)]
            if delays:
                raise TPLinkRateLimited(min(delays))
            # An empty peer cannot mask rejected credentials. A transient
            # outage should be retried before asking for a new password.
            if all(isinstance(err, (TPLinkAuthError, TPLinkMFARequiredError)) for err in failures):
                raise failures[0]
            if len(failures) == 2:
                raise TPLinkCloudError("Both cloud device lists failed")
            raise TPLinkCloudError("No devices returned during a partial outage")
        missing = {
            key for key, device in devices.items()
            if (is_kh100(device) or (
                device.get("status") == 0
                and isinstance(device.get("deviceType"), str)
                and device["deviceType"] in SMART_TYPES
            ))
            and valid_thing_id(key)
            and not thing_server(device)
            and all(
                device.get(field) in (None, "") or wap_origin(device[field])
                for field in ("appServerUrl", "appServerUrlV2")
            )
        }
        if missing and self.tapo.token:
            await self._async_attach_routes(devices, missing)
        elif missing:
            for key in missing:
                devices[key]["_route_error"] = "no_tapo_session"
        return list(devices.values())

    async def _async_attach_routes(
        self, devices: dict[str, dict[str, Any]], missing: set[str]
    ) -> None:
        """Resolve once for the account and keep failures out of other devices' polls."""
        now = asyncio.get_running_loop().time()
        if now >= self._routes_expire:
            self._routes.clear()
        if missing.difference(self._routes) and now >= self._retry_routes:
            self._retry_routes = now + 60
            self._route_error = None
            self._route_code = None
            try:
                async with asyncio.timeout(12):
                    routes = await self._async_call(
                        self.tapo, lambda: self.tapo.async_resolve_routes(missing)
                    )
            except (TPLinkCloudError, TimeoutError) as err:
                self._route_error = "directory_failed"
                code = getattr(err, "error_code", None)
                if type(code) is int:
                    self._route_code = code
            else:
                self._routes = routes
                self._routes_expire = now + 3600
        for key in missing:
            if server := self._routes.get(key):
                devices[key]["appServerUrlV2"] = server
            else:
                devices[key]["_route_error"] = self._route_error or "no_matching_thing"
                devices[key]["_route_code"] = self._route_code

    async def async_smart_request(
        self, device: dict[str, Any], command: dict[str, Any]
    ) -> dict[str, Any]:
        """Use the Tapo session even if Kasa listed this device first."""
        server = thing_server(device)
        if not server:
            raise TPLinkCloudError("Missing regional IoT server")
        return await self._async_call(
            self.tapo,
            lambda: self.tapo.async_thing_service(server, device["deviceId"], command),
            retry=command.get("method") in ("get_device_info", "get_child_device_list"),
        )

    async def async_device_request(
        self, device: dict[str, Any], request_data: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Send a passthrough command to a device from the merged list."""
        cloud = self.cloud_for(device.get("cloud_type", "kasa"))
        app_server_url = device.get("appServerUrl") or cloud.host
        device_id = device["deviceId"]
        return await self._async_call(
            cloud,
            lambda: cloud.async_passthrough(app_server_url, device_id, request_data),
            # Only the known polling reads are safe to replay after expiry.
            retry=request_data in (
                {"system": {"get_sysinfo": None}},
                {"emeter": {"get_realtime": {}}},
            ),
        )
