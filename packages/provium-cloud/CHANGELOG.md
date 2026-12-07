# Changelog

## [1.2.0](https://github.com/Project-Provium/provium/compare/provium-cloud-v1.1.0...provium-cloud-v1.2.0) (2026-12-02)


### Features

* **cloud:** accept caller-supplied run UUIDs idempotently ([1805beb](https://github.com/Project-Provium/provium/commit/1805beb630e3999ef92d7b753e6202160ec5cc22))


### Bug Fixes

* **cloud:** check local job lock support before starting workers ([d9777ce](https://github.com/Project-Provium/provium/commit/d9777ce7c976e0d1e870246241388cabcb9eae8e))
* **pipeline:** report missing S3 input artifacts during admission ([5c75178](https://github.com/Project-Provium/provium/commit/5c7517860efb30d8e53f13bf30a034becd4745b5))

## [1.1.0](https://github.com/Project-Provium/provium/compare/provium-cloud-v1.0.0...provium-cloud-v1.1.0) (2026-12-02)


### Features

* **cloud:** add a local process executor for pipeline jobs ([89ffdfe](https://github.com/Project-Provium/provium/commit/89ffdfef4a72e41d9e436394c405ef228ca5d67c))
* **cloud:** add a local process executor for pipeline jobs ([5e03b1b](https://github.com/Project-Provium/provium/commit/5e03b1b13d4813d3491a825b41c4f8f560d3bf2b))

## [1.0.0](https://github.com/Project-Provium/provium/compare/provium-cloud-v0.1.0...provium-cloud-v1.0.0) (2026-12-01)


### ⚠ BREAKING CHANGES

* **cloud:** Cloud management commands and CloudClient now require a running controller. Use provium cloud ACTION and configure the controller URL. Update worker images to support provium cloud worker.

### Features

* **cloud:** manage runs through a persistent REST controller ([2aea975](https://github.com/Project-Provium/provium/commit/2aea975e8acaa7a7db22591070da4c1d00da9ba6))

## 0.1.0 (2026-11-21)


### Features

* **cloud:** release AWS Batch orchestration package ([35ab673](https://github.com/Project-Provium/provium/commit/35ab6730f80d9feb2df4e1b3568065eccfc048a6))
* **cloud:** release AWS Batch orchestration package ([b861759](https://github.com/Project-Provium/provium/commit/b861759fd556c61dd46c341d99c2714864b84adc))
