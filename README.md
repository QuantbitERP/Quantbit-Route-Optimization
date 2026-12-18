# Quantbit Routing Optimization

Route planning (pickup-and-delivery VRP) for Frappe sites. Optional add-on: it works alone and lights up an integration for each host app it finds.

- **Engine** (`engine/`): OR-Tools solver. It reads a time and distance matrix from a swappable provider (Haversine, OSRM, and a reserved hook for traffic sources).
- **Adapters** (`adapters/`): where jobs and vehicles come from and what an accepted plan creates. The **TMS** adapter loads open Transport Jobs and creates draft Transport Trips. It is enabled on every `bench migrate` only if `quantbit_3pl` is installed.
- **DocTypes**: Routing Settings, Route Plan Run (with Job, Vehicle, Result Stop and Unassigned tables).

Install: `bench get-app <repo>`, `bench --site <site> install-app quantbit_routing_optimization`, `bench --site <site> migrate`.
OSRM setup: `quantbit_routing_optimization/docs/OSRM_SETUP.md`. Tests: `python -m unittest quantbit_routing_optimization.tests.test_engine`.

Extension points (in any app's hooks.py): `quantbit_routing_providers`, `quantbit_routing_adapters`.
