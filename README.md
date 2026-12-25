# Inkbird Wifi — Home Assistant Custom Integration

One-click cloud-account setup for the **Inkbird IM-03-W WiFi gateway** and its paired **IBS-P03R** temperature/humidity sub-sensors. Sign in with the Inkbird app credentials you already have — no need to grab `device_id` / `local_key` by hand.

At runtime the integration prefers a **direct LAN** TCP connection (fast, no internet needed) and seamlessly falls back to **Tuya cloud polling** when the device isn't reachable on the broadcast domain (different VLAN, firewalled UDP, etc.). Whichever path works first is sticky.

> Unofficial, and depends on the INKBIRD and Tuya clouds for signing in: it can stop working if they change their service. Tested with one IM-03-W gateway and IBS-P03R sensors.

## Requirements

- INKBIRD IM-03-W WiFi gateway, already paired through the INKBIRD app.
- INKBIRD app account (email + password, or Google sign-in).
- `tinytuya >= 1.13.0` and `pycryptodome` (HA already ships both).

## Installation

Needs Home Assistant 2026.3 or newer.

### Marketplace (HACS before Home Assistant 2026.11)

1. Go to **Settings → Marketplace**, open the menu and choose **Custom repositories**.
2. Add `https://github.com/errrrata/hacs-inkbird-wifi`, type **Integration**.
3. Install **Inkbird Wifi**, and restart Home Assistant if it asks for it.

### Manual

Copy `custom_components/inkbird_wifi/` from this repo into your Home Assistant `config/custom_components/` directory and restart Home Assistant.

## Configuration

**Settings → Devices & Services → Add Integration → Inkbird Wifi**, then choose one of:

### Sign in with INKBIRD email + password

| Field | Description |
|-------|-------------|
| Email | Your INKBIRD account email |
| Password | Your INKBIRD account password |
| Country code | Phone country code (`1` US, `34` Spain, `44` UK, `86` China, …) |
| Region | Tuya datacenter: `us`, `eu`, `cn`, `in` |

### Sign in with Google

If your INKBIRD account was created via "Continue with Google", you don't have a password. The integration needs just your **Google account ID** (the 21-digit numeric `sub` claim from Google's OpenID identity).

**Method A — OAuth Playground, userinfo only (recommended):** never handle an idToken yourself; only the `sub` ever leaves Google's servers.

1. Open <https://developers.google.com/oauthplayground> in a browser.
2. Step 1: expand "Google OAuth2 API v2" and tick `https://www.googleapis.com/auth/userinfo.profile`.
3. Click **Authorize APIs**, sign in with the Google account you use for INKBIRD, grant consent.
4. Step 2: click **Exchange authorization code for tokens**.
5. Step 3: change the request URL field to `https://www.googleapis.com/oauth2/v2/userinfo` and click **Send the request**.
6. The response JSON contains `"id": "123456789012345678901"` — that 21-digit number is your `sub`. Copy it.
7. Paste it into HA's "Numeric Google sub" field.

**Method B — paste a full idToken** (also fine, just exposes more on screen): same steps 1–4, but copy the `id_token` field from the Step 2 response and paste the entire JWT into HA's field. The integration extracts `sub` locally with `_extract_google_sub()`, discards the rest, and never sends the idToken anywhere.

**Method C — decode an existing idToken locally:** any JWT you already have from a Google login. Paste at <https://jwt.io> (client-side, no network upload) or just split on `.` and base64url-decode the second part. Copy the `sub` field from the JSON payload.

| Field | Description |
|-------|-------------|
| Email | The email tied to your INKBIRD account |
| Numeric Google sub (or full idToken) | 21-digit `sub`, OR a full JWT we'll extract `sub` from |
| Country code | Phone country code (e.g. `1` US, `34` Spain, `44` UK, `86` China) |
| Region | Tuya datacenter: `us`, `eu`, `cn`, `in` |

### After login

The integration:
1. Calls INKBIRD's backend to look up your account (`/smartAgent/user/login`).
2. Bridges into the Tuya cloud session (`smartlife.m.user.uid.password.login.reg`, with the OEM password RSA-encrypted using a pubkey fetched at login time).
3. Lists your homes (`tuya.m.location.list`) and devices (`tuya.m.my.group.device.list`).
4. If only one IM-03-W is found, it's auto-selected; otherwise a picker appears.
5. Broadcasts on the LAN for the device's current IP (UDP 6667). If found, the LAN path is enabled and stored.
6. Creates the config entry with both LAN params (host + localKey + version) and cloud creds (email + Google sub / password + region + country code).

If the LAN broadcast scan fails (different subnet / VLAN, firewall blocking UDP), the entry is saved without `host` and the coordinator uses the cloud path on every refresh.

## Entities

For each paired IBS-P03R sub-sensor:

| Entity | Type | Unit |
|--------|------|------|
| `{sensor_name} Temperature` | `sensor` | °C |
| `{sensor_name} Humidity` | `sensor` | % (only if the sub-sensor has a humidity probe) |

New sub-sensors paired in the INKBIRD app appear in HA after the next successful poll.

## Polling behaviour

- **Interval**: every 120 seconds.
- **LAN path**: connects via tinytuya v3.4, sends DP 129 (scan trigger), waits up to 25 s for DP 102 (the aggregated 51-byte-per-sensor blob). Trigger is retried every 12 s within that window. On connection failure, broadcast-scans for the device's current LAN IP; if a new IP shows up, the config entry is updated automatically (handles DHCP renewals).
- **Cloud path**: calls `tuya.m.device.dp.publish` to ask the gateway for a fresh scan (best-effort, ignored on failure), then `tuya.m.device.get` to read the cached DP 102 from Tuya cloud.
- **Stale data**: if a poll returns no reading for a sensor, its last one is kept for up to 10 minutes. After that the sensor becomes `unknown`, or `unavailable` if the gateway cannot be reached at all. Readings that the cloud holds for a gateway that is offline are ignored.

## Protocol notes

- **Tuya protocol**: v3.4 over TCP 6668 with AES-128 session key (LAN), or HTTPS+AES-128-GCM postData + HMAC-SHA256 sign (cloud).
- **DP 102** decode (51-byte records, per slot):
  - byte 0: validity flag (0x00/0xff = empty)
  - bytes 9–10: temperature little-endian int16, ÷10 → °C (0x7FFF = no probe)
  - bytes 11–12: humidity little-endian uint16, ÷10 → % (0 or 0xFFFF = no humidity)
  - bytes 36–50: sensor name (null-terminated ASCII)
- **DP 129**: write `True` to trigger a BLE sub-sensor scan.
- `nowait=True` is used for the LAN scan trigger so the receive loop can read DP 102 from the socket buffer.

For the gory details of how the cloud login + crypto were reverse-engineered from the INKBIRD app, see the comments in `tuya_cloud.py`.

## Security & privacy

### What this integration sends where

For email/password accounts:
- INKBIRD backend (`api-inkbird.com`): your email + password + country code, over HTTPS with the app's static API-key headers extracted from the APK (not secrets; they identify the app, not the user).
- Tuya cloud (`a1.<region>.tuyaus.com`): every signed API call uses your session token + the rebuilt `getEncryptoKey` AES-128-GCM, identical to what the INKBIRD app does.

For Google accounts:
- INKBIRD backend gets your email and your `sub`. **Your idToken is never transmitted by this integration.** The config flow decodes it locally with `_extract_google_sub()` and only the resulting `sub` (the 21-digit numeric Google account ID) is sent.
- Tuya cloud gets `"1_<sub>"` as the username on the bridging UID-login call.

What's stored in your HA config entry (`.storage/core.config_entries`): `device_id`, `local_key`, `host`, `email`, either `password` or `google_sub`, `region`, `country_code`. Everything is local to your HA instance.

### Signing in with Google

INKBIRD's service identifies Google users by their numeric account ID (`sub`), so **treat that number like a password**:
- Don't share it, or screenshots of the setup form that show it.
- Don't paste an idToken into websites that send it to a server.
- It is permanent: Google does not let you change it. If you would rather not use it, sign in with an INKBIRD email and password instead.

The integration takes the `sub` out of the idToken on your own system and sends only that, never the token.

## Debug logging

```yaml
logger:
  logs:
    custom_components.inkbird_wifi: debug
```

The coordinator logs one INFO line when the path changes (`Sensor data now coming via lan` / `via cloud`). DEBUG adds why a path failed. Logins and cloud responses are never logged.

## License and trademarks

[MIT](LICENSE). This is an unofficial project, not affiliated with or endorsed by INKBIRD or Tuya. Product and company names belong to their owners and are used only to say what this works with. The protocol was worked out by studying how the app talks to its cloud. No code from the app is included.
