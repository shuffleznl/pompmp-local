# Pomp MP Local for Home Assistant

Pomp MP Local exposes telemetry and Heat, Cool and Off for a DeWarmte Pomp MP using the original Raspberry Pi controller and a restricted LAN SSH connection. The original controller stays in charge of the heat pump. The telemetry bridge passively observes the USB RS-485 adapter and publishes only decoded values from matching, CRC-checked replies. Individual readings become unavailable when their source stops responding.

## Prerequisites

- An owner-managed Raspberry Pi with the original controller already running as `dewarmte-control.service`, using the `dewarmte` account and `/var/lib/dewarmte/home`. The bridge expects the Pi's FTDI adapter at `/dev/ttyUSB0` and the Pomp MP and meters on units 251, 32 and 34.
- Home Assistant can reach that Pi over SSH, and its installation has the OpenSSH client available. This setup is verified with Home Assistant Container.

## Install

1. Generate a dedicated Ed25519 key from a shell that can access Home Assistant's `/config` directory. Put the key at `/config/.pompmp-original/id_ed25519` with owner-only permissions. Copy only its `.pub` file to the Pi. Record the Pi's independently verified SSH host key in `/config/.pompmp-original/known_hosts` under the Pi hostname or IP you will configure.
2. On the Pi, unpack this repository and run `sudo sh home-assistant/install-pi-bridge.sh /path/to/ha-key.pub HA_SOURCE_IP`. Use the source IP the Pi sees for connections from Home Assistant. The installer provisions a locked account and starts the passive telemetry service. It can upgrade the previous Pomp MP mode-only setup using the same key. The installer leaves the current mode in place.
3. Add [shuffleznl/pompmp-local](https://github.com/shuffleznl/pompmp-local) as a custom **Integration** repository in Marketplace or HACS and install it. Restart Home Assistant when prompted. Go to **Settings → Devices & services → Add integration → Pomp MP Local**. Set the Pi host, SSH account `pompmp-ha` and the two key paths.
4. Check **Pomp MP Local Electric power** alongside the existing electricity meter and confirm that mode reflects the Pi's effective setting. Repoint automations after comparison. The [companion dashboard](https://github.com/shuffleznl/pompmp-local-dashboard) uses the integration's default entity IDs.

[![Open in Home Assistant Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=shuffleznl&repository=pompmp-local&category=integration)

## Pi Wi-Fi

On a Pi that uses `wpa_supplicant` and `dhcpcd` on `wlan0`, run `sudo sh home-assistant/install-pi-network.sh` after installing the main bridge. This adds the restricted network commands. It leaves the current Wi-Fi profile in place. Home Assistant shows the Wi-Fi interface, SSID, IP, MAC, and signal strength in dBm as diagnostic entities.

Use **Configure** on the Pomp MP Local integration to scan or enter an SSID manually. Manual entry can mark a network as hidden. The flow supports open and WPA/WPA2-Personal networks. Enter the Wi-Fi password in the masked field. Home Assistant sends it over the pinned SSH connection and does not store it in the integration configuration.

The Pi tries the new network and saves it only after Home Assistant reconnects to the Pi and confirms the trial. If the configured Pi address will change, enter the new address or hostname in the flow so Home Assistant can confirm using the existing host-key pin. Without confirmation the Pi restores its previous saved profile. The network must remain reachable from the Home Assistant source address authorized for the restricted SSH key.

## Data and controls

- Unit 251 provides pump temperatures, compressor frequency, operating mode, enable, defrost, faults and separate heat/cool targets.
- Unit 32 provides electrical input power in watts and total electricity in kWh. Unit 34 supplies heat output, thermal energy and flow. These are independent measurements. This integration does not include heater meter 33 in unit 32's power. That optional meter was unresponsive in the reference captures.
- Heat follows the heating contact in the OEM winter season. Cool requires OEM cooling activation and uses its summer thermostat behavior. Off withdraws ordinary space demand. Verify chilled-water flow and condensation protection before using Cool. The selector confirms the original controller's effective setting before reporting a change. Existing forced or scheduled modes can make the local selector unavailable.
- **Heating water setpoint** (`number.pomp_mp_local_heating_temperature`) adjusts both endpoints of an existing flat OEM heating curve together. Install the optional Pi helper with `sudo sh home-assistant/install-pi-temperature.sh` after installing the main bridge. The control accepts whole degrees from 20 to 30 °C and respects a lower configured water limit. It is available in Heat when the original controller uses a compatible flat curve without temperature corrections. Setpoint changes leave thermostat demand, the heat pump's own protection and defrost logic in effect. The separate heating supply target sensor shows the command observed on the bus.

The software is independent of DeWarmte. It provides current local data and control; it does not migrate historical cloud data or the cloud app's account controls. To remove the integration, remove its config entry and stop `pompmp-telemetry.service` on the Pi. The original controller continues with its last confirmed settings.
