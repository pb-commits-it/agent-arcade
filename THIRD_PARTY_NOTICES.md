# Third-Party Notices

After Hours source code, schemas, SVG diagrams, and documentation are licensed under the MIT License (`LICENSE`, Copyright (c) 2026 Paul E. Bergeron).

All fifteen Game Boy / Game Boy Color ROMs bundled in `assets/` are unmodified, open-source homebrew binaries redistributed under permissive open licenses (`MIT`, `Zlib`, `CC0-1.0`, and `MIT; CC-BY-4.0`). Zero commercial, proprietary, copyleft (`GPL`/`LGPL`/`AGPL`), or ShareAlike (`CC BY-SA`) game binaries are distributed in this repository. Each bundled ROM is accompanied by licence texts and attribution notices at `assets/<id>-LICENSE.txt` and is verified by SHA-256 in `scripts/verify_assets.py` and `arcade/library.py`.

## 1. Bundled Homebrew Game Boy / Game Boy Color ROMs

| Cab | ID | Title | Creators & Credits | License | ROM File (`Bytes`) | SHA-256 (first 16) | Pinned Upstream Source & Sidecar |
|---:|---|---|---|---|---|---|---|
| 01 | `domination` | Domination | Graham Coulby (IonicLimb); GBT Player by Antonio Nino Diaz | `MIT` | `domination.gb` (`65,536`) | `3e87c6be7de03ecb` | [gcoulby/Domination](https://github.com/gcoulby/Domination/tree/ba3e2aef80f97bbc5c4f18cb7f253bb35a12e6b1) · `assets/domination-LICENSE.txt` |
| 02 | `flooder` | Flooder | Oliver Balfour | `MIT` | `flooder.gb` (`32,768`) | `fc5b3c68dc9a8685` | [Obalfour/Flooder](https://github.com/Obalfour/Flooder/tree/29991e4306e6b8da4d7750f9818d2c30dcf8b78a) · `assets/flooder-LICENSE.txt` |
| 03 | `tobu-tobu-girl-deluxe` | Tobu Tobu Girl Deluxe | Tangram Games (Simon Larsen and contributors) | `MIT; CC-BY-4.0` | `tobudx.gb` (`262,144`) | `0a0e8018dbbc8d7f` | [SimonLarsen/tobutobugirl-dx](https://github.com/SimonLarsen/tobutobugirl-dx/tree/4985d4d282aa43229f250ffa3b0d86998ebd55d3) · `assets/tobu-tobu-girl-deluxe-LICENSE.txt` |
| 04 | `2048` | 2048 GB | Sanqui; tile graphics by beware | `Zlib` | `2048.gb` (`32,768`) | `3ea2376b15b34bd2` | [Sanqui/2048-gb](https://github.com/Sanqui/2048-gb/tree/e44f94f898c1e0de7caa1160c82c0da36ff5eb05) · `assets/2048-LICENSE.txt` |
| 05 | `adjustris` | Adjustris | Dave VanEe (tbsp) | `CC0-1.0` | `adjustris.gb` (`32,768`) | `47f1fa0b5d0ee47f` | [tbsp/Adjustris](https://github.com/tbsp/Adjustris/tree/d899e2f539c07ac49fd42c055605bf778a2df09d) · `assets/adjustris-LICENSE.txt` |
| 06 | `libbet` | Libbet and the Magic Floor | Damian Yerrick; original Magic Floor concept by Martin Korth | `Zlib` | `libbet.gb` (`32,768`) | `079d161bf2bff4f3` | [pinobatch/libbet](https://github.com/pinobatch/libbet/tree/1232e71dc1ac852786ad9825316e19d2b341bc4a) · `assets/libbet-LICENSE.txt` |
| 07 | `square-fall` | Square Fall | Bjorn (bjorn_nah); GBT Player by Antonio Nino Diaz | `MIT` | `square-fall.gb` (`32,768`) | `d16024a37bec3d7e` | [bjorn-nah/square_fall](https://github.com/bjorn-nah/square_fall/tree/2859cb7aeb9310cd3fd91b6048800efe4ef33446) · `assets/square-fall-LICENSE.txt` |
| 08 | `rebound` | Rebound (demo) | DevEd | `MIT` | `rebound.gbc` (`131,072`) | `195765b8ca3b0fb7` | [DevEd2/Rebound](https://github.com/DevEd2/Rebound/tree/cc2966e1643d480d0780fb6cc5b9ef53d5ef6898) · `assets/rebound-LICENSE.txt` |
| 09 | `postbot` | PostBot | Tobias Rojahn | `MIT` | `postbot.gb` (`65,536`) | `65824d3d7df8003f` | [MasterIV/PostBot](https://github.com/MasterIV/PostBot/tree/5e9316ae37761171870fd6350b55725b83d59e6c) · `assets/postbot-LICENSE.txt` |
| 10 | `squishy-the-turtle` | Squishy the Turtle | Cppchriscpp | `MIT` | `squishy-the-turtle.gb` (`131,072`) | `ac1e2eff95cdcf71` | [potatolain/SquishyTheTurtle](https://github.com/potatolain/SquishyTheTurtle/tree/c6559831aef5ec9a37448dec3d69d88015b8c29b) · `assets/squishy-the-turtle-LICENSE.txt` |
| 11 | `slime-trials` | Slime Trials | Canite (Canight); music from GB-Studio-Community-Assets (Beatscribe / Ember Bland) | `MIT` | `slime-trials.gb` (`65,536`) | `38879f865221131e` | [Canite/SlimeTrials](https://github.com/Canite/SlimeTrials/tree/a2cf7141eccc5259e9042163a2283d5ae8db93a8) · `assets/slime-trials-LICENSE.txt` |
| 12 | `unstoppable-knight` | Unstoppable Knight | Rafael Garcia (Rafagars); music from GB-Studio-Community-Assets (Ember Bland) | `MIT` | `unstoppable-knight.gb` (`32,768`) | `42637b68a3d28060` | [Rafagars/Unstoppable-Knight-GB](https://github.com/Rafagars/Unstoppable-Knight-GB/tree/f218f69322c9a641b2d81deaaf7a751453b0453b) · `assets/unstoppable-knight-LICENSE.txt` |
| 13 | `jp` | JP | Graham Coulby (IonicLimb) | `MIT` | `jp.gb` (`65,536`) | `417fa2e7287fb26f` | [gcoulby/JP](https://github.com/gcoulby/JP/tree/9c058be14f6eda6af3eef6493734d230104812eb) · `assets/jp-LICENSE.txt` |
| 14 | `dawn-will-come` | Dawn Will Come | eishiya; artwork by H0lyhandgrenade and eishiya; music by Kezia Salmon; GB Studio engine by Chris Maltby | `MIT; CC-BY-4.0` | `dawn-will-come.gb` (`2,097,152`) | `3a3b9881b5a3a370` | [eishiya/DawnWillCome](https://github.com/eishiya/DawnWillCome/tree/6c05ff018f8ba3486b98d350999937c7aa3935ce) · `assets/dawn-will-come-LICENSE.txt` |
| 15 | `sushi-nights` | Sushi Nights | Zalo, Kirblue, MaikelOrtega_, sergiodeprado; ZGB engine by Gonzalo de Santos Garcia | `MIT` | `sushi-nights.gb` (`131,072`) | `5b3203e60e8815ac` | [Zal0/SushiNights](https://github.com/Zal0/SushiNights/tree/11bfad461858a071d755a816547ba06cb022865e) · `assets/sushi-nights-LICENSE.txt` |

Binary archive provenance for GBDev Homebrew Hub releases: [`gbdev/database` commit `434b8d35af69d6bf8184fe1bc9a4c41294c8ad42`](https://github.com/gbdev/database/tree/434b8d35af69d6bf8184fe1bc9a4c41294c8ad42).

## 2. Explicit Creative Commons Attribution 4.0 International (`CC BY 4.0`) Credits

Two bundled games combine `MIT`-licensed code with `CC BY 4.0`-licensed creative assets ([https://creativecommons.org/licenses/by/4.0/](https://creativecommons.org/licenses/by/4.0/)):

- **Tobu Tobu Girl Deluxe (`assets/tobudx.gb`, SHA-256 `0a0e8018dbbc8d7f8cd99f05e7cdc7b4cc9e358ecfe9377ebfb2291a84c6e310`):** Source code Copyright (c) 2017 Tangram Games (`MIT`). Visual, text, sound, and music assets Copyright (c) Tangram Games / Simon Larsen and contributors (`CC BY 4.0`). Distributed unmodified; no changes were made to the ROM binary or its embedded assets.
- **Dawn Will Come (`assets/dawn-will-come.gb`, SHA-256 `3a3b9881b5a3a3708e217efd73f443f6a97782d3b0d3a2086e1a00ac176e5e9f`):** Game code Copyright (c) 2021 eishiya and original GB Studio engine code Copyright (c) 2020 Chris Maltby (`MIT`). Artwork Copyright (c) H0lyhandgrenade and eishiya; music Copyright (c) Kezia Salmon (`CC BY 4.0`). Distributed unmodified; no changes were made to the ROM binary or its embedded assets.

## 3. Runtime Dependencies (Installed via Lockfiles, Not Vendored)

Runtime packages pinned in `requirements.lock`, `requirements-server.lock`, and `package-lock.json` are installed from public package registries at build/test time and are not vendored in this repository:

- `pyboy` (`2.7.0`): `LGPL-3.0-only` (dynamically imported unmodified from PyPI)
- `pysdl2` (`0.9.17`): `Zlib` / Public Domain; `pysdl2-dll` (`2.32.10`): `MPL-2.0`
- `fastapi`, `pydantic`, `h11`: `MIT`
- `starlette`, `uvicorn`, `httpx`, `websockets`, `numpy`, `click`, `anyio`: `BSD-3-Clause` / `MIT`
- `pillow` (`12.3.0`): `MIT-CMU`; `certifi`: `MPL-2.0`
- `@agentclientprotocol/sdk` (`1.4.0`) and ACP worker adapter (`1.10.0`, see `package-lock.json`): `Apache-2.0`
