# Flowcase Setup Guide

This guide provides detailed instructions for setting up Flowcase, including both basic and advanced configurations with Authentik authentication.

## Table of Contents

- [Prerequisites](#prerequisites)
- [Installation](#installation)
- [Configuration](#configuration)
- [Accessing Flowcase](#accessing-flowcase)
- [Authentik Integration (Optional)](#authentik-integration-optional)
- [Upgrading](#upgrading)
- [Troubleshooting](#troubleshooting)

## Prerequisites

Before installing Flowcase, ensure you have:

1. **Docker** (version 20.10 or later)
   - Download: https://www.docker.com/get-started
   - Verify: `docker --version`

2. **Docker Compose** (version 2.0 or later)
   - Usually included with Docker Desktop
   - Verify: `docker compose version`

3. **System Requirements:**
   - At least 2GB RAM
   - 10GB free disk space
   - Network access for downloading images

4. **Permissions:**
   - Linux/Mac: User in `docker` group or `sudo` access
   - Windows: Docker Desktop running with WSL2

## Installation

### Step 1: Download the Compose file

```bash
mkdir flowcase
cd flowcase
curl -fLO https://raw.githubusercontent.com/flowcase/flowcase/main/docker-compose.yml
```

In Windows PowerShell, type `curl.exe` instead of `curl`.

You only need the full repository for the [Authentik setup](authentik.md) or to build Flowcase from source.

### Step 2: Start Flowcase

```bash
docker compose up -d
```

The `-d` flag runs containers in detached mode (background).

### Step 3: Create the admin account

Open `http://localhost`. On first visit Flowcase shows a setup page where you
choose the admin username and password. Do this right after starting, since
whoever opens the page first creates the admin. To check progress or errors:

```bash
docker compose logs -f
```

## Configuration

### Environment Variables

> These variables are only needed for the optional Traefik + Authentik overlay. A plain `docker compose up -d` needs no `.env`.

| Variable | Description | Example | Required |
|----------|-------------|---------|----------|
| `DOMAIN` | Your domain name | `localhost` or `flowcase.example.com` | Yes |
| `ADMIN_EMAIL` | Email for Let's Encrypt notifications | `admin@example.com` | Yes |
| `CA_SERVER` | ACME certificate authority | Staging: `https://acme-staging-v02.api.letsencrypt.org/directory`<br>Production: `https://acme-v02.api.letsencrypt.org/directory` | Yes |
| `PG_PASS` | PostgreSQL database password | Secure random string | Yes |
| `AUTHENTIK_SECRET_KEY` | Authentik secret key | Secure random string (min 32 chars) | Yes |
| `PG_USER` | PostgreSQL username | `authentik` (default) | No |
| `PG_DB` | PostgreSQL database name | `authentik` (default) | No |
| `AUTHENTIK_IMAGE` | Authentik Docker image | `ghcr.io/goauthentik/server` (default) | No |
| `AUTHENTIK_TAG` | Authentik version tag | `2025.6.4` (default) | No |

### Docker Compose Configuration

The main `docker-compose.yml` includes:
- **Flowcase Web**: Main application server
- **Nginx**: Reverse proxy for Flowcase

The optional `docker-compose.authentik.yml` adds:
- **Traefik**: Reverse proxy and load balancer
- **Authentik**: Identity provider (optional authentication)

### Enabling Authentik

The default `docker-compose.yml` runs only Flowcase (web + nginx). Traefik and
Authentik are an optional overlay. See [authentik.md](authentik.md)
for the full steps. It needs the full repository, not just `docker-compose.yml`; in short:

```bash
docker compose -f docker-compose.yml -f docker-compose.authentik.yml up -d
```

The overlay turns on the Traefik middleware and the `--traefik-authentik` flag
together, so you do not edit `docker-compose.yml` by hand.

### Desktop Isolation

Every desktop gets its own Docker network, `flowcase_generated_<id>`, which only nginx joins. Desktops cannot reach each other or the web app directly. These networks use addresses from `198.18.0.0/15`.

Desktops can still reach your LAN and the Docker host. To stop that, turn on **Block desktops from the LAN and the Docker host** in the admin panel under Settings. It applies at once to all desktops that have their own network, and it blocks:

- `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `100.64.0.0/10` and `169.254.0.0/16`, except DNS (port 53), because most hosts use a DNS server on the LAN
- every address of the Docker host
- all IPv6

It does not block:

- a LAN that uses public IP addresses
- the additional `lan_` or `vlan_` network of a droplet. Desktops that share one can also reach each other there
- VNC, RDP and SSH droplets, which only connect to the server you set

The option adds an nftables table named `flowcase` to the Docker host, so the host needs a Linux kernel with nftables.

## Accessing Flowcase

### Without Authentik (Default)

1. **Access the application:**
   - `http://localhost` (for HTTPS, put your own reverse proxy in front or use the Authentik setup)

2. **First visit:** create the admin account on the setup page, then sign in with it.
   Additional users can be added from the admin panel.

### With Authentik Enabled

1. **Access Authentik Admin Panel:**
   - URL: `https://authentik.localhost` (or `https://authentik.yourdomain.com`)
   - Default username: `akadmin`
   - Password: Check terminal logs or reset via command

2. **Access Flowcase:**
   - URL: `https://localhost` (or your domain)
   - You'll be redirected to Authentik for authentication
   - After login, you'll access Flowcase

## Authentik Integration (Optional)

Authentik provides enterprise-grade authentication and authorization. Follow these steps to enable it:

### Step 1: Access Authentik Admin

1. Navigate to `https://authentik.localhost` (or your domain)
2. Log in with default credentials:
   - Username: `akadmin`
   - Password: Check your terminal logs for the initial password

### Step 2: Create Proxy Provider

1. Go to **Applications → Providers**
2. Click **Create** → **Proxy Provider**
3. Configure:
   - **Name**: `Flowcase Proxy`
   - **Authorization flow**: Select default authorization flow
   - **External host**: `https://localhost` (or your domain)
   - **Internal host**: `http://flowcase-nginx:80`
   - **Forward auth (single application)**: ✅ Enabled
   - **Forward auth (domain)**: Leave empty
   - **Cookie domain**: Leave empty
4. Click **Create**

### Step 3: Create Application

1. Go to **Applications → Applications**
2. Click **Create**
3. Configure:
   - **Name**: `Flowcase`
   - **Slug**: `flowcase` (auto-generated)
   - **Provider**: Select `Flowcase Proxy`
   - **Launch URL**: `https://localhost` (or your domain)
4. Click **Create**

### Step 4: Configure Outpost

1. Go to **Applications → Outposts**
2. Find the default outpost (or create one)
3. Edit the outpost:
   - **Name**: `Default Outpost`
   - **Integration**: `Docker`
   - **Type**: `Proxy`
   - **Applications**: Select `Flowcase`
   - **Configuration**: Ensure it's enabled
4. Click **Update**

### Step 5: Enable Authentik Middleware and Flag

Start with the overlay, which sets both together:

```bash
docker compose -f docker-compose.yml -f docker-compose.authentik.yml up -d
```

### Step 6: Create Users in Authentik

1. Go to **Directory → Users**
2. Click **Create**
3. Add users that match Flowcase usernames
4. Assign users to groups as needed

### Step 7: Test Authentication

1. Navigate to `https://localhost` (or your domain)
2. You should be redirected to Authentik login
3. After successful login, you'll access Flowcase

## Upgrading

```bash
docker compose pull
docker compose up -d
```

On start, Flowcase upgrades its database. Before that it saves the old one as `data/flowcase-before-<version>.db`. If the upgrade fails, the database stays as it was and `docker compose logs web` shows why.

If you edited `nginx/default.conf` in the nginx volume and the new version changes that file, your copy is kept as `default.conf.old`. Add your changes again.

### To per-desktop networks

Add the `sysctls` lines of the `nginx` service from the new `docker-compose.yml` to yours. They stop nginx from routing between desktops. Desktops that were open during the upgrade stay on the shared network, and the LAN option does not cover them. Destroy them and start new ones.

### From 0.4.0

Download the new `docker-compose.yml` first (see [Step 1](#step-1-download-the-compose-file)), into the same folder. Then run the commands above.

If Docker says that `flowcase_default_network` has an incorrect label, close all desktops, then run `docker compose down` and `docker network rm flowcase_default_network` and start again.

### From 0.2.0 or 0.3.0

These versions ran as one container without Compose. Close all desktops, then remove the old container and network:

```bash
docker rm -f <old flowcase container>
docker network rm flowcase_default_network
```

Follow [Step 1](#step-1-download-the-compose-file), then copy your old data folder in before the first start:

```bash
docker compose create
docker compose cp /path/to/your/data/. web:/flowcase/data
docker compose up -d
```

Versions before 0.2.0 cannot be upgraded.

### After upgrading from 0.4.0 or older

- Users, passwords, groups, droplets and registries are kept. Everyone can still use the droplets they could use before.
- Desktops that were open during the upgrade no longer connect. Destroy them and start new ones.
- If a droplet no longer starts, edit it and change its image tag to the new version.
- Persistent profiles are now Docker volumes, so they start empty. The old files are still on the host. To move them, let the user start the droplet once and destroy it, find the new volume with `docker volume ls --filter name=flowcase_profile_`, then copy the files:

  ```bash
  docker run --rm -v /old/profile/folder:/from:ro -v <volume name>:/to alpine cp -a /from/. /to/
  ```

  In 0.2.0 the old folder is `profiles/<droplet id>/<user id>` in your data folder.

### Going back

Restore the saved database, then set `image:` in `docker-compose.yml` to the version you had. Changes made since the upgrade are lost, and open desktops are removed:

```bash
docker compose down
docker compose run --rm --no-deps web cp data/flowcase-before-<version>.db data/flowcase.db
```

## Troubleshooting

### Container Won't Start

**Check logs:**
```bash
docker compose logs
```

**Common issues:**
- Missing environment variables (Authentik setup only): Ensure `.env` file exists with all required variables
- Port conflicts: Check if ports 80/443 are already in use
- Insufficient resources: Ensure Docker has enough RAM/CPU allocated

### Can't Access Application

**Without Authentik:**
- Try `http://localhost` instead of `https://localhost`
- Check if containers are running: `docker compose ps`
- Check nginx logs: `docker compose logs nginx`

**With Authentik:**
- Ensure Authentik is configured (see [Authentik Integration](#authentik-integration-optional))
- Check Authentik logs: `docker compose logs authentik_server`
- Make sure you started with both `-f` files (see [Enabling Authentik](#enabling-authentik)). Plain `docker compose up -d` does not use Authentik

### Certificate Warnings

For localhost development, certificate warnings are expected. To fix:
1. Use a proper domain name
2. Update `DOMAIN` in `.env`
3. Ensure DNS points to your server
4. Use production CA_SERVER

### Database Connection Issues

**Reset database:**
```bash
docker compose down -v
docker compose up -d
```

⚠️ **Warning**: This will delete all data!

### Authentik "Not Found" Error

This means Authentik is intercepting requests but the proxy provider isn't configured:
1. Follow [Authentik Integration](#authentik-integration-optional) steps
2. Or go back to running without Authentik. Do not only remove the middleware: anyone could then log in as any user
   ```bash
   docker compose -f docker-compose.yml -f docker-compose.authentik.yml down
   docker compose up -d
   ```

### Reset Authentik Admin Password

```bash
docker compose exec authentik_server ak create_admin
```

### View Application Logs

```bash
# All services
docker compose logs -f

# Specific service
docker compose logs -f web
docker compose logs -f nginx
docker compose logs -f traefik
```

### Restart Services

```bash
# Restart all
docker compose restart

# Restart specific service
docker compose restart web
docker compose restart nginx
```

### Stop Flowcase

```bash
docker compose down
```

### Remove Everything (Including Data)

```bash
docker compose down -v
```

⚠️ **Warning**: This permanently deletes all data!

## Production Deployment

### Security Checklist

- [ ] Change all default passwords
- [ ] Use strong `PG_PASS` and `AUTHENTIK_SECRET_KEY`
- [ ] Use production `CA_SERVER`
- [ ] Configure proper domain name
- [ ] Enable Authentik for authentication
- [ ] Set up firewall rules
- [ ] Configure backups
- [ ] Enable monitoring/logging
- [ ] Review and update security settings

### Recommended Production Settings

```env
DOMAIN=flowcase.yourdomain.com
ADMIN_EMAIL=admin@yourdomain.com
CA_SERVER=https://acme-v02.api.letsencrypt.org/directory
PG_PASS=<strong-random-password-32-chars>
AUTHENTIK_SECRET_KEY=<strong-random-key-50-chars>
```

### Backup

**Database backup:**
```bash
docker compose exec postgresql pg_dump -U authentik authentik > backup.sql
```

**Restore:**
```bash
docker compose exec -T postgresql psql -U authentik authentik < backup.sql
```

## Getting Help

- **Documentation**: Check this guide and README.md
- **Issues**: Open an issue on GitHub
- **Security**: See SECURITY.md for security-related concerns

## Next Steps

After setup:
1. Log in with the admin account you created
2. Create your first droplet/container
3. Configure user permissions
4. Set up Authentik (optional but recommended)
5. Customize settings as needed

Enjoy using Flowcase! 🎉

