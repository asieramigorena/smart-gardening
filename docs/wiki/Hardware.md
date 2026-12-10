# Hardware

Each node is a **Raspberry Pi 5** with a **Seeed Grove Base Hat**, three sensors and one actuator.
There are two nodes in the MVP: `pi-01` in bed `bed-1` and `pi-02` in bed `bed-2`. The wiring is
defined in one place in the code,
[`node/src/gardening_node/sensors.py`](https://github.com/asieramigorena/smart-gardening/blob/main/node/src/gardening_node/sensors.py);
the rest of the node only calls `read_all()`.

## Sensors and actuator

| Device | Kind | Grove port | Pin / channel | Measures | Range and unit | Contract field |
|---|---|---|---|---|---|---|
| Soil moisture sensor | Analogue, read through the hat's 12-bit ADC over I2C | `A0` | ADC channel 0 | Water in the soil | Raw count `0-4095`; converted to m³ of water in the bed | `soil_moisture_raw`, `soil_moisture` |
| Light sensor | Analogue, read through the hat's ADC over I2C | `A2` | ADC channel 2 | Ambient light | `0-100` % of the sensor range | `light` |
| DHT11 temperature and humidity sensor | Digital, single-wire protocol on one GPIO | `D5` | BCM 5 | Air temperature, relative humidity | °C (DHT11: 0-50 °C, ±2 °C), % | `air_temp`, `air_humidity` |
| LED | Digital GPIO output (actuator) | `D16` | BCM 16 | **Simulates the irrigation valve**: on while the valve is open | on / off | — |

The course asks for sensors of three kinds; here they are **analogue through an ADC** (soil, light),
**I2C** (the bus the hat's ADC is read over) and **digital GPIO with a timing protocol** (DHT11).

### The Grove Base Hat ADC (I2C)

The Pi has no analogue inputs, so the analogue ports `A0` and `A2` are read by the hat's
microcontroller and fetched over I2C bus 1. Newer hats (MM32 chip) answer at address `0x08`, older
ones (STM32) at `0x04`; set `GROVE_ADC_ADDRESS` in the node's config if `i2cdetect -y 1` shows
`0x04`. `node/setup.sh` enables I2C if it is off.

### The DHT11 on the Raspberry Pi 5

The DHT11 answers a start pulse with 40 bits encoded in the length of high pulses (about 27 µs for
a 0, 70 µs for a 1). Polling the pin from Python is not precise enough, so
[`dht.py`](https://github.com/asieramigorena/smart-gardening/blob/main/node/src/gardening_node/dht.py)
timestamps every edge with `lgpio` (nanosecond resolution) and decodes the frame afterwards, with a
checksum check. On the Pi 5 the 40-pin header is on the `pinctrl-rp1` GPIO chip, whose number
changes with the kernel, so the code looks it up by label.

### The valve (LED)

In the MVP the valve is an **LED on `D16`** (see
[Design decisions](Design-decisions#led-simulated-valve-for-the-mvp)). The `Valve` class in
`sensors.py` is the only code that switches it, so a relay driving a real solenoid valve can
replace the LED on the same pin without changing the rest of the node. The valve is
switched off by a local timer on the Pi, not by a second message, so it closes even if the
network drops while it is open.

## Wiring

```mermaid
flowchart LR
    subgraph Pi["Raspberry Pi 5 + Grove Base Hat"]
        A0["A0 (ADC ch 0)"]
        A2["A2 (ADC ch 2)"]
        D5["D5 (BCM 5)"]
        D16["D16 (BCM 16)"]
        ADC["Hat ADC<br/>I2C 0x08 / 0x04"]
    end
    Soil["Soil moisture sensor"] --- A0
    Light["Light sensor"] --- A2
    DHT["DHT11"] --- D5
    D16 --- LED["LED = valve"]
    A0 --- ADC
    A2 --- ADC
```

Each Grove sensor is plugged into its port with a standard 4-pin Grove cable (power, ground,
signal); no soldering or breadboard is needed.

## Checking the hardware

On the Pi, from `~/smart-gardening/node`:

```bash
./run.sh -m gardening_node.check_sensors              # 5 readings, 1 s apart
./run.sh -m gardening_node.check_sensors -n 10 --led  # 10 readings, then blink the LED
./run.sh -m gardening_node.check_sensors --adc-address 0x04   # older hat
```

A sensor that fails gives `null` in its field and an error line; the others still read. If both
analogue values are `null`, the hat is at the other I2C address.

## Soil probe calibration

The probe gives a raw ADC count. The model needs the **volumetric water content θ** (m³ of water per
m³ of soil), and Grafana shows the **water in the whole bed** in m³. Both come from a two-point
linear calibration:

```
θ = θ_dry + (raw − raw_dry) · (θ_wet − θ_dry) / (raw_wet − raw_dry)        (clamped to 0-1)
soil_moisture (m³) = θ × bed length × bed width × bed depth
```

The same four numbers go in **two places**, so the node and the decision API turn the same raw
count into the same θ:

| Where | Names |
|---|---|
| The Pi's `/etc/smart-gardening/node.env` | `SOIL_RAW_DRY`, `SOIL_RAW_WET`, `SOIL_THETA_DRY`, `SOIL_THETA_WET` (+ `SOIL_BED_LENGTH_M`, `SOIL_BED_WIDTH_M`, `SOIL_BED_DEPTH_M`) |
| [`devices.toml`](https://github.com/asieramigorena/smart-gardening/blob/main/devices.toml) at the repository root | `raw_dry`, `raw_wet`, `theta_dry`, `theta_wet` |

Procedure (full version in
[`node/README.md`](https://github.com/asieramigorena/smart-gardening/blob/main/node/README.md#soil-moisture-calibration)):

1. Air-dried soil from the bed in a pot, probe at bed depth: the median raw value is `raw_dry`;
   `theta_dry` is about 0.05 for loam.
2. Soak the pot, drain for about 30 minutes, read again: `raw_wet`; `theta_wet` is about field
   capacity (0.25 for loam).
3. Write the values in both places, drop `provisional = true` in `devices.toml`, restart the node
   service and deploy the server.
4. Run the calibration check, which must end with `OK calibrated`:
   `tools/calibration/run.sh <user>@<node-host>` (see [Tooling and CI](Tooling-and-CI#calibration-check)).

**Current state:** both probes use a **provisional** air/water calibration (probe in air = θ 0.0,
prongs in water = θ 1.0, `provisional = true` in `devices.toml`): `pi-01` `raw_dry = 0`,
`raw_wet = 2030`; `pi-02` `raw_dry = 0`, `raw_wet = 2317`. With it, θ values and doses are
indicative only; the demo runbook says to keep
the decision service stopped for a device until its probe is calibrated in the bed's soil.

## Bill of materials (per node)

| Item | Quantity |
|---|---|
| Raspberry Pi 5 with power supply and microSD card (Raspberry Pi OS) | 1 |
| Grove Base Hat for Raspberry Pi | 1 |
| Grove soil moisture sensor | 1 |
| Grove light sensor | 1 |
| Grove temperature and humidity sensor (DHT11) | 1 |
| Grove LED | 1 |
| Grove cables | 4 |
| Network: Wi-Fi or Ethernet with outbound access to AWS IoT Core on port 8883 and to NTP | — |

The exact sensor models beyond the DHT11 are not recorded in the repository; check the hardware
before ordering parts to reproduce it.
