#!/usr/bin/env python3
"""Discover Flask and Streamlit services (with run.sh, .venv, .env, requirements.txt)
and encapsulate each into a Docker microservice with Dockerfile, .dockerignore,
and a root docker-compose.yml compatible with an existing host Nginx reverse proxy.
"""

from __future__ import annotations

import argparse
import os
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable


DEFAULT_PYTHON_VERSION = "3.12"
DEFAULT_STREAMLIT_PORT = 8501
DEFAULT_FLASK_PORT = 5000
DEFAULT_GUNICORN_PORT = 8000

DOCKERIGNORE_CONTENT = """\
.venv/
venv/
env/
.env
.env.*
__pycache__/
*.py[cod]
*$py.class
*.pyo
*.pyd
.Python
.git/
.gitignore
.pytest_cache/
.mypy_cache/
.ruff_cache/
*.log
Dockerfile
docker-compose*.yml
.dockerignore
"""


@dataclass
class ServiceSpec:
    name: str
    path: Path
    service_type: str  # "streamlit", "flask", "gunicorn", "python"
    port: int
    cmd: list[str]
    has_requirements: bool
    has_env: bool
    has_venv: bool
    warnings: list[str] = field(default_factory=list)


def sanitize_service_name(name: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "-", name.strip().lower()).strip("-_")
    return cleaned or "service"


def parse_env_file(env_path: Path) -> dict[str, str]:
    env_vars: dict[str, str] = {}
    if not env_path.is_file():
        return env_vars
    for raw_line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        env_vars[key] = value
    return env_vars


def _strip_shell_wrappers(tokens: list[str]) -> list[str]:
    """Strip common run.sh prefixes like nohup, env, .venv/bin/ prefixes, and trailing &."""
    if not tokens:
        return tokens
    if tokens[-1] == "&":
        tokens = tokens[:-1]
    while tokens and tokens[0] in ("nohup", "exec"):
        tokens = tokens[1:]
    if not tokens:
        return tokens
    # Normalize .venv/bin/foo or /abs/path/.venv/bin/foo -> foo
    exe = tokens[0]
    if "/bin/" in exe:
        tokens = [Path(exe).name, *tokens[1:]]
    return tokens


def _extract_run_lines(run_sh: Path) -> tuple[list[str], dict[str, str]]:
    """Return candidate command lines and inline env vars from run.sh."""
    raw_text = run_sh.read_text(encoding="utf-8", errors="replace")
    # Join backslash-continued lines
    joined = re.sub(r"\\\r?\n", " ", raw_text)
    inline_env: dict[str, str] = {}
    commands: list[str] = []

    for raw_line in joined.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        # Handle inline exports
        if line.startswith("export "):
            rest = line[len("export ") :].strip()
            if "=" in rest:
                k, v = rest.split("=", 1)
                inline_env[k.strip()] = v.strip().strip("'\"")
            continue
        # Handle chained commands like `source .venv/bin/activate && streamlit run app.py`
        parts = [p.strip() for p in re.split(r"\s*&&\s*|\s*;\s*", line) if p.strip()]
        for part in parts:
            if re.match(r"^(set\s+[-+]|cd\s+|source\s+|\.\s+|mkdir\s+|echo\s+|pip\s+install)", part):
                continue
            commands.append(part)

    return commands, inline_env


def _parse_flag_value(tokens: list[str], flags: tuple[str, ...]) -> str | None:
    for idx, tok in enumerate(tokens):
        for flag in flags:
            if tok == flag and idx + 1 < len(tokens):
                return tokens[idx + 1]
            if tok.startswith(f"{flag}="):
                return tok.split("=", 1)[1]
    return None


def _remove_flags(tokens: list[str], flags_with_values: tuple[str, ...]) -> list[str]:
    result: list[str] = []
    skip_next = False
    for tok in tokens:
        if skip_next:
            skip_next = False
            continue
        matched = False
        for flag in flags_with_values:
            if tok == flag:
                skip_next = True
                matched = True
                break
            if tok.startswith(f"{flag}="):
                matched = True
                break
        if not matched:
            result.append(tok)
    return result


def _parse_port_from_bind(bind_val: str | None) -> int | None:
    if not bind_val:
        return None
    m = re.search(r":(\d+)$", bind_val.strip())
    if m:
        return int(m.group(1))
    if bind_val.isdigit():
        return int(bind_val)
    return None


def inspect_service(service_dir: Path) -> ServiceSpec | None:
    run_sh = service_dir / "run.sh"
    if not run_sh.is_file():
        return None

    name = sanitize_service_name(service_dir.name)
    has_requirements = (service_dir / "requirements.txt").is_file()
    has_env = (service_dir / ".env").is_file()
    has_venv = (service_dir / ".venv").is_dir() or (service_dir / "venv").is_dir()
    warnings: list[str] = []

    if not has_requirements:
        warnings.append("Missing requirements.txt; container will not install pip dependencies.")

    env_vars = parse_env_file(service_dir / ".env")
    commands, inline_env = _extract_run_lines(run_sh)
    merged_env = {**env_vars, **inline_env}

    # Pick the primary app-launching command
    chosen_tokens: list[str] = []
    for cmd_str in commands:
        try:
            tokens = shlex.split(cmd_str)
        except ValueError:
            tokens = cmd_str.split()
        # Extract leading KEY=VAL env assignments
        while tokens and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=.*", tokens[0]):
            k, v = tokens[0].split("=", 1)
            merged_env[k] = v
            tokens = tokens[1:]
        tokens = _strip_shell_wrappers(tokens)
        if not tokens:
            continue
        joined_cmd = " ".join(tokens)
        if any(kw in joined_cmd for kw in ("streamlit", "gunicorn", "flask", "waitress", ".py")):
            chosen_tokens = tokens
            break
    if not chosen_tokens and commands:
        try:
            chosen_tokens = _strip_shell_wrappers(shlex.split(commands[-1]))
        except ValueError:
            chosen_tokens = _strip_shell_wrappers(commands[-1].split())

    if not chosen_tokens:
        warnings.append("Could not detect launch command in run.sh; defaulting to `python app.py`.")
        chosen_tokens = ["python", "app.py"]

    exe = chosen_tokens[0]
    args = chosen_tokens[1:]

    # Detect `python -m streamlit ...` or `python -m flask ...` or `python -m gunicorn ...`
    if exe.startswith("python") and len(args) >= 2 and args[0] == "-m":
        exe = args[1]
        args = args[2:]

    env_port = int(merged_env["PORT"]) if merged_env.get("PORT", "").isdigit() else None

    if exe == "streamlit" or (len(args) >= 1 and args[0] == "run" and "streamlit" in " ".join(chosen_tokens)):
        service_type = "streamlit"
        port_str = _parse_flag_value(args, ("--server.port", "-p"))
        port = int(port_str) if (port_str and port_str.isdigit()) else (env_port or DEFAULT_STREAMLIT_PORT)
        clean_args = _remove_flags(args, ("--server.address", "--server.headless", "--server.port"))
        cmd = [
            "streamlit",
            *clean_args,
            f"--server.port={port}",
            "--server.address=0.0.0.0",
            "--server.headless=true",
        ]
    elif exe == "gunicorn":
        service_type = "gunicorn"
        bind_val = _parse_flag_value(args, ("-b", "--bind"))
        port = _parse_port_from_bind(bind_val) or env_port or DEFAULT_GUNICORN_PORT
        clean_args = _remove_flags(args, ("-b", "--bind"))
        cmd = ["gunicorn", "--bind", f"0.0.0.0:{port}", *clean_args]
    elif exe == "flask":
        service_type = "flask"
        port_str = _parse_flag_value(args, ("-p", "--port"))
        port = (
            int(port_str)
            if (port_str and port_str.isdigit())
            else (
                int(merged_env["FLASK_RUN_PORT"])
                if merged_env.get("FLASK_RUN_PORT", "").isdigit()
                else (env_port or DEFAULT_FLASK_PORT)
            )
        )
        clean_args = _remove_flags(args, ("-h", "--host", "-p", "--port"))
        if "FLASK_APP" in merged_env and "--app" not in clean_args and "-A" not in clean_args:
            cmd = ["flask", "--app", merged_env["FLASK_APP"], *clean_args, "--host=0.0.0.0", f"--port={port}"]
        else:
            cmd = ["flask", *clean_args, "--host=0.0.0.0", f"--port={port}"]
    else:
        service_type = "flask" if (service_dir / "app.py").is_file() else "python"
        port_str = _parse_flag_value(args, ("-p", "--port"))
        port = int(port_str) if (port_str and port_str.isdigit()) else (env_port or DEFAULT_FLASK_PORT)
        normalized_exe = "python" if exe.startswith("python") else exe
        cmd = [normalized_exe, *args]
        warnings.append(
            "Service is launched directly via Python; verify the script binds to 0.0.0.0 (not 127.0.0.1)."
        )

    return ServiceSpec(
        name=name,
        path=service_dir,
        service_type=service_type,
        port=port,
        cmd=cmd,
        has_requirements=has_requirements,
        has_env=has_env,
        has_venv=has_venv,
        warnings=warnings,
    )


def render_dockerfile(spec: ServiceSpec, python_version: str = DEFAULT_PYTHON_VERSION) -> str:
    cmd_json = ", ".join(f'"{part}"' for part in spec.cmd)

    if spec.service_type == "streamlit":
        healthcheck = (
            f'HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \\\n'
            f'  CMD curl -fsS http://localhost:{spec.port}/_stcore/health || exit 1'
        )
    else:
        healthcheck = (
            f'HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \\\n'
            f'  CMD python -c "import socket; s=socket.create_connection((\'127.0.0.1\', {spec.port}), 2); s.close()" || exit 1'
        )

    requirements_block = (
        "COPY requirements.txt .\n"
        "RUN pip install --no-cache-dir --upgrade pip \\\n"
        "    && pip install --no-cache-dir -r requirements.txt\n"
        if spec.has_requirements
        else "# No requirements.txt found\n"
    )

    extra_env = (
        "    STREAMLIT_BROWSER_GATHER_USAGE_STATS=false \\\n"
        if spec.service_type == "streamlit"
        else ""
    )

    return f"""# Auto-generated by dockerize_services.py ({spec.service_type})
FROM python:{python_version}-slim

ENV PYTHONDONTWRITEBYTECODE=1 \\
    PYTHONUNBUFFERED=1 \\
{extra_env}    PORT={spec.port}

WORKDIR /app

RUN apt-get update \\
    && apt-get install -y --no-install-recommends curl \\
    && rm -rf /var/lib/apt/lists/*

{requirements_block}
COPY . .

RUN useradd --create-home --shell /bin/bash appuser \\
    && chown -R appuser:appuser /app
USER appuser

EXPOSE {spec.port}

{healthcheck}

CMD [{cmd_json}]
"""


def render_compose(
    specs: Iterable[ServiceSpec],
    root_dir: Path,
    bind_host: str = "127.0.0.1",
) -> str:
    lines: list[str] = [
        "# Auto-generated by dockerize_services.py",
        "services:",
    ]
    used_ports: dict[int, str] = {}

    for spec in specs:
        if spec.port in used_ports:
            spec.warnings.append(
                f"Port {spec.port} conflicts with service '{used_ports[spec.port]}'. Adjust host port mapping in docker-compose.yml."
            )
        used_ports[spec.port] = spec.name

        rel_path = os.path.relpath(spec.path, root_dir)
        if not rel_path.startswith("."):
            rel_path = f"./{rel_path}"

        lines.extend(
            [
                f"  {spec.name}:",
                f"    build:",
                f"      context: {rel_path}",
                f"      dockerfile: Dockerfile",
                f"    container_name: {spec.name}",
                f"    restart: unless-stopped",
                f"    ports:",
                f'      - "{bind_host}:{spec.port}:{spec.port}"',
            ]
        )
        if spec.has_env:
            lines.extend(
                [
                    f"    env_file:",
                    f"      - {rel_path}/.env",
                ]
            )
        lines.extend(
            [
                f"    networks:",
                f"      - microservices",
            ]
        )

    lines.extend(
        [
            "",
            "networks:",
            "  microservices:",
            "    driver: bridge",
            "",
        ]
    )
    return "\n".join(lines)


def render_nginx_snippet(specs: Iterable[ServiceSpec]) -> str:
    lines = ["# Nginx upstream/location reference for dockerized services"]
    for spec in specs:
        lines.extend(
            [
                f"# Service: {spec.name} ({spec.service_type})",
                f"location /{spec.name}/ {{",
                f"    proxy_pass http://127.0.0.1:{spec.port}/;",
                f"    proxy_http_version 1.1;",
                f"    proxy_set_header Host $host;",
                f"    proxy_set_header X-Real-IP $remote_addr;",
                f"    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;",
                f"    proxy_set_header X-Forwarded-Proto $scheme;",
            ]
        )
        if spec.service_type == "streamlit":
            lines.extend(
                [
                    f'    proxy_set_header Upgrade $http_upgrade;',
                    f'    proxy_set_header Connection "upgrade";',
                    f"    proxy_read_timeout 86400;",
                ]
            )
        lines.append("}\n")
    return "\n".join(lines)


def discover_services(root_dir: Path, single_service: Path | None = None) -> list[ServiceSpec]:
    specs: list[ServiceSpec] = []
    if single_service is not None:
        spec = inspect_service(single_service.resolve())
        if spec:
            specs.append(spec)
        return specs

    if (root_dir / "run.sh").is_file():
        spec = inspect_service(root_dir)
        if spec:
            specs.append(spec)
        return specs

    for entry in sorted(root_dir.iterdir()):
        if entry.is_dir() and not entry.name.startswith("."):
            spec = inspect_service(entry)
            if spec:
                specs.append(spec)
    return specs


def write_file_safe(path: Path, content: str, force: bool, dry_run: bool) -> str:
    if path.exists() and not force:
        return "skipped (exists)"
    if dry_run:
        return "would write"
    path.write_text(content, encoding="utf-8")
    return "written"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Encapsulate Flask & Streamlit services (run.sh, .venv, .env, requirements.txt) into Docker microservices."
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path.cwd(),
        help="Root directory containing service subdirectories (default: current directory).",
    )
    parser.add_argument(
        "--service",
        type=Path,
        default=None,
        help="Process a single service directory instead of scanning --root.",
    )
    parser.add_argument(
        "--python-version",
        default=DEFAULT_PYTHON_VERSION,
        help=f"Python base image version (default: {DEFAULT_PYTHON_VERSION}).",
    )
    parser.add_argument(
        "--bind-host",
        default="127.0.0.1",
        help="Host IP to bind published ports in docker-compose.yml (default: 127.0.0.1 for host Nginx).",
    )
    parser.add_argument(
        "--no-compose",
        action="store_true",
        help="Do not generate root docker-compose.yml.",
    )
    parser.add_argument(
        "--nginx-snippet",
        action="store_true",
        help="Also generate nginx-upstreams.conf snippet in --root.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing Dockerfile, .dockerignore, and docker-compose.yml.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview detected services and files without writing anything.",
    )
    parser.add_argument(
        "--build",
        action="store_true",
        help="Run `docker compose build` after generating files.",
    )
    parser.add_argument(
        "--up",
        action="store_true",
        help="Run `docker compose up -d --build` after generating files.",
    )

    args = parser.parse_args(argv)
    root_dir = args.root.resolve()
    single_service = args.service.resolve() if args.service else None

    specs = discover_services(root_dir, single_service)
    if not specs:
        print(f"No services with run.sh found under {single_service or root_dir}.", file=sys.stderr)
        return 1

    print(f"Discovered {len(specs)} service(s):")
    for spec in specs:
        df_status = write_file_safe(
            spec.path / "Dockerfile",
            render_dockerfile(spec, python_version=args.python_version),
            force=args.force,
            dry_run=args.dry_run,
        )
        di_status = write_file_safe(
            spec.path / ".dockerignore",
            DOCKERIGNORE_CONTENT,
            force=args.force,
            dry_run=args.dry_run,
        )
        print(
            f"  - {spec.name} [{spec.service_type}] port={spec.port} cmd={spec.cmd} "
            f"| Dockerfile: {df_status}, .dockerignore: {di_status}"
        )
        for warning in spec.warnings:
            print(f"    WARNING: {warning}")

    compose_root = single_service.parent if single_service else root_dir
    if not args.no_compose:
        compose_path = compose_root / "docker-compose.yml"
        compose_status = write_file_safe(
            compose_path,
            render_compose(specs, compose_root, bind_host=args.bind_host),
            force=args.force,
            dry_run=args.dry_run,
        )
        print(f"docker-compose.yml ({compose_path}): {compose_status}")

    if args.nginx_snippet:
        nginx_path = compose_root / "nginx-upstreams.conf"
        nginx_status = write_file_safe(
            nginx_path,
            render_nginx_snippet(specs),
            force=args.force,
            dry_run=args.dry_run,
        )
        print(f"nginx-upstreams.conf ({nginx_path}): {nginx_status}")

    if not args.dry_run and (args.build or args.up):
        cmd = ["docker", "compose", "up", "-d", "--build"] if args.up else ["docker", "compose", "build"]
        print(f"Running: {' '.join(cmd)} in {compose_root}")
        proc = subprocess.run(cmd, cwd=compose_root, check=False)
        return proc.returncode

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
