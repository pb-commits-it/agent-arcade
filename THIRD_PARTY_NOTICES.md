# Third-Party Notices

After Hours source code, schemas, SVG diagram markup, and documentation are licensed under the MIT License (`LICENSE`, Copyright (c) 2026 Paul E. Bergeron). Embedded SVG diagram fonts are licensed under the SIL Open Font License 1.1 as detailed in Section 3 below.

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

## 3. Embedded SVG Diagram Fonts (SIL Open Font License 1.1)

The architecture diagrams (`docs/figures/architecture.svg` and `docs/figures/architecture-dark.svg`) embed six WOFF2 font files across three open-source typefaces via inline `data:font/woff2;base64` URIs so the diagrams render identically offline without external CDN requests (`web/art/arcade-floor.svg` embeds zero fonts). Both `IBM Plex Mono` binaries are unmodified official upstream release files from `@ibm/plex-mono@2.5.0` (`ibm-plex-mono.zip` SHA-256 `6d23f01257663d8cc49a0d64c22ced630b79e0e2a0ac08a0da86e9a38bbc481c`, full `1,207`-glyph tables with untouched OpenType `name` records). `Instrument Serif` and `Inter Tight` declare no Reserved Font Name in their upstream `OFL.txt` notices.

| Family & Weight | Version / Release | Upstream Source | Copyright & RFN Notice | Bytes | WOFF2 SHA-256 |
|---|---|---|---|---:|---|
| `Instrument Serif` Regular (`400`, normal) | `1.000` | [Instrument/instrument-serif](https://github.com/Instrument/instrument-serif) | `Copyright 2022 The Instrument Serif Project Authors (https://github.com/Instrument/instrument-serif)` · No Reserved Font Name | `21,032` | `5eb09b5ac0e28b67c2f041c8ba6d244604ca0c0980d65912ab2d47fed84ddc31` |
| `Inter Tight` Regular (`400`, normal) | `3.004` | [rsms/inter-tight](https://github.com/rsms/inter-tight) | `Copyright 2022 The Inter Project Authors (https://github.com/rsms/inter-tight)` · No Reserved Font Name | `22,016` | `6f32da94d4f26e98cb6ccd97034d306aa38945322c816f54a93c7d15dc0905b8` |
| `Inter Tight` Medium (`500`, normal) | `3.004` | [rsms/inter-tight](https://github.com/rsms/inter-tight) | `Copyright 2022 The Inter Project Authors (https://github.com/rsms/inter-tight)` · No Reserved Font Name | `22,616` | `6c0019f88d5bc179f2c972998ed8c14e779254566da9081c5e29f364a0a0aeb6` |
| `Inter Tight` SemiBold (`600`, normal) | `3.004` | [rsms/inter-tight](https://github.com/rsms/inter-tight) | `Copyright 2022 The Inter Project Authors (https://github.com/rsms/inter-tight)` · No Reserved Font Name | `22,660` | `db1a039d03ed646ef6a899f9ff92bf2f6fe382a49f1b0992066e85caf88b5be9` |
| `IBM Plex Mono` Regular (`400`, normal, unmodified) | `2.005` (`@ibm/plex-mono@2.5.0`) | [IBM/plex (`@ibm/plex-mono@2.5.0`)](https://github.com/IBM/plex/releases/tag/%40ibm%2Fplex-mono%402.5.0) | `Copyright © 2017 IBM Corp. with Reserved Font Name "Plex"` | `49,248` | `ba204497f16b6d334cee9d1e963a831b73e3a56e1d6300a8489d18df7214b350` |
| `IBM Plex Mono` Medium (`500`, normal, unmodified) | `2.005` (`@ibm/plex-mono@2.5.0`) | [IBM/plex (`@ibm/plex-mono@2.5.0`)](https://github.com/IBM/plex/releases/tag/%40ibm%2Fplex-mono%402.5.0) | `Copyright © 2017 IBM Corp. with Reserved Font Name "Plex"` | `50,400` | `33faf307fa6031fb4062276d7320a6d632de890cbb347576fd80cfa01077bc25` |

### Verbatim SIL Open Font License, Version 1.1

```text
Copyright 2022 The Instrument Serif Project Authors (https://github.com/Instrument/instrument-serif)
Copyright 2022 The Inter Project Authors (https://github.com/rsms/inter-tight)
Copyright © 2017 IBM Corp. with Reserved Font Name "Plex"

This Font Software is licensed under the SIL Open Font License, Version 1.1.
This license is copied below, and is also available with a FAQ at:
https://scripts.sil.org/OFL

-----------------------------------------------------------
SIL OPEN FONT LICENSE Version 1.1 - 26 February 2007
-----------------------------------------------------------

PREAMBLE
The goals of the Open Font License (OFL) are to stimulate worldwide
development of collaborative font projects, to support the font creation
efforts of academic and linguistic communities, and to provide a free and
open framework in which fonts may be shared and improved in partnership
with others.

The OFL allows the licensed fonts to be used, studied, modified and
redistributed freely as long as they are not sold by themselves. The
fonts, including any derivative works, can be bundled, embedded, 
redistributed and/or sold with any software provided that any reserved
names are not used by derivative works. The fonts and derivatives,
however, cannot be released under any other type of license. The
requirement for fonts to remain under this license does not apply
to any document created using the fonts or their derivatives.

DEFINITIONS
"Font Software" refers to the set of files released by the Copyright
Holder(s) under this license and clearly marked as such. This may
include source files, build scripts and documentation.

"Reserved Font Name" refers to any names specified as such after the
copyright statement(s).

"Original Version" refers to the collection of Font Software components as
distributed by the Copyright Holder(s).

"Modified Version" refers to any derivative made by adding to, deleting,
or substituting -- in part or in whole -- any of the components of the
Original Version, by changing formats or by porting the Font Software to a
new environment.

"Author" refers to any designer, engineer, programmer, technical
writer or other person who contributed to the Font Software.

PERMISSION & CONDITIONS
Permission is hereby granted, free of charge, to any person obtaining
a copy of the Font Software, to use, study, copy, merge, embed, modify,
redistribute, and sell modified and unmodified copies of the Font
Software, subject to the following conditions:

1) Neither the Font Software nor any of its individual components,
in Original or Modified Versions, may be sold by itself.

2) Original or Modified Versions of the Font Software may be bundled,
redistributed and/or sold with any software, provided that each copy
contains the above copyright notice and this license. These can be
included either as stand-alone text files, human-readable headers or
in the appropriate machine-readable metadata fields within text or
binary files as long as those fields can be easily viewed by the user.

3) No Modified Version of the Font Software may use the Reserved Font
Name(s) unless explicit written permission is granted by the corresponding
Copyright Holder. This restriction only applies to the primary font name as
presented to the users.

4) The name(s) of the Copyright Holder(s) or the Author(s) of the Font
Software shall not be used to promote, endorse or advertise any
Modified Version, except to acknowledge the contribution(s) of the
Copyright Holder(s) and the Author(s) or with their explicit written
permission.

5) The Font Software, modified or unmodified, in part or in whole,
must be distributed entirely under this license, and must not be
distributed under any other license. The requirement for fonts to
remain under this license does not apply to any document created
using the Font Software.

TERMINATION
This license becomes null and void if any of the above conditions are
not met.

DISCLAIMER
THE FONT SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND,
EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO ANY WARRANTIES OF
MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT
OF COPYRIGHT, PATENT, TRADEMARK, OR OTHER RIGHT. IN NO EVENT SHALL THE
COPYRIGHT HOLDER BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY,
INCLUDING ANY GENERAL, SPECIAL, INDIRECT, INCIDENTAL, OR CONSEQUENTIAL
DAMAGES, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING
FROM, OUT OF THE USE OR INABILITY TO USE THE FONT SOFTWARE OR FROM
OTHER DEALINGS IN THE FONT SOFTWARE.
```

## 4. Runtime Dependencies (Installed via Lockfiles, Not Vendored)

Runtime packages pinned in `requirements.lock`, `requirements-server.lock`, and `package-lock.json` are installed from public package registries at build/test time and are not vendored in this repository:

- `pyboy` (`2.7.0`): `LGPL-3.0-only` (dynamically imported unmodified from PyPI)
- `pysdl2` (`0.9.17`): `Zlib` / Public Domain; `pysdl2-dll` (`2.32.10`): `MPL-2.0`
- `fastapi`, `pydantic`, `h11`: `MIT`
- `starlette`, `uvicorn`, `httpx`, `websockets`, `numpy`, `click`, `anyio`: `BSD-3-Clause` / `MIT`
- `pillow` (`12.3.0`): `MIT-CMU`; `certifi`: `MPL-2.0`
- `@agentclientprotocol/sdk` (`1.4.0`) and ACP worker adapter (`1.10.0`, see `package-lock.json`): `Apache-2.0`
