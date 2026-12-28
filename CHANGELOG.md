# Changelog

## [0.4.1](https://github.com/totaldebug/luxmodbus/compare/0.4.0...0.4.1) (2026-12-28)


### Bug Fixes

* Detect and ignore mirrored hold data in extended input banks ([e8eb7a4](https://github.com/totaldebug/luxmodbus/commit/e8eb7a457c80ec78e6b80974c8302dfc53b973aa))
* Detect and ignore mirrored hold data in extended input banks ([a93bbd0](https://github.com/totaldebug/luxmodbus/commit/a93bbd0602cbe4cee2218a5e3f3a3b1c50fa0b81))

## [0.4.0](https://github.com/totaldebug/luxmodbus/compare/0.3.1...0.4.0) (2026-12-09)


### Features

* Add Modbus exception decoding, BMS 5000+ batteries, buttons, 7-day schedules, and voltage scaling ([89cbff2](https://github.com/totaldebug/luxmodbus/commit/89cbff2a95771e324f5f314a7d50e8d919696d28))
* Add Modbus exception decoding, BMS 5000+ batteries, buttons, 7-day schedules, and voltage scaling ([a96c276](https://github.com/totaldebug/luxmodbus/commit/a96c2766c578f47eff20e76eeffec3fda623b28c))
* Add Modbus TCP/RTU transports, auto-detect probe, and luxmodbus-dump CLI ([daabbc8](https://github.com/totaldebug/luxmodbus/commit/daabbc88c13ee5205787d0bf32398c644fdbf45e))
* Add Modbus TCP/RTU transports, auto-detect probe, and luxmodbus-dump CLI ([be03601](https://github.com/totaldebug/luxmodbus/commit/be03601ea8fca16c38105935f5a7b7a037f226c0))
* Fix live audit bugs, add missing hold registers, clock encode, and model-aware BMS scaling ([27779e6](https://github.com/totaldebug/luxmodbus/commit/27779e6065550bfb27a452c5180f8ea123f1e357))


### Bug Fixes

* Resolve ruff formatting, mypy test typing, and Python 3.12 probe test hang ([ffa0094](https://github.com/totaldebug/luxmodbus/commit/ffa0094cda7e89ffa24fe558302acffc5cd788a3))

## [0.3.1](https://github.com/totaldebug/luxmodbus/compare/0.3.0...0.3.1) (2026-07-01)


### Bug Fixes

* Correct battery_current scale to 0.1 A (reg 98) ([d55a154](https://github.com/totaldebug/luxmodbus/commit/d55a1548b7981cdf8584208fd15fcad45de93280))

## [0.3.0](https://github.com/totaldebug/luxmodbus/compare/0.2.0...0.3.0) (2026-06-29)


### Features

* Source EPS L1/L2 from 127/128, fix BMS scale, add model/firmware decode ([f87ee35](https://github.com/totaldebug/luxmodbus/commit/f87ee354cf21956172246cde89570eb9509a7d38))

## [0.2.0](https://github.com/totaldebug/luxmodbus/compare/0.1.0...0.2.0) (2026-06-29)


### Features

* Add status-code decoder and enable parity sensors by default ([51610af](https://github.com/totaldebug/luxmodbus/commit/51610af117c97d6223ce713b6b3623b3f9565d15))
* Map grid-support and peak-shaving hold registers (spec Table 8) ([f5801ef](https://github.com/totaldebug/luxmodbus/commit/f5801ef77936d5060538547e8e366c27a67f320e))

## [0.1.0](https://github.com/totaldebug/luxmodbus/compare/0.0.1...0.1.0) (2026-06-28)


### Features

* Add write path — request builders, encode_value, response unpacking ([f1e44fc](https://github.com/totaldebug/luxmodbus/commit/f1e44fc165cc3b29aede5a87164985334ac01911))
* Expand hold-register coverage from spec Table 8 ([048452e](https://github.com/totaldebug/luxmodbus/commit/048452efb6b196a4622423d175b3364be168cc27))
* Initial release ([c15d9ca](https://github.com/totaldebug/luxmodbus/commit/c15d9ca222b4f2c651d545a239ed2678e5d61a50))
* Map live-discovered hold registers, relax bounds to real hardware ([357db71](https://github.com/totaldebug/luxmodbus/commit/357db71eb2f57cd367b972d50310e7243aa91cbb))


### Bug Fixes

* Correct write_multi framing to spec Table 6 layout ([78924bc](https://github.com/totaldebug/luxmodbus/commit/78924bca4d107c6fcd082637a0ff04caecc5dea0))
