# Running OSRM for Quantbit Routing Optimization

The app only needs an `osrm-routed` URL. Where it runs is your choice. Until one is set, Routing Settings uses **Haversine** (straight line x detour factor), which needs no server.

## 1. Get map data
Download an `.osm.pbf` for your region (for example from Geofabrik) into an empty folder, say `/srv/osrm/data/region.osm.pbf`.

## 2. Prepare it (once per map update). Use MLD, not CH
MLD answers the `/table` matrix calls the planner makes, and it can take traffic speed files later (`osrm-customize --segment-speed-file`).

```
osrm-extract   -p profiles/car.lua region.osm.pbf
osrm-partition region.osrm
osrm-customize region.osrm
```

## 3. Run it
```
osrm-routed --algorithm mld --max-table-size 1000 region.osrm      # listens on :5000
```
`--max-table-size` must be at least the **OSRM Matrix Chunk** in Routing Settings (default 100; the planner splits bigger plans).

### With Docker (optional, only a convenience)
```
docker run -t -v /srv/osrm/data:/data ghcr.io/project-osrm/osrm-backend osrm-extract   -p /opt/car.lua /data/region.osm.pbf
docker run -t -v /srv/osrm/data:/data ghcr.io/project-osrm/osrm-backend osrm-partition /data/region.osrm
docker run -t -v /srv/osrm/data:/data ghcr.io/project-osrm/osrm-backend osrm-customize /data/region.osrm
docker run -d -p 5000:5000 -v /srv/osrm/data:/data ghcr.io/project-osrm/osrm-backend osrm-routed --algorithm mld --max-table-size 1000 /data/region.osrm
```

### Without Docker
Build from source (https://github.com/Project-OSRM/osrm-backend, needs cmake, Boost, Lua, TBB) or use a packaged binary, then run steps 2 and 3.

## 4. Point the app at it
Routing Settings: Matrix Provider = OSRM, OSRM Base URL = `http://<host>:5000`. Keep "Fall back to Haversine" on so a server outage does not stop planning (the plan records that it fell back).

## Trucks
OSRM serves one profile per server. For truck rules (height, weight, hazmat) copy `car.lua` to `truck.lua`, edit it, run a second server on another port, and set that URL for the plan. Do not use the public demo server (`router.project-osrm.org`) beyond a smoke test: it forbids production use and is rate limited.

## Traffic later
Add a provider class (see `engine/providers/traffic_stub.py`) and register it with the `quantbit_routing_providers` hook. Nothing else changes. OSRM itself can also take periodic speed files through `osrm-customize --segment-speed-file`.
