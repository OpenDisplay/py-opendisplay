# Changelog

## [8.16.1](https://github.com/OpenDisplay/py-opendisplay/compare/v8.16.0...v8.16.1) (2026-12-24)


### Bug Fixes

* **firmware:** check for nrf-ota before a USB install resets the display ([b14e4b9](https://github.com/OpenDisplay/py-opendisplay/commit/b14e4b9e867ad9e7e9ade6d68c21feb18814eb54))
* photos on the 7.09" Spectra 6 have a green tint ([caf1ad5](https://github.com/OpenDisplay/py-opendisplay/commit/caf1ad52bc0cfee492f4c6697ed05d94126a2328))
* reboot and sleep no longer hang when the display drops the link first ([9238748](https://github.com/OpenDisplay/py-opendisplay/commit/92387484bde5272c9149d7c81d19e475f7dc75a7))
* report the press of another button that shares the byte ([ff615c0](https://github.com/OpenDisplay/py-opendisplay/commit/ff615c01354d0a8456124cf59bfc5dd33d577c72))
* **sec2:** write the JSON key store on Windows without a directory fsync ([2ad8743](https://github.com/OpenDisplay/py-opendisplay/commit/2ad87439417ffe71397ff0918e588641c917ce9b))
* **sec2:** write the JSON key store on Windows without a directory fsync ([e9b5081](https://github.com/OpenDisplay/py-opendisplay/commit/e9b5081692a6f5b0565a25efcc98411e09f2dc84)), refs [#348](https://github.com/OpenDisplay/py-opendisplay/issues/348)
* **transport:** connect without WinRT's cached GATT services on Windows ([68af32e](https://github.com/OpenDisplay/py-opendisplay/commit/68af32e2a5085edf888eae20ad35a1e832745438))
* **transport:** connect without WinRT's cached GATT services on Windows ([04234a6](https://github.com/OpenDisplay/py-opendisplay/commit/04234a61d891565d5e2c7269863da6e0fd9db841))
* update the bundled panel drive database to release 3.4.0 ([b04806a](https://github.com/OpenDisplay/py-opendisplay/commit/b04806a4a13a2937806db04b0f683841e76fef71))

## [8.16.0](https://github.com/OpenDisplay/py-opendisplay/compare/v8.15.0...v8.16.0) (2026-12-13)


### Features

* claim by button hold, and the 3.5 claim refusals ([f5fdcd5](https://github.com/OpenDisplay/py-opendisplay/commit/f5fdcd5ea5430c46edc8c8431ffc2448729023d5))


### Bug Fixes

* an accept window closed by the third code is not accepted either ([6efcf6b](https://github.com/OpenDisplay/py-opendisplay/commit/6efcf6b49dd6ec250e24ef0fba3cec5d588e859c))

## [8.15.0](https://github.com/OpenDisplay/py-opendisplay/compare/v8.14.1...v8.15.0) (2026-12-10)


### Features

* flash an ESP32 through an ESPHome proxy in blocks it can carry ([20c3863](https://github.com/OpenDisplay/py-opendisplay/commit/20c3863fa7e134eae57af72a15a8af422c34ed66))

## [8.14.1](https://github.com/OpenDisplay/py-opendisplay/compare/v8.14.0...v8.14.1) (2026-12-09)


### Bug Fixes

* drop DTR for the 1200-baud touch, so it works through an ESPHome proxy ([c954f30](https://github.com/OpenDisplay/py-opendisplay/commit/c954f304d50431cb83132bc55877060f8901baad))
* send DFU packets an ESPHome proxy can carry, and report a failed package ([d7564ad](https://github.com/OpenDisplay/py-opendisplay/commit/d7564add3072e64a39b499ff2f531d2e92bf2289))

## [8.14.0](https://github.com/OpenDisplay/py-opendisplay/compare/v8.13.1...v8.14.0) (2026-12-09)


### Features

* install firmware over USB on an nRF52840 through its bootloader ([95ca95a](https://github.com/OpenDisplay/py-opendisplay/commit/95ca95ad1dc66c28713db0f5748740ce5899d1eb))
* show the USB install's progress in the setup run ([c159f80](https://github.com/OpenDisplay/py-opendisplay/commit/c159f80c6e15f698224d7d62ef6e7ded7d90020c))
* the setup run installs 3.0 over USB on a 2.x nRF52840 ([9124276](https://github.com/OpenDisplay/py-opendisplay/commit/9124276f1637234d786e51450fd86b06eb4fd58c))

## [8.13.1](https://github.com/OpenDisplay/py-opendisplay/compare/v8.13.0...v8.13.1) (2026-12-09)


### Bug Fixes

* report a substituted drive mode when its compressed upload is refused for size ([c8b8082](https://github.com/OpenDisplay/py-opendisplay/commit/c8b80825c152131a1fc6ad65c9fcd4a9dd79e463))

## [8.13.0](https://github.com/OpenDisplay/py-opendisplay/compare/v8.12.0...v8.13.0) (2026-12-09)


### Features

* draw Spectra 6 multi-pass modes such as colour24 ([eaeb81a](https://github.com/OpenDisplay/py-opendisplay/commit/eaeb81aa54441bb2ec27b49b6355082813f3fabf))

## [8.12.0](https://github.com/OpenDisplay/py-opendisplay/compare/v8.11.0...v8.12.0) (2026-12-09)


### Features

* encode a drive-mode image apart from sending it ([2cc86fe](https://github.com/OpenDisplay/py-opendisplay/commit/2cc86fe2fc4f5f8d1f92d18d3f9ba53bef1cbc20))


### Bug Fixes

* stop warning about 4-gray on a panel whose drive mode declares it ([7f507d0](https://github.com/OpenDisplay/py-opendisplay/commit/7f507d0bb397ffa3b180e3ab77dc1daeda958d40))

## [8.11.0](https://github.com/OpenDisplay/py-opendisplay/compare/v8.10.2...v8.11.0) (2026-12-08)


### Features

* **device:** let connect() reuse a config kept from an earlier connection ([c103bf2](https://github.com/OpenDisplay/py-opendisplay/commit/c103bf2be4e27cd85579e8b18bba6b1b2b4d9b76))

## [8.10.2](https://github.com/OpenDisplay/py-opendisplay/compare/v8.10.1...v8.10.2) (2026-12-08)


### Bug Fixes

* **firmware:** let a claimed nRF's next link find SMP after the unlock ([73688f2](https://github.com/OpenDisplay/py-opendisplay/commit/73688f247166f00a36aa26cfdf54a08735bab4d6))

## [8.10.1](https://github.com/OpenDisplay/py-opendisplay/compare/v8.10.0...v8.10.1) (2026-12-07)


### Bug Fixes

* read the config again when a chunk is lost on the way ([4202418](https://github.com/OpenDisplay/py-opendisplay/commit/42024184828b4dc269ff684e9ffbe7c2cb652086))

## [8.10.0](https://github.com/OpenDisplay/py-opendisplay/compare/v8.9.2...v8.10.0) (2026-12-07)


### Features

* migrate --dry-run plans the move on a 2.x display ([ff2159c](https://github.com/OpenDisplay/py-opendisplay/commit/ff2159cee5f12a4a114ae2d14e8fb6bc983ac312))
* plan a 2.x display's move to firmware 3 and find its release file ([e5ec02a](https://github.com/OpenDisplay/py-opendisplay/commit/e5ec02aad74f092ae9e8dafe8b4d172b0533bf47))
* ReleaseDownloader takes an async fetcher and can keep nothing on disk ([147c2aa](https://github.com/OpenDisplay/py-opendisplay/commit/147c2aada031c10895a0bf28157af63a9ab039ff))
* update() takes 2.x BG22 displays; add flash_apploader() ([3f3731e](https://github.com/OpenDisplay/py-opendisplay/commit/3f3731e2221b5e642788c80dcec2d31134a9b1f9))


### Bug Fixes

* report an encrypted BG22's move, plan moves for current firmware, clear the cache in the runner ([d8485e9](https://github.com/OpenDisplay/py-opendisplay/commit/d8485e970fca5cd5685b22cd0e0f4b880344fed7))


### Documentation

* connect() in the 2.x security examples, correct the ESP32 version note and the facade's status ([16bfc05](https://github.com/OpenDisplay/py-opendisplay/commit/16bfc058a3cbc39d90cee781f9f62e889528a690))
* design for firmware move and update helpers ([70527dc](https://github.com/OpenDisplay/py-opendisplay/commit/70527dce0ec3b968f7676c78cf225a00460cc92c))
* firmware update pages follow update() on 2.x BG22 and dev.profile.target ([abb27d8](https://github.com/OpenDisplay/py-opendisplay/commit/abb27d80c9460f3409fc75de6eb854ac379fb2a2))
* implementation plan for firmware move and update helpers ([08990d7](https://github.com/OpenDisplay/py-opendisplay/commit/08990d7b7bde3899ab7d3ad7fa3b5bd766f2fe2a))
* split README into docs/ and refresh for the connect() API ([b732981](https://github.com/OpenDisplay/py-opendisplay/commit/b7329818015ae27e8f00b649c49d6d5f522d6544))

## [8.9.2](https://github.com/OpenDisplay/py-opendisplay/compare/v8.9.1...v8.9.2) (2026-12-06)


### Bug Fixes

* **config-json:** read config JSON written before the Toolbox field names ([e93c273](https://github.com/OpenDisplay/py-opendisplay/commit/e93c2732b8928d8251dfa628478918b41c2c3b35))

## [8.9.1](https://github.com/OpenDisplay/py-opendisplay/compare/v8.9.0...v8.9.1) (2026-12-05)


### Bug Fixes

* close the BLE client in disconnect() after a link drop ([acd95a9](https://github.com/OpenDisplay/py-opendisplay/commit/acd95a9179631678684976291b147abed6494575))

## [8.9.0](https://github.com/OpenDisplay/py-opendisplay/compare/v8.8.0...v8.9.0) (2026-12-04)


### Features

* let a migration leave out a preset's experimental modes ([5c84cd8](https://github.com/OpenDisplay/py-opendisplay/commit/5c84cd8ad20ae6da45be7a8099e596a4ca4a1258))


### Bug Fixes

* a reboot whose write the reset cuts off is not an error ([7535786](https://github.com/OpenDisplay/py-opendisplay/commit/753578625e2bc66f4fd68d2c17b7a5c3f1862e34))
* leave out drive modes the device's firmware cannot inflate ([78af984](https://github.com/OpenDisplay/py-opendisplay/commit/78af9842f8556df78604542614708490788f59aa))
* say why a migration rewrites drive data when a panel is named ([62f1d42](https://github.com/OpenDisplay/py-opendisplay/commit/62f1d42b3624359e6add79cebd63e9e0d045a04c))
* update the bundled panel drive database to release 3.3.2 ([4d874d8](https://github.com/OpenDisplay/py-opendisplay/commit/4d874d803c33eeadff9c12a50a3f664c6699c0ea))

## [8.8.0](https://github.com/OpenDisplay/py-opendisplay/compare/v8.7.0...v8.8.0) (2026-12-02)


### Features

* third-party firmware and read-only configs (OpenDisplay standard § 11.7) ([1f7bde4](https://github.com/OpenDisplay/py-opendisplay/commit/1f7bde4bf544d9967c3dcd2d5d34aef96bb5966f)), closes [#284](https://github.com/OpenDisplay/py-opendisplay/issues/284)


### Bug Fixes

* connect and identify displays as the OpenDisplay standard says ([43a9608](https://github.com/OpenDisplay/py-opendisplay/commit/43a960803c61b047d0bae9f01bce532b5531acb1)), closes [#284](https://github.com/OpenDisplay/py-opendisplay/issues/284)
* map BWRY and GRAY4 codes as the OpenDisplay standard says ([d80dad7](https://github.com/OpenDisplay/py-opendisplay/commit/d80dad791072628186eb2f7c0a07030f479f9864)), closes [#284](https://github.com/OpenDisplay/py-opendisplay/issues/284)
* refuse the frame layouts the OpenDisplay standard does not allow ([ccca403](https://github.com/OpenDisplay/py-opendisplay/commit/ccca403d3a797f12971b0e2ffd962d5065b147f5)), closes [#284](https://github.com/OpenDisplay/py-opendisplay/issues/284)
* upload as the OpenDisplay standard says ([83a5a77](https://github.com/OpenDisplay/py-opendisplay/commit/83a5a77fa21a8f1584eda2e501a66467b8fb9dab)), closes [#284](https://github.com/OpenDisplay/py-opendisplay/issues/284)

## [8.7.0](https://github.com/OpenDisplay/py-opendisplay/compare/v8.6.0...v8.7.0) (2026-12-01)


### Features

* deep sleep with a wake cycle (CMD_DEEP_SLEEP extended form, protocol 2.7) ([81da9d9](https://github.com/OpenDisplay/py-opendisplay/commit/81da9d99c8d700668d1be0857ca4f3296b5c6da3))
* **drive:** draw only the changed rectangle in AREA and FAST modes ([b3cb323](https://github.com/OpenDisplay/py-opendisplay/commit/b3cb323cccce01c9654f0ee345af4c43db1e6490))
* **drive:** encode a single-pass mode at its own scheme and palette ([53d62ff](https://github.com/OpenDisplay/py-opendisplay/commit/53d62ffde3b13d7a3feacfa38c86d98e64e74245))
* **drive:** leave a built-in controller's load-state modes out of the mode list ([5fbd059](https://github.com/OpenDisplay/py-opendisplay/commit/5fbd059b50e6a085fcbbe8c6fcedbda53e5e7f1b))
* **drive:** read the display_mode tail (structs 2.9) ([98b71d3](https://github.com/OpenDisplay/py-opendisplay/commit/98b71d368fc1fe131ea40f8851b8498ca6fff020)), closes [#272](https://github.com/OpenDisplay/py-opendisplay/issues/272)
* **drive:** send only changed pixels in hold-code drive modes ([de0207f](https://github.com/OpenDisplay/py-opendisplay/commit/de0207fc66f2b85fcb7734d400bab03799e463fe))
* **drive:** show(region=...) limits a drive-mode write to one area of the panel ([1a41006](https://github.com/OpenDisplay/py-opendisplay/commit/1a41006f98fc4e55a2fe518e696cfcbe7548035b))
* **panels:** bundle the Firmware_Unified 3.3.0 drive presets ([b5a056d](https://github.com/OpenDisplay/py-opendisplay/commit/b5a056da122cca938e7d6722aa0fba5d6ef71c25))


### Bug Fixes

* **drive:** use a mode palette that carries the paper white tail (structs 2.13) ([03a4904](https://github.com/OpenDisplay/py-opendisplay/commit/03a4904b3e4a060049285717a37fd8e5fad7ffb9))
* **panels:** a built-in controller keeps its own drive modes ([773fc68](https://github.com/OpenDisplay/py-opendisplay/commit/773fc68a663b4d0385223748bf756ec870c6320a))
* read 0xB0 calibration Lab as D50 media-relative, without renormalising ([6430f89](https://github.com/OpenDisplay/py-opendisplay/commit/6430f897feede66a374f270b38deeda248b94846))


### Documentation

* E1003 rectangle modes are gc16 and du; a2 draws nothing on its panel ([6727617](https://github.com/OpenDisplay/py-opendisplay/commit/67276174369bf15bd720c04493bd152c4fd4065c))

## [8.6.0](https://github.com/OpenDisplay/py-opendisplay/compare/v8.5.1...v8.6.0) (2026-11-29)


### Features

* **drive:** read compressed display_mode sequences (structs 2.8) ([d8d68ad](https://github.com/OpenDisplay/py-opendisplay/commit/d8d68adf29aa2c4eafd5fbbd3c807a785f868d89)), closes [#267](https://github.com/OpenDisplay/py-opendisplay/issues/267)


### Bug Fixes

* **presets:** let the drive presets sync skip other preset types ([d9b9b53](https://github.com/OpenDisplay/py-opendisplay/commit/d9b9b534b9d45c17758ebf7406373854dcfd9da5))
* **presets:** read only drive-presets entries of a release manifest ([430d1a7](https://github.com/OpenDisplay/py-opendisplay/commit/430d1a71dc1433313725caecd8a70125a4987164))

## [8.5.1](https://github.com/OpenDisplay/py-opendisplay/compare/v8.5.0...v8.5.1) (2026-11-29)


### Bug Fixes

* **config:** let a config packet's reserved bytes default to zero ([5a5e829](https://github.com/OpenDisplay/py-opendisplay/commit/5a5e829fca4f1989162997b5df89cca31b070984))

## [8.5.0](https://github.com/OpenDisplay/py-opendisplay/compare/v8.4.0...v8.5.0) (2026-11-29)


### Features

* **config:** write colour scheme 8 in the form the firmware takes ([41d1b15](https://github.com/OpenDisplay/py-opendisplay/commit/41d1b152f844dc2fe3107affe4ff753fd9e632ee))
* **firmware:** store the config in the new firmware's form after an update ([7bc7974](https://github.com/OpenDisplay/py-opendisplay/commit/7bc797483616e40ddbd68a0b0ba0d8ca8003a65a))
* **layout:** DisplayConfig frame layout (protocol structs 2.5) ([36667d0](https://github.com/OpenDisplay/py-opendisplay/commit/36667d019fbc8640ad0d75f285b58038c8c48bc7))
* **sensors:** decode AHT20 readings; test the Channel Sounding flag ([1fbd9d2](https://github.com/OpenDisplay/py-opendisplay/commit/1fbd9d2e65483dd427367ddf80a540c2e35a20e8))


### Bug Fixes

* accept any epaper-dithering 7.x from 7.0.1 ([92e9bc8](https://github.com/OpenDisplay/py-opendisplay/commit/92e9bc81c6ca59b2e9b774924e4a804ce4ad5d29))
* **config:** change a display's drive modes with its colour scheme ([7bd73e0](https://github.com/OpenDisplay/py-opendisplay/commit/7bd73e06fdce12a2f07d062bffb617d9afd825ae))

## [8.4.0](https://github.com/OpenDisplay/py-opendisplay/compare/v8.3.1...v8.4.0) (2026-11-26)


### Features

* name an unsealed refusal discarded inside a SEC2 session in the timeout ([aba0bd1](https://github.com/OpenDisplay/py-opendisplay/commit/aba0bd1680efb60a04851e447a794cc4f4ff3828))
* name the drive write ETAG_MISMATCH refusal (protocol 2.5) ([baf1c92](https://github.com/OpenDisplay/py-opendisplay/commit/baf1c92053bb58dfdaa9f7b892b57a91c77e409f))
* name the remaining DeviceFlags bits, including the active-low power pin ([2b937f0](https://github.com/OpenDisplay/py-opendisplay/commit/2b937f069ab805c212c22b56408403d0efb06655))
* read the release board from READ_IDENT and update from the release by it ([9996671](https://github.com/OpenDisplay/py-opendisplay/commit/9996671f7086313fff2b5349352184e63ef4a44e))
* resume a stalled SMP upload on a new link instead of starting over ([0c26734](https://github.com/OpenDisplay/py-opendisplay/commit/0c2673466543a909e7f021975952b4c9d87bf059))
* show the no-reset-pattern flag and warn before it leaves a claimed display unrecoverable ([b8bcc9e](https://github.com/OpenDisplay/py-opendisplay/commit/b8bcc9edea1727e5c753aba31e3d89a1eb21ad43))
* take the panel drive data from the firmware release ([bef56b9](https://github.com/OpenDisplay/py-opendisplay/commit/bef56b993ce103ade8a4b91963c01ccf611e5223))


### Bug Fixes

* accept the 0xAE and 0xB1 tails after the drive sequence ([4530d17](https://github.com/OpenDisplay/py-opendisplay/commit/4530d17864f4cf6d1a642102c40f873fb84799da))
* check the setup screen instead of drawing while the device is in claim mode ([354f8f8](https://github.com/OpenDisplay/py-opendisplay/commit/354f8f8bba0d2df3d8b138ba59e02ad80db82b07))
* draw the setup test pattern from the scheme's palette ([b236da7](https://github.com/OpenDisplay/py-opendisplay/commit/b236da703de4572f6e91c0ea8fc987870a6aa532))
* drop a config chunk delivered twice instead of splicing it into the config ([8a404df](https://github.com/OpenDisplay/py-opendisplay/commit/8a404dfab3097bdddb22aaa0e5d234cfb47e4324))
* share stray-frame skip so facade stays under line limit ([7aab276](https://github.com/OpenDisplay/py-opendisplay/commit/7aab2769c596f339c70411aa02ea49c183f1a2e7))
* skip stray frames in read_firmware_version ([befcb46](https://github.com/OpenDisplay/py-opendisplay/commit/befcb463cf4faaf3e19ddede7ecf9e5f617365d0))
* update the bundled panel drive database to release 3.1.1, with a sync script ([3df9941](https://github.com/OpenDisplay/py-opendisplay/commit/3df99416fb4cca2aaa661f2e2de898894411d939))


### Documentation

* say how a firmware update goes on after a stalled transfer ([#262](https://github.com/OpenDisplay/py-opendisplay/issues/262)) ([7c0e761](https://github.com/OpenDisplay/py-opendisplay/commit/7c0e76170779c84857675dc122eb0270fb7898b8))

## [8.3.1](https://github.com/OpenDisplay/py-opendisplay/compare/v8.3.0...v8.3.1) (2026-11-22)


### Bug Fixes

* connect() runs no 2.x handshake over LAN ([cfbd913](https://github.com/OpenDisplay/py-opendisplay/commit/cfbd9131038c43779ad6b2824f5a7b2ffed4086b))

## [8.3.0](https://github.com/OpenDisplay/py-opendisplay/compare/v8.2.0...v8.3.0) (2026-11-22)


### Features

* export Sec2KeyRequiredError and DeviceLockedError from opendisplay ([13e6698](https://github.com/OpenDisplay/py-opendisplay/commit/13e669871d9302b608e9413fd45d67a8bbdde681))


### Bug Fixes

* **config-json:** use the Toolbox field names and keep touch/flash pins ([2c6cd28](https://github.com/OpenDisplay/py-opendisplay/commit/2c6cd28a4d2fee729419819a346a913d365ab27a))
* connect() to a 2.x BG22 with encryption on and to 3.0 builds without SEC2 ([ad36f37](https://github.com/OpenDisplay/py-opendisplay/commit/ad36f377a2665b56f1cf91265368fe25244d110c))
* warn about the BWR/BWY plane and width bugs only on firmware before 2.10 ([38582bd](https://github.com/OpenDisplay/py-opendisplay/commit/38582bde31c63a9143895f68be6def6288c02452))

## [8.2.0](https://github.com/OpenDisplay/py-opendisplay/compare/v8.1.1...v8.2.0) (2026-11-21)


### Features

* add opendisplay.connect() returning a Device with a profile and a config view ([14d642b](https://github.com/OpenDisplay/py-opendisplay/commit/14d642bc5acb41e38a22c2653d1c303f46f292f5))
* an in-process record of displays that are redrawing ([dfe4929](https://github.com/OpenDisplay/py-opendisplay/commit/dfe492997ec33d1476e27c33aafe3c54dddafeec))
* an SMP client for firmware 3.0 updates, connected through the library's own BLE path ([f306419](https://github.com/OpenDisplay/py-opendisplay/commit/f306419ee791edf8c75feeb1d16ff8d088302792))
* BWRY uploads use the code map the device's config declares ([13bfc2a](https://github.com/OpenDisplay/py-opendisplay/commit/13bfc2a986b197cb4186621beb02a17ff7038959))
* claim a firmware 3.0 device, with keys staged before CONFIRM in the caller's key store ([9a66b41](https://github.com/OpenDisplay/py-opendisplay/commit/9a66b41bad21b1f133db456815247a52878826f7))
* classify a device and plan its setup steps (opendisplay.setup) ([2e502c8](https://github.com/OpenDisplay/py-opendisplay/commit/2e502c8c63f0b452f8ce1b3ac7256d888f682fef))
* **cli:** add backup-config and migrate ([6d80cc8](https://github.com/OpenDisplay/py-opendisplay/commit/6d80cc84b79259569236297e9db34a2c3a3c4ba7))
* **cli:** add claim, unclaim and rotate-key ([7c7ab49](https://github.com/OpenDisplay/py-opendisplay/commit/7c7ab492067b7a91cadb1fd5e897d0005bc9930b))
* **cli:** add key export and key import; warn that a rotation leaves other clients on the old key ([2c6fc45](https://github.com/OpenDisplay/py-opendisplay/commit/2c6fc45e80e120660e15469b1acf668583680513))
* **cli:** allow for a redraw by default, with --no-wait to fail fast ([893f5af](https://github.com/OpenDisplay/py-opendisplay/commit/893f5af6530adb4e10e2605d6559404d5af4cb0e))
* commands that make the panel redraw note it, and the read-back waits instead of retrying ([defcd58](https://github.com/OpenDisplay/py-opendisplay/commit/defcd58324802ca0a1dc15243f1486449db4b08c))
* connect reads a stored config without a display leniently and keeps its other packets ([ce03495](https://github.com/OpenDisplay/py-opendisplay/commit/ce03495915c4a687e61f6a545d349e63fe92c29c))
* connect waits for a display that is redrawing ([c0eb797](https://github.com/OpenDisplay/py-opendisplay/commit/c0eb797d8a4e9d07d08189d273e0412bcd92b879))
* connect() reads SEC_STATUS first and opens a SEC2 session; Device.security claims, rotates and unclaims ([e396810](https://github.com/OpenDisplay/py-opendisplay/commit/e3968103666c78839e9bbe82bdc0eecea1f9a12c))
* describe a device with one profile built from firmware, config and identity ([161f4cc](https://github.com/OpenDisplay/py-opendisplay/commit/161f4cc068724bb3d6fd7cdaa04ff9fcb5334cda))
* dev.config.clear() (CONFIG_CLEAR 0x0045) and `opendisplay raw` ([b08afac](https://github.com/OpenDisplay/py-opendisplay/commit/b08afac0de6bc8e192b3a0d8aaaf76423b0f628b))
* encode an image for a multi-pass drive mode ([43db60c](https://github.com/OpenDisplay/py-opendisplay/commit/43db60cd9f005648522c636fc7edf4e57a5ccf19))
* fetch release files from GitHub, checked against the manifest and cached ([23efb8b](https://github.com/OpenDisplay/py-opendisplay/commit/23efb8be55c787a83b50bf21daed80508eabb516))
* migrate writes a backup's secrets inside the SEC2 session of a claimed device ([539290b](https://github.com/OpenDisplay/py-opendisplay/commit/539290ba4b2b1239a0deaac52820553baf385375))
* opendisplay setup, upgrade and update ([9ddd24f](https://github.com/OpenDisplay/py-opendisplay/commit/9ddd24fdd0e227035eba110c6e54d97cf64cd9f6))
* parse a Firmware_Unified release manifest ([ea56fb4](https://github.com/OpenDisplay/py-opendisplay/commit/ea56fb405d1752e298f32e62fc80dada8e6d378e))
* parse the first move from 2.x over Bluetooth in the release manifest ([5d4ca4f](https://github.com/OpenDisplay/py-opendisplay/commit/5d4ca4f0b67907eef7be53ce95d5f2e62331542f))
* plan and apply the migration of a config to firmware 3.0 drive data ([d458550](https://github.com/OpenDisplay/py-opendisplay/commit/d458550ae069f3b4e7a507ed5e88d906a256dae4))
* raise typed errors for needs-migration, panel-busy and config-write-busy refusals ([ecee1a9](https://github.com/OpenDisplay/py-opendisplay/commit/ecee1a969f63f12973e81da495dbce6da72f9334))
* raise typed errors when firmware 3.0 refuses a config for its secrets or key ([ea40a1f](https://github.com/OpenDisplay/py-opendisplay/commit/ea40a1f7cba050a1d228b1a84bc04ec032d24454))
* read claim and session state from advertisements and ignore slots of unconfigured devices ([4e12ead](https://github.com/OpenDisplay/py-opendisplay/commit/4e12ead3cc80d469bab466c724fe14be08b86f80))
* read device identity (READ_IDENT 0x0046) with the 3.0 tail ([02f4b9d](https://github.com/OpenDisplay/py-opendisplay/commit/02f4b9df80f78798adb871f583ab960790243bab))
* retry a busy SEC2 handshake after the panel's pass, within the rate limit ([3c8c4bb](https://github.com/OpenDisplay/py-opendisplay/commit/3c8c4bb4faca63d1327524177b7ffa70064d8223))
* rotate and unclaim a device key over the SEC2 session ([00b9b97](https://github.com/OpenDisplay/py-opendisplay/commit/00b9b97150d5dbd9068262c9005b4c2a8e044ab5))
* run the setup flow step by step, pausing on requests (SetupRun) ([db23095](https://github.com/OpenDisplay/py-opendisplay/commit/db230954a04c5c6e5ef601b59d2ec6b9fa00b6c4))
* SEC2 key derivation, commitment, confirmation code and transcripts ([888519b](https://github.com/OpenDisplay/py-opendisplay/commit/888519bf85f5ac8095086bb4df3d52cde9d4048a))
* SEC2 primitives (CMAC, CCM with a 12-byte tag, P-256 ECDH with point validation) ([016f5a4](https://github.com/OpenDisplay/py-opendisplay/commit/016f5a4cab022ee4a7410017102cd5d1a11e22ef))
* SEC2 wire layer and the security state in opendisplay info ([df03de3](https://github.com/OpenDisplay/py-opendisplay/commit/df03de37d6b0b9d3aee5f3832d7d2fd889c12dae))
* step over the FindMy packet, expose action-table and controller packets, fix calibration signedness ([e25383b](https://github.com/OpenDisplay/py-opendisplay/commit/e25383b232ad595d573a775467438e9be8ac77de))
* the library's own SMP client, replacing smpclient and the smp extra ([b0ea6aa](https://github.com/OpenDisplay/py-opendisplay/commit/b0ea6aa6509e2c7c3077326e0c2c497c9dc0ada4))
* the SEC2 sealed session and its HELLO/FINISH handshake ([7ab4320](https://github.com/OpenDisplay/py-opendisplay/commit/7ab4320989723c7838fb4ee17fb38b7e2a0d580f))
* update a firmware 3.x device over Bluetooth with dev.firmware.update() ([7c54d51](https://github.com/OpenDisplay/py-opendisplay/commit/7c54d5170512c3546d4b0368932a797ac3f7743a))
* upload in a named drive mode through CMD_DRIVE_WRITE_START ([9274d27](https://github.com/OpenDisplay/py-opendisplay/commit/9274d27d740f92e35c3760cb20ac77cc8b6aab70))
* vendor the panel drive database and query it ([62a4e52](https://github.com/OpenDisplay/py-opendisplay/commit/62a4e522bf454be80e40470372624421c839274f))
* wait for a reply while the display is redrawing ([3158dd4](https://github.com/OpenDisplay/py-opendisplay/commit/3158dd4e7586298d13bfbf5f2288840abf4b2a98))


### Bug Fixes

* a cancelled LAN read no longer leaves a header read behind ([dbcd866](https://github.com/OpenDisplay/py-opendisplay/commit/dbcd8665f727c8dc3e8659495cce49d97e846d4e))
* **cli:** every command opens a SEC2 session on a claimed display, with the key store ([e76396c](https://github.com/OpenDisplay/py-opendisplay/commit/e76396c486a5fccff447b293b264797f7ea25d66))
* **cli:** setup, upgrade, update and raw take --key-store from the shared device options ([38ead90](https://github.com/OpenDisplay/py-opendisplay/commit/38ead90c523e55f5fb4afc1b867141cb5980c617))
* connect survives a malformed identity reply; pin how a 2.x key fails on firmware 3.0 ([27c4301](https://github.com/OpenDisplay/py-opendisplay/commit/27c4301ecbb8a9c56911bc00e7e48aa1c0cb15d0))
* encode drive-mode uploads off the event loop and give show() explicit options ([3deb8a8](https://github.com/OpenDisplay/py-opendisplay/commit/3deb8a80af924c6291958fc922528da73c28cda7))
* find the SMP service behind a proxy that cached the 2.x service table ([b292fa8](https://github.com/OpenDisplay/py-opendisplay/commit/b292fa86ff064d78ec1ff31e3db5b1e607c5b85a))
* info survives a broken identity reply; the identity error says when the device was merely silent ([1a01a53](https://github.com/OpenDisplay/py-opendisplay/commit/1a01a53ff3b0691f25b19d3c0b49e631a3f332dc))
* keep every FindMy packet, guard each carried packet kind on write-config, calibration L* is signed ([d0f739b](https://github.com/OpenDisplay/py-opendisplay/commit/d0f739b37161f2d595827e73390dc6f2be6a0ed4))
* mark an uploaded image by the hash the device reports, not the file's ([4ed573c](https://github.com/OpenDisplay/py-opendisplay/commit/4ed573c02f8c4aeea3df0b18f8ebb969c88e87dc))
* migrate restores a backup that needs no migration and writes 0x27 as an unclaimed device stores it ([0fbd4b7](https://github.com/OpenDisplay/py-opendisplay/commit/0fbd4b7abb34d955801795ce1d6400d09c5f5834))
* migrate verifies a config whose security packet the device rewrote on store ([f64174e](https://github.com/OpenDisplay/py-opendisplay/commit/f64174e79eb74d8e7d737a68edef38a48e62f00e))
* probes whose silence means unsupported keep their normal timeout under a redraw note ([84cbb1d](https://github.com/OpenDisplay/py-opendisplay/commit/84cbb1d9d5f41c68d84958b05e0776cdff8f81d7))
* refuse a drive mode whose scheme the encoder cannot produce ([ac0fa87](https://github.com/OpenDisplay/py-opendisplay/commit/ac0fa875a4e29bc0dcf00602753a208fbe03301a))
* report the running image only when the device refuses to mark it ([801c192](https://github.com/OpenDisplay/py-opendisplay/commit/801c1925161326736d99bdcb35922ab84174cdc6))
* say so when the running nRF image is sent again, and take the version from READ_IDENT when the image says 0.0.0 ([90e4e85](https://github.com/OpenDisplay/py-opendisplay/commit/90e4e85509213d62fa1de7add438f2d3a664bf57))
* say when a key passed for an unclaimed 3.0 display is unused, and why LAN stays plaintext ([fa0febc](https://github.com/OpenDisplay/py-opendisplay/commit/fa0febca7f0c71a6e9dfe7ed07c150a7708e0568))
* **setup:** check the panel after the run wrote the config, and print each step ([7f8f8c2](https://github.com/OpenDisplay/py-opendisplay/commit/7f8f8c20aa0eb1e0f24477e4bd24e76ba078d4fd))
* start a stalled SMP upload over in shorter bursts ([7ab0328](https://github.com/OpenDisplay/py-opendisplay/commit/7ab03281df33906731717ac13bbd242ef4e62e1c))
* the profile models native-controller partial support and takes code_map from display 0 ([4758834](https://github.com/OpenDisplay/py-opendisplay/commit/47588344a1198fec5685cfec0d0d00d7f28c00b9))
* the profile takes partial support on 3.0 from the partial mode and keeps each mode's scheme ([4f9cc5a](https://github.com/OpenDisplay/py-opendisplay/commit/4f9cc5a2ae56bfe2ecab1759ecfacf46651d7389))
* trackers start over after an unconfigured advertisement instead of comparing across it ([cbf3925](https://github.com/OpenDisplay/py-opendisplay/commit/cbf39253db279bed58980d87ca0f14d4c54dde32))
* unlock a claimed device again after the reboot, and report SMP failures before it ([9ebf7c5](https://github.com/OpenDisplay/py-opendisplay/commit/9ebf7c5b8396fcd16f76af9484af4e1799bd70a7))
* wait for a panel that is still redrawing before reading the config back ([d5d3f0e](https://github.com/OpenDisplay/py-opendisplay/commit/d5d3f0e12e3020ba926438a0ae9c00b3a5cc11d9))


### Documentation

* a 2.x key on 3.0 is signalled by auth status 0x05, not by needs-migration ([73d19e5](https://github.com/OpenDisplay/py-opendisplay/commit/73d19e5f7e43c333c525caf77bf65426beb1d6cd))
* add the firmware 3.0 design, plans and executor rules ([73b7b25](https://github.com/OpenDisplay/py-opendisplay/commit/73b7b25fb742d28e1bebdd66e7d0553638eaaac5))
* approve the piece 3b design and write its task steps ([55976cd](https://github.com/OpenDisplay/py-opendisplay/commit/55976cd3496b3c62770424166b3d0186a7cb003f))
* correct the key-adoption claim and record the piece 3a decisions ([f84cf54](https://github.com/OpenDisplay/py-opendisplay/commit/f84cf542dd76ebde195deb9c91d53299a7abccc9))
* describe how the library and CLI wait for a redrawing display ([85ee996](https://github.com/OpenDisplay/py-opendisplay/commit/85ee996c0aea6595d27c5a76b82a55349fcd146c))
* describe the device package in the agent notes ([5439f17](https://github.com/OpenDisplay/py-opendisplay/commit/5439f172893d951ce281cd7496541fd461452921))
* design for waiting out a panel redraw ([1192af5](https://github.com/OpenDisplay/py-opendisplay/commit/1192af58cfd80700848b92f9cc1fab276dd63bc7))
* document firmware 3.0 migration, drive modes and device keys in the README ([e8c0dae](https://github.com/OpenDisplay/py-opendisplay/commit/e8c0dae4b1100b1707f30a191c14317100631dad))
* piece 2b reads the identity on connect only for firmware 3.0 and up ([aee2cd8](https://github.com/OpenDisplay/py-opendisplay/commit/aee2cd8cf95482fb377284ced93096bba55724bc))
* plan for waiting out a panel redraw ([7bac932](https://github.com/OpenDisplay/py-opendisplay/commit/7bac932eec1538779d68b76b90662de36d5113ba))
* record piece 2b firmware findings and progress ([e25c524](https://github.com/OpenDisplay/py-opendisplay/commit/e25c524e3b1dda94f523b9fe0845135df2eb6be6))
* record piece 3a proven on the E1002 ([537a0f3](https://github.com/OpenDisplay/py-opendisplay/commit/537a0f35815a965a014b4cae26966d2496380224))
* record piece 3b proven on glass and the stale 0x0085 targets line ([afbdb0f](https://github.com/OpenDisplay/py-opendisplay/commit/afbdb0fc44424324d2439b4bb2eb663428c61e1c))
* record the piece 2b review findings for pieces 3a, 4 and 6 ([a12c306](https://github.com/OpenDisplay/py-opendisplay/commit/a12c306d24e4a7a38be1e69ef8d32d3403b91869))
* record the piece 3b review outcome ([e23317c](https://github.com/OpenDisplay/py-opendisplay/commit/e23317c7a96f53cc4686bf26cef58147607c58a0))
* record the piece 4 decisions and the items earlier pieces left for it ([0e5f174](https://github.com/OpenDisplay/py-opendisplay/commit/0e5f1749499debc2c42c80363a5caef75008f3fc))
* record which commands make the firmware redraw ([293768a](https://github.com/OpenDisplay/py-opendisplay/commit/293768a0a9bb0eb7da5602b64b0c739b17d17b52))

## [8.1.1](https://github.com/OpenDisplay/py-opendisplay/compare/v8.1.0...v8.1.1) (2026-11-14)


### Bug Fixes

* **cli:** refuse a write-config that would delete unrecognised config packets ([b7c7467](https://github.com/OpenDisplay/py-opendisplay/commit/b7c7467cd3f39ad0bd096c731e1f7df01466e4bf))
* don't take a repeated auth challenge frame for the step-2 response ([861e4f3](https://github.com/OpenDisplay/py-opendisplay/commit/861e4f37d939e9c2608eacf4ad47118966650b36)), closes [#141](https://github.com/OpenDisplay/py-opendisplay/issues/141)
* fall back to a full upload when no aligned partial rectangle fits the panel ([d5b6334](https://github.com/OpenDisplay/py-opendisplay/commit/d5b633460eda33a1b485c27644e2d6233b2146f0)), closes [#169](https://github.com/OpenDisplay/py-opendisplay/issues/169)
* keep unrecognised config packets across a JSON export and import ([8fa71cf](https://github.com/OpenDisplay/py-opendisplay/commit/8fa71cfe2f537c0c08ed97aa4e9d998d9b0b766d))
* never attempt PIPE_WRITE on a LAN transport for partial updates ([d63cc4f](https://github.com/OpenDisplay/py-opendisplay/commit/d63cc4fa941c74551fcafe3a9b8f0d17618ac53d))
* recover from timeouts and link drops on the TCP transport too ([a7ccb02](https://github.com/OpenDisplay/py-opendisplay/commit/a7ccb020a00b7b41b465f81622e176a7a07f66ad))
* refresh in the requested mode when a full upload is made with a partial state ([00b634d](https://github.com/OpenDisplay/py-opendisplay/commit/00b634d750d9ce6f80b19f735c34fa8fb606cebb))
* report the released version as __version__ ([6b22cfc](https://github.com/OpenDisplay/py-opendisplay/commit/6b22cfc97ffb7bf9bfe56349aabafd33e9bdd509))
* resolve transparency to white and convert colour profiles to sRGB ([26a803a](https://github.com/OpenDisplay/py-opendisplay/commit/26a803ab0aa6ec5d65908b9bbd0569bb161e1578))
* return False from clear_gatt_cache when the backend fails to clear ([e0e1736](https://github.com/OpenDisplay/py-opendisplay/commit/e0e1736ee730edc145870f50329ca3492d4ecc3a))


### Documentation

* cite the right protocol rule for no PIPE_WRITE on LAN ([9dcd3c5](https://github.com/OpenDisplay/py-opendisplay/commit/9dcd3c5f335649c42fc6b7dfd1aecc18bd1acc48))

## [8.1.0](https://github.com/OpenDisplay/py-opendisplay/compare/v8.0.1...v8.1.0) (2026-11-11)


### Features

* add preview_image for showing a prepared frame as the panel shows it ([728a1c0](https://github.com/OpenDisplay/py-opendisplay/commit/728a1c0eb79c5ca91e3950cca6887c086433beff))

## [8.0.1](https://github.com/OpenDisplay/py-opendisplay/compare/v8.0.0...v8.0.1) (2026-11-11)


### Bug Fixes

* restore ColorScheme.accent_color ([9b76353](https://github.com/OpenDisplay/py-opendisplay/commit/9b763533f0005fb2ae1473d5f87b1100ad4099b9))

## [8.0.0](https://github.com/OpenDisplay/py-opendisplay/compare/v7.18.1...v8.0.0) (2026-11-11)


### ⚠ BREAKING CHANGES

* requires epaper-dithering 7. tone and gamut take 0.0–1.0 numbers only ("auto"/"off" removed). Panels 39 and 33 use idealised palettes until measured; panel 35 uses the v2 Spectra 6 measurement; DitherMode is a string enum.
* ColorScheme is an IntEnum owned by py-opendisplay; GRAYSCALE_8, .palette and .accent_color are gone.

### Features

* define ColorScheme in py-opendisplay instead of re-exporting epaper-dithering's ([f91f5d8](https://github.com/OpenDisplay/py-opendisplay/commit/f91f5d8a38662e553745a6a28486c0e049f5635c))
* move to epaper-dithering 7 with py-opendisplay's own palette table ([1ecd02d](https://github.com/OpenDisplay/py-opendisplay/commit/1ecd02d6dc80505203cfe993326bb25993957201))


### Documentation

* add epaper-dithering 7 migration design and plan ([5ef3ec7](https://github.com/OpenDisplay/py-opendisplay/commit/5ef3ec7323a80171061bce0206fd02752d97460d))
* describe py-opendisplay's palette table ([acb5cf9](https://github.com/OpenDisplay/py-opendisplay/commit/acb5cf9ad04da4922b7f72a6c16457387c5f7612))
* explain how to add a measured palette ([edf0c57](https://github.com/OpenDisplay/py-opendisplay/commit/edf0c57ac647e4c9f4431c71f1ff8d8b099b4ebd))
* note epaper-dithering 7's output change on measured-palette panels ([4e5b237](https://github.com/OpenDisplay/py-opendisplay/commit/4e5b237ebb89b3bbfceaec2c127a63d33b51c4b4))
* note what Step 2 has to change for firmware palettes ([ca29742](https://github.com/OpenDisplay/py-opendisplay/commit/ca297421f75a0502d88ac44856250e4c4535ac5b))
* record the BWRY panel-code band test for Step 2 ([925b82c](https://github.com/OpenDisplay/py-opendisplay/commit/925b82ce54f412bedcd6f137cc2f87e35543c2d5))

## [7.18.1](https://github.com/OpenDisplay/py-opendisplay/compare/v7.18.0...v7.18.1) (2026-10-07)


### Bug Fixes

* **deps:** bump epaper-dithering to 6.1.1 for pyo3 security fix ([3098374](https://github.com/OpenDisplay/py-opendisplay/commit/3098374ddba610047fcce8204e932e121fa774cd))

## [7.18.0](https://github.com/OpenDisplay/py-opendisplay/compare/v7.17.1...v7.18.0) (2026-10-07)


### Features

* add DBS refinement option to image preparation and upload ([0eab04d](https://github.com/OpenDisplay/py-opendisplay/commit/0eab04db3dfed79956995feefd01698fdceeafdc))


### Bug Fixes

* **config:** keep packets the parser does not recognise on write-back ([5be7c9d](https://github.com/OpenDisplay/py-opendisplay/commit/5be7c9d5db2bdca256d1718b16cf67114706bbca))
* prepare images off the event loop in upload_image ([83a16db](https://github.com/OpenDisplay/py-opendisplay/commit/83a16db9327698d100bcc8fe9db00f8a87f42b04))

## [7.17.1](https://github.com/OpenDisplay/py-opendisplay/compare/v7.17.0...v7.17.1) (2026-09-30)


### Bug Fixes

* don't swap yellow/red on BWRY panel 0x001E ([23c1bf3](https://github.com/OpenDisplay/py-opendisplay/commit/23c1bf3bafbcdbc8806379b685d1412c6d94dab0)), closes [#161](https://github.com/OpenDisplay/py-opendisplay/issues/161)

## [7.17.0](https://github.com/OpenDisplay/py-opendisplay/compare/v7.16.0...v7.17.0) (2026-09-25)


### Features

* add parse_landing_url() to decode device QR deep links ([cf95ba6](https://github.com/OpenDisplay/py-opendisplay/commit/cf95ba6bc5791f3600b06df24b8444f008f1736a))


### Bug Fixes

* Fix deep_sleep() opcode after the protocol 2.1 split (0x0052 -&gt; 0x0053) ([b866896](https://github.com/OpenDisplay/py-opendisplay/commit/b8668962de03c5cec14f2cdb295b773e5a9fc519))


### Documentation

* an all-zero QR key slot means encryption off or key hidden ([a6a5480](https://github.com/OpenDisplay/py-opendisplay/commit/a6a5480b7a6718c5bef9314936ff671903dafb3c))
* bring AGENTS.md in line with the WiFi transport and current CLI ([4fa6a6e](https://github.com/OpenDisplay/py-opendisplay/commit/4fa6a6eeec519e87c4606dda5e0005b7a979decd))

## [7.16.0](https://github.com/OpenDisplay/py-opendisplay/compare/v7.15.0...v7.16.0) (2026-08-14)


### Features

* map 13.3" Spectra 6 split panel to the v2 measured palette ([85eeee2](https://github.com/OpenDisplay/py-opendisplay/commit/85eeee28500938474a8f293245641e0167f4d3c2))


### Bug Fixes

* **device:** ignore frames from other commands during a config read ([1e26804](https://github.com/OpenDisplay/py-opendisplay/commit/1e268044ae7802071fc70179340e4ed8094b7843))
* **transport:** flush the notification queue on every BLE disconnect ([0f39f42](https://github.com/OpenDisplay/py-opendisplay/commit/0f39f42756d51af6ff6ad9f6ca0d3e3e34a339f3))

## [7.15.0](https://github.com/OpenDisplay/py-opendisplay/compare/v7.14.2...v7.15.0) (2026-08-03)


### Features

* **sensors:** expose SHT40 temperature and humidity readings ([1656a2a](https://github.com/OpenDisplay/py-opendisplay/commit/1656a2aa67540a383ffe3db717eb365af405f776))


### Bug Fixes

* **advertisement:** stop tracking dynamic bytes that are not buttons ([54b04b7](https://github.com/OpenDisplay/py-opendisplay/commit/54b04b76534ace31963865f23e436ebf1adcb771))

## [7.14.2](https://github.com/OpenDisplay/py-opendisplay/compare/v7.14.1...v7.14.2) (2026-07-30)


### Bug Fixes

* **cli:** report all config packets in info via a table-driven renderer ([3d723a2](https://github.com/OpenDisplay/py-opendisplay/commit/3d723a20997012acbb936de1d2106b7bc79586a6))
* **cli:** report all config packets in info via a table-driven renderer ([3fd74e2](https://github.com/OpenDisplay/py-opendisplay/commit/3fd74e23479379de0330f5519658fd667b2b608f))
* **discovery:** bind zeroconf handler by the keyword names it dispatches with ([d5a7ed6](https://github.com/OpenDisplay/py-opendisplay/commit/d5a7ed63393556a133f0a7ee32d97c08342c4daf))

## [7.14.1](https://github.com/OpenDisplay/py-opendisplay/compare/v7.14.0...v7.14.1) (2026-07-27)


### Bug Fixes

* Fix ADC ladder BinaryInputs wire layout ([d04c32c](https://github.com/OpenDisplay/py-opendisplay/commit/d04c32c5c128d87336cca1555e0b336856f54b92))
* parse the trailing patch byte in the firmware version response ([dde29df](https://github.com/OpenDisplay/py-opendisplay/commit/dde29df558158cc69183b2e471e938fcfad75fc5))
* parse the trailing patch byte in the firmware version response ([fe6cecb](https://github.com/OpenDisplay/py-opendisplay/commit/fe6cecb049a6d34e40359acbf3f5da30183b7217))
* show the patch component in the CLI tree and device log ([31998c3](https://github.com/OpenDisplay/py-opendisplay/commit/31998c3764516e262330a3b12c357907bc65f890))
* show the patch component in the CLI tree and device log ([08bff11](https://github.com/OpenDisplay/py-opendisplay/commit/08bff11a05366d41946f2ae44d578b9cc5f23d42))


### Documentation

* add AGENTS.md guidance for AI coding agents ([4593653](https://github.com/OpenDisplay/py-opendisplay/commit/4593653c024e7deed820027dba9f291b1bb60c9a))

## [7.14.0](https://github.com/OpenDisplay/py-opendisplay/compare/v7.13.1...v7.14.0) (2026-07-23)


### Features

* support SEVEN_COLOR and BWGBRY_SPLIT color schemes (protocol v2) ([dcc61de](https://github.com/OpenDisplay/py-opendisplay/commit/dcc61de4017a94b858e79598bdeab9be17bd6334))
* support SEVEN_COLOR and BWGBRY_SPLIT color schemes (protocol v2) ([c66182c](https://github.com/OpenDisplay/py-opendisplay/commit/c66182c3180993d833c99233021ee43a99d3b80b))


### Bug Fixes

* **transport:** scale PIPE_WRITE retransmit budget for large uploads ([a8e33db](https://github.com/OpenDisplay/py-opendisplay/commit/a8e33db03df182589e2541248029b7e3a43cd4ce))
* **transport:** scale PIPE_WRITE retransmit budget for large uploads ([984039e](https://github.com/OpenDisplay/py-opendisplay/commit/984039e9f9b8c64e50f0f23a294ce35a834e79e3))

## [7.13.1](https://github.com/OpenDisplay/py-opendisplay/compare/v7.13.0...v7.13.1) (2026-07-17)


### Bug Fixes

* **transport:** close all BLE notification-watcher leak paths ([d99313a](https://github.com/OpenDisplay/py-opendisplay/commit/d99313a11d07913db3fc0c5d13bce60544e4fcb6))

## [7.13.0](https://github.com/OpenDisplay/py-opendisplay/compare/v7.12.0...v7.13.0) (2026-07-16)


### Features

* add melody notation parser and builder ([22f5319](https://github.com/OpenDisplay/py-opendisplay/commit/22f5319e9b827d8a0159404cb479f1903cec7045))
* add named PowerOption fields for charger, min-wake, and screen-timeout ([4e02599](https://github.com/OpenDisplay/py-opendisplay/commit/4e02599a5c2a45092887eeebeccaa48503ffce8d))
* add NFC endpoint protocol builders (command 0x0083) ([9763d5c](https://github.com/OpenDisplay/py-opendisplay/commit/9763d5c0664303e8cb24f696efdf77522b3595fe))
* add NFC response validation and typed exceptions ([5439897](https://github.com/OpenDisplay/py-opendisplay/commit/5439897c2c42dc078362f60184faf1c139ad130a))
* add NFC tag write support (command 0x0083) ([d7f49c0](https://github.com/OpenDisplay/py-opendisplay/commit/d7f49c09b5569b7e09299284e4532ced5de659e8))
* add write_nfc device methods ([1d3051d](https://github.com/OpenDisplay/py-opendisplay/commit/1d3051d7338c408dcfa8f2cb9eb68a1981f0e2c5))


### Bug Fixes

* preserve PowerOption reserved bytes across JSON round-trip ([4507538](https://github.com/OpenDisplay/py-opendisplay/commit/4507538f640f4f79854bf5852bf5f7a32939c9e4))

## [7.12.0](https://github.com/OpenDisplay/py-opendisplay/compare/v7.11.2...v7.12.0) (2026-07-13)


### Features

* add deep sleep command (0x0052) ([4bec890](https://github.com/OpenDisplay/py-opendisplay/commit/4bec89098bb450fb1e0783de0cfd6aa58b3f066b))
* add deep sleep command (0x0052) ([f78908c](https://github.com/OpenDisplay/py-opendisplay/commit/f78908ca0b5139eb8dfbd8964c35d6cd953e8491))
* partial-region refresh over the PIPE_WRITE sliding window ([5d1374e](https://github.com/OpenDisplay/py-opendisplay/commit/5d1374e52355684546d612d3bae6a16222caf6db))
* PIPE_WRITE sliding-window client (0x0080-0x0082) with QUIC selective repeat ([a19099f](https://github.com/OpenDisplay/py-opendisplay/commit/a19099fb70a0c27122ac55907abbb16509d5a9dc))
* send 0x71 image-data chunks with BLE write-without-response ([3f1a0c1](https://github.com/OpenDisplay/py-opendisplay/commit/3f1a0c13fc13e2fa9890add406c39a83f3cc71f5))


### Bug Fixes

* bound and broaden BLE stale-GATT-cache connect recovery ([7940ac7](https://github.com/OpenDisplay/py-opendisplay/commit/7940ac7f134cac971c2b607df0d0705c42375d73))
* don't mask auth/integrity errors in the pipe-partial fallback ([47b56ac](https://github.com/OpenDisplay/py-opendisplay/commit/47b56ac3af5e0cd3d5a26b0cb9e2ae20fdfcd870))
* support grayscale images in fit_image padding ([7301958](https://github.com/OpenDisplay/py-opendisplay/commit/7301958b2c1f3e5babbf9d7e27d877e48db78d47))

## [7.11.2](https://github.com/OpenDisplay/py-opendisplay/compare/v7.11.1...v7.11.2) (2026-07-06)


### Bug Fixes

* actually lock epaper-dithering 5.0.9 (stale uv index cache) ([a906119](https://github.com/OpenDisplay/py-opendisplay/commit/a9061199da180b19909938be8e151c81bd033ac0))
* bump epaper-dithering to 5.0.9 (FFI validation hardening) ([a13fe74](https://github.com/OpenDisplay/py-opendisplay/commit/a13fe74635065489dfd97780fef9fdb0c3cf29c2))
* bump epaper-dithering to 5.0.9 (FFI validation hardening) ([e1a29ec](https://github.com/OpenDisplay/py-opendisplay/commit/e1a29ec767935cff29733f9d74a8caa252726085))

## [7.11.1](https://github.com/OpenDisplay/py-opendisplay/compare/v7.11.0...v7.11.1) (2026-07-06)


### Bug Fixes

* bump epaper-dithering to 5.0.8 (tone=auto NaN collapse) ([4981bb7](https://github.com/OpenDisplay/py-opendisplay/commit/4981bb78dc56ce46a570c8e921389562d8c69e4c))
* bump epaper-dithering to 5.0.8 (tone=auto NaN collapse) ([b229c36](https://github.com/OpenDisplay/py-opendisplay/commit/b229c36a4e762b2f8e8ce2d43b7160f19547ba41))

## [7.11.0](https://github.com/OpenDisplay/py-opendisplay/compare/v7.10.0...v7.11.0) (2026-07-06)


### Features

* export PartialState and document partial updates ([dbeb369](https://github.com/OpenDisplay/py-opendisplay/commit/dbeb369700abbc3192f8aea108ec3eed8510c8e6))
* export PartialState and document partial updates ([1bf6ecf](https://github.com/OpenDisplay/py-opendisplay/commit/1bf6ecfdc4d703f49860f609610f4e209f45abfa))
* honor partial_update_support=2 (full-frame partial stream) ([8b89f33](https://github.com/OpenDisplay/py-opendisplay/commit/8b89f3307523eda5101b3db7fa5e143928ff392d))
* honor partial_update_support=2 (full-frame partial stream) ([8d3d4a2](https://github.com/OpenDisplay/py-opendisplay/commit/8d3d4a2f5581c6cd01a0789a3576e09091ddfbd5))
* warn about firmware upload limitations for BWR/BWY and non-aligned widths (C1/C2) ([84bf22c](https://github.com/OpenDisplay/py-opendisplay/commit/84bf22c04b1a3c007986168c0ca02bd46f115d5b))
* warn about firmware upload limitations for BWR/BWY and non-aligned widths (C1/C2) ([8c130fe](https://github.com/OpenDisplay/py-opendisplay/commit/8c130feb14e930473d32a6a3185833698dd77b9f))


### Bug Fixes

* always compress image uploads with a 9-bit zlib window (C3) ([7e38eae](https://github.com/OpenDisplay/py-opendisplay/commit/7e38eae7a92bdc46e80d3abe803c4528c0fd869c))
* always compress image uploads with a 9-bit zlib window (C3) ([c56e003](https://github.com/OpenDisplay/py-opendisplay/commit/c56e003d4d94750edef70d0c6ab235db953c4f0a))
* apply the streaming-decompression gate to partial stream compression too ([d8cab8a](https://github.com/OpenDisplay/py-opendisplay/commit/d8cab8ac6a2122624054e14fe12b5a207e46acfc))
* BWR red sets both bitplanes to match firmware and website ([fda1f8e](https://github.com/OpenDisplay/py-opendisplay/commit/fda1f8e1ca8310ea051c53caa580bb6c414803ae))
* BWR red sets both bitplanes to match firmware and website ([ab2fe6a](https://github.com/OpenDisplay/py-opendisplay/commit/ab2fe6a84707ddcdea8295727a0e68016f56d59d))
* carry across octets when computing the nRF DFU MAC (+1) (§4) ([88ae351](https://github.com/OpenDisplay/py-opendisplay/commit/88ae3513fe347379929f578318b1c0ce68842a00))
* carry across octets when computing the nRF DFU MAC (+1) (§4) ([48b8b9c](https://github.com/OpenDisplay/py-opendisplay/commit/48b8b9cdc69abb5e78e220227fe6c07c2d9bb886))
* compress uploads for streaming-decompression-only configs; rename ZIPXL ([97a54e6](https://github.com/OpenDisplay/py-opendisplay/commit/97a54e68d8842c3a4ef54100be78e782f1b4d236))
* compress uploads for streaming-decompression-only configs; rename ZIPXL ([446641b](https://github.com/OpenDisplay/py-opendisplay/commit/446641b7856cab49d45dad6670f74804823b0d4b))
* config serialization correctness — padding, mfr metadata, sizes, tx_power ([5ff94a9](https://github.com/OpenDisplay/py-opendisplay/commit/5ff94a90f50ccd4050efccb95a1e093b074e254c))
* config serialization correctness — padding, mfr metadata, sizes, tx_power (C7/C8/M5/M6) ([8bd3504](https://github.com/OpenDisplay/py-opendisplay/commit/8bd3504162c0adbb155c64a38c868307d7277250))
* drain stale notifications and recover on read timeout (C6) ([e6fc38b](https://github.com/OpenDisplay/py-opendisplay/commit/e6fc38bc53b22dc59340c6039049d5a11baa2201))
* drain stale notifications and recover on read timeout (C6) ([d5467ba](https://github.com/OpenDisplay/py-opendisplay/commit/d5467bab28c95e660f034e27fb0fd3a0a161dffc))
* emit NFC config packets last so firmware keeps flash/data_extended (M4) ([f22dae1](https://github.com/OpenDisplay/py-opendisplay/commit/f22dae157ef14b3dda81a4c7a70bf1795998d755))
* emit NFC config packets last so firmware keeps flash/data_extended (M4) ([294f47b](https://github.com/OpenDisplay/py-opendisplay/commit/294f47be0139fab0e10a08ab2cf0b38356c0c212))
* minor model/encoding validation (§4) ([5f4bcd1](https://github.com/OpenDisplay/py-opendisplay/commit/5f4bcd1e6250985f6347852ab91439495cb19e0b))
* minor model/encoding validation (§4) ([8184ae5](https://github.com/OpenDisplay/py-opendisplay/commit/8184ae52686b0bb2265073d64c1aed83971a8927))
* **ota:** align nRF DFU MAC increment to nrf-ota no-carry convention + add discovery fallback ([0ed1128](https://github.com/OpenDisplay/py-opendisplay/commit/0ed1128cafb82624fcf02ea6ef90e4e7de7b4cf3))
* **ota:** align nRF DFU MAC increment to nrf-ota no-carry convention + add discovery fallback ([356575e](https://github.com/OpenDisplay/py-opendisplay/commit/356575e99a7e3068eb84edf9d1674dbaee81ff04))
* **ota:** drop name-based selection in find_nrf_dfu_device (match nrf-ota [#7](https://github.com/OpenDisplay/py-opendisplay/issues/7)) ([5d1dde5](https://github.com/OpenDisplay/py-opendisplay/commit/5d1dde53fe4230bc056aa683e70e414fc514bb0b))
* partial-upload guards — MONO-only, 8-align, NACK fallback, etag commit (M1/M2/M10) ([ce931ed](https://github.com/OpenDisplay/py-opendisplay/commit/ce931ede33d28dfe31b96c71c754f9a92b7f0c0e))
* partial-upload guards — MONO-only, 8-align, NACK fallback, etag commit (M1/M2/M10) ([63730ee](https://github.com/OpenDisplay/py-opendisplay/commit/63730ee8b1aaa009e9cdc9152182b58dba9ca3f3))
* per-panel BWRY code table + 4-gray table additions (M3) ([68ef815](https://github.com/OpenDisplay/py-opendisplay/commit/68ef8155eb3f69382e5644cdc5a99403b72ff91e))
* per-panel BWRY code table + 4-gray table additions (M3) ([c47608c](https://github.com/OpenDisplay/py-opendisplay/commit/c47608c30d97dc9f9534adfb44e63697dc6e0183))
* preserve real config data through JSON export/import (M7) ([59f4160](https://github.com/OpenDisplay/py-opendisplay/commit/59f41605e758372663473169b60c45973f939c17))
* preserve real config data through JSON export/import (M7) ([2c86017](https://github.com/OpenDisplay/py-opendisplay/commit/2c86017e9ff4cac0346c4e0ff92d9a386895141b))
* Raise IntegrityCheckError on decrypt/integrity-failure frame ([742adad](https://github.com/OpenDisplay/py-opendisplay/commit/742adad9644ba178cff5e78fa1665ef7724bd843))
* serialize device commands and clear session on disconnect (C5, M9) ([4b99477](https://github.com/OpenDisplay/py-opendisplay/commit/4b99477918061e4e3a8af22aa0167659c7c23198))
* serialize device commands and clear session on disconnect (C5, M9) ([bf72bd7](https://github.com/OpenDisplay/py-opendisplay/commit/bf72bd7cf7ae2d20dbda60a40f877c3ec501d627))
* surface device error frames with typed exceptions (§4) ([376d118](https://github.com/OpenDisplay/py-opendisplay/commit/376d1189f7b799d65ed1625f116774efd90e0cbc))
* surface device error frames with typed exceptions (§4) ([63a28f5](https://github.com/OpenDisplay/py-opendisplay/commit/63a28f5b6bdfd9ad4d80e3d7c0c3e8693ad0f3d7))
* undefined DEFAULT_ZLIB_WINDOW_BITS in deferred compression path ([45d21fa](https://github.com/OpenDisplay/py-opendisplay/commit/45d21fa333aba5235e179ee1b4d15f8c4d1f476f))
* undefined DEFAULT_ZLIB_WINDOW_BITS in deferred compression path ([abacf4c](https://github.com/OpenDisplay/py-opendisplay/commit/abacf4cb42e6736516e0d12ea46afee4fb365a27))
* use CRC-16/CCITT for config CRC to match firmware/toolbox ([aad11ec](https://github.com/OpenDisplay/py-opendisplay/commit/aad11ec381cc0e308035a70a6540b60022489e32))
* validate LED group_repeats 1-254 and tolerate raw 0xFF on parse (M11) ([299c18c](https://github.com/OpenDisplay/py-opendisplay/commit/299c18c1e50e8def412fcea4e831814d9a5c14ce))
* validate LED group_repeats 1-254 and tolerate raw 0xFF on parse (M11) ([9d7134e](https://github.com/OpenDisplay/py-opendisplay/commit/9d7134e70a1cbbd6db5537877aae6367b6c2b3c3))
* verify the device's mutual-auth server proof (M8) ([ce6ac6f](https://github.com/OpenDisplay/py-opendisplay/commit/ce6ac6ff6de836f7e0d8987019b76af1e05c45e8))
* verify the device's mutual-auth server proof (M8) ([ba89249](https://github.com/OpenDisplay/py-opendisplay/commit/ba89249250b5d2d56ea6f9be7a934422df78445d))
* write_config first chunk must carry 200 data bytes (C4) ([388a372](https://github.com/OpenDisplay/py-opendisplay/commit/388a372e3a1696f6b2776c1875165b0745cee136))
* write_config first chunk must carry 200 data bytes (C4) ([40835a9](https://github.com/OpenDisplay/py-opendisplay/commit/40835a9328f67d674bb9f244f8d77f93c49be2f0))


### Performance Improvements

* defer full-frame compression when a partial upload may succeed ([c8b398a](https://github.com/OpenDisplay/py-opendisplay/commit/c8b398a26ede48ef94a31880913e408cc7261886))
* defer full-frame compression when a partial upload may succeed ([fbbf95e](https://github.com/OpenDisplay/py-opendisplay/commit/fbbf95ee802d42cbd3b55038c279820187f9bd0f))
* vectorize image and bitplane encoders ([f9a39fe](https://github.com/OpenDisplay/py-opendisplay/commit/f9a39fe0c7330cfd08fa10c4746ea9585bbfe477))
* vectorize image and bitplane encoders ([0a16768](https://github.com/OpenDisplay/py-opendisplay/commit/0a16768ecae90dc2ff03433c4f1f3b67daaf8fd8))
* vectorize partial-update bounding rect and segment encoder ([068f7f6](https://github.com/OpenDisplay/py-opendisplay/commit/068f7f664cb15c129e656001f1ca592f5b4ec727))
* vectorize partial-update bounding rect and segment encoder ([5483ad6](https://github.com/OpenDisplay/py-opendisplay/commit/5483ad66e0fc52638cd930f6a38d9fbaf3186c08))

## [7.10.0](https://github.com/OpenDisplay/py-opendisplay/compare/v7.9.0...v7.10.0) (2026-07-03)


### Features

* Add adc_ladder() factory for ADC resistor-ladder binary inputs ([dab93b1](https://github.com/OpenDisplay/py-opendisplay/commit/dab93b19b5214b894e1866ba876371a33ca99064))
* add Seeed board types 9-13 from live config tool ([bbbfa49](https://github.com/OpenDisplay/py-opendisplay/commit/bbbfa49fa6010942033f54173e1696ce26e6af80))
* parse data_extended (0x2c) identity packet ([1116efe](https://github.com/OpenDisplay/py-opendisplay/commit/1116efee00d27be69d20e3cd0fe08160abbbd2bf))

## [7.9.0](https://github.com/OpenDisplay/py-opendisplay/compare/v7.8.0...v7.9.0) (2026-06-07)


### Features

* Introduce 512-byte compression window for ZIPXL ([5afed09](https://github.com/OpenDisplay/py-opendisplay/commit/5afed09bc8aeb920fb6cc72b215c53d5748be28f))

## [7.8.0](https://github.com/OpenDisplay/py-opendisplay/compare/v7.7.0...v7.8.0) (2026-06-03)


### Features

* add landing_url() device deep-link encoder ([72a8637](https://github.com/OpenDisplay/py-opendisplay/commit/72a8637d3a028d8fd571336770e222881acb5b94))

## [7.7.0](https://github.com/OpenDisplay/py-opendisplay/compare/v7.6.0...v7.7.0) (2026-06-03)


### Features

* parse nfc_config (0x2a) and flash_config (0x2b) packets ([4807bf0](https://github.com/OpenDisplay/py-opendisplay/commit/4807bf0eb0ce2bf88f2e112ac01b454ca8052154))

## [7.6.0](https://github.com/OpenDisplay/py-opendisplay/compare/v7.5.0...v7.6.0) (2026-06-02)


### Features

* sync Solum/OpenDisplay board types with config tool ([7002029](https://github.com/OpenDisplay/py-opendisplay/commit/700202998dd44a7ff495c0f62b39f3d4918d6a5c))
* sync Solum/OpenDisplay board types with config tool ([1872016](https://github.com/OpenDisplay/py-opendisplay/commit/18720167c1582c4ca292ac1f2caf1db6d3bea3ac))

## [7.5.0](https://github.com/OpenDisplay/py-opendisplay/compare/v7.4.1...v7.5.0) (2026-06-02)


### Features

* BLE OTA firmware updates over Bluetooth proxies ([71c9062](https://github.com/OpenDisplay/py-opendisplay/commit/71c90627f7908a62e62184196c139f58b6eb8cb5))

## [7.4.1](https://github.com/OpenDisplay/py-opendisplay/compare/v7.4.0...v7.4.1) (2026-05-30)


### Bug Fixes

* Allow uncompressed transport for 4-gray uploads ([d3470c6](https://github.com/OpenDisplay/py-opendisplay/commit/d3470c6d9033ad3e0e9f940919fa6e7739f62930))
* serialize_display_config dropping full_update_mC ([09bbc0e](https://github.com/OpenDisplay/py-opendisplay/commit/09bbc0e87feee8fb443968789a9666f174eb718f))

## [7.4.0](https://github.com/OpenDisplay/py-opendisplay/compare/v7.3.2...v7.4.0) (2026-05-29)


### Features

* add BLE OTA firmware update support for nRF devices ([40db8d7](https://github.com/OpenDisplay/py-opendisplay/commit/40db8d7b96db52ea2652768f4c654e886d64e142))
* add Silabs EFR32BG22 OTA support and document firmware update paths ([271742a](https://github.com/OpenDisplay/py-opendisplay/commit/271742a42f545233d1986d75f42e61a45fbfdc1f))
* encode GRAYSCALE_4 as two 1-bit planes host-side ([12b7e0e](https://github.com/OpenDisplay/py-opendisplay/commit/12b7e0ef61e03cb871de9a52eb6b96f085949123))


### Documentation

* add macOS OTA limitation note to README ([f6ff268](https://github.com/OpenDisplay/py-opendisplay/commit/f6ff268794b2943321752083ad97cf6f6e8b2728))

## [7.3.2](https://github.com/OpenDisplay/py-opendisplay/compare/v7.3.1...v7.3.2) (2026-05-25)


### Bug Fixes

* change buzzer command ID from 0x0075 to 0x0077, remove firmware version guard ([2695351](https://github.com/OpenDisplay/py-opendisplay/commit/26953516e2c52affbaf62313ce95e653ca9ab148))

## [7.3.1](https://github.com/OpenDisplay/py-opendisplay/compare/v7.3.0...v7.3.1) (2026-05-25)


### Bug Fixes

* increase uncompressed END ACK timeout to 90s ([0bf6868](https://github.com/OpenDisplay/py-opendisplay/commit/0bf6868b2527332a9ed2af815cb3e279fbf55a2f))
* update test to expect TIMEOUT_UNCOMPRESSED_END_ACK for end ACK ([229bd3e](https://github.com/OpenDisplay/py-opendisplay/commit/229bd3ec3e25d34d98ddbbfecb683c26b7c7bb3e))

## [7.3.0](https://github.com/OpenDisplay/py-opendisplay/compare/v7.2.5...v7.3.0) (2026-05-25)


### Features

* add BuzzerActivateConfig for command 0x0075 ([a67a07c](https://github.com/OpenDisplay/py-opendisplay/commit/a67a07c0fc19c50c08f38c62f5c51f75b1710cd2))
* add EFR32BG22 to ICType enum ([6eb020c](https://github.com/OpenDisplay/py-opendisplay/commit/6eb020ceb95f1dc9155f3b3654e94a8bf02da90e))
* add firmware_release_repo() mapping by IC type ([a5a0454](https://github.com/OpenDisplay/py-opendisplay/commit/a5a045432c7b7d87d4718c4a8bc18ea7b32455b7))
* implement activate_buzzer() BLE command (0x0075) ([b809423](https://github.com/OpenDisplay/py-opendisplay/commit/b809423f132089f4c3a80ceff8d08cf0545582af))

## [7.2.5](https://github.com/OpenDisplay/py-opendisplay/compare/v7.2.4...v7.2.5) (2026-05-23)


### Bug Fixes

* **ci:** drop release-please config file, use inline release-type only ([8bd98d1](https://github.com/OpenDisplay/py-opendisplay/commit/8bd98d1da9d5113c816ad2dc1bb917fffbda4fca))
* **ci:** remove package-name from release-please config to preserve v-prefix tags ([3eac811](https://github.com/OpenDisplay/py-opendisplay/commit/3eac811de005040a64e95fe56db0356aeb3bc38d))
* **ci:** scope uv cache key per Python version to avoid matrix race ([40aa266](https://github.com/OpenDisplay/py-opendisplay/commit/40aa26623e56405febf383153cbeff46434e5385))

## [7.2.4](https://github.com/OpenDisplay/py-opendisplay/compare/v7.2.3...v7.2.4) (2026-05-23)


### Bug Fixes

* **battery:** update voltage tables for CR2450 and 2s supercap packs with PMIC ([d2f231a](https://github.com/OpenDisplay/py-opendisplay/commit/d2f231aa7d5f4bba13c0693bc5615f97300be1a3))
* correct test voltage values and typo for new battery tables ([5971081](https://github.com/OpenDisplay/py-opendisplay/commit/59710819dbf43b9af908d217cee044bc6f3ac553))

## [7.2.3](https://github.com/OpenDisplay/py-opendisplay/compare/v7.2.2...v7.2.3) (2026-05-21)


### Bug Fixes

* bump epaper-dithering to 5.0.6 (fixes missing manylinux x86_64 wheels) ([d6a43b9](https://github.com/OpenDisplay/py-opendisplay/commit/d6a43b90bbe4d9ca5c153c049d7d633ae4cbede9))

## [7.2.2](https://github.com/OpenDisplay/py-opendisplay/compare/v7.2.1...v7.2.2) (2026-05-21)


### Bug Fixes

* bump epaper-dithering to 5.0.5 (adds musllinux aarch64 wheels) ([4c6d87c](https://github.com/OpenDisplay/py-opendisplay/commit/4c6d87c3161476e081a9d95d0efd7a2ea5fa2de4))

## [7.2.1](https://github.com/OpenDisplay/py-opendisplay/compare/v7.2.0...v7.2.1) (2026-05-21)


### Bug Fixes

* bump epaper-dithering to 5.0.4 (adds musllinux x86_64 wheels) ([b298c87](https://github.com/OpenDisplay/py-opendisplay/commit/b298c8749940262b4df4ec4abbd89742fe725385))
* remove pyrefly from runtime dependencies ([0ec0e0d](https://github.com/OpenDisplay/py-opendisplay/commit/0ec0e0d29c80b2091eea6e4cb7c5086ab74e319e))

## [7.2.0](https://github.com/OpenDisplay/py-opendisplay/compare/v7.1.0...v7.2.0) (2026-05-19)


### Features

* Add touch event parsing and TouchTracker to advertisement module ([64f1580](https://github.com/OpenDisplay/py-opendisplay/commit/64f158040431ef3d5d8015ea2c9fbcbe36f06602))

## [7.1.0](https://github.com/OpenDisplay/py-opendisplay/compare/v7.0.0...v7.1.0) (2026-05-19)


### Features

* add partial update support ([449e52f](https://github.com/OpenDisplay/py-opendisplay/commit/449e52f1475bd44b4967d4c73dba5c1ccb8a67cf))

## [7.0.0](https://github.com/OpenDisplay/py-opendisplay/compare/v6.1.1...v7.0.0) (2026-05-18)


### ⚠ BREAKING CHANGES

* depends on epaper-dithering 5.0.0 which swapped GRAYSCALE_8 and GRAYSCALE_16 firmware values to match the actual firmware convention (GRAYSCALE_16=6, GRAYSCALE_8=7 reserved).

### Bug Fixes

* bump epaper-dithering to 5.0.0 and fix GRAYSCALE_16 encoding ([b964696](https://github.com/OpenDisplay/py-opendisplay/commit/b96469667861386bbf749881dda025151f718e97))

## [6.1.1](https://github.com/OpenDisplay/py-opendisplay/compare/v6.1.0...v6.1.1) (2026-05-18)


### Bug Fixes

* add missing ColorScheme.GRAYSCALE_8 encoding ([ac4bf3d](https://github.com/OpenDisplay/py-opendisplay/commit/ac4bf3dc5e78ea81c18c49e2a35714b41f913869))

## [6.1.0](https://github.com/OpenDisplay/py-opendisplay/compare/v6.0.0...v6.1.0) (2026-05-06)


### Features

* pin epaper dithering 4.1 ([3fe27d8](https://github.com/OpenDisplay/py-opendisplay/commit/3fe27d8179145e596eb2f8058c2340b1432269b5))

## [6.0.0](https://github.com/OpenDisplay/py-opendisplay/compare/v5.9.0...v6.0.0) (2026-05-03)


### ⚠ BREAKING CHANGES

* migrate to epaper-dithering v4 API

### Features

* migrate to epaper-dithering v4 API ([91d3c23](https://github.com/OpenDisplay/py-opendisplay/commit/91d3c235ea9fc66a9fd658506f515afe41f920b1))


### Bug Fixes

* increase uncompressed data chunk ACK timeout for Spectra/ACeP displays ([8892ec2](https://github.com/OpenDisplay/py-opendisplay/commit/8892ec23f2f16389adc5aae40b20947c169561bd))
* reliable upload across encrypted/slow-display device types ([6740626](https://github.com/OpenDisplay/py-opendisplay/commit/6740626bd8d941f7f1733fc4798d53796e3148b3))
* reliable upload across encrypted/slow-display device types ([ab1b636](https://github.com/OpenDisplay/py-opendisplay/commit/ab1b636243d18c735ca0ebae7dbe4ad91666b2c8))

## [5.9.0](https://github.com/OpenDisplay/py-opendisplay/compare/v5.8.2...v5.9.0) (2026-04-02)


### Features

* add GRAYSCALE_16 (4bpp) encoding support ([9b5983b](https://github.com/OpenDisplay/py-opendisplay/commit/9b5983ba01ed064325828e97b37efd1b0eebff6e))

## [5.8.2](https://github.com/OpenDisplay/py-opendisplay/compare/v5.8.1...v5.8.2) (2026-04-02)


### Bug Fixes

* bump epaper-dithering version to support GRAYSCALE_8 and GRAYSCALE_16 ([eb80b94](https://github.com/OpenDisplay/py-opendisplay/commit/eb80b94a0c4e0b5418546cd35e435f020751caf2))

## [5.8.1](https://github.com/OpenDisplay/py-opendisplay/compare/v5.8.0...v5.8.1) (2026-04-02)


### Bug Fixes

* add refresh display state ([947686e](https://github.com/OpenDisplay/py-opendisplay/commit/947686e81d2051b2d596d76894cdca68b6046ad1))
* apply device config rotation additively during image upload ([6c1363f](https://github.com/OpenDisplay/py-opendisplay/commit/6c1363fce2ea364c77b7ff153b30a2ee6eb6cadb))
* fix encryption ([fd2ed20](https://github.com/OpenDisplay/py-opendisplay/commit/fd2ed207a2723fccbe088569f482a343764c2b77))
* progress bar starts at left edge ([d580f17](https://github.com/OpenDisplay/py-opendisplay/commit/d580f17c6112c027c784fc433662052ec531b2c2))
* show rotation degrees correctly ([1f67c5b](https://github.com/OpenDisplay/py-opendisplay/commit/1f67c5b01b4fa10467c784c90e6fcec4126f0080))

## [5.8.0](https://github.com/OpenDisplay/py-opendisplay/compare/v5.7.0...v5.8.0) (2026-04-01)


### Features

* add cli ([5178320](https://github.com/OpenDisplay/py-opendisplay/commit/517832062a29fec0fe5c038bffe117a4fa569057))
* add default file path to export-config cli command ([e1d52ca](https://github.com/OpenDisplay/py-opendisplay/commit/e1d52caef0a4f220711847f55b1f8f4c7edc74db))
* protocol 1.2 support ([866bfce](https://github.com/OpenDisplay/py-opendisplay/commit/866bfcea3ba75f7b2b35b16580085dcfdff57f2b))

## [5.7.0](https://github.com/OpenDisplay/py-opendisplay/compare/v5.6.0...v5.7.0) (2026-03-24)


### Features

* add initial support for encryption ([28c24f9](https://github.com/OpenDisplay/py-opendisplay/commit/28c24f9622ee900ffca08f91197a79e69e1db5bc))
* support reauthentication ([3214ead](https://github.com/OpenDisplay/py-opendisplay/commit/3214ead07f4c4f48ede373764fb84f84993541c8))

## [5.6.0](https://github.com/OpenDisplay/py-opendisplay/compare/v5.5.0...v5.6.0) (2026-03-24)


### Features

* add python 14 to supported versions ([2d97f2f](https://github.com/OpenDisplay/py-opendisplay/commit/2d97f2f334fe76204ef1f0eb1a82d5a019c8147f))


### Bug Fixes

* respect device supports_zip when choosing upload protocol ([5320a5a](https://github.com/OpenDisplay/py-opendisplay/commit/5320a5a6a7a6ebbb34a78e8eac813cb3db8c3fc5))

## [5.5.0](https://github.com/OpenDisplay/py-opendisplay/compare/v5.4.0...v5.5.0) (2026-03-07)


### Features

* add py.typed marker and fix strict mypy errors ([959176b](https://github.com/OpenDisplay/py-opendisplay/commit/959176bcd275591f5d9bfbcc2922ae363f12ad3b))
* add py.typed marker and fix strict mypy errors and add prek ([c1cf3b4](https://github.com/OpenDisplay/py-opendisplay/commit/c1cf3b4aff940518c410236e3f0fec8ef44bdb4e))

## [5.4.0](https://github.com/OpenDisplay/py-opendisplay/compare/v5.3.0...v5.4.0) (2026-03-06)


### Features

* add voltage_to_percent function ([fd93f82](https://github.com/OpenDisplay/py-opendisplay/commit/fd93f8243e636e943080882b1a1d2ee7a035d5e1))

## [5.3.0](https://github.com/OpenDisplay/py-opendisplay/compare/v5.2.0...v5.3.0) (2026-03-06)


### Features

* **models:** update config models for firmware spec v1.1 ([5bfccea](https://github.com/OpenDisplay/py-opendisplay/commit/5bfccea1d4a528dfcea7839f7d0c35ac421a5cd4))

## [5.2.0](https://github.com/OpenDisplay/py-opendisplay/compare/v5.1.0...v5.2.0) (2026-03-06)


### Features

* Add calibration preset for panel_ic_type 55 ([2852550](https://github.com/OpenDisplay/py-opendisplay/commit/285255061ff1189ca7c399d310b33729f5a6cfb6))
* Add is_flex property to OpenDisplayDevice ([031a778](https://github.com/OpenDisplay/py-opendisplay/commit/031a7780616e9a475279851304aea88b48ab60d7))

## [5.1.0](https://github.com/OpenDisplay-org/py-opendisplay/compare/v5.0.0...v5.1.0) (2026-02-18)


### Features

* add way of calling prepare_image() without async context ([da53f7e](https://github.com/OpenDisplay-org/py-opendisplay/commit/da53f7eaba02f53e7ea5ffe992f9859d33a78d8c))

## [5.0.0](https://github.com/OpenDisplay-org/py-opendisplay/compare/v4.4.0...v5.0.0) (2026-02-15)


### ⚠ BREAKING CHANGES

* change upload rotation semantics to be clockwise

### Features

* change upload rotation semantics to be clockwise ([d350f02](https://github.com/OpenDisplay-org/py-opendisplay/commit/d350f0251c2bc473f53accd5a62073080fcb32ac))

## [4.4.0](https://github.com/OpenDisplay-org/py-opendisplay/compare/v4.3.0...v4.4.0) (2026-02-15)


### Features

* **upload:** add enum-based per-image rotation before fit in pipeline ([38a06bc](https://github.com/OpenDisplay-org/py-opendisplay/commit/38a06bcddc4d65a85c06d1f1790b4033a163fabb))

## [4.3.0](https://github.com/OpenDisplay-org/py-opendisplay/compare/v4.2.0...v4.3.0) (2026-02-14)


### Features

* **advertisements:** add v1 button tracker ([386b67a](https://github.com/OpenDisplay-org/py-opendisplay/commit/386b67a003fe0ddd12f8fcc57bc5f5c04c047f2a))
* **config:** expose binary input button_data_byte_index and align 0x25 layout ([5981cfd](https://github.com/OpenDisplay-org/py-opendisplay/commit/5981cfd8df4537ef0c236858a02b8cf05a6fa227))
* **config:** support wifi_config packet (0x26) ([8de1e96](https://github.com/OpenDisplay-org/py-opendisplay/commit/8de1e96e2b3e3f584098764c31459c2eb16e08e6))
* **protocol:** add typed LED activate API and handle legacy wifi config packet ([ed9676a](https://github.com/OpenDisplay-org/py-opendisplay/commit/ed9676aa2e172de6f10b1adcf352c183d0c51774))
* **protocol:** support firmware v1 config/advertisement updates ([9e929ed](https://github.com/OpenDisplay-org/py-opendisplay/commit/9e929eddb3f193dd36bed731d092970a8402382d))

## [4.2.0](https://github.com/OpenDisplay-org/py-opendisplay/compare/v4.1.0...v4.2.0) (2026-02-14)


### Features

* return processed preview image from upload_image ([54d6ddc](https://github.com/OpenDisplay-org/py-opendisplay/commit/54d6ddcf1736b6d151d70ce9103191d34715fad8))

## [4.1.0](https://github.com/OpenDisplay-org/py-opendisplay/compare/v4.0.0...v4.1.0) (2026-02-13)


### Features

* require at least one display in config parse and JSON import ([758d7a6](https://github.com/OpenDisplay-org/py-opendisplay/commit/758d7a6caa5d18043a65aa9480b622a775e7a3b0))


### Bug Fixes

* resolve display color scheme enum using from_value ([a2931db](https://github.com/OpenDisplay-org/py-opendisplay/commit/a2931db06f69e85528ca1ec40db3823d86d6779f))

## [4.0.0](https://github.com/OpenDisplay-org/py-opendisplay/compare/v3.2.0...v4.0.0) (2026-02-13)


### ⚠ BREAKING CHANGES

* make core config packets non-optional across models and serialization

### Features

* add typed board type mappings and lookup helpers ([2731ee1](https://github.com/OpenDisplay-org/py-opendisplay/commit/2731ee1bf3371af70329f0decef8407f41f11c4c))
* enforce required config packets for parse and write ([6f2d59d](https://github.com/OpenDisplay-org/py-opendisplay/commit/6f2d59d740cc14510e7109b84aa5621920b605b6))
* make core config packets non-optional across models and serialization ([3749da6](https://github.com/OpenDisplay-org/py-opendisplay/commit/3749da6baf94d1be2d41328d4226522a14f7d6ac))

## [3.2.0](https://github.com/OpenDisplay-org/py-opendisplay/compare/v3.1.0...v3.2.0) (2026-02-13)


### Features

* add display diagonal inches computed property ([538a604](https://github.com/OpenDisplay-org/py-opendisplay/commit/538a6041f5f4dd383204a7ebfac25879b554e581))

## [3.1.0](https://github.com/OpenDisplay-org/py-opendisplay/compare/v3.0.0...v3.1.0) (2026-02-13)


### Features

* add typed board manufacturer API and docs ([a79eb8d](https://github.com/OpenDisplay-org/py-opendisplay/commit/a79eb8d9d1c9c2ed440a77930115d6c7b90f84f8))

## [3.0.0](https://github.com/OpenDisplay-org/py-opendisplay/compare/v2.5.1...v3.0.0) (2026-02-11)


### ⚠ BREAKING CHANGES

* add FitMode image fitting strategies (contain, cover, crop, stretch)

### Features

* add FitMode image fitting strategies (contain, cover, crop, stretch) ([786c614](https://github.com/OpenDisplay-org/py-opendisplay/commit/786c6144f6524f75ddb90013fa15c0d06dd1ad7f))

## [2.5.1](https://github.com/OpenDisplay-org/py-opendisplay/compare/v2.5.0...v2.5.1) (2026-02-11)


### Bug Fixes

* bump epaper-dithering version ([2dfd846](https://github.com/OpenDisplay-org/py-opendisplay/commit/2dfd8461ae6e02fe3e01c3f5cbf3b22af8b12049))

## [2.5.0](https://github.com/OpenDisplay-org/py-opendisplay/compare/v2.4.0...v2.5.0) (2026-02-11)


### Features

* bump epaper-dithering version and expose tone compression option ([c7d3dd1](https://github.com/OpenDisplay-org/py-opendisplay/commit/c7d3dd1cde26c81883793686e019360741004039))

## [2.4.0](https://github.com/OpenDisplay-org/py-opendisplay/compare/v2.3.0...v2.4.0) (2026-02-09)


### Features

* bump epaper-dithering version to 0.5.1 ([9ff01ba](https://github.com/OpenDisplay-org/py-opendisplay/commit/9ff01bad1620937cac7d671a23037cbfa81451b9))

## [2.3.0](https://github.com/OpenDisplay-org/py-opendisplay/compare/v2.2.0...v2.3.0) (2026-02-04)


### Features

* **epaper-dithering:** bump version for corrected palette ([2a2d5ff](https://github.com/OpenDisplay-org/py-opendisplay/commit/2a2d5ff7a72b7cb49d54ab82581275af591df67f))

## [2.2.0](https://github.com/OpenDisplay-org/py-opendisplay/compare/v2.1.0...v2.2.0) (2026-02-03)


### Features

* **palettes:** add automatic measured palette selection ([ae35b26](https://github.com/OpenDisplay-org/py-opendisplay/commit/ae35b26fd83fcbc65ccd8444fc29b5a258b4e865))

## [2.1.0](https://github.com/OpenDisplay-org/py-opendisplay/compare/v2.0.0...v2.1.0) (2026-01-12)


### Features

* add device reboot command (0x000F) ([147371d](https://github.com/OpenDisplay-org/py-opendisplay/commit/147371d617e92e7cf3d425c86608641eeabeea7b))
* **config:** add device configuration writing with JSON import/export ([4665d98](https://github.com/OpenDisplay-org/py-opendisplay/commit/4665d98eccfdc90b419f092f43d0c03a34471860))

## [2.0.0](https://github.com/OpenDisplay-org/py-opendisplay/compare/v1.0.0...v2.0.0) (2026-01-11)


### ⚠ BREAKING CHANGES

* Dithering functionality moved to standalone epaper-dithering package

### Code Refactoring

* extract dithering to epaper-dithering package ([95aa3c1](https://github.com/OpenDisplay-org/py-opendisplay/commit/95aa3c1700cad438b36146443e01f1fb8bcb00f3))

## [1.0.0](https://github.com/OpenDisplay-org/py-opendisplay/compare/v0.3.0...v1.0.0) (2026-01-09)


### ⚠ BREAKING CHANGES

* **connection:** Removed get_device_lock from public API. The global per-device lock mechanism has been removed in favor of simpler single-instance usage pattern.

### Features

* **connection:** integrate bleak-retry-connector for reliable connections ([088c187](https://github.com/OpenDisplay-org/py-opendisplay/commit/088c187c32e6b6564ef5d12184dbe57976e60cf7))

## [0.3.0](https://github.com/OpenDisplay-org/py-opendisplay/compare/v0.2.1...v0.3.0) (2025-12-30)


### Features

* add sha to firmware version parsing ([a47d58e](https://github.com/OpenDisplay-org/py-opendisplay/commit/a47d58e07d20b232b65b56d74edef64477497a37))


### Bug Fixes

* fix compressed image upload with chunking ([5d1b48a](https://github.com/OpenDisplay-org/py-opendisplay/commit/5d1b48a3ce8e7fae27526fa1d7495f81ef0bd65d)), closes [#5](https://github.com/OpenDisplay-org/py-opendisplay/issues/5)


### Documentation

* add git commit SHA documentation ([0e2ef50](https://github.com/OpenDisplay-org/py-opendisplay/commit/0e2ef50b7b813e87aceaa7620e7759325dcce0e7))

## [0.2.1](https://github.com/OpenDisplay-org/py-opendisplay/compare/v0.2.0...v0.2.1) (2025-12-30)


### Bug Fixes

* correct advertisement data ([ec152ba](https://github.com/OpenDisplay-org/py-opendisplay/commit/ec152ba53ec7c543957db2b6f618f4485c927b68))


### Documentation

* improve README.md ([e90a612](https://github.com/OpenDisplay-org/py-opendisplay/commit/e90a6128fe20b1bbbfcbaa0b303c72e8ab5359d8))

## [0.2.0](https://github.com/OpenDisplay-org/py-opendisplay/compare/v0.1.1...v0.2.0) (2025-12-29)


### Features

* add more dithering algorithms ([1b2fc6a](https://github.com/OpenDisplay-org/py-opendisplay/commit/1b2fc6aeef3ef6c3b81e0c23855d38a61e00a62b))

## [0.1.1](https://github.com/OpenDisplay-org/py-opendisplay/compare/v0.1.0...v0.1.1) (2025-12-29)


### Bug Fixes

* add conftest ([673db99](https://github.com/OpenDisplay-org/py-opendisplay/commit/673db99bfa85608a2d5bcdea1a36d37b25e76b51))

## 0.1.0 (2025-12-29)


### Features

* add discovery function ([2760ef9](https://github.com/OpenDisplay-org/py-opendisplay/commit/2760ef913440b8689bdc6c39d09050fc5f757b64))

## 0.1.0 (2025-12-29)

### Features

* Initial release of py-opendisplay
* BLE device discovery with `discover_devices()` function
* Connect by device name or MAC address
* Automatic image upload with compression support
* Device interrogation and capability detection
* Image resize warnings for automatic resizing
* Support for multiple color schemes (BW, BWR, BWY, BWRY, BWGBRY, GRAYSCALE_4)
* Firmware version reading
* TLV config parsing for OpenDisplay protocol

### Documentation

* Quick start guide with examples
* API documentation
* Image resizing behavior documentation
