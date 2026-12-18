# 0001. Pin the Phase 1 DSH baseline to v0.3.0-rc.4

- Status: Accepted
- Date: 2026-12-18

## Context

Kyfab's Phase 1 desktop client is based on a DSH Desktop enterprise distribution. DSH is under active development and its upstream README states that compatibility-breaking changes are expected.

The Phase 1 client distribution, DSH Adapter, Agent Node bridge, and compatibility tests need one known dependency version.

## Decision

Phase 1 pins the DSH baseline to **v0.3.0-rc.4** across:

- DSH Desktop distribution and bundled DSH runtime;
- the workbench bundle and shell patch tests;
- the DSH Adapter and Agent Node bridge;
- Windows/macOS enterprise distribution builds.

Upgrades to a newer DSH version require an ADR update and a compatibility regression, and must not be treated as automatic dependency updates.

## Consequences

- Development environments must run the pinned version when validating Phase 1 behavior.
- The upstream DSH version/tag and the thin fork's patch base must be recorded in the repository before implementation.
- DSH's MIT license, copyright notices, and third-party notices must be preserved for the pinned distribution.
- Shell patches and workbench bundle integration must be regression-tested when DSH changes.
