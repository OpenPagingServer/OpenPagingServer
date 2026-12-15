Open Paging Server is currently in beta and not ready for production use yet.

# 📢 Open Paging Server

### Open Paging Server is a free & open source public address, bell, and mass notification system that runs on existing VoIP infrastructure
Open Paging Server can be used standalone or integrated via SIP with any PBX, Unified Communications stack, or service provider. It has a comprehensive endpoint ecosystem of official and third-party endpoint modules to support thousands of models of endpoints.
Open Paging Server is written in Python & PHP. Allowing for great flexibility, quick deployment, and support for many systems.

### Features:
- Live Paging
- Mass Notification Messages (Visual & Audio)
- Bells
- More to come!

### Endpoint Support
Examples of official endpoint modules for Open Paging Server include:
- [Cisco](https://github.com/OpenPagingServer/cisco) IP Phones (built-in integration with Unified Communications Manager)
- [Polycom](https://github.com/OpenPagingServer/polycom)
- [Yealink](https://github.com/OpenPagingServer/yealink)
- [Snom](https://github.com/OpenPagingServer/snom)
- [Discord Webhooks](https://github.com/OpenPagingServer/discordwebhook)

### Install Open Paging Server
Open Paging Server can be installed on Debian Linux using:

```
curl -fsSL https://install.openpagingserver.org | bash
```
Please note that this install script is still in beta and may have issues.
[Install script's repo](https://github.com/OpenPagingServer/Installer)

### Identity settings

Set `PROHIBIT_IDENTITY_DISABLE=true` in the server’s `.env` and restart the web service to prevent disabling LDAP sync once enabled, turning off single sign-on, or resetting Identity settings.

### Email settings

Under **System Settings → Email**, set the From address and select local Postfix or remote SMTP. Local Postfix submits mail through the system's `/usr/sbin/sendmail` command. For remote SMTP, enter the server, port, and credentials if required, then choose STARTTLS or implicit TLS.

**Allow sending broadcasts via email** is enabled by default. With an email transport configured, text and audio broadcasts go to recipients’ registered addresses according to their notification preferences. Audio is attached as a WAV using the internal streaming codec. For verification and password recovery links, set **URL of this server** to the public HTTPS address users use to reach OPS. Before requiring verification, mark your own email as verified in **Manage Users**. With verification required, unverified users must confirm their address before accessing the web app. Password recovery is available to local users with a verified address.


## Developer mode

Set `DEV_MODE=true` in the server's `.env` and restart OpenPagingServer. Developer mode is intended for development systems.

Place an unpacked endpoint module in `/var/lib/openpagingserver/devepm/<module-id>/`. Add an `index.py` at the folder root or in `payload/`. The folder name is the module ID and display name. Use letters, digits, underscores, or hyphens for the folder name. Optionally add a root `manifest.json` with an `input_type` of `Input`, `Output`, or `Input+Output` (default `Output`) and put `web.py` at the root or in `web/`. A trusted signed package takes priority for the same module ID. Package uploads still require a trusted signature.

Developer mode adds visual and log warnings, appends `DEVMODE` to outgoing short messages, and adds a spoken warning to outgoing audio. Install Festival with the KAL voice, or another supported local TTS voice, for the spoken warning.

## Plugins

Administrators manage plugins under **System Settings → Features → Plugins**. Upload a
signed `.opsplugin` package, review its permissions, and enable it. The plugin's
pages appear in its entry. A changed package needs fresh consent.

An `.opsplugin` is a gzip-compressed tar archive containing `manifest.xml` and
`plugin.wasm` at its root. Use the endpoint module signing format and trusted CA
store, with the certificate and signature at `.signature/cert.pem` and
`.signature/signature.sig`. With `DEV_MODE=1`, place an unsigned `.opsplugin` archive
in `/var/lib/openpagingserver/devplugin`, or copy an unpacked folder there
with `manifest.xml` and `plugin.wasm` at its root. Folder and archive names
can differ from the manifest ID. An unpacked folder takes precedence over
an archive with the same ID. Duplicate folders or duplicate archives at the
same precedence are reported. Newly discovered developer plugins appear as Disabled
under Features → Plugins. Review permissions there before enabling, including
after a change to the folder's manifest or WebAssembly code. Developer plugins
have their own storage namespace.

Add a root-level `icon.png` to an archive or developer folder to replace the
default puzzle-piece icon. Use a PNG up to 512 × 512 pixels and 128 KiB.
Alternatively, set `icon="puzzle-piece"` on the `plugin` element to use a Font
Awesome Solid icon on the card. Add `icon-color="#16836C"` for any six-digit
hex color.
Optional `developer` and `description` attributes on the `plugin` element appear
on the settings card.

```xml
<plugin id="example" name="Example" version="1.0" api="1"
        developer="Example Project" description="Displays an overview.">
  <permissions>
    <permission id="broadcast_view" mode="required"/>
    <permission id="sip" mode="optional"/>
  </permissions>
  <pages>
    <page id="overview" title="Overview"/>
  </pages>
</plugin>
```

Requirable permissions honor the manifest's `required` or `optional` mode.
Non-requirable permissions always need opt-in. Filesystem, SQL, and shell access
also display a browser confirmation.

| Permission | Category | Host operations |
| --- | --- | --- |
| `local_network` | Requirable | `network.exchange` to RFC 1918 IPv4 and IPv6 unique local addresses |
| `internet` | Requirable | `network.exchange` to global unicast addresses |
| `sip` | Requirable | Inspect configured trunks and outputs, probe SIP servers, create dialplan triggers, and place or hang up calls |
| `broadcast_view` | Requirable | `broadcasts.list` |
| `broadcast_manage` | Requirable | `groups.list` and `broadcasts.send` |
| `assets` | Requirable | `assets.create` and `assets.download` |
| `usb` | Requirable with a device allowlist. All-device access is optional and dangerous. | `usb.list`, `usb.control`, `usb.read`, and `usb.write` |
| `sound_card` | Requirable | `sound.list`, `sound.record`, and `sound.play` through the built-in sound card manager |
| `code_patches` | Optional and dangerous | Download packaged patch files for manual application |
| `filesystem` | Non-requirable | `filesystem.read` and `filesystem.write` as the server user |
| `sql` | Non-requirable | `sql.query` as the server's MariaDB account |
| `shell` | Non-requirable | `shell.run` as the server user |

Legacy manifests that declare `groups_view` or `broadcast_send` show the
combined permission. An administrator must grant the combined permission
before the plugin can use either operation.

### USB devices and code patches

Declare the USB device allowlist in the manifest with four-digit hexadecimal
vendor and product IDs. Every device matching a listed pair is eligible.

```xml
<permissions>
  <permission id="usb" mode="required"/>
  <permission id="code_patches" mode="optional"/>
</permissions>
<usb>
  <device vendor="1234" product="abcd"/>
</usb>
<patches>
  <patch file="patches/example.patch"/>
</patches>
```

Use `<usb access="all"/>` with optional `usb` permission to request unrestricted
USB device access. Administrators must confirm the dangerous permission. USB
transfers require libusb 1.0 and OS access to the selected device.

Include each declared patch in the `.opsplugin` archive or developer folder.
After reviewing the plugin and granting `code_patches`, administrators can
download its patch files from the Plugins card. In a checkout of the matching
Open Paging Server version, run `git apply --check /path/to/example.patch`,
then `git apply /path/to/example.patch` and deploy the patched checkout through
the usual deployment process. Patch files are data in the plugin package and
have no WebAssembly host operation or runtime loader.

### Sidebar links and user access

Pages are administrator-only by default. Add a space-separated `roles` list to
expose a page to `user` or `receiver` accounts. A sidebar item links to a page
and can specify a narrower role list. To require an additional grant, declare a
plugin-specific user permission and reference it on the page.

```xml
<user-permissions>
  <permission id="view-summary" label="View the summary"/>
</user-permissions>
<pages>
  <page id="summary" title="Summary" roles="admin user receiver" permission="view-summary"/>
</pages>
<sidebar>
  <item page="summary" label="Plugin summary" roles="admin user" icon="tower-broadcast"/>
</sidebar>
```

Use `icon="tower-broadcast"` to select a Font Awesome solid icon or
`icon-file="icon.png"` to select a root-level PNG from the plugin package.
PNG sidebar icons use the same size limits as the card icon. An item with no
icon specified shows a puzzle piece.

Administrators assign plugin permissions when editing a user or receiver under
**Manage Users → User Permissions**. Grants apply to the current package version.
Existing grants assigned by role are still honored. On a direct URL visit, the
server checks the page roles and grants. Administrators can open every page to
manage and preview the plugin.

To advertise a page to logged-out visitors, include `guest` in the page's
`roles` and add a sidebar item that includes or inherits that role. Links from
enabled plugins appear on the login screen and in the guest dashboard sidebar
when Guest Receiver is enabled. Guests receive no plugin user grants, so omit
the page's `permission` attribute for guest access.

```xml
<pages>
  <page id="status" title="Service status" roles="admin user receiver guest"/>
</pages>
<sidebar>
  <item page="status" label="Service status" icon="circle-info"/>
</sidebar>
```

The current user's role and plugin permissions, sidebar role filters, and custom
user permission declarations are available without any host permission. The host
API for non-admin page requests is limited to the clock, system names, and
plugin-owned storage.

### Scheduled plugins

Declare `scheduled="true"` on the `plugin` element and require
`broadcast_manage`. The bell scheduler sends an enabled scheduled plugin a
`TICK` event about every 15 seconds, with an empty `page` and no signed-in
user. Tick handlers may use `time.now`, `time.local`, `storage.read`, and
`broadcasts.custom`. Use `time.local` with an IANA `zone` and optional Unix
timestamp in `at` to get local display time and a local calendar day.

`broadcasts.custom` takes a `title` and recipient group IDs in `groups`.
Set `shortmessage`, `longmessage` (or the legacy `text`), optional local
asset names in `audio` (a list), `icon`, and `image`, plus optional
`priority`, `color`, and `expires_minutes`. The default priority is Normal
and expiration is five minutes. Scheduled sends require a stable `key`.
To validate local media selections on POST, use `broadcasts.media.validate`.
The audio list also accepts the message editor's silence blocks and TTS tokens
for installed offline voices.

Declare clips such as `<audio><clip id="notice" file="audio/en/notice.mp3"
label="Notice" icon="bell"/></audio>` in the plugin manifest. Audio entries
can reference that clip as `plugin-clip/notice`. A message editor action
can set `audio_clip: "notice"` to show a button that adds it to the sequence.
Broadcasts archive the exact clip bytes so authorized receivers and history
can replay them after a plugin is updated or disabled.

A plugin page can return `links` containing declared page IDs and
`refresh_seconds` from 15 to 300 to refresh a read-only page periodically.
A `summary` list with `label`, `value`, and optional `detail` renders overview cards.
Plugin pages display their title above the content. Set `toolbar` or `menu` to a list
of actions with a declared `page`, optional `label` and Font Awesome `icon`. Set
`icon_only` on a toolbar action to hide its visible label. The host filters actions
by the user's page access.
Return `tabs` with page IDs and labels to show left-aligned tabs. Set
`active_tab` to highlight a tab across multiple pages, or `page_picker` with
a `label` and `pages` to render a dropdown that navigates between pages.
Add `listed="false"` to a manifest page to omit it from the plugin management
card while keeping it available through plugin navigation. For a broadcast
editor, an administrator page with Send broadcasts permission can return
`action.layout = "message"` to use the shared message controls.

Plugin action fields may set `type` to `select`, `multiselect`, `timezone`,
or `location`. Select controls take `options` with `value` and `label`.
Multiselect values are arrays. A location field accepts and submits the
`latitude` and `longitude` fields and includes a local coastline map.

The offline basemap in `srv/web/assets/plugin-map-osm.json` is a simplified
adaptation of OSMData's [May 25, 2026 coastline archive](https://ftp.uni-erlangen.de/pub/openstreetmapdata.com-archive/2026-05-25/).
Map data is copyright OpenStreetMap contributors and licensed under
[ODbL 1.0](https://opendatacommons.org/licenses/odbl/1-0/).

### Plugin API 1

The server creates a fresh WebAssembly instance per page request. Export a linear
`memory`, `ops_buffer() -> i32`, and `ops_handle(input_length: i32) -> i32`.
Reserve 64 KiB at the address returned by `ops_buffer`. The server writes a
UTF-8 JSON event containing `page`, `method`, `fields`, and `user` to that
address. The `user` object contains `role` (`admin`, `user`, `receiver`, or `guest`) and
`permissions` (the current plugin's granted user permission IDs). Write
the UTF-8 JSON response to the same address and return its byte length.

Page responses can contain `paragraphs` (an array of strings) and an optional
`action` object with a button `label` and `fields`. Each field has an `id`, a
`label`, and an optional `value`. The server renders these elements and passes
submitted field values to the plugin as a POST event.

The module can import `ops.call(input, input_length, output, output_capacity) -> i32`.
Send a UTF-8 JSON object with an `op` and its arguments. The broker writes
`{"ok":true,"result":...}` or `{"ok":false,"error":"..."}` and returns the number
of bytes written. A return of `-1` indicates a buffer or invocation limit.
Binary responses use `{"base64":"..."}`.

- `time.now` returns UTC time and needs no permission.
- `system.info` returns the server and site names and needs no permission.
- `storage.read` and `storage.write` take a `database` name (default `main`),
  `sql`, and optional positional `params`. Each database uses SQLite SQL and
  persists in MariaDB, scoped to the plugin ID and signing key. Private storage
  needs Python 3.11 or later and needs no permission.
- `network.exchange` takes an IP literal `address`, `port`, optional UTF-8
  `data`, and optional `tls` and `hostname` for certificate validation. It
  returns a single bounded TCP read.
- `assets.create` takes a `name` and either `text` or `base64`. `assets.download`
  takes a `name` and an HTTP(S) `url` and requires `local_network` or `internet`
  for the resolved destination. Downloads require HTTP 200 and redirects are
  rejected. Both operations use the Assets upload format rules and return
  `{ "name": "…", "size": 123 }`. Existing asset names are protected.
- `usb.list` returns allowed device IDs and their vendor and product codes.
  `usb.control` takes an `id`, `request_type`, `request`, and optional `value`
  and `index`. `usb.read` and `usb.write` take an `id` and a USB `endpoint`
  address. Incoming transfers take `length` and return base64. Outgoing
  transfers take `base64` and return the byte count. Transfers are limited to
  8192 bytes and one second each.
- `sound.list` returns configured endpoint `id`, `name`, and `direction`.
  `sound.record` takes an input `id` and an optional `frames` count (default 1)
  and returns `base64` PCM with the captured `frames` count. `sound.play` takes
  an output `id` and `base64` PCM and returns the queued `frames` count. Audio
  is signed 16-bit little-endian PCM, 48 kHz stereo, in blocks of 20 ms (3840
  bytes). Each operation accepts up to eight frames at a time. The manager
  shares input capture and mixes output with other sound card sources.
- `sip.outputs`, `sip.trunks`, and `sip.triggers` list configured SIP resources.
  `sip.probe` takes a SIP output `id`. On a plugin form POST,
  `sip.trigger.create` takes a `name`, `extension`, and `kind` (`page`,
  `message`, `panic`, `#testtone`, `#echotest`, or `disa`). Provide a list of
  recipient group IDs in `groups` for page, message, and panic triggers and
  a `message_id` for message triggers. Page, message, and DISA triggers may use a
  `passcode`.
- `sip.call` places an outbound call on a configured `trunk_id` to a dial
  `number` on a plugin form POST. It returns an `id` when answered.
  Set `duration` in seconds to hang up automatically after 1–60 seconds
  (default 10). Query `sip.call.status` during the call or send a POST with
  `sip.call.hangup` and that `id`. Call status and hangup are scoped to the
  plugin that placed the call. The call uses the server's SIP signaling and
  does not stream plugin audio. Re-save SIP permission for previously enabled
  plugins to authorize the new call and trigger operations.
- `broadcasts.send` takes a message
  `template` ID and an array of recipient group IDs in `groups`.
- `sql.query` takes `sql` and optional `params`. Filesystem calls take a
  `path` and writes also take UTF-8 `text`. `shell.run` takes an `args` array
  with the program and its arguments and returns the exit code.
- Network calls, SIP probes, sending broadcasts, storage writes, asset creation,
  USB access, sound card access, and full-access operations require an
  administrator's form submission. Packages are limited to 2 MiB. The
  sandbox limits memory, instructions, and host calls.
