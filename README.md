# Flask & Streamlit to Docker Microservices

`dockerize_services.py` scans a directory of Flask and Streamlit services (each containing a `run.sh`, `.venv`, `.env`, and `requirements.txt`) and encapsulates each service into an isolated Docker microservice with a root `docker-compose.yml` designed to sit behind your existing host Nginx.

## What it generates

For each discovered service directory (containing `run.sh`):
- **`Dockerfile`**: Uses `python:3.12-slim` (configurable), installs `requirements.txt` with layer caching, runs as a non-root `appuser`, adds a `HEALTHCHECK`, and rewrites the launch command from `run.sh` to bind to `0.0.0.0` (so Nginx/Docker port forwarding works).
- **`.dockerignore`**: Excludes `.venv/`, `venv/`, `.env`, `.env.*`, `__pycache__/`, `.git/`, and logs so host virtualenvs and secrets are never baked into the image.

At the root directory:
- **`docker-compose.yml`**: Defines each service with `env_file: ./<service>/.env`, `restart: unless-stopped`, and binds `127.0.0.1:<port>:<port>` so existing host Nginx `proxy_pass http://127.0.0.1:<port>` configurations continue working without changes.
- **`nginx-upstreams.conf`** *(optional, with `--nginx-snippet`)*: Reference Nginx `location` blocks (including WebSocket upgrade headers for Streamlit).

## Usage

```bash
# Preview what will be detected and generated without modifying files
python3 dockerize_services.py --root /path/to/services --dry-run

# Generate Dockerfile, .dockerignore, and docker-compose.yml
python3 dockerize_services.py --root /path/to/services

# Also generate an Nginx reference snippet
python3 dockerize_services.py --root /path/to/services --nginx-snippet

# Generate, build images, and start all microservices
python3 dockerize_services.py --root /path/to/services --up

# Process a single service directory
python3 dockerize_services.py --service /path/to/services/my-flask-app

# Overwrite existing Dockerfiles / docker-compose.yml
python3 dockerize_services.py --root /path/to/services --force
```
