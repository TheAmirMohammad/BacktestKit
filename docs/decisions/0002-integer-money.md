# 0002: Integer fixed-point money and quantities

## Status
Accepted

## Context
Float accounting drifts (`0.1 + 0.2 != 0.3`). Over hundreds of thousands of fills the error is
small but it breaks exact replay hashes and exact accounting invariants.

## Decision
Prices are stored as integer ticks (`PRICE_SCALE = 10_000`), quantities as integer lots
(`QTY_SCALE = 10_000`), cash as `price * qty` in the product scale. Fees and slippage are rounded
once per fill, always against the trader. Floats appear only in reported metrics.

## Consequences
- Accounting identities (`equity - initial == realized + unrealized - fees`) hold exactly and are
  property-tested with hypothesis.
- Price precision is fixed at 4 decimals; instruments quoted finer (some FX, crypto) would need a
  per-instrument scale.
