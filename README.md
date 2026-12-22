# QR Login for Home Assistant

Sign in to Home Assistant without retyping your password and OTP every time —
from an incognito window, a shared computer, or a new browser — by approving
the request from a device that is already signed in.

It is the same idea as WhatsApp Web, and follows the shape of the OAuth Device
Authorization Grant (RFC 8628): the browser that wants in is anonymous, and a
second, already-authenticated device decides whether to let it through.

Everything is configured from the UI. No YAML.

## How it works

You open `/qr_login/start` on the device you want to sign in on and pick one of
two channels:

**QR code** — the page shows a QR code. Scan it with any device. The approval
page it opens works out how to authenticate you: a browser that already has a
Home Assistant session shows the request straight away, the Companion App
authenticates through its native bridge, and a browser with no session is
offered the app or a normal login instead of a dead end.

**Push notification** — you type the username you are requesting access for. If
it matches a configured mapping, an actionable notification goes to the
approving device with two numbers and a **Reject** button: tap the number the
requesting screen shows. Nothing else to open.

Either way the approver sees the requesting IP and user agent, and which
account the token will be issued for, and has to pick the verification code
shown on the requesting screen before confirming. The waiting browser
then picks up the result and is signed in.

## Installation

Requires Home Assistant 2024.8 or newer.

### HACS

Add `https://github.com/luivit/qr_login` as a custom repository of type
*Integration*, install **QR Login**, then restart Home Assistant.

### Manually

1. Copy `custom_components/qr_login/` into your `config/custom_components/`.
2. Restart Home Assistant.

Either way, finish with **Settings → Devices & Services → Add integration →
QR Login**.

## Configuration

The options flow covers enabled channels, reCAPTCHA v3, rate limiting, the
notification cooldown and the session timeout.

**User mappings** are what make the push channel useful. Each entry maps a
username someone can type to the Home Assistant account the token is issued
for, plus the device that receives the approval request. The two need not be
the same person — an administrator can approve access for a dedicated
non-admin service account.

Without a mapping the token is always issued for whoever approves: a username
typed by an anonymous requester is only a lookup key, never a target.

## Admin panel

A **QR Login** entry appears in the sidebar for administrators, listing the
requests currently in flight with their IP, user agent, target account and
time left, and letting you cancel any of them. Below it, a short history of
recently resolved requests and how they ended.

## Security

> **Read this first.** A token issued by QR Login is a full Home Assistant
> session that **skips the password and any MFA/OTP**. Whoever approves a
> request lets the requesting browser in. Approve only requests you started
> yourself, with the requesting screen in front of you; never approve a link
> or QR code someone sent you.

- **Number matching.** The requesting browser shows a two-digit verification
  code. The approver must pick it among decoys, on the approval page or among
  the notification buttons; a wrong pick rejects the request. A blind tap on
  an unsolicited request does not sign anyone in.
- **Token pickup is bound to the requesting browser.** `/start` returns a
  private poll secret that never appears in the QR code, the approval URL or
  the notification. Knowing the session id (for example by photographing the
  QR code) is not enough to collect the token.
- **Push approvals are bound to the notified device.** Notification actions
  carry a random nonce that only the notified device receives, and the event
  must come from the Companion App of the user who owns that mobile_app
  registration. Events fired by other users, automations or scripts are
  ignored.
- **Who may approve.** An unmapped request is always issued for the
  approver's own account. A mapped request may be approved by an
  administrator, by the mapped account itself or by the owner of the mapped
  device; nobody else can even see its details.
- **No double approvals.** A session is claimed synchronously before the
  token is created; a token minted for a request that was meanwhile
  cancelled, expired or switched off is revoked immediately.
- **Uncollected tokens are revoked** when a request expires, is cancelled,
  the integration is unloaded or the kill switch is turned off.
- **Account restrictions are honoured.** Inactive and system accounts are
  never issued tokens; `local_only` accounts only for requests from the local
  network.
- **Local network only** (option, recommended): refuse login requests coming
  from public IP addresses.
- Session ids are `secrets.token_urlsafe(24)`, single use, and expire after
  120 seconds by default.
- The response to a login request is identical, and returned just as fast,
  whether or not the username is mapped.
- Per-IP rate limiting (IPv6 grouped by /64) and a global limit that only
  counts requests that passed reCAPTCHA, plus an optional server-side
  reCAPTCHA v3 check (action and hostname verified, minimum score 0.3,
  fails closed).
- A mapping only uses a channel the administrator has enabled.
- `switch.qr_login_enabled` disables everything instantly, including requests
  already in flight. Only an administrator can turn it back on; after a
  restart the feature stays closed until its last state is restored.
- The pages load no third-party script except Google reCAPTCHA, and only when
  it is configured. They are served with a restrictive Content Security
  Policy, `no-referrer` and `nosniff`.
- Issued tokens are ordinary Home Assistant refresh tokens: they show up under
  active sessions and can be revoked from the native UI.

Behind a reverse proxy, set `use_x_forwarded_for` and `trusted_proxies` in
`http:` so rate limiting and the local network check see the real client
address. Without it every request appears to come from the proxy.

## Languages

English is the base language, with Italian included. Config flow strings live
in `strings.json` and `translations/` (`en.json` is a copy of `strings.json`), page strings in
`www/static/i18n.js`, and the push notification wording in
`notify_channel.py`.

## License

[MIT](LICENSE). Bundles [qrcodejs](https://github.com/davidshimjs/qrcodejs)
v1.0.0 (MIT); see
[`custom_components/qr_login/www/static/README.md`](custom_components/qr_login/www/static/README.md).
