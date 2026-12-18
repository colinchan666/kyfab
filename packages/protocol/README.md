# Kyfab protocol

> Status: contract v0.1 is being reviewed for parallel implementation.  
> The W2 contract cut provides generated OpenAPI 3.1, JSON Schema, AsyncAPI, fixtures, and mocks for independent development. The contract is validated and frozen at W4 after the M1 PoC.

The current normative contract is [Interface contracts](../../docs/architecture/interface-contracts.md). Supporting definitions:

- [Domain glossary](../../docs/architecture/domain-glossary.md)
- [State machines](../../docs/architecture/state-machines.md)
- [Data model](../../docs/architecture/data-model.md)
- [Development standards](../../docs/engineering/development-standards.md)

Rules:

- Do not hand-edit generated protocol artifacts; regenerate them from the contract definitions.
- Do not introduce fields, states, message types, or endpoints outside the contract.
- DRI: A owns the protocol infrastructure and common envelopes; B owns Agent, runtime, and message contracts; C owns task, authorization, and knowledge contracts; D consumes the contracts in the client.
- Breaking changes require a contract version bump and a migration/compatibility note.
