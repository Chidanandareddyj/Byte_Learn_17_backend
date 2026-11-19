# Docker

This guide is folded into [README.md](./README.md).

On EC2, from `Byte_Learn_17_backend/`:

```bash
cp .env.example .env
docker compose up -d --build
docker compose logs -f worker renderer
```

The renderer is internal only (`expose: 8000`, no host ports). The worker talks to it at `http://renderer:8000` and waits for the renderer healthcheck.

The `job_queue` named volume must persist so in-flight render jobs survive restarts. Do not use `docker compose down -v` while jobs may be running.
