# RouteSphere — logistics operations in Streamlit

RouteSphere is a focused Streamlit application for shipment tracking and fleet operations. It is adapted from the RouteSphere logistics domain in [`app_shell`](https://github.com/shobhit75/app_shell) and retains the shared engine's tenant-scoped records, tool permissions, approval queue, audit trail, synthetic data, and optional AI assistant.

## Run locally

Python 3.10+ is recommended.

```bash
python -m venv .venv
source .venv/bin/activate           # Windows: .venv\\Scripts\\activate
pip install -r requirements.txt
streamlit run app.py
```

The root `app.py` configures the logistics domain and in-process API automatically. No separate API server or API key is required for the demo. The mock assistant and operational workflows work without an external model provider.

Alternatively, use the provided Make targets:

```bash
make install
make test-domain DOMAIN=logistics
make demo-ui DOMAIN=logistics
```

The default Makefile domain is `logistics`.

## Streamlit Community Cloud

1. Select this repository (`shobhit75/sl_route`) in Streamlit Community Cloud.
2. Set the **Main file path** to `app.py`.
3. Deploy. No secrets are needed for the synthetic-data demo.

The demo uses an ephemeral SQLite store. Its data can reset when the hosting process restarts; do not use it for real operational records.

## Demo identities

Choose a tenant (`acme` or `globex`) and an operational role in the sidebar. For an identity-scoped driver or customer view, use `DRV-101` or `CUST-301` as the user ID. The dispatcher can propose operational changes; a separately authorized fleet planner can approve them.

Example shipments: `SHP-5001` (in transit, Indore to Bhopal), `SHP-5002` (delivered), and `SHP-5003` (ready for assignment). Example vehicles include `VEH-1001` and `VEH-1003`; `DRV-103` is an available driver for the ready shipment.

## Included workflows

- Shipment status, manifest, and ETA lookup.
- Shipment creation, driver/vehicle assignment, dispatch, and rerouting.
- Simulated GPS event ingestion with validation and duplicate-event handling.
- Warehouse checkpoint scans, delivery completion references, and maintenance flags.
- Fleet availability and heuristic route ordering.
- Role- and tenant-scoped access, approval-gated writes, audit, and supported compensation.

## Limits and safety

All seeded records are synthetic. GPS and ETA are simulated, route ordering is a simple heuristic, and proof of delivery is stored as a reference rather than image/signature evidence. No live maps, carriers, notifications, or identity provider are connected. This is a demo and assessment slice, not a production dispatch system. Do not enter real customer, driver, shipment, or credential data.

To run the regression suite:

```bash
pip install -r requirements-dev.txt
make test-domain DOMAIN=logistics
```

See [`docs/routesphere.md`](docs/routesphere.md) for detailed domain scope and [`docs/API.md`](docs/API.md) for the API surface.
