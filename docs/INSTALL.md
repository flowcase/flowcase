# Installation Guide

This is a quick reference guide. For detailed instructions, see [SETUP.md](SETUP.md).

## Quick Installation

1. **Download and start Flowcase:**
   ```bash
   mkdir flowcase
   cd flowcase
   curl -fLO https://raw.githubusercontent.com/flowcase/flowcase/main/docker-compose.yml
   docker compose up -d
   ```

   In Windows PowerShell, type `curl.exe` instead of `curl`.

2. **Access:**
   - Open `http://localhost`
   - Create the admin account on the first-time setup page

## What Gets Installed

- Flowcase web application
- Nginx reverse proxy

Single sign-on and automatic HTTPS (Traefik, Authentik, PostgreSQL and Redis) are not part of this. They are an
optional add-on, see [authentik.md](authentik.md).

## Next Steps

- Read [SETUP.md](SETUP.md) for detailed configuration
- Configure Authentik (optional) - see [authentik.md](authentik.md)
- Create your first container/droplet
- Customize settings

## Troubleshooting

See [SETUP.md](SETUP.md#troubleshooting) for detailed troubleshooting.

Quick fixes:
```bash
# Check status
docker compose ps

# View logs
docker compose logs -f

# Restart
docker compose restart

# Reset (⚠️ deletes data)
docker compose down -v
docker compose up -d
```

