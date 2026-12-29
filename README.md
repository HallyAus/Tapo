# Tapo & Kasa Cloud Bridge for Home Assistant

Use Home Assistant to read and control supported Tapo and Kasa devices through the TP-Link cloud. The bridge polls every 60 seconds by default. It needs internet access and a TP-Link account. Local discovery is optional.

## What's new in 1.3.0

* **Experimental SMART support.** If the app works but a bulb, plug or switch shows offline, the bridge can try the account's regional IoT service. A powered bulb can be connected while its light is off. An L530E test exposed a missing regional server. This revision adds account discovery and needs confirmation on that bulb.
* **More reliable polling.** The bridge tries a paged inventory when a cloud rejects the legacy list request. Devices share session renewals. If a cloud asks the bridge to slow down, the bridge pauses requests to that cloud while the other continues. A failed refresh keeps the last inventory and blocks control until recovery.
* **Switch confirmation.** The bridge checks the cloud and device replies for errors. A late acknowledgement cannot overwrite a newer poll. Writes are never automatically repeated after session expiry.
* **Account recovery.** Reauthentication checks the original account before sending credentials and lets you correct a typo. Updating a stored session no longer reloads the integration.
* **Energy readings.** If a meter reports power first and total energy later, the additional sensor appears automatically. Zero is a valid reading.
* **Experimental KH100 support.** The bridge can discover KE100 radiator valves through their hub and show temperature and battery readings.

See [Testing SMART devices](#experimental-support-for-smart-devices-reported-offline) for limitations and the diagnostic fields to share if a device stays unavailable.

## What you get

| Device type | Entities |
|---|---|
| Smart plugs & wall switches (P100/P105/P110/P115, HS1xx, HS2xx, KP1xx, KS2xx, …) | Switch |
| Power strips (HS300, KP303, KP400, EP40, …) | One switch per outlet |
| Bulbs (L510/L530, KL series, …) | Light (brightness, color, and color temperature where supported) |
| Energy-monitoring devices (P110/P115, HS110, KP115/KP125, …) | Power, voltage, current, total energy sensors |
| KE100 radiator valves paired to a KH100 | Temperature and battery sensors when reported by the hub. Read only and awaiting hardware confirmation. |
| **Every device on the account** (incl. hubs, cameras, vacuums) | Cloud connectivity binary sensor |

The integration also fires `tapo_cloud_device_offline` / `tapo_cloud_device_online` events when the bridge confirms a change in cloud connectivity. For the experimental SMART route, two consecutive missed reads are required before an offline event.

Each cloud-connectivity sensor exposes a `matter_capable` attribute flagging devices whose hardware is Matter-certified — those can be commissioned into Home Assistant's fully local Matter integration instead. See the [Matter migration guide](docs/MATTER.md) for the long-term exit strategy from TP-Link's protocol churn.

### Local protocol detection

When local probing is enabled, the bridge sends UDP discovery queries on enabled private and link local IPv4 subnets selected by Home Assistant. It binds to a specific address on each subnet and ignores replies from other networks. You can disable this in **Configure** without disabling cloud control. The connection sensor reports the detected protocol in `local_protocol`. The `tpap_locked` and `locally_controllable` attributes describe the protocol seen by this bridge.

## Installation

### Via HACS (recommended)

1. In HACS, open **⋮ → Custom repositories**.
2. Add `https://github.com/HallyAus/Tapo` with category **Integration**.
3. Install **Tapo & Kasa Cloud Bridge** and restart Home Assistant.

### Manual

Copy `custom_components/tapo_cloud` into your Home Assistant `config/custom_components/` directory and restart.

## Setup

1. Go to **Settings → Devices & Services → Add Integration** and search for **Tapo & Kasa Cloud Bridge**.
2. Sign in with your TP-Link account (the one you use in the Tapo/Kasa app).
3. If your account has two-step verification, you'll be prompted for the code TP-Link emails you — once per cloud (Kasa and Tapo are separate clouds behind the same account).

The bridge discovers devices returned by the two cloud lists. The polling interval is adjustable under the integration's **Configure** option (15–600 seconds).

## How it works

TP-Link runs two parallel clouds for the same account:

| | Kasa cloud | Tapo cloud |
|---|---|---|
| Endpoint | `n-wap.tplinkcloud.com` | `n-wap.i.tplinkcloud.com` |
| Passthrough | V1 `{"method":"passthrough"}` on `/` | V2 `POST /api/v2/common/passthrough` |

Account requests use HMAC-SHA1 signatures. The cloud relays commands over the device's own connection.

The bridge verifies HTTPS certificates using the system trust store and TP-Link's bundled CA. It checks the destination before sending credentials and refuses redirects. TP-Link's existing request format also requires an MD5 body digest and shared app signing keys. Those keys identify the application. Keep Home Assistant backups private because the config entry contains your account credentials. Avoid sharing raw HTTP traces, which can contain session tokens.

### KH100 hubs and KE100 valves

The KH100 must appear in the cloud inventory and the Tapo session must be able to reach its regional IoT service. Home Assistant does not need a direct connection to the valve network. The bridge reads the hub's child list and links each supported KE100 to its parent. If the hub omits a reading, its sensor can appear on a later poll. An unreachable valve or incomplete child list makes its existing readings unavailable. No heating commands are sent.

### Experimental support for SMART devices reported offline

Some bulbs, plugs and switches work in the mobile app while the device list reports `status: 0`. When the initial listing lacks a regional IoT server, the bridge queries the signed Tapo service directory and looks for an exact match in the account’s device list. A match can specify a different region from the account. The bridge only uses validated TP-Link HTTPS origins and refuses redirects. Once it has a route, the bridge tries a `get_device_info` read through `services-sync`. A valid `device_on: false` means that the device is connected and switched off. A successful read enables control through the same service. This route does not provide transitions or energy readings.

After a missed SMART read, controls become unavailable and the connection sensor reports unknown. A second consecutive miss marks the device offline. A longer cloud outage can still look like a device outage. The bridge cannot use this route if neither cloud lists the device or provides a supported regional server.

For testing, leave the bulb powered and switch it off in the app. Check that Home Assistant reports connected and off, then turn it on, change brightness and turn it off in Home Assistant. Check the physical bulb and the state after each poll. If it fails, share only the model, firmware, `regional_server_available`, `via_thing`, `smart_error` and `smart_error_code` from diagnostics. Keep account details, identifiers, URLs and raw responses private.

## Limitations

- Cloud polling: state changes made outside HA can take up to one polling interval to appear.
- Requires an internet connection and TP-Link's cloud to be up.
- Brightness and colour controls depend on what each bulb reports. Some models only support switching on and off.
- Other hubs, sensors, cameras and vacuums expose cloud connectivity only.
- TP-Link could change the cloud API at any time; this is an unofficial client.

## Credits & license

- Cloud protocol: [piekstra/tplink-cloud-api](https://github.com/piekstra/tplink-cloud-api) (GPL-3.0)
- TPAP tracking: [python-kasa/python-kasa#1590](https://github.com/python-kasa/python-kasa/issues/1590)

This project is licensed under the [GPL-3.0](LICENSE).

*This is an unofficial project, not affiliated with TP-Link. Tapo and Kasa are trademarks of TP-Link Corporation.*
