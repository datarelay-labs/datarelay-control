# Shared deterministic business dataset

Fixed-seed generator (`seed=42`) emitting the same logical entities across transports.

## Generate

```bash
cd e2e
npm run lab:business-data:generate
# or
python3 lab/business-data/generate_business_dataset.py
```

## Fixture files

Generated per transport: `postgres/shared_business_seed.sql`, `s3/*`, `sftp/*`,
`http/*` / `wiremock-files/*` and `webhook/events.ndjson`. Load them into the local
native fixtures out of band (seeding is not automated).

## Tests

```bash
npm run lab:business-data:test
npm run lab:wiremock-stateful:test
npm run lab:local-coverage:test
```

Canonical IDs (examples): `customer-001`, `order-001`, `product-001`.

Allowed cross-source differences: transport metadata, ordering (unless sorted),
webhook subset size, product-added source fields.
