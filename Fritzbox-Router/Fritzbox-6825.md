# Setup of Fritzbox 6825 - LTE-Router

## SIM-card

1. Insert SIM-Card and power on the Fritzbox
1. Connect to the WiFi of the Fritzbox and naviagete in a Webbrowser to `http://192.168.178.1`. Login to the Config-website of the Fritzbox.
1. Wizards >> Configuring the Internet-Connection. Just follow the instructions. No Pin-Code was needed for the SIM (SIM-card for pure Data-tarifes seems to have no PIN-Protection activated)

The vendor of the SIM-card was contacted to provide a fixed public IPv4-Address, since this Provider per default uses Carrier-Grade-NAT and doesn't support IPv6.

## Internet-Connection

Internet >> Account-Information

- Settings / Internet Connection >> "Use mobile network for internet connection". At "Select your internet service provider" select the vendor of the SIM-Card 
- IPv6 >> Since the Provider doesn't support IPv6, IPv6 is disabled completely

## Internet >> MyFRITZ!Account

A MyFRITZ!Account is necessary, so that the Fritzbox gets a public DNS-Name. The Fritzbox must be registered with the MyFRITZ!-Account. Create a new Fritzbox-user or use the existing one, to grant access from the Internet: "The following FRITZ!Box users can log in to your FRITZ!Box from the internet:" ... The password for this user must be strong (the default-password cannot be used, and must be changed). Use the Button "Configure FRITZ!Box User" or navigate to "System > FRITZ!Box Users > User"

## Wifi

Wifi >> Wi-Fi Network: Note SSID and Wifi-Password (Changes here of course dicsonnent wifi)

## Wireguard-Access

Internet >> Permmit Access >> VPN-Wireguard

- "Add Wireguard Connection"
- Connect a single device
- Assign a unique name to the wireguard-connection: "water-reservoir"
- Push Button on Fritzbox to confirm
- button "Download Settings" --> This downloads `wg_config.conf`. The contents of this file are confidential and stored in the Password-Manager.

Rename this file to `wg_waterres.conf` and import it with `nmcli` on a Linux-Device:

```sh
nmcli connection import type wireguard file path/to/wg_waterres.conf
nmcli connection up wg_waterres
```

## Access to devices from the Internet

Internet >> Permit Access >> FRITZ!Box-Services: Activate "Internet access to the FRITZ!Box via HTTPS enabled" and copy the Port-Number (or the whole https-URL with Port-Number): Like `https://<somestring>.myfritz.net:<someportno>`


### Port-Forwarding to main-raspberry-pi

Internet >> Permit Access >> Port Sharing >> Button "Add Device for Sharing"

1. Device: main-raspberry-pi
1. Button "New sharing"
1. MyFRITZ!-Sharing >> Application: HTTP-Server
1. Activate "Enable sharing" (if not already checked)
1. Button "OK"

Enable ssh-Portforwarding to main-raspberry-pi:

1. Button "New sharing"
1. Application: Other Application
1. Name: ssh
1. Scheme: "Manual Entry", "ssh://"
1. Port to device: 22
1. Activate "Enable sharing" (if not already checked)
1. Button "OK"

Then Button "Apply".

The website can be reached via `http://main-raspberry-pi.<somestring>.myfritz.net`

The main-raspberry-pi can be reached via ssh with: `ssh pi@main-raspberry-pi.<somestring>.myfritz.net`

