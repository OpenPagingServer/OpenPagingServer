<!--  
⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⣠⠀⠀⠀⠀⠉⠙⠻⣦⡀⠀⠀⠀
⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢀⣠⣴⣿⣿⠀⠀⠀⠘⠲⣤⡀⠈⢻⡄⠀⠀
⠀⠀⠀⡄⠀⣴⣶⣶⣶⣶⣶⣾⣿⣿⣿⣿⣿⣿⠀⠀⠀⣦⡀⠈⢻⡄⠈⣿⠀⠀
⠀⠀⠀⡇⠀⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⠀⡇⠀⢸⡷⠀⢸⡷⠀⣿⡇⠀
⠀⠀⠀⠃⠀⠻⠿⠿⠿⠿⠿⢿⣿⣿⣿⣿⣿⣿⠀⠀⠀⠟⠁⢀⣼⠃⢀⣿⠀⠀
⠀⠀⠀⠀⠀⢲⣶⣶⠀⠀⠀⠀⠀⠈⠙⠻⣿⣿⠀⠀⠀⢠⠴⠛⠁⢀⣼⠃⠀⠀
⠀⠀⠀⠀⠀⠘⣿⣿⣆⠀⠀⠀⠀⠀⠀⠀⠀⠙⠀⠀⠀⠀⣀⣠⣴⠟⠁⠀⠀⠀
⠀⠀⠀⠀⠀⠀⢻⣿⣿⣆⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠈⠉⠀⠀⠀⠀⠀⠀
⠀⠀⠀⠀⠀⠀⠘⠛⠛⠛
-->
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


## Developer mode

Set `DEV_MODE=true` in the server's `.env` and restart OpenPagingServer. Developer mode is intended for development systems.

Place an unpacked endpoint module in `/var/lib/openpagingserver/devepm/<module-id>/`. Add an `index.py` at the folder root or in `payload/`. The folder name is the module ID and display name. Use letters, digits, underscores, or hyphens for the folder name. Optionally add a root `manifest.json` with an `input_type` of `Input`, `Output`, or `Input+Output` (default `Output`) and put `web.py` at the root or in `web/`. A trusted signed package takes priority for the same module ID. Package uploads still require a trusted signature.

Developer mode adds visual and log warnings, appends `DEVMODE` to outgoing short messages, and adds a spoken warning to outgoing audio. Install Festival with the KAL voice, or another supported local TTS voice, for the spoken warning.
