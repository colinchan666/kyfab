# Contributing

Kyfab is in repository bootstrap. **External code contributions are not open yet.**

Before external contributions open, the project must publish:

- the final source-available license;
- the CLA process (ICLA for individuals and CCLA for organizations);
- the commercial-license and branding-waiver process;
- contributor, security, and community guidelines.

Every external contributor will be required to sign a CLA. A DCO-only sign-off will not be sufficient. The CLA must allow the project owner to relicense and commercially license contributions; the final text will be reviewed by counsel.

Do not include code from Multica, DeepSeek Harness proprietary optional payloads, or any other code whose license is incompatible with the project's final licensing model.

DSH upstream contributions are separate and follow the upstream MIT project's contribution process.

For now, maintainers should keep changes small, document decisions in `docs/adr/`, and avoid committing secrets, local paths, API keys, certificates, or private deployment configuration.

The Phase 1 parallel-development baseline is documented in the [development standards](docs/engineering/development-standards.md), [architecture overview](docs/architecture/overview.md), and [interface contracts](docs/architecture/interface-contracts.md). Contract changes require review from the owning module DRI.
