# Exposure service — stage 1

Build and start (no manual setup):

```
docker build -t exposure-stage-1 . && docker run --rm -e PORT=8080 -p 8080:8080 exposure-stage-1
```

The service listens on `$PORT`, keeps its journal in `/data` inside the container, and
replays it on start. `GET /health` answers `200` once ready.
