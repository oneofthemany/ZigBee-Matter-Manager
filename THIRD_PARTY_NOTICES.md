# Third-Party Notices

ZigBee Matter Manager is licensed under the GNU General Public License v3.0
(see [LICENSE](LICENSE)). It uses the third-party components listed below.
Each component remains under its own license; nothing in this file modifies
those licenses.

## Vendored frontend libraries

These are redistributed in this repository under `static/js/vendor/`,
`static/vendor/` and `static/therapy/` with their original license headers or
license file intact. They are
vendored rather than loaded from a CDN so the UI works on an isolated LAN
with no internet access.

| Component | Copyright | License |
|---|---|---|
| [Apache ECharts](https://echarts.apache.org/) (`js/vendor/echarts.min.js`) | The Apache Software Foundation | Apache-2.0 |
| [pdf.js](https://mozilla.github.io/pdf.js/) (`js/vendor/pdf.min.js`, `pdf.worker.min.js`) | Mozilla Foundation | Apache-2.0 |
| [hls.js](https://github.com/video-dev/hls.js) 1.6.16 (`js/vendor/hls.min.js`) | Dailymotion and hls.js contributors | Apache-2.0 |
| [Bootstrap](https://getbootstrap.com/) 5.3.0 (`vendor/bootstrap.min.css`, `bootstrap.bundle.min.js`) | The Bootstrap Authors | MIT |
| [Leaflet](https://leafletjs.com/) 1.9.4 (`vendor/leaflet.js`, `leaflet.css`) | Vladimir Agafonkin, CloudMade | BSD-2-Clause |
| esptool-js (`vendor/esptool-js/bundle.js`; see `docs/esp-serial.md`) | see `vendor/esptool-js/LICENSE` | Apache-2.0 |
| React and React DOM (compiled into `therapy/assets/index-therapy.js`) | Facebook, Inc. and its affiliates | MIT |
| [Font Awesome Free](https://fontawesome.com/) 6.5.1 (`vendor/fontawesome/`) | Fonticons, Inc. | see below |

ECharts, pdf.js, hls.js and esptool-js are provided under the Apache License, Version 2.0:
<http://www.apache.org/licenses/LICENSE-2.0>. They are distributed on an
"AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express
or implied.

Font Awesome Free is tri-licensed (<https://fontawesome.com/license/free>):
the icon graphics under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/),
the fonts in `vendor/fontawesome/webfonts/` under
[SIL OFL 1.1](https://scripts.sil.org/OFL), and the CSS under MIT.

## Python dependencies

Installed from PyPI at build/deploy time (see `requirements.txt`); not
redistributed in this repository.

| Package | License |
|---|---|
| ai-edge-litert | Apache-2.0 |
| aiohomekit | Apache-2.0 |
| aiohttp | Apache-2.0 |
| aiomqtt | BSD-3-Clause |
| bellows | GPL-3.0 |
| blueair_api | MIT |
| cryptography | Apache-2.0 / BSD-3-Clause (dual) |
| duckdb | MIT |
| fastapi | MIT |
| greeclimate | MIT |
| httpx | BSD-3-Clause |
| kokoro-onnx | MIT |
| markdown-it-py | MIT |
| midea-local | MIT |
| numpy | BSD-3-Clause |
| pyatv | MIT |
| pychromecast | MIT |
| pydantic | MIT |
| python-matter-server | Apache-2.0 |
| python-multipart | Apache-2.0 |
| pyyaml | MIT |
| soco | MIT |
| sounddevice | MIT |
| tidalapi | LGPL-3.0 |
| tzdata | Apache-2.0 |
| uvicorn | BSD-3-Clause |
| zeroconf | LGPL-2.1 |
| zha-quirks (zhaquirks) | Apache-2.0 |
| zigpy | GPL-3.0 |
| zigpy-znp | GPL-3.0 |

Also installed, each under the license in its own package metadata:
aioesphomeapi, esptool, pillow, py-spy, shapely, uk-fuel-prices-api and
zigpy-deconz.

## Downloaded at runtime

Fetched only when the feature that needs them is used; not redistributed in
this repository or in the app image. The object-detection sidecar's models and
library (see `docs/vision.md` §Models):

| Component | Copyright | License |
|---|---|---|
| SSDLite MobileDet COCO models and labels ([google-coral/test_data](https://github.com/google-coral/test_data)) | Google LLC | Apache-2.0 |
| libedgetpu ([feranick/libedgetpu](https://github.com/feranick/libedgetpu) build of Google's Edge TPU runtime) | Google LLC | Apache-2.0 |
| YuNet face detector ([OpenCV Zoo](https://github.com/opencv/opencv_zoo)) | from `ShiqiYu/libfacedetection.train` | MIT |
| SFace face recogniser ([OpenCV Zoo](https://github.com/opencv/opencv_zoo)) | the SFace paper's author | Apache-2.0 |

Place search downloads the postal datasets you install (see
`docs/place-search.md`):

- **GeoNames** — Postal data © GeoNames, CC BY 4.0.
- **Open Postcode Geo** — Contains OS data © Crown copyright and database right; ONS data © Crown copyright and database right. Open Government Licence v3.0.

The Kokoro-82M voice model (from the
[kokoro-onnx](https://github.com/thewh1teagle/kokoro-onnx) releases) and the
[go2rtc](https://hub.docker.com/r/alexxit/go2rtc) container image are also
fetched on demand, each under its own license.

The Coral M.2 kernel driver (`scripts/coral_driver.sh`) is built on the host
from [KyleGospo/gasket-dkms](https://github.com/KyleGospo/gasket-dkms), a
maintained fork of Google's gasket-driver (GPL-2.0).

## Rust components

The optional `zmm_eq` and `zmm_telemetry` wheels are compiled at build time from
Rust crates listed with their exact versions in `zmm_eq/Cargo.lock` and
`zmm_telemetry/Cargo.lock`: pyo3 for both, plus duckdb (with its bundled DuckDB),
parking_lot and chrono for `zmm_telemetry`. Each crate remains under its own
license.

## Hue Sync controller

`zmm_huesync/src/root-hsb.pem` is Signify's public root certificate for Philips Hue
sync boxes, as distributed in [aiohuesyncbox](https://github.com/mvdwetering/aiohuesyncbox)
(Apache-2.0).

The `zmm_huesync` wheel is compiled from Rust crates listed with their exact versions
in `zmm_huesync/Cargo.lock`, chiefly pyo3, ureq, rustls, openssl, x509-parser and serde_json
(all available under Apache-2.0), rustls-webpki (ISC) and ring (Apache-2.0 AND ISC).
The rest are under MIT, Apache-2.0, ISC, BSD-3-Clause, Unicode-3.0, Unlicense or
CDLA-Permissive-2.0 terms.

The colour message format in `modules/hue_stream.py` and the bridge answers in
`zmm_huesync/src/bridge.rs` follow [bifrost](https://github.com/chrivers/bifrost) (GPL-3.0).

Philips Hue is a trademark of Signify. This project is not affiliated with or endorsed
by Signify.

## Acknowledgements

- **[huesyncbox](https://github.com/mvdwetering/huesyncbox)** — the Home Assistant integration whose controls the Hue Sync module follows. No source code from it is included.

- **[zigpy](https://github.com/zigpy/zigpy) / [bellows](https://github.com/zigpy/bellows)** — the Zigbee stack this project is built on.
- **[python-matter-server](https://github.com/home-assistant-libs/python-matter-server)** — the Home Assistant team's Matter/CHIP SDK wrapper, run as a managed subprocess for Matter support.
- **[ZHA](https://www.home-assistant.io/integrations/zha/), [zhaquirks](https://github.com/zigpy/zha-device-handlers), and [Zigbee2MQTT](https://www.zigbee2mqtt.io/)** — prior art whose published documentation and design patterns (device quirks, group handling, coordinator resilience) informed independent implementations in this project. No source code from these projects is included.
- **[Home Assistant MQTT Discovery](https://www.home-assistant.io/integrations/mqtt/#mqtt-discovery)** — the published integration protocol this project implements for HA interoperability.
- **[OpenStreetMap](https://www.openstreetmap.org/)** — map tiles are proxied/cached from tile.openstreetmap.org. Map data © OpenStreetMap contributors, available under the [Open Database License](https://www.openstreetmap.org/copyright).
- **[Open-Meteo](https://open-meteo.com/)** — free weather API used by the Heating Advisor.

"Home Assistant" is a trademark of Nabu Casa, Inc. This project is not
affiliated with or endorsed by Nabu Casa, the Zigbee2MQTT project, or the
Music Assistant project.
