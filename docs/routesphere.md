# RouteSphere in the shared app shell

RouteSphere is the logistics domain pack under `domains/logistics/`. It uses the existing shared AI Core Engine, Streamlit shell, tenant-aware records, tool gateway, approval queue, audit trail and generic API. It is not a second application or a replacement for the existing EnterpriseX and AgentSphere domain packs.

## Demonstrable workflows

The domain ships deterministic synthetic shipments, drivers and vehicles for `acme` and `globex`. Its tool manifest currently covers:

- Shipment tracking, manifests and estimated arrival lookup.
- Shipment creation, driver/vehicle assignment, dispatch and approved rerouting.
- Simulated GPS-event ingestion with coordinate validation, tenant isolation and duplicate-event handling.
- Warehouse checkpoint scans, delivery completion with an external proof reference, and vehicle maintenance flags.
- Fleet availability summaries and a route-ordering demonstration using a nearest-neighbour distance heuristic.

Read tools use the shared schema/scope gateway. All state-changing tools are declared as writes and pause for approval; a different authorized user must approve. Domain compensation handlers restore supported prior state. Driver and customer reads are filtered to their assigned/customer-owned shipments, with the demo identity expected to match the seeded `DRV-` or `CUST-` identifier. The common `/v1/domain`, `/v1/tools`, `/v1/records`, `/v1/approvals` and audit endpoints continue to drive the generic UI.

## Demo identities and example IDs

Choose `customer_service` for general support, `dispatcher` for proposed operational changes, `fleet_planner` for a separate approver, `warehouse_operator` for scans, `driver` with user ID `DRV-101`, or `customer` with user ID `CUST-301`.

Example records include `SHP-5001` (in transit, Indore to Bhopal), `SHP-5002` (delivered) and `SHP-5003` (ready for assignment). Vehicles include `VEH-1001` and `VEH-1003`; available driver `DRV-103` can be paired with `VEH-1003` for the ready shipment.

## Run and verify

```sh
make test-domain DOMAIN=logistics
make demo-ui DOMAIN=logistics
make run-api DOMAIN=logistics
```

The tests exercise tenant and resource-level checks, lifecycle restrictions, separate approval, vehicle capacity, GPS idempotency, compensation, route estimates and input validation. Machine-readable tools and OpenAPI are exported under `docs/contracts/logistics/` by `make contracts`.

## Scope and production boundaries

This domain pack is a working assessment/demo slice inside the common shell; it is not a claim that all fifteen handbook assessments have been completed as an integrated production logistics platform. The current shared shell is Streamlit/Python rather than the brief's requested Next.js/Express/PostgreSQL multi-service architecture. Seed data is synthetic; GPS is not a device feed; ETA does not use live traffic; route sequencing is a simple heuristic; proof of delivery is represented by a reference rather than stored image/signature evidence; and the shared runtime store is SQLite. No external map, shipping, notification or identity provider is connected. The existing repository contains PostgreSQL schema artifacts but no production Postgres store implementation.

The handbook areas this first expansion demonstrates most directly are shipment/fleet/driver operations, route sequencing, tracking events, approval-gated dispatch/rerouting, warehouse checkpoints, proof references, maintenance flags, tool contracts, tests, tenant/role checks and graceful model independence. Real integrations, a fully normalized database and migrations, service separation, background jobs, a production-ready customer-facing dashboard and end-to-end observability/deployment evidence remain follow-on assessment work.
