<!-- ha-marketplace:exclude-start -->
[![Validate integration](https://github.com/j1philli/smartbnb-home-assistant/actions/workflows/validate.yml/badge.svg)](https://github.com/j1philli/smartbnb-home-assistant/actions/workflows/validate.yml)
[![Latest release](https://img.shields.io/github/v/release/j1philli/smartbnb-home-assistant)](https://github.com/j1philli/smartbnb-home-assistant/releases/latest)
[![License](https://img.shields.io/github/license/j1philli/smartbnb-home-assistant)](LICENSE)

# SmartBNB for Home Assistant
<!-- ha-marketplace:exclude-end -->

Give guests a web page for the lights, switches, fans, blinds, scenes and climate controls you choose. Each guest's access follows their stay. Guests need no Home Assistant account. The bridge connects out to SmartBNB over HTTPS and WebSocket, so you can keep Home Assistant off the public internet.

## Before you start

Create a [SmartBNB listing](https://smartbnb.app/host/listings) and connect its Airbnb calendar. You need administrator access to Home Assistant and an internet connection. The bridge is MIT licensed. The [hosted service](https://smartbnb.app/#pricing) includes a 30-day card-free trial from the first pairing on your account. After that, each listing costs USD 20 per month or USD 200 per year.

<!-- ha-marketplace:exclude-start -->
## Install

[![Open SmartBNB in Home Assistant Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=j1philli&repository=smartbnb-home-assistant&category=integration)

In Home Assistant 2026.11 or later, open **Settings → Marketplace → Add from link**. Connect GitHub if asked. Paste `https://github.com/j1philli/smartbnb-home-assistant`, choose **Integration**, and install SmartBNB. Restart if Home Assistant asks.

**Already using HACS?** Keep your existing installation when you upgrade Home Assistant. If you still use the HACS interface, [add the custom repository](https://my.home-assistant.io/redirect/hacs_repository/?owner=j1philli&repository=smartbnb-home-assistant&category=integration) under **Integration**. Use only one installation method per home.

**Manual installation** is also available. Extract the [installer ZIP](https://smartbnb.app/downloads/smartbnb.zip) into the Home Assistant configuration directory. Verify that the manifest is at `/config/custom_components/smartbnb/manifest.json`, then restart. The GitHub source archive includes extra folders and is unsuitable for direct extraction there.
<!-- ha-marketplace:exclude-end -->

## Pair your home

[![Set up SmartBNB in Home Assistant](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=smartbnb)

1. Open the listing in the [host console](https://smartbnb.app/host/listings). Select **Generate pairing code**. The code works once and expires in 15 minutes.
2. Go to **Settings → Devices & services → Add integration → SmartBNB**. Keep the API URL set to `https://api.smartbnb.app` and enter your pairing code.
3. Choose the entities SmartBNB can see and control. An empty selection shares nothing. Use **Configure** to change your selection later.
4. In the host console, choose which of those devices to show guests. Confirm that the home is connected before sharing a guest link.

Repeat for each home. Pairing again for the same listing replaces its bridge connection and keeps your device choices. If Home Assistant says the listing is already configured, check the host console before removing the entry.

## Privacy and access

SmartBNB receives the identifiers, names, states and supported attributes of selected entities, keypad configuration status and the results of guest commands. The service sends device requests and a stay schedule. Optional error reporting includes the integration version and a sanitized traceback. Keep Home Assistant configuration and backups private because they may contain the bridge token and stay codes.

Locks and keypad scheduling are off by default. Review the integration options before enabling either. Use a dedicated keypad slot. An offline bridge retains its last local schedule. Check the schedule after an extended outage and remove unused codes when retiring the bridge.

## Updates and troubleshooting

- **Updating** — Back up Home Assistant first. Install updates through the original installation method and restart when prompted. Existing connections reconnect automatically.
- **Offline home** — Check outbound HTTPS and WebSocket access to `api.smartbnb.app`. Select **Refresh connection** in the listing after connectivity returns.
- **Missing devices** — Check the Home Assistant selection and then the host console. A selected device that becomes unavailable stays selected and recovers automatically.
- **Expired code** — Generate a new code and use it on the same listing. Never put a pairing code in an issue.
- **Removing SmartBNB** — Remove the integration entry under **Devices & services** before uninstalling the files. Manage subscription renewal separately in the host console.

[Report a problem](https://github.com/j1philli/smartbnb-home-assistant/issues/new/choose) with your versions and steps to reproduce it. Keep guest information, calendar links, tokens, passcodes and credentials out of reports.

<!-- ha-marketplace:exclude-start -->
## Development

Use Python 3.13 or 3.14. Install `jsonschema==4.26.0` and run `python -m unittest discover -s tests`. These tests use simulated entities and versioned protocol examples without contacting a home or the hosted service. CI also runs Hassfest and the HACS integration validator.
<!-- ha-marketplace:exclude-end -->
