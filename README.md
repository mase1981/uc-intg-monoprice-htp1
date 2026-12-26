# Monoprice HTP-1 Integration for Unfolded Circle Remote 2/3

![Monoprice HTP-1](https://img.shields.io/badge/Monoprice-HTP--1-red)
[![GitHub Release](https://img.shields.io/github/v/release/mase1981/uc-intg-monoprice-htp1?style=flat-square)](https://github.com/mase1981/uc-intg-monoprice-htp1/releases)
![License](https://img.shields.io/badge/license-MPL--2.0-blue?style=flat-square)
[![GitHub issues](https://img.shields.io/github/issues/mase1981/uc-intg-monoprice-htp1?style=flat-square)](https://github.com/mase1981/uc-intg-monoprice-htp1/issues)
[![Community Forum](https://img.shields.io/badge/community-forum-blue?style=flat-square)](https://unfolded.community/)
[![Discord](https://badgen.net/discord/online-members/zGVYf58)](https://discord.gg/zGVYf58)
![GitHub Downloads (all assets, all releases)](https://img.shields.io/github/downloads/mase1981/uc-intg-monoprice-htp1/total?style=flat-square)
[![Buy Me A Coffee](https://img.shields.io/badge/buy%20me%20a%20coffee-donate-yellow.svg?style=flat-square)](https://buymeacoffee.com/meirmiyara)
[![PayPal](https://img.shields.io/badge/PayPal-donate-blue.svg?style=flat-square)](https://paypal.me/mmiyara)
[![Github Sponsors](https://img.shields.io/badge/GitHub%20Sponsors-30363D?&logo=GitHub-Sponsors&logoColor=EA4AAA&style=flat-square)](https://github.com/sponsors/mase1981)

Control your Monoprice HTP-1 from an Unfolded Circle Remote. The integration provides media-player controls, a customizable remote layout, live receiver status, and access to the hosted Bass EQ (BEQ) catalogue.

## Features

### Media player

- Turn the HTP-1 on and off.
- Adjust volume with the slider or volume buttons.
- Mute and unmute.
- Select from inputs configured and made visible on the HTP-1.
- Select the receiver's available surround modes.
- View the current input, volume, mute state, and audio information.

The volume slider maps to the volume range reported by your HTP-1. To help prevent sudden changes, a single slider update is limited to a maximum 5 dB change.

### BEQ catalogue

Browse and search the hosted BEQ catalogue from the Remote. Search matches both titles and authors. The catalogue listing is kept separate from the filter data, so the integration downloads a filter when you select it rather than downloading the entire catalogue to the Remote.

You need an internet connection from the Remote or Docker host to use the hosted catalogue. Docker is no longer required just to browse or load BEQ filters.

**Loading and clearing BEQ filters**

- Selecting a BEQ loads it into the HTP-1's PEQ according to the selected **PEQ Location** and confirmed Dirac state:
  - **Pre-Dirac:** BEQ filters are loaded onto the LFE (`sub1`) PEQ channel.
  - **Post-Dirac:** BEQ filters are replicated across all configured and present subwoofer PEQ channels. This placement is available only when Dirac is explicitly **Off** or **Bypassed**.
- BEQ loading is unavailable when the integration cannot determine the PEQ Location or Dirac state, or when Post-Dirac placement is selected while Dirac is active.
- Loading another BEQ replaces the previously loaded BEQ filters. Other PEQ bands are left alone.
- The integration turns PEQ on when it loads a BEQ.
- Clearing BEQ resets BEQ-tagged bands to neutral settings across all PEQ channels, including bands marked with legacy BEQ tags. It does not clear unrelated PEQ bands or turn PEQ off.
- A BEQ can contain up to 16 filters. The HTP-1 must have enough available PEQ bands on every target channel. Capacity is checked before filters are applied; if any target channel does not have enough room, the new filter is rejected without partially applying it or replacing the existing BEQ.
- Catalogue values are prepared for the HTP-1's supported PEQ ranges. The supported ranges are 10–20,000 Hz, -99 to +20 dB, and Q 0.1–10.

### Remote entity

The Remote entity includes three built-in pages:

- **Main** – numbered input buttons, Info, Last Input, Dim, and the color buttons.
- **Pad** – input cycling and sound-mode shortcuts.
- **Toggles** – Dirac, Night, Loudness, Bluetooth pairing, and presets.

The standard Remote buttons control volume, mute, and dialog level. The Remote entity also exposes a list of commands that can be used in activities and custom macros, including input selection, sound modes, Dirac, Night Mode, Loudness, PEQ, and Seat Shaker controls.

### Select entities

The integration creates these selectable controls:

- **Input** – choose a visible HTP-1 input.
- **Calibration** – choose a valid saved Dirac calibration slot.
- **Surround Mode** – choose an available surround or upmix mode.
- **Seat Shaker Preset** – choose preset 1 through 6.

### Sensor entities

The integration provides live status for:

| Sensor | What it reports |
|---|---|
| Input | Current input |
| Volume | Current volume in dB |
| Mute | Mute on/off |
| Seat Shaker Trim | Current Seat Shaker trim |
| Seat Shaker Mute | Seat Shaker mute state |
| Seat Shaker Preset | Current Seat Shaker preset |
| Loudness | Loudness on/off |
| Night Mode | Night Mode on/off |
| PEQ | Parametric EQ on/off |
| Sound Mode | Current surround or upmix mode |
| Audio Format | Incoming audio format |
| Output Audio Format | Current output audio format |
| Dirac Slot | Active calibration, Dirac Bypass, Dirac Off, or lifecycle status |
| Video Mode | Video resolution and available HDR/video details |
| Connection | Receiver connection status |
| BEQ Filter | Name of the loaded BEQ filter, or None |

**Dirac Slot status**

The **Dirac Slot** sensor reports the HTP-1's confirmed Dirac calibration state and indicates when a calibration change is in progress.

- **Calibration name** – the active, confirmed Dirac calibration.
- **Dirac Bypass** – Dirac is bypassed.
- **Dirac Off** – Dirac is off.
- **Loading <target>** – the HTP-1 has accepted a calibration change and is applying the requested slot. If the target name isn't available, the sensor displays **Loading calibration**.
- **Not applied: <reason>** – the requested calibration change was refused, failed, or could not be confirmed.

A calibration request is not considered successful just because the HTP-1 acknowledges it. The integration waits for the change to complete and verifies the resulting calibration state before reporting it as active.

If a change fails or cannot be confirmed, the sensor displays the failure reason rather than presenting the requested calibration as active. The last confirmed calibration is retained internally, but the receiver's actual state may be uncertain if communication was interrupted.

Common failure reasons include **standby**, **busy**, and **timeout**. Other receiver errors may also be displayed.

### Number entities

The integration provides Number entities for adjusting these live HTP-1 settings:

| Number control | Range | Step |
|---|---:|---:|
| Seat Shaker Trim | -24 to +6 dB | 1 dB |
| Seat Shaker LFE Gain | 0 to +12 dB | 0.5 dB |
| Center Channel Trim | -12 to +12 dB | 0.25 dB |
| Main LFE Channel Trim | -12 to +12 dB | 0.25 dB |

These controls reflect the receiver's current values and stay synchronized when settings are changed on the HTP-1. Adjustments change the current settings; they do not modify saved presets. Seat Shaker adjustments are accepted only when the integration confirms that a supported Seat Shaker output is active.

## Requirements and network access

- An Unfolded Circle Remote 2 or Remote 3.
- A Monoprice HTP-1 connected to your network and powered on during setup.
- The Remote (or the Docker host) must be able to reach the HTP-1's IP address.
- The HTP-1 control connection uses the configured HTTP / WebSocket port (default **80**) at `/ws/controller`. The port can be changed during setup to match your HTP-1 network configuration.
- The hosted BEQ catalogue requires outbound internet access to GitHub Pages over HTTPS.

The Remote and HTP-1 do not have to be on the same subnet if your network routes traffic between them and the firewall allows the connection. A DHCP reservation for the HTP-1 is recommended so its address does not change.

**BEQ catalogue security:** The catalogue is downloaded over HTTPS with certificate-chain and hostname verification enabled. The integration uses the CA bundle provided by `certifi`, which is included in the packaged driver. If certificate verification cannot be completed, the catalogue request fails; TLS verification is not disabled.

## Installation

### Option 1: Install on the Remote

1. Open the [integration Releases page](https://github.com/mase1981/uc-intg-monoprice-htp1/releases).
2. Download the latest `uc-intg-monoprice-htp1-<version>-aarch64.tar.gz` package.
3. Open the Remote's web interface at `http://<remote-ip>`.
4. Go to **Settings → Integrations → Add Integration**.
5. Upload the downloaded package.

### Option 2: Run with Docker

Docker is an alternative installation method, not a requirement for BEQ browsing.

The published image is available from GitHub Container Registry:

```text
ghcr.io/mase1981/uc-intg-monoprice-htp1:latest
```

**Docker Compose**

```yaml
services:
  uc-intg-monoprice-htp1:
    image: ghcr.io/mase1981/uc-intg-monoprice-htp1:latest
    container_name: uc-intg-monoprice-htp1
    network_mode: host
    volumes:
      - ./htp1-data:/data
    environment:
      - UC_CONFIG_HOME=/data
      - UC_INTEGRATION_HTTP_PORT=9090
      - UC_INTEGRATION_INTERFACE=0.0.0.0
      - PYTHONPATH=/app
    restart: unless-stopped
```

**Docker Run**

```bash
docker run -d --name uc-htp1 --restart unless-stopped --network host \
  -v htp1-config:/app/config \
  -e UC_CONFIG_HOME=/app/config \
  -e UC_INTEGRATION_INTERFACE=0.0.0.0 \
  -e UC_INTEGRATION_HTTP_PORT=9090 \
  -e PYTHONPATH=/app \
  ghcr.io/mase1981/uc-intg-monoprice-htp1:latest
```

The Docker host must be able to reach the HTP-1 and access the internet for the hosted BEQ catalogue.

## Configuration

1. Make sure the HTP-1 is powered on and connected to your network.
2. Install and start the integration.
3. In the Remote web interface, open **Settings → Integrations** and select the Monoprice HTP-1 integration.
4. Choose **Configure**.
5. Enter a device name, the HTP-1's IP address, and its HTTP / WebSocket port. The port defaults to **80**; change it if your HTP-1 is configured to use a different port.
6. The integration checks the connection using the supplied address and port before saving the configuration. If the check fails, confirm the address, port, network access, and that the HTP-1 is powered on, then try again.

After setup, the integration creates a media player, a Remote entity, select entities, sensor entities, and Number entities for the receiver.

## Using the integration

### Media player

Use the media player to control power, volume, mute, input, and surround mode. The volume slider uses the range reported by the receiver and limits each slider update to a 5 dB step to avoid sudden jumps.

### BEQ browsing

1. Open the media browser on the HTP-1 media player.
2. Open **BEQ Catalogue** and choose a category, or use search.
3. Select a filter to load it into the HTP-1.
4. To remove the currently loaded BEQ, choose **Clear BEQ** in the browser.

An internet connection is required to browse the hosted catalogue and retrieve a selected filter. If the catalogue cannot be reached and no cached catalogue is available, browsing will be unavailable until the connection is restored.

### Remote commands and activities

Use the Remote entity's built-in pages or its available commands in Remote activities and macros. Commands include power, volume, mute, input shortcuts, sound modes, Dirac, Night Mode, Loudness, PEQ, and Seat Shaker functions. The Seat Shaker commands include mute, preset selection, and trim up/down.

### During a Dirac calibration change

The HTP-1 temporarily restricts other control operations while it applies a Dirac calibration.

- Volume adjustments are held and consolidated while the calibration is applying. After successful completion, the integration applies the resulting volume request if it can do so safely.
- Other state-changing commands, including power, mute, input, surround mode, BEQ, Seat Shaker, menu, and IR commands, are temporarily unavailable. Retry them after the calibration change completes.
- If the calibration change fails, times out, or the connection is lost, pending volume adjustments are discarded rather than applied using potentially outdated calibration values.

Check the **Dirac Slot** sensor for the final status before assuming a requested calibration is active.

## ❤️ Support Development ❤️
If you find this integration useful, consider supporting development:
[![GitHub Sponsors](https://img.shields.io/badge/Sponsor-GitHub-pink?style=for-the-badge&logo=github)](https://github.com/sponsors/mase1981)
[![Buy Me A Coffee](https://img.shields.io/badge/Buy%20Me%20A%20Coffee-FFDD00?style=for-the-badge&logo=buy-me-a-coffee&logoColor=black)](https://www.buymeacoffee.com/meirmiyara)
[![PayPal](https://img.shields.io/badge/PayPal-00457C?style=for-the-badge&logo=paypal&logoColor=white)](https://paypal.me/mmiyara)
Your support helps maintain this integration. Thank you! ❤️

## Credits

- **Developer**: Meir Miyara
- **Monoprice**: High-performance HTP-1 AV processor
- **Unfolded Circle**: Remote 2/3 integration framework (ucapi)
- **Protocol**: Monoprice HTP-1 WebSocket API
- **Community**: Testing and feedback from UC community

## License

This project is licensed under the Mozilla Public License 2.0 (MPL-2.0) - see LICENSE file for details.

## Support & Community

- **GitHub Issues**: [Report bugs and request features](https://github.com/mase1981/uc-intg-monoprice-htp1/issues)
- **UC Community Forum**: [General discussion and support](https://unfolded.community/)
- **Developer**: [Meir Miyara](https://www.linkedin.com/in/meirmiyara)
- **Monoprice Support**: [Official Monoprice Support](https://www.monoprice.com/pages/support)

---

**Made with ❤️ for the Unfolded Circle and Monoprice Communities**



**Thank You**: Meir Miyara
