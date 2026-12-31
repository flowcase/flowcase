FROM python:3.11-slim

WORKDIR /flowcase

COPY config /flowcase/config
COPY models /flowcase/models
COPY nginx /flowcase/nginx
# /flowcase/nginx is hidden by a volume, upgrades copy the config from here
COPY nginx/default.conf /flowcase/config/nginx/default.conf
COPY routes /flowcase/routes
COPY static /flowcase/static
COPY templates /flowcase/templates
COPY utils /flowcase/utils
COPY __init__.py run.py gunicorn.conf.py /flowcase/
COPY requirements.txt /flowcase

# nft applies the firewall rules for "Block desktops from the LAN"
RUN apt-get update && apt-get install -y --no-install-recommends nftables && rm -rf /var/lib/apt/lists/*

# Install Python dependencies
RUN pip install --trusted-host pypi.python.org -r requirements.txt