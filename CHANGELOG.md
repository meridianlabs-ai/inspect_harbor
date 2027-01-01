# Changelog

## [1.1.0](https://github.com/meridianlabs-ai/inspect_harbor/compare/v1.0.2...v1.1.0) (2027-01-01)


### Security

* read only the host variables named in host_env_allow ([#320](https://github.com/meridianlabs-ai/inspect_harbor/issues/320)) ([84585d6](https://github.com/meridianlabs-ai/inspect_harbor/commit/84585d686831dd2fb01110e7ede4c81385313bcd))


### Features

* run separate-mode verifiers in their own sandbox ([#319](https://github.com/meridianlabs-ai/inspect_harbor/issues/319)) ([45953dc](https://github.com/meridianlabs-ai/inspect_harbor/commit/45953dcca782eca8941b1aadf73439b4e6e65233))


### Bug Fixes

* create /logs/agent before the solver runs ([#329](https://github.com/meridianlabs-ai/inspect_harbor/issues/329)) ([53d0992](https://github.com/meridianlabs-ai/inspect_harbor/commit/53d09923fd352232f1ab690ffa625540f8c0d73a))
* update Harbor registry tasks ([#290](https://github.com/meridianlabs-ai/inspect_harbor/issues/290)) ([5d2fb4f](https://github.com/meridianlabs-ai/inspect_harbor/commit/5d2fb4f2cb80c7007b5993829871969824392952))

## [1.0.2](https://github.com/meridianlabs-ai/inspect_harbor/compare/v1.0.1...v1.0.2) (2026-12-28)


### Security

* check git URLs and commits before they reach git ([#312](https://github.com/meridianlabs-ai/inspect_harbor/issues/312)) ([2460ca0](https://github.com/meridianlabs-ai/inspect_harbor/commit/2460ca0c8c5b7d0a9cb16720446deabc3f09c826))
* judge short-form mounts the same under any Unicode version ([#322](https://github.com/meridianlabs-ai/inspect_harbor/issues/322)) ([7df1973](https://github.com/meridianlabs-ai/inspect_harbor/commit/7df19730ffb6de2d459d61f4c3ab96f7a535ef89))
* keep verifier keys out of eval logs ([#287](https://github.com/meridianlabs-ai/inspect_harbor/issues/287)) ([ce0a7a2](https://github.com/meridianlabs-ai/inspect_harbor/commit/ce0a7a2a192d91506445b1635171b2ddd3d35075))
* validate hub names and descriptions in generated tasks ([#268](https://github.com/meridianlabs-ai/inspect_harbor/issues/268)) ([8620564](https://github.com/meridianlabs-ai/inspect_harbor/commit/86205645018c538b1c7ff8b53dd1b530cf7793ba))
* validate hub task identifiers and archive paths ([#272](https://github.com/meridianlabs-ai/inspect_harbor/issues/272)) ([06c4f67](https://github.com/meridianlabs-ai/inspect_harbor/commit/06c4f67e829bc499c4dcd110465c50fa4b5813bd))


### Bug Fixes

* accept task directories with a docker_image and no environment/ ([#281](https://github.com/meridianlabs-ai/inspect_harbor/issues/281)) ([c04bc31](https://github.com/meridianlabs-ai/inspect_harbor/commit/c04bc315a10bf87a1d5917b33f6865db91eb52c4))
* keep hub downloads working when writers share a cache on Windows ([#316](https://github.com/meridianlabs-ai/inspect_harbor/issues/316)) ([f4f2ea0](https://github.com/meridianlabs-ai/inspect_harbor/commit/f4f2ea0b0d8603026661f5ece832c27671f8ed06))
* read and write text files as UTF-8 on every host ([#314](https://github.com/meridianlabs-ai/inspect_harbor/issues/314)) ([4ab77a9](https://github.com/meridianlabs-ai/inspect_harbor/commit/4ab77a97284a3e4ab393ffa34e593690556f7108))
* read compose paths on a Windows host as Compose reads them there ([#317](https://github.com/meridianlabs-ai/inspect_harbor/issues/317)) ([3c45f00](https://github.com/meridianlabs-ai/inspect_harbor/commit/3c45f00a75c8178336789a22a9d26c2b6bbc5094))
* refuse multi-service environments on Modal ([#288](https://github.com/meridianlabs-ai/inspect_harbor/issues/288)) ([5a98485](https://github.com/meridianlabs-ai/inspect_harbor/commit/5a98485ca9d3973a8d847d4bd2d2c6ff14e99337))
* require a grant for compose keys that reach past the task ([#299](https://github.com/meridianlabs-ai/inspect_harbor/issues/299)) ([9f6a89b](https://github.com/meridianlabs-ai/inspect_harbor/commit/9f6a89bef2fdd5728f33d23b23d3965b4bc56bb6))
* require inspect-ai &gt;=0.3.289 ([#273](https://github.com/meridianlabs-ai/inspect_harbor/issues/273)) ([b97c911](https://github.com/meridianlabs-ai/inspect_harbor/commit/b97c9116f6fc32502c1d7e446b6a07c2645f3d5b))
* run a test script without a shebang under bash, as Harbor does ([#255](https://github.com/meridianlabs-ai/inspect_harbor/issues/255)) ([d468fc5](https://github.com/meridianlabs-ai/inspect_harbor/commit/d468fc58fcb5fb06f32f24f1424a6860456c0601))
* run compose tasks the way Harbor layers them ([#283](https://github.com/meridianlabs-ai/inspect_harbor/issues/283)) ([baedf3b](https://github.com/meridianlabs-ai/inspect_harbor/commit/baedf3b048b7aa1a49a9664bee1fc73eb2ab72f0))
* run the default agent's tools as the task's agent user ([#300](https://github.com/meridianlabs-ai/inspect_harbor/issues/300)) ([f15e5c9](https://github.com/meridianlabs-ai/inspect_harbor/commit/f15e5c91215cea2479309c85c33e2a87fb9b8b39))
* substitute compose variables into parsed values, as Compose does ([#301](https://github.com/meridianlabs-ai/inspect_harbor/issues/301)) ([14b0458](https://github.com/meridianlabs-ai/inspect_harbor/commit/14b0458712541972cd751846d89907706b8ba1b8))
* update Harbor registry tasks ([#214](https://github.com/meridianlabs-ai/inspect_harbor/issues/214)) ([27b721e](https://github.com/meridianlabs-ai/inspect_harbor/commit/27b721e945d3a0c0c271731d328bbadeaeea2669))
* warn when the oracle's solution script exits with a non-zero code ([#321](https://github.com/meridianlabs-ai/inspect_harbor/issues/321)) ([3d2b19b](https://github.com/meridianlabs-ai/inspect_harbor/commit/3d2b19b95cefaf3dc0b87888069ad6ee978fd1f2))

## [1.0.1](https://github.com/meridianlabs-ai/inspect_harbor/compare/v1.0.0...v1.0.1) (2026-12-08)


### Bug Fixes

* update Harbor registry tasks ([#184](https://github.com/meridianlabs-ai/inspect_harbor/issues/184)) ([600386c](https://github.com/meridianlabs-ai/inspect_harbor/commit/600386c6e1e5ea4ab88766dce78becb4c80b1db3))
* update Harbor registry tasks ([#192](https://github.com/meridianlabs-ai/inspect_harbor/issues/192)) ([f21d5f7](https://github.com/meridianlabs-ai/inspect_harbor/commit/f21d5f760a6c9467ad1e3d4a8e91344697d619e0))
* update Harbor registry tasks ([#193](https://github.com/meridianlabs-ai/inspect_harbor/issues/193)) ([794ec64](https://github.com/meridianlabs-ai/inspect_harbor/commit/794ec648445dfce5162c10ff39ba7a691497264f))
* update Harbor registry tasks ([#197](https://github.com/meridianlabs-ai/inspect_harbor/issues/197)) ([3acfd95](https://github.com/meridianlabs-ai/inspect_harbor/commit/3acfd95883b8e6215ae6e8ecc4c56d7277ea1612))
* update Harbor registry tasks ([#198](https://github.com/meridianlabs-ai/inspect_harbor/issues/198)) ([9b8216d](https://github.com/meridianlabs-ai/inspect_harbor/commit/9b8216d54a01e107c7c35fc53949977fbe59ae79))
* update Harbor registry tasks ([#201](https://github.com/meridianlabs-ai/inspect_harbor/issues/201)) ([6f5d6d0](https://github.com/meridianlabs-ai/inspect_harbor/commit/6f5d6d075c359d21be5ffe61302237c5b425f797))
* update Harbor registry tasks ([#202](https://github.com/meridianlabs-ai/inspect_harbor/issues/202)) ([e3a0d9b](https://github.com/meridianlabs-ai/inspect_harbor/commit/e3a0d9bc738e77739792ca06ad7bbb1d845c8da6))
* update Harbor registry tasks ([#203](https://github.com/meridianlabs-ai/inspect_harbor/issues/203)) ([aaa7917](https://github.com/meridianlabs-ai/inspect_harbor/commit/aaa791720e7c6da8319b15382539c38d2d353cbe))
* update Harbor registry tasks ([#207](https://github.com/meridianlabs-ai/inspect_harbor/issues/207)) ([1dbd166](https://github.com/meridianlabs-ai/inspect_harbor/commit/1dbd166ee963b814b9bf34a06cfcb832b05914c3))
* update Harbor registry tasks ([#209](https://github.com/meridianlabs-ai/inspect_harbor/issues/209)) ([60bc038](https://github.com/meridianlabs-ai/inspect_harbor/commit/60bc03883e17465ec9e143e24e6a4a892a333c1d))
* update Harbor registry tasks ([#212](https://github.com/meridianlabs-ai/inspect_harbor/issues/212)) ([8b5379d](https://github.com/meridianlabs-ai/inspect_harbor/commit/8b5379dac92ff532eca4b6ec223e0de9eb826221))

## [1.0.0](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.7.6...v1.0.0) (2026-09-23)


### ⚠ BREAKING CHANGES

* drop the harbor dependency with an independent task adapter ([#174](https://github.com/meridianlabs-ai/inspect_harbor/issues/174))
* inspect_harbor no longer depends on the `harbor` package; it loads Harbor tasks with its own adapter. What changes for existing users:

### Features

* drop the harbor dependency with an independent task adapter ([#174](https://github.com/meridianlabs-ai/inspect_harbor/issues/174)) ([1434b78](https://github.com/meridianlabs-ai/inspect_harbor/commit/1434b78d804b91ab95d2f329e24eae8ab4620c95))


### Bug Fixes

* built images are tagged `hb__<environment content hash>` as Harbor ([1434b78](https://github.com/meridianlabs-ai/inspect_harbor/commit/1434b78d804b91ab95d2f329e24eae8ab4620c95))
* dataset filters (`dataset_task_names`, ([1434b78](https://github.com/meridianlabs-ai/inspect_harbor/commit/1434b78d804b91ab95d2f329e24eae8ab4620c95))
* the verifier script is exec'd directly so its shebang picks the ([1434b78](https://github.com/meridianlabs-ai/inspect_harbor/commit/1434b78d804b91ab95d2f329e24eae8ab4620c95))
* update Harbor registry tasks ([#172](https://github.com/meridianlabs-ai/inspect_harbor/issues/172)) ([4b7b0ea](https://github.com/meridianlabs-ai/inspect_harbor/commit/4b7b0eaaf26798664798755903fdb29fae2e58a1))
* update Harbor registry tasks ([#175](https://github.com/meridianlabs-ai/inspect_harbor/issues/175)) ([b92372b](https://github.com/meridianlabs-ai/inspect_harbor/commit/b92372b73e5a8dc1258d1e5156328ecc4b92bf00))

## [0.7.6](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.7.5...v0.7.6) (2026-09-21)


### Bug Fixes

* run verifier.collect commands before scoring ([#155](https://github.com/meridianlabs-ai/inspect_harbor/issues/155)) ([b3084e0](https://github.com/meridianlabs-ai/inspect_harbor/commit/b3084e00095e950571d381f602484a2f75592dc3))
* update Harbor registry tasks ([#160](https://github.com/meridianlabs-ai/inspect_harbor/issues/160)) ([87bcc48](https://github.com/meridianlabs-ai/inspect_harbor/commit/87bcc48fcbd4d3f2d7e54e20c6221869b0e2eeb5))
* update Harbor registry tasks ([#162](https://github.com/meridianlabs-ai/inspect_harbor/issues/162)) ([a0f6d51](https://github.com/meridianlabs-ai/inspect_harbor/commit/a0f6d519c75234b0fdfac02504e9ecc2d232b612))
* update Harbor registry tasks ([#168](https://github.com/meridianlabs-ai/inspect_harbor/issues/168)) ([9cdf112](https://github.com/meridianlabs-ai/inspect_harbor/commit/9cdf112b4fe5f8a345cbead9105cf962113de17b))

## [0.7.5](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.7.4...v0.7.5) (2026-08-31)


### Bug Fixes

* update Harbor registry tasks ([#157](https://github.com/meridianlabs-ai/inspect_harbor/issues/157)) ([51be170](https://github.com/meridianlabs-ai/inspect_harbor/commit/51be170968e236c664d738355975f777db1419d5))
* update Harbor registry tasks ([#159](https://github.com/meridianlabs-ai/inspect_harbor/issues/159)) ([af32983](https://github.com/meridianlabs-ai/inspect_harbor/commit/af3298319f62268337879d897f9d3c7cc9c9bc59))

## [0.7.4](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.7.3...v0.7.4) (2026-08-24)


### Bug Fixes

* require inspect-ai &gt;=0.3.259 (compose restart/stdin_open/tty support) ([#150](https://github.com/meridianlabs-ai/inspect_harbor/issues/150)) ([41d1e7a](https://github.com/meridianlabs-ai/inspect_harbor/commit/41d1e7a57ce249bb0a7abb3f40c9fb326d0b28c5))
* support harbor 0.21 and 0.22 ([#156](https://github.com/meridianlabs-ai/inspect_harbor/issues/156)) ([0db8871](https://github.com/meridianlabs-ai/inspect_harbor/commit/0db88713dc87b9ed7c04243c559853825e3df2c6))
* update Harbor registry tasks ([#152](https://github.com/meridianlabs-ai/inspect_harbor/issues/152)) ([93798e5](https://github.com/meridianlabs-ai/inspect_harbor/commit/93798e5943788803102c114c75e955860ffdc901))
* update Harbor registry tasks ([#153](https://github.com/meridianlabs-ai/inspect_harbor/issues/153)) ([5660f94](https://github.com/meridianlabs-ai/inspect_harbor/commit/5660f94d1827e41772dc8f9a5a69b3a0b5a65e77))

## [0.7.3](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.7.2...v0.7.3) (2026-08-17)


### Bug Fixes

* update Harbor registry tasks ([#145](https://github.com/meridianlabs-ai/inspect_harbor/issues/145)) ([bf76a95](https://github.com/meridianlabs-ai/inspect_harbor/commit/bf76a95169c1f38f3e3043ab7f9b0dbfeb9b1614))

## [0.7.2](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.7.1...v0.7.2) (2026-08-05)


### Bug Fixes

* update Harbor registry tasks ([#143](https://github.com/meridianlabs-ai/inspect_harbor/issues/143)) ([71cae5d](https://github.com/meridianlabs-ai/inspect_harbor/commit/71cae5d5dd57366b60eac6a67264a4de74c57d0d))

## [0.7.1](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.7.0...v0.7.1) (2026-08-03)


### Bug Fixes

* update Harbor registry tasks ([#141](https://github.com/meridianlabs-ai/inspect_harbor/issues/141)) ([a79801c](https://github.com/meridianlabs-ai/inspect_harbor/commit/a79801c596bfa62e5b3428c26d19ebc93c544eb2))

## [0.7.0](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.6.4...v0.7.0) (2026-07-30)


### Features

* map task.toml healthcheck to the compose service healthcheck ([#139](https://github.com/meridianlabs-ai/inspect_harbor/issues/139)) ([65cf775](https://github.com/meridianlabs-ai/inspect_harbor/commit/65cf7759b9decf4849a17f3e14a98af8e5fc0cf1))


### Bug Fixes

* update Harbor registry tasks ([#136](https://github.com/meridianlabs-ai/inspect_harbor/issues/136)) ([1ee0baf](https://github.com/meridianlabs-ai/inspect_harbor/commit/1ee0bafcbdf9a85584667cfdc8cbabe0077fccfc))
* update Harbor registry tasks ([#138](https://github.com/meridianlabs-ai/inspect_harbor/issues/138)) ([0c49b4c](https://github.com/meridianlabs-ai/inspect_harbor/commit/0c49b4c43d45e7acd9dd417551309c4dc23e4c0c))
* update Harbor registry tasks ([#140](https://github.com/meridianlabs-ai/inspect_harbor/issues/140)) ([65ce83d](https://github.com/meridianlabs-ai/inspect_harbor/commit/65ce83d06e1beeaaa09eeb1c3cfcb967130796c3))

## [0.6.4](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.6.3...v0.6.4) (2026-07-22)


### Bug Fixes

* update Harbor registry tasks ([#134](https://github.com/meridianlabs-ai/inspect_harbor/issues/134)) ([470088e](https://github.com/meridianlabs-ai/inspect_harbor/commit/470088efc7823c98620ea8be69aa20680b95d0cf))

## [0.6.3](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.6.2...v0.6.3) (2026-07-21)


### Bug Fixes

* update Harbor registry tasks ([#131](https://github.com/meridianlabs-ai/inspect_harbor/issues/131)) ([c08185c](https://github.com/meridianlabs-ai/inspect_harbor/commit/c08185c8b3add1e6bc1df2486350365f15eb1a10))
* update Harbor registry tasks ([#133](https://github.com/meridianlabs-ai/inspect_harbor/issues/133)) ([da5c110](https://github.com/meridianlabs-ai/inspect_harbor/commit/da5c11083fa5f4b3baa514e907690553b577bffa))

## [0.6.2](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.6.1...v0.6.2) (2026-07-14)


### Bug Fixes

* update Harbor registry tasks ([#125](https://github.com/meridianlabs-ai/inspect_harbor/issues/125)) ([be2a743](https://github.com/meridianlabs-ai/inspect_harbor/commit/be2a7436935a7a21ae52c9611cfdc9870636f736))


### Documentation

* add contributing guide ([#123](https://github.com/meridianlabs-ai/inspect_harbor/issues/123)) ([79df692](https://github.com/meridianlabs-ai/inspect_harbor/commit/79df6924d2bdb5a253a609071cf3e7516b4da3ce))

## [0.6.1](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.6.0...v0.6.1) (2026-07-13)


### Bug Fixes

* update Harbor registry tasks ([#120](https://github.com/meridianlabs-ai/inspect_harbor/issues/120)) ([448d207](https://github.com/meridianlabs-ai/inspect_harbor/commit/448d2076094585c2fe679881f77e5eac44e28405))

## [0.6.0](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.5.17...v0.6.0) (2026-07-10)


### Features

* upgrade to harbor 0.17.1 ([#113](https://github.com/meridianlabs-ai/inspect_harbor/issues/113)) ([b8cc099](https://github.com/meridianlabs-ai/inspect_harbor/commit/b8cc09909acace47e7770df6cb72134a73328de6))


### Bug Fixes

* update Harbor registry tasks ([#115](https://github.com/meridianlabs-ai/inspect_harbor/issues/115)) ([78542ff](https://github.com/meridianlabs-ai/inspect_harbor/commit/78542fff0a10b7f4bd920167dfe249088e2e82ab))
* update Harbor registry tasks ([#117](https://github.com/meridianlabs-ai/inspect_harbor/issues/117)) ([e8ca6db](https://github.com/meridianlabs-ai/inspect_harbor/commit/e8ca6db286194d0095a4388972cb16e54d581e1f))

## [0.5.17](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.5.16...v0.5.17) (2026-07-08)


### Bug Fixes

* update Harbor registry tasks ([#111](https://github.com/meridianlabs-ai/inspect_harbor/issues/111)) ([086f0e7](https://github.com/meridianlabs-ai/inspect_harbor/commit/086f0e777f455f2ae2a3a5e45439360e0774f9bc))

## [0.5.16](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.5.15...v0.5.16) (2026-07-07)


### Bug Fixes

* update Harbor registry tasks ([#109](https://github.com/meridianlabs-ai/inspect_harbor/issues/109)) ([d6e891b](https://github.com/meridianlabs-ai/inspect_harbor/commit/d6e891bc1342740ee0b46ef9622053c21fecd8a5))

## [0.5.15](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.5.14...v0.5.15) (2026-07-06)


### Bug Fixes

* update Harbor registry tasks ([#107](https://github.com/meridianlabs-ai/inspect_harbor/issues/107)) ([3700667](https://github.com/meridianlabs-ai/inspect_harbor/commit/3700667e9a8cd453c3887db8300aa1b4c37b125c))

## [0.5.14](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.5.13...v0.5.14) (2026-07-02)


### Bug Fixes

* update Harbor registry tasks ([#104](https://github.com/meridianlabs-ai/inspect_harbor/issues/104)) ([4f45606](https://github.com/meridianlabs-ai/inspect_harbor/commit/4f456061cd50d2b9901431aff5c90e129084d23a))

## [0.5.13](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.5.12...v0.5.13) (2026-06-29)


### Bug Fixes

* update Harbor registry tasks ([#102](https://github.com/meridianlabs-ai/inspect_harbor/issues/102)) ([ed03ca3](https://github.com/meridianlabs-ai/inspect_harbor/commit/ed03ca3deec1a596c7c11eb48e37e09ca6422fa0))

## [0.5.12](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.5.11...v0.5.12) (2026-06-22)


### Bug Fixes

* update Harbor registry tasks ([#100](https://github.com/meridianlabs-ai/inspect_harbor/issues/100)) ([63f0939](https://github.com/meridianlabs-ai/inspect_harbor/commit/63f09394ba375fccd31b687759c954d6683fba57))

## [0.5.11](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.5.10...v0.5.11) (2026-06-18)


### Bug Fixes

* update Harbor registry tasks ([#98](https://github.com/meridianlabs-ai/inspect_harbor/issues/98)) ([a19a048](https://github.com/meridianlabs-ai/inspect_harbor/commit/a19a048ea924fe2ae035f2ebe30c2e914c98de29))

## [0.5.10](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.5.9...v0.5.10) (2026-06-17)


### Bug Fixes

* update Harbor registry tasks ([#96](https://github.com/meridianlabs-ai/inspect_harbor/issues/96)) ([1ecadcc](https://github.com/meridianlabs-ai/inspect_harbor/commit/1ecadcc061352b1c0c43cd65363f1d5bfc83d2ee))

## [0.5.9](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.5.8...v0.5.9) (2026-06-15)


### Bug Fixes

* update Harbor registry tasks ([#94](https://github.com/meridianlabs-ai/inspect_harbor/issues/94)) ([1376705](https://github.com/meridianlabs-ai/inspect_harbor/commit/1376705c03818672a2c01eeec040d8eff2091c91))

## [0.5.8](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.5.7...v0.5.8) (2026-06-12)


### Bug Fixes

* update Harbor registry tasks ([#92](https://github.com/meridianlabs-ai/inspect_harbor/issues/92)) ([779bd58](https://github.com/meridianlabs-ai/inspect_harbor/commit/779bd5856edc81de0e66f6996af2e6954d95517f))

## [0.5.7](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.5.6...v0.5.7) (2026-06-08)


### Bug Fixes

* update Harbor registry tasks ([#89](https://github.com/meridianlabs-ai/inspect_harbor/issues/89)) ([bd47cb4](https://github.com/meridianlabs-ai/inspect_harbor/commit/bd47cb41d66f875f0220fd475833ddd7efd4b78d))

## [0.5.6](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.5.5...v0.5.6) (2026-06-03)


### Bug Fixes

* **converters:** correct network isolation + resolve task env vars ([#87](https://github.com/meridianlabs-ai/inspect_harbor/issues/87)) ([d06950d](https://github.com/meridianlabs-ai/inspect_harbor/commit/d06950d3475212ea83c92c2a6b28ed3ba4472522))

## [0.5.5](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.5.4...v0.5.5) (2026-06-01)


### Bug Fixes

* update Harbor registry tasks ([#84](https://github.com/meridianlabs-ai/inspect_harbor/issues/84)) ([61192ad](https://github.com/meridianlabs-ai/inspect_harbor/commit/61192ad9b9257d3e92d7aa38c3ee2a68a6f51290))

## [0.5.4](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.5.3...v0.5.4) (2026-05-20)


### Bug Fixes

* stable docker image tags so repeat eval runs reuse the cached image ([#82](https://github.com/meridianlabs-ai/inspect_harbor/issues/82)) ([749ba78](https://github.com/meridianlabs-ai/inspect_harbor/commit/749ba78bf437b18f1cf29d4b86b4daf3b1c6a9c8))

## [0.5.3](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.5.2...v0.5.3) (2026-05-18)


### Bug Fixes

* update Harbor registry tasks ([#79](https://github.com/meridianlabs-ai/inspect_harbor/issues/79)) ([3c3c9f8](https://github.com/meridianlabs-ai/inspect_harbor/commit/3c3c9f8ce7af9cafe1906d0a09a392968f9af12f))

## [0.5.2](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.5.1...v0.5.2) (2026-05-12)


### Bug Fixes

* update Harbor registry tasks ([#76](https://github.com/meridianlabs-ai/inspect_harbor/issues/76)) ([660d5ca](https://github.com/meridianlabs-ai/inspect_harbor/commit/660d5caaecbe0696fc43a632d0444c633a6b3d09))


### Documentation

* add post-merge publish step to nightly-pr-triage skill ([#78](https://github.com/meridianlabs-ai/inspect_harbor/issues/78)) ([fc9ad48](https://github.com/meridianlabs-ai/inspect_harbor/commit/fc9ad4888c356be282f21490506650981b76da85))

## [0.5.1](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.5.0...v0.5.1) (2026-05-08)


### Bug Fixes

* add title to overrides ([#73](https://github.com/meridianlabs-ai/inspect_harbor/issues/73)) ([cd5c1dc](https://github.com/meridianlabs-ai/inspect_harbor/commit/cd5c1dc5715c21f5f6f44dc1514cace789c9e1bf))
* split description into desc + desc_trunc in registry-listing.yml ([#71](https://github.com/meridianlabs-ai/inspect_harbor/issues/71)) ([0154d4a](https://github.com/meridianlabs-ai/inspect_harbor/commit/0154d4a163aa197aae6262e3cecba52d4c8dad7f))
* update Harbor registry tasks ([#74](https://github.com/meridianlabs-ai/inspect_harbor/issues/74)) ([4a399d1](https://github.com/meridianlabs-ai/inspect_harbor/commit/4a399d1be3fe6b75b26fc3a74fd90826d1da4676))

## [0.5.0](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.4.18...v0.5.0) (2026-05-07)


### Features

* migrate to Harbor 0.6 with self-service registry ([#69](https://github.com/meridianlabs-ai/inspect_harbor/issues/69)) ([7838993](https://github.com/meridianlabs-ai/inspect_harbor/commit/7838993b85b7b8229246fa70f85466be31443e16))

## [0.4.18](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.4.17...v0.4.18) (2026-04-27)


### Bug Fixes

* update Harbor registry tasks ([#67](https://github.com/meridianlabs-ai/inspect_harbor/issues/67)) ([f7e8364](https://github.com/meridianlabs-ai/inspect_harbor/commit/f7e836452508d52d75e35c769c9da025a32a687a))


### Documentation

* searchable registry listing + per-benchmark landing pages ([#65](https://github.com/meridianlabs-ai/inspect_harbor/issues/65)) ([ccbda21](https://github.com/meridianlabs-ai/inspect_harbor/commit/ccbda21ae9d201f15ad02f2d306b9020ca971683))

## [0.4.17](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.4.16...v0.4.17) (2026-04-21)


### Bug Fixes

* embed Harbor URL in each task's docstring ([#64](https://github.com/meridianlabs-ai/inspect_harbor/issues/64)) ([b76d374](https://github.com/meridianlabs-ai/inspect_harbor/commit/b76d374e9370673004b5d39b4cb4a242f01fb12f))
* restore registry tracker and repoint docs URLs to new Harbor site ([#61](https://github.com/meridianlabs-ai/inspect_harbor/issues/61)) ([cc00228](https://github.com/meridianlabs-ai/inspect_harbor/commit/cc002285fe4e5fe03e73ef098cfd8ae833c8f3df))

## [0.4.16](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.4.15...v0.4.16) (2026-04-08)


### Bug Fixes

* apply resource overrides only to default service ([#56](https://github.com/meridianlabs-ai/inspect_harbor/issues/56)) ([ea5e86f](https://github.com/meridianlabs-ai/inspect_harbor/commit/ea5e86f5676c80f114969c555df68ff182ba953d))

## [0.4.15](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.4.14...v0.4.15) (2026-04-01)


### Bug Fixes

* pin harbor&lt;0.3.0 and bump inspect-ai&gt;=0.3.201 ([#52](https://github.com/meridianlabs-ai/inspect_harbor/issues/52)) ([0cb0a46](https://github.com/meridianlabs-ai/inspect_harbor/commit/0cb0a4682af660990b7ac73fc2a8ce627f682479))

## [0.4.14](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.4.13...v0.4.14) (2026-03-30)


### Bug Fixes

* update Harbor registry tasks ([#50](https://github.com/meridianlabs-ai/inspect_harbor/issues/50)) ([5f49ac9](https://github.com/meridianlabs-ai/inspect_harbor/commit/5f49ac99f33c88ce89ed791b9dd3e7ad992c4347))

## [0.4.13](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.4.12...v0.4.13) (2026-03-25)


### Bug Fixes

* pin litellm&lt;1.82.7 to block compromised versions ([#48](https://github.com/meridianlabs-ai/inspect_harbor/issues/48)) ([5e7328b](https://github.com/meridianlabs-ai/inspect_harbor/commit/5e7328b73601dad3e1f77e944b23dfbaf20609ac))
* update Harbor registry tasks ([#47](https://github.com/meridianlabs-ai/inspect_harbor/issues/47)) ([10752d5](https://github.com/meridianlabs-ai/inspect_harbor/commit/10752d53c39d74b0d9f075bfa7ffc4eb71ec9020))

## [0.4.12](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.4.11...v0.4.12) (2026-03-24)


### Bug Fixes

* update Harbor registry tasks ([#45](https://github.com/meridianlabs-ai/inspect_harbor/issues/45)) ([dc25090](https://github.com/meridianlabs-ai/inspect_harbor/commit/dc2509029c67dd389971a7db826c303e484358c4))

## [0.4.11](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.4.10...v0.4.11) (2026-03-18)


### Bug Fixes

* enforce network mode & handle variable expansion ([#43](https://github.com/meridianlabs-ai/inspect_harbor/issues/43)) ([3858da2](https://github.com/meridianlabs-ai/inspect_harbor/commit/3858da2ebc6bee99e2c5211af62156344d376e52))

## [0.4.10](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.4.9...v0.4.10) (2026-03-16)


### Bug Fixes

* enforce allow_internet network mode in compose-file path ([#42](https://github.com/meridianlabs-ai/inspect_harbor/issues/42)) ([14bdc24](https://github.com/meridianlabs-ai/inspect_harbor/commit/14bdc24750b646eb98a55ad619631546d9a0dbd2))
* update Harbor registry tasks ([#40](https://github.com/meridianlabs-ai/inspect_harbor/issues/40)) ([290c0ca](https://github.com/meridianlabs-ai/inspect_harbor/commit/290c0cad0c158b16a0d09840f4f59f2aa4ef7efa))

## [0.4.9](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.4.8...v0.4.9) (2026-03-11)


### Bug Fixes

* update Harbor registry tasks ([#38](https://github.com/meridianlabs-ai/inspect_harbor/issues/38)) ([47dd23f](https://github.com/meridianlabs-ai/inspect_harbor/commit/47dd23fc45be4d129a49262c57f41aa402f4859e))

## [0.4.8](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.4.7...v0.4.8) (2026-03-05)


### Bug Fixes

* update Harbor registry tasks ([#36](https://github.com/meridianlabs-ai/inspect_harbor/issues/36)) ([ec31a18](https://github.com/meridianlabs-ai/inspect_harbor/commit/ec31a18c970b6d4ced2c12d2e6f903d7775a333f))

## [0.4.7](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.4.6...v0.4.7) (2026-03-03)


### Bug Fixes

* update Harbor registry tasks ([#34](https://github.com/meridianlabs-ai/inspect_harbor/issues/34)) ([e810779](https://github.com/meridianlabs-ai/inspect_harbor/commit/e810779be81fccce70bbfb120cb54feb50a5e159))

## [0.4.6](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.4.5...v0.4.6) (2026-03-02)


### Bug Fixes

* update Harbor registry tasks ([#32](https://github.com/meridianlabs-ai/inspect_harbor/issues/32)) ([fd04b4a](https://github.com/meridianlabs-ai/inspect_harbor/commit/fd04b4aa68969701c4ab4d67001e9b0db4e7b512))

## [0.4.5](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.4.4...v0.4.5) (2026-02-24)


### Bug Fixes

* update Harbor registry tasks ([#29](https://github.com/meridianlabs-ai/inspect_harbor/issues/29)) ([9252db7](https://github.com/meridianlabs-ai/inspect_harbor/commit/9252db775f65cb41e5083ee1c4b89745f0972353))

## [0.4.4](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.4.3...v0.4.4) (2026-02-23)


### Bug Fixes

* update Harbor registry tasks ([#27](https://github.com/meridianlabs-ai/inspect_harbor/issues/27)) ([663915c](https://github.com/meridianlabs-ai/inspect_harbor/commit/663915c903a2ac64a78354c2d10c1a0c3fff8062))

## [0.4.3](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.4.2...v0.4.3) (2026-02-18)


### Bug Fixes

* Update Harbor Registry Tasks ([#25](https://github.com/meridianlabs-ai/inspect_harbor/issues/25)) ([7c8e394](https://github.com/meridianlabs-ai/inspect_harbor/commit/7c8e394a983e0c3bf48111167481ef23ad359c75))

## [0.4.2](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.4.1...v0.4.2) (2026-02-14)


### Documentation

* add credits section to README ([#22](https://github.com/meridianlabs-ai/inspect_harbor/issues/22)) ([2621ac7](https://github.com/meridianlabs-ai/inspect_harbor/commit/2621ac7245cef755db93c3856ddc928292d4fb70))

## [0.4.1](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.4.0...v0.4.1) (2026-02-12)


### Documentation

* improve REGISTRY.md table formatting and highlight featured datasets ([#20](https://github.com/meridianlabs-ai/inspect_harbor/issues/20)) ([8d995aa](https://github.com/meridianlabs-ai/inspect_harbor/commit/8d995aabba94ac59e6db234584645e915762930a))

## [0.4.0](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.3.0...v0.4.0) (2026-02-12)


### Features

* add autogenerated REGISTRY.md with dataset catalog ([#19](https://github.com/meridianlabs-ai/inspect_harbor/issues/19)) ([f643583](https://github.com/meridianlabs-ai/inspect_harbor/commit/f643583b6d116ba6ff1d4dbd5148202054cf6ea1))
* add static task generation from Harbor registry ([#14](https://github.com/meridianlabs-ai/inspect_harbor/issues/14)) ([801fcb4](https://github.com/meridianlabs-ai/inspect_harbor/commit/801fcb4b024381f3f8b15128ee9e0697e2458e5b))


### Bug Fixes

* add RELEASE_PLEASE_TOKEN to update-registry workflow ([#16](https://github.com/meridianlabs-ai/inspect_harbor/issues/16)) ([3cd9ebc](https://github.com/meridianlabs-ai/inspect_harbor/commit/3cd9ebc34db41bd495c61e7d22e544b295084d94))
* remove timestamp from generated tasks ([#18](https://github.com/meridianlabs-ai/inspect_harbor/issues/18)) ([08ffc96](https://github.com/meridianlabs-ai/inspect_harbor/commit/08ffc962d75bd2131118790e1bc030d820a1813a))

## [0.3.0](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.2.0...v0.3.0) (2026-02-11)


### Features

* add resource override parameters to harbor() task ([#11](https://github.com/meridianlabs-ai/inspect_harbor/issues/11)) ([e765c4c](https://github.com/meridianlabs-ai/inspect_harbor/commit/e765c4c26952773a8b10817f3f53ebc43e7321c8))

## [0.2.0](https://github.com/meridianlabs-ai/inspect_harbor/compare/v0.1.1...v0.2.0) (2026-02-10)


### Features

* simplify harbor() API by removing solver parameter ([#7](https://github.com/meridianlabs-ai/inspect_harbor/issues/7)) ([37ef434](https://github.com/meridianlabs-ai/inspect_harbor/commit/37ef434a522f77366ca9b94f23425ef08cf8bc0a))


### Bug Fixes

* add RELEASE_PLEASE_TOKEN to release workflow ([#8](https://github.com/meridianlabs-ai/inspect_harbor/issues/8)) ([f99615c](https://github.com/meridianlabs-ai/inspect_harbor/commit/f99615c187206f36d0f746d5dfdd21f77589a970))

## 0.1.0 (2026-02-10)

### Features

* Initial release of inspect_harbor
* Inspect AI interface to Harbor tasks
* Support for Harbor task execution and evaluation
* Integration with Inspect AI evaluation registry

### Documentation

* Add comprehensive README with usage examples
* Add project documentation and setup instructions

### Miscellaneous

* Set up CI/CD with GitHub Actions
* Add test suite with pytest
* Configure code quality tools (ruff, pyright)
* Add pre-commit hooks
