# Using a COM port set to Crestron

Most people should use **Texecom Connect** with a SmartCom or ComIP ([Setting it up](setup.md)). Crestron is the other way in: one of the panel's COM ports set to **Crestron System**, reached through a serial-to-network adapter ([build your own](#build-your-own-adapter), or a ComIP switched to Crestron), or a USB-serial cable on the Home Assistant machine.

It's useful for keeping the Texecom app on its SmartCom while Home Assistant uses a spare COM port, including a SmartCom that [turns Home Assistant away](troubleshooting.md#smartcom-firmware-v5) (firmware V5 or Monitor Mode): Crestron on COM3 has been shown working alongside one.

## How it differs from Texecom Connect

- **Zone names can't be read.** You enter how many zones and areas you have; they appear as *Zone 1*, *Zone 2*… and you rename them in Home Assistant.
- **Only open/closed (active/clear)** is reported for zones: no tamper, mains or keypad display. **With the UDL code, you can switch on power and event-log readings** (⚙️ → **Power and event-log readings**, off by default): every 30 minutes Home Assistant reads the panel and battery voltages and currents, and any new entries in the panel's event log (each shows in the activity list, *panel log: Remote Part Arm 2*, and is a `texecom_event` of type `log`). Each reading holds back the panel's other updates for a while (about 30 seconds on an Elite 168, over 2 minutes on an Elite 24); none is taken while an area is arming, in entry or in alarm. On a panel with one area, an alarm while it isn't set (a tamper, say) ends once someone enters a code at a keypad, as the panel never says so itself. If Home Assistant restarts or the integration reloads, the next reading carries on from where the last one stopped (up to the last 30 entries), so what the panel logged in between still shows. **About 12 seconds after Home Assistant arms** through Texecom Connect, the log is read whether or not the readings are on: a part arm shows as armed as soon as the log says so (rather than when the panel releases its held-back updates, ~30 s or more later), and an arm that failed (a door left open) shows *Alarm not set* and the alarm goes back to *Off* instead of staying on *Arming*.
- **An arm at the keypad doesn't say whether it was full or part.** Choose how it shows (**When armed at the keypad, show as**).
- **Part arms work for area 1 only.**
- **After arming or disarming from Home Assistant**, the panel holds back its other updates for about 30 seconds. Nothing is lost, but sensors update late.
- **The UDL code is only needed for arming, disarming and the readings.** Without it you get the zone sensors, and the alarm shows its state without arm buttons.
- **Some panels only take arm and disarm commands in the Texecom Connect form** over this port (seen on a Premier Elite 168, V6.06.03). Home Assistant tries that last, in the same session, so it can take about 10 seconds to arm or disarm.

## Set up the COM port

At the keypad: engineer code → *UDL/Digi Options* → 8 *Com Port Setup* → choose the port → *No* to edit → 8 *Crestron System* → *Yes* to save. (Or ask your installer, or use Wintex.)

## Add it to Home Assistant

**Settings → Devices & services → Add integration → Texecom → Crestron**, then:

- **Over the network**: the adapter's IP address and port (often 23), the UDL code (optional), and how many zones and areas you have. Home Assistant checks the panel answers before it saves.
- **Serial cable**: the device path (a `/dev/serial/by-id/…` path survives restarts; an adapter on the network goes under **Over the network** instead), the speed set for the COM port (often 19200), the UDL code (optional), and the zone and area counts.

Then choose your arm modes, as for Texecom Connect.

## Build your own adapter

A small Wi-Fi board on the COM port does the same job as a shop-bought serial-to-network adapter, for a few pounds. Two have been shown working with Crestron: a **Wemos D1 mini** (ESP8266) running ESP Easy's *Serial Server* or ESP-Link (the maintainer's Elite 24 used one), and a **Raspberry Pi Zero 2 W** running `ser2net`. It needs some soldering, and the panel's lid open, so ask your installer if you're not sure.

- **Logic levels:** the panel's COM port uses **5 V** logic; these boards use 3.3 V. Put a level converter between them: the board's 3.3 V output is too weak for the panel. Some 4-channel converter boards haven't worked where an 8-channel one did.
- **Wiring:** the panel's TX goes to the board's RX, and its RX to the board's TX. Connect through a Texecom ComPort+ (JAL-0001) adapter, or check the pinout for your panel in Texecom's installation manual.
- **Power:** from the panel's 12 V auxiliary supply through a 12 V-to-5 V buck converter. A Pi Zero 2 W drew about 0.375 A; the auxiliary supply gives about 1 A in all, shared with the detectors.
- **Clone Wemos D1 boards:** the USB chip loads the RX pin. Either remove the resistor in series with RX (after flashing the board), which is the easier fix, or move the serial port to GPIO13 and GPIO15; but then the board won't start while the panel holds GPIO15 high, so unplug that wire briefly whenever it powers up.
- **Serial settings:** **19200** baud, 8 data bits, no parity, 1 stop bit (2 also worked; even parity didn't). Set the same speed for the COM port on the panel.
- **The network side:** a TCP port that passes bytes straight through. With `ser2net`, for example: `accepter tcp,10001` with `connector serialdev,/dev/serial0,19200n81`. Then add it in Home Assistant **over the network**, with the board's address and that port.

## Options

**Arm buttons**, **Home Assistant alarm code**, **Keypad user names** and **Rebuild the Alarm dashboard** work as for Texecom Connect ([Options](using.md#options)). Crestron has no notifications, panel clock or re-reading of zones, and adds:

| Option | What it does |
|---|---|
| **When armed at the keypad, show as** | Away, Home or Night: Crestron doesn't say which |
| **Check the panel every** | How often Home Assistant asks the panel whether it's armed (it corrects missed events, and reconnects if the panel goes quiet). 0 turns it off |

---

[← Back to the README](../../README.md)
