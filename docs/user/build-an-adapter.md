# Build your own COM-port adapter

A small Wi-Fi board on one of the panel's COM ports lets Home Assistant reach the panel over your network. It does the job of a shop-bought serial-to-network adapter, and it's one way round a SmartCom in Monitor Mode, which [shuts Home Assistant out](troubleshooting.md#smartcom-firmware-v5).

This page builds the adapter this integration's Crestron support was developed and tested on: a **Wemos D1** board running **ESP Easy**, on COM3 of a Premier Elite 24 (firmware V6.05.03) that also had a SmartCom. Two other ways in have worked too: [Texecom Connect through an ESP32](#texecom-connect-through-an-esp32), and [a shop-bought adapter](#a-shop-bought-adapter).

Before you start:

- **The steps below are for a COM port set to *Crestron System*.** See [how that differs from Texecom Connect](crestron.md#how-it-differs-from-texecom-connect).
- **It means opening the panel**, a little soldering and a multimeter. The panel has mains wiring inside and a tamper switch on its lid: put the panel into engineer mode at the keypad before you open the lid, or the tamper can set off the alarm. If you're not sure, ask your installer.
- **It isn't a Texecom product, and you build it at your own risk.** A lead on the wrong pin can damage the board or the panel's COM port. The checks below are there to catch mistakes before the panel is involved, so don't skip them.

## What you need

| Part | Notes | About |
|---|---|---|
| **Wemos D1** (ESP8266) | The larger board, the size and shape of an Arduino Uno, sold as "D1 R2", "D1 WiFi" or "D1 WiFi Uno" (the one built here was AZDelivery's). The small *D1 mini* has the same chip but hasn't been tried | About £14 |
| **8-channel logic level converter**, 3.3 V to 5 V | The panel works at 5 V and the D1 at 3.3 V. Get an 8-channel one: see [step 5](#5-wire-the-level-converter-and-test-again) | £1–6 |
| **12 V to 5 V converter** with a micro-USB plug | Powers the D1 from the panel. The kind sold for dash cams, or for running a Raspberry Pi from 12 V | About £14 |
| **Jumper leads** ("Dupont" leads) | Female-to-female and male-to-female, about 20 cm | £1–4 |
| **Texecom ComPort+** (JAL-0001) | Only for COM3 on an Elite 12, 24, 48, 64, 88 or 168: it plugs into the panel's digi-modem connector and gives you the COM3 pins. An Elite 640 has COM3 on its board. Trade suppliers list it in packs of five (about £95 a pack), so ask your installer for a single one | |

Prices are a rough guide, from UK shops in December 2026.

You also need a micro-USB **data** cable, a computer with Chrome or Edge, a fine-tipped soldering iron and a multimeter.

Any spare COM port will do. With a SmartCom fitted, that's usually COM3.

## How it fits together

![Wiring between the alarm panel, the level converter and the Wemos D1](../images/adapter-wiring.svg)

| From | To | What it carries |
|---|---|---|
| COM port pin 3 (0 V) | Level converter **GND**, 5 V side | 0 V |
| COM port pin 4 (RX) | Level converter channel 1, 5 V side | Data into the panel |
| COM port pin 5 (TX) | Level converter channel 2, 5 V side | Data out of the panel |
| D1 **GND** | Level converter **GND**, 3.3 V side | 0 V |
| D1 **TX** | Level converter channel 1, 3.3 V side | Data into the panel |
| D1 **RX** | Level converter channel 2, 3.3 V side | Data out of the panel |
| D1 **5V** | Level converter **HV** (or **VB**) | 5 V for the converter's panel side |
| D1 **3V3** | Level converter **LV** (or **VA**), and **OE** if it has one | 3.3 V for the converter's D1 side |
| Panel **Aux 12 V** + and − | 12 V to 5 V converter, then the D1's USB socket | Power |

TX and RX cross over: what the panel sends on its TX pin arrives at the D1's RX pin, and the other way round.

The COM port is a row of five pins, and a ComPort+ has the same five:

| Pin | What it is |
|---|---|
| 1 | +12 V. Not used here: leave it free |
| 2 | Not used |
| 3 | 0 V |
| 4 | RX: data into the panel |
| 5 | TX: data out of the panel |

[Step 6](#6-connect-it-to-the-panel) shows how to find pin 1 with a multimeter.

## 1. Put ESP Easy on the D1

Do this first: after [step 4](#4-free-the-rx-pin-from-the-usb-chip) the board can't be loaded over USB any more.

1. Plug the D1 into your computer with the USB cable.
2. In Chrome or Edge, open [ESP Easy's installer](https://td-er.nl/ESPEasy/). Choose the entry called **Normal 4M** (the one that lists ESP8266 first, not the *IR* or *VCC* ones), click **Install** and pick the D1's serial port.
3. When it finishes, the D1 starts its own Wi-Fi network, called **ESP_Easy_0** or similar (password `configesp`). Join it from a phone or computer and open `http://192.168.4.1/setup`. Choose your home Wi-Fi and enter its password. (The D1 only uses 2.4 GHz Wi-Fi.)
4. The D1 joins your network. Find its address there (your router's list of devices shows it, and ESP Easy's set-up page usually does too), write it down, and reserve that address for the D1 in your router, so Home Assistant always finds it in the same place.
5. Open that address in a browser. On the **Config** tab, set an **Admin Password** (the user name is `admin`), so nobody else on your network can change the D1's settings.

## 2. Make it a serial bridge

In the D1's web pages:

1. **Tools → Advanced → Serial Console Settings:** untick **Enable Serial Port Console** and press **Submit**. Otherwise ESP Easy keeps the RX and TX pins for its own log messages, and the bridge can't use them.
2. On the **Devices** tab, add a device of type **Communication - Serial Server**:

   | Setting | Value |
   |---|---|
   | Name | `panel` |
   | Enabled | Ticked |
   | Serial Port | **HW Serial0** (the board's RX and TX pins) |
   | TCP Port | **23** |
   | Baud Rate | **19200** |
   | Serial Config | **8 bit, no parity, 1 stop bit** |
   | Event Processing | **None** |
   | RX Receive Timeout | **200** (ms). Lines from the panel may arrive a few at a time; Home Assistant sorts them out |

   Leave everything else as it is, and press **Submit**.
3. **Tools → Reboot.**

## 3. Test it on its own

This checks the D1, its Wi-Fi and the settings, before anything else is connected.

1. With the D1 still on USB, join its **RX** and **TX** pins with one jumper lead. (On some boards they're marked **RX←D0** and **TX→D1**.)
2. From a computer, connect to the D1's address on port 23:
   - **Mac:** `nc -c 192.168.1.50 23` in Terminal (with your D1's address)
   - **Linux:** `nc -C 192.168.1.50 23`
   - **Windows:** [PuTTY](https://www.chiark.greenend.org.uk/~sgtatham/putty/), with the D1's address, port 23 and connection type **Raw**
3. Type `hello` and press Enter. **A second `hello` should appear under the one you typed:** that's the D1 sending it back.
4. Pull the jumper lead off and try again: now only the one you typed appears. Close the connection.

If no second `hello` appeared with the jumper on, go back over step 2.

## 4. Free the RX pin from the USB chip

On these boards the USB chip is wired to the same RX pin the panel has to use, through a small resistor. The panel's signal isn't strong enough to win, so the D1 never hears the panel. Taking that resistor off fixes it. Both boards that have run this way had it taken off (one had 220 Ω resistors, the other 470 Ω).

1. Unplug the D1 from everything.
2. Find the two tiny resistors next to the USB chip (the long chip beside the USB socket, marked **CH340**). Set the multimeter to continuity: the one you want has one end joined to the **RX** pin on the header.
3. Remove it with the soldering iron: heat one end, then the other, and slide it off. Taking both resistors off does no harm.
4. Plug the D1 back in to USB and repeat [step 3](#3-test-it-on-its-own). It should pass exactly as before.

From now on the USB socket only powers the board: it can't be loaded over USB again unless the resistor goes back. ESP Easy can usually still be updated from its own pages (**Tools → Update Firmware**).

## 5. Wire the level converter, and test again

Use an **8-channel** converter. On one of these builds, several 4-channel boards didn't work where an 8-channel one worked straight away. 4-channel boards have worked on other builds, so it isn't a rule, but the 8-channel kind is the safer buy. Only two of its channels are used.

1. With the D1 unplugged, connect the D1 to the converter's 3.3 V side, as in the table above: **3V3** to **LV** (or **VA**), **GND** to **GND**, **TX** to channel 1, **RX** to channel 2. If the converter has a pin marked **OE**, join it to **3V3** as well: it switches the converter on.
2. Connect the D1's **5V** pin to the converter's **HV** (or **VB**) pin.
3. Fit three leads to the converter's 5 V side, for the panel: **GND**, channel 1 and channel 2. Label them *0 V*, *panel RX* and *panel TX*.
4. Plug the D1 in to USB. Join the *panel RX* and *panel TX* leads together and repeat the test from [step 3](#3-test-it-on-its-own). **The second `hello` should appear**, and stop appearing when you part the two leads.
5. With the multimeter, measure each of those two leads against the *0 V* lead. Both should read about 5 V, and neither more.

If that passes, the D1, the converter and your wiring work in both directions. If it doesn't, don't connect it to the panel: see [If it doesn't work](#if-it-doesnt-work).

## 6. Connect it to the panel

1. At the keypad, [set the COM port to *Crestron System*](crestron.md#set-up-the-com-port).
2. **Find the pins.** With the multimeter on DC volts and its black probe on the **Aux 12 V −** terminal, touch the red probe to each end pin of the COM port, taking care not to bridge two pins. The end that reads about 13 to 14 V is pin 1; the other end reads about 5 V. Pin 3, in the middle, reads 0 V.
3. **Connect the three leads** from step 5: *0 V* to pin 3, *panel RX* to pin 4, *panel TX* to pin 5. Leave pins 1 and 2 free, and make sure no bare metal can touch pin 1: it carries 12 V, which would destroy the converter.
4. **Connect the power.** Wire the 12 V to 5 V converter's input to the panel's **Aux 12 V** terminals, + to + and − to −. Before plugging it into the D1, check its output with the multimeter if you can: about 5 V.
5. Plug the converter into the D1's USB socket. The D1's light comes on and it joins your Wi-Fi within about half a minute.
6. Put the D1 and the level converter where nothing bare can touch the panel's circuit board or a metal case: a small plastic box is ideal. Then close the lid and check the D1 is still on your Wi-Fi, as a metal case weakens the signal.

Make each connection once, with care. These boards have also been run straight from the panel's 12 V, but one died after 12 V was plugged in and unplugged several times, and the board's own 12 V input is rated for 7 to 12 V, while the panel's supply runs at 13.0 to 13.9 V. The converter avoids both problems.

## 7. Check the panel answers

1. Connect to the D1 on port 23 again, as in [step 3](#3-test-it-on-its-own).
2. Type `ASTATUS` (in capitals) and press Enter. **The panel answers** (in under a second on an Elite 24) with a line like `"NN`: one letter for each area, `Y` if it's armed and `N` if it isn't.
3. Open a door that has a contact on it, or walk past a detector. Lines like `"Z0071` appear: zone 7 active. The last digit is `1` for active and `0` for clear.
4. **Close the connection.** The D1 serves one connection at a time, and yours would get in Home Assistant's way.

Nothing from the panel? Swap the *panel RX* and *panel TX* leads at the COM port: it's the usual mistake, and it does no harm. Then see [If it doesn't work](#if-it-doesnt-work).

## 8. Add it to Home Assistant

**Settings → Devices & services → Add integration → Texecom → Crestron → Over the network**, with the D1's address and port **23**. The rest is as in [Add it to Home Assistant](crestron.md#add-it-to-home-assistant).

## If it doesn't work

| What happens | What to check |
|---|---|
| Step 1: the installer finds no serial port | The USB cable is a charging-only one, or the computer needs the driver for the CH340 chip |
| Step 3: nothing comes back | The jumper is on the wrong pins: it goes on the ones marked **RX←D0** and **TX→D1**, not the pins marked **SDA** and **SCL**. *Enable Serial Port Console* is still ticked, the Serial Server isn't *Enabled*, or the port isn't 23. Reboot the D1 after changing any of these |
| Step 4: it passed before the resistor came off, and not after | A solder bridge, or a lifted pad, where the resistor was |
| Step 5: nothing comes back through the converter | The converter needs **both** 3V3 and 5V, and **OE** joined to 3V3 if it has that pin. Try another converter, of the 8-channel kind |
| Step 7: nothing from the panel | The two data leads are swapped. The COM port isn't set to *Crestron System*. The RX resistor is still on the board |
| Step 7: lines arrive from the panel, but `ASTATUS` gets no answer | The D1-to-panel direction: check the D1's **TX** lead and the converter's 5 V supply |
| Odd characters instead of readable lines | The serial settings: 19200, 8 bit, no parity, 1 stop bit |
| Home Assistant says something turned the connection away, or that it couldn't connect | The port isn't 23, the Serial Server isn't *Enabled*, or the D1 has a new address (reserve it in your router) |
| Home Assistant keeps losing the panel | Something else is connecting to the D1 as well (your test, Wintex, a second Home Assistant): each new connection knocks the last one off |
| Home Assistant says it connected but the panel didn't answer | As for step 7 |

More on Home Assistant's messages: [Troubleshooting](troubleshooting.md).

## Good to know

- **One connection at a time.** A second one knocks the first off, so don't point Wintex or another Home Assistant at the D1 while this one is using it.
- **Wintex works through it too**, with the COM port left on *Crestron System*: point Wintex at the D1's address and port 23. Disable the Texecom entry in Home Assistant first (⋮ → **Disable**), or the two keep knocking each other off. When Wintex disconnects, the port goes back to Crestron by itself after a short pause; then enable the entry again.
- **Keep it on your home network.** Port 23 has no password: anything on your network can connect to it. Never forward that port from the internet.
- **It runs from the panel's supply**, so in a power cut it adds a little to the load on the panel's battery.

## Texecom Connect through an ESP32

A board like this can carry **Texecom Connect** too, which reads zone names and keypad users from the panel and gives more than Crestron does (tamper and mains haven't been tried through a board like this yet). One tester has run it this way on an Elite 64 (firmware V5.00.03) with three areas: setup, zones, arming Away and a part arm, disarming, arms at the keypad, an alarm naming the zone, and the keypad users' names all worked ([#36](https://github.com/metaljay/ha-texecom/issues/36), with photos and the full set-up).

How that one was built:

- **The panel:** the ESP32 on **COM1**, with every COM port set to *Nothing Fitted*, and no SmartCom. The serial settings were copied from the Texecom ComWiFi module that the tester had used before.
- **The board:** an ESP32 development board (NodeMCU-32S), a level converter between it and the panel, and a buck (step-down) converter powered from the panel's 12 V. Its serial pins (GPIO16 and GPIO17) aren't shared with the USB chip, so there's no resistor to take off.
- **The firmware:** [ESPHome](https://esphome.io/) with the [`stream_server`](https://github.com/oxan/esphome-stream-server) add-on, on port **10001**, at **19200 baud, 8 bits, no parity, 2 stop bits**. The part that matters:

  ```yaml
  external_components:
    - source: github://oxan/esphome-stream-server

  uart:
    - id: uart_bus
      tx_pin: GPIO17 # to the panel's RX (COM port pin 4), through the converter
      rx_pin: GPIO16 # from the panel's TX (COM port pin 5), through the converter
      baud_rate: 19200
      data_bits: 8
      parity: none
      stop_bits: 2

  stream_server:
    - uart_id: uart_bus
      port: 10001
  ```

- **In Home Assistant:** add it as **Texecom Connect**, with the ESP32's address, port **10001** and the UDL code, as in [Setting it up](setup.md). Wintex worked through it as well (use one connection at a time).

Not known yet: whether it works on COM3 through a ComPort+, or alongside a SmartCom in Monitor Mode. If you try either, please say how it went on [#61](https://github.com/metaljay/ha-texecom/issues/61).

## A shop-bought adapter

An Elite 168 (V6.06.03) has run Crestron through a **USR-TCP232-306** serial-to-network box (about £41), with Home Assistant part arming and disarming, power readings and the event log ([#54](https://github.com/metaljay/ha-texecom/issues/54)). No soldering on this one, but the lead into the box's 9-pin serial socket came with the old Crestron system, and nobody has seen its panel end yet. It must turn the panel's 5 V signals into RS-232, as Texecom's PC-Com lead does. **Don't wire the box's socket straight to the COM port pins:** RS-232 uses voltages the panel's port isn't made for.

- **The panel:** COM3 set to *Crestron System*. The serial lead (about 2 m) came from the Crestron system it replaced, so whether a Texecom PC-Com lead does the same job isn't confirmed yet.
- **The box:** powered from its own mains adapter. Serial at **19200, 8 bits, no parity, 1 stop bit, no flow control**; network side as a **TCP server on port 10001**.
- **In Home Assistant:** **Crestron → Over the network**, with the box's address and port 10001.

Good to know: this box lets up to four connections in at once and sends each the same data, so it doesn't knock the last one off like the D1 does; still, use one at a time. When something connects, it first sends whatever was waiting in its buffer, so the first second or so of data may be old.

## Other ways that have worked

- **A Raspberry Pi Zero 2 W running `ser2net`**, with a level converter between the Pi and the panel (a 4-channel one worked here) and the same 12 V to 5 V converter. The Pi drew about 0.375 A; the panel's auxiliary supply gives about 1 A in all, shared with the detectors. In `ser2net`: `accepter tcp,10001` with `connector serialdev,/dev/serial0,19200n81`. Add it in Home Assistant with the Pi's address and port 10001.
- **ESP-Link instead of ESP Easy** on the same D1, also on port 23, at 19200 with either 1 or 2 stop bits (even parity didn't work). ESP-Link hasn't been updated since 2020.
- **Leaving the resistor on**, and moving the serial port to GPIO13 and GPIO15 instead. This worked with ESP-Link, with a catch: the board won't start while that connection holds GPIO15 high, so the lead has to be unplugged briefly whenever it powers up. ESP Easy's setting for those pins is *HW Serial0 swap*, which hasn't been tried.

## Not confirmed yet

- **ESPHome on the Wemos D1** for Crestron. ESPHome's `stream_server` didn't work on a D1 before the resistor in [step 4](#4-free-the-rx-pin-from-the-usb-chip) was found; it hasn't been tried since.
- **ESPHome's `serial_proxy`**, which would let Home Assistant use an ESPHome board's serial port without the `stream_server` add-on. The integration doesn't support it: it would need a new way to connect.

---

[← Back to Crestron](crestron.md) · [← Back to the README](../../README.md)
