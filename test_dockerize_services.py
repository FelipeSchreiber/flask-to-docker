import tempfile
import unittest
from pathlib import Path

from dockerize_services import (
    DOCKERIGNORE_CONTENT,
    discover_services,
    inspect_service,
    main,
    render_compose,
    render_dockerfile,
    render_nginx_snippet,
)


class TestDockerizeServices(unittest.TestCase):
    def _create_service(
        self,
        root: Path,
        name: str,
        run_sh: str,
        requirements: str = "flask==3.0.0\n",
        env_content: str | None = "SECRET_KEY=dev\n",
        with_venv: bool = True,
    ) -> Path:
        svc = root / name
        svc.mkdir(parents=True, exist_ok=True)
        (svc / "run.sh").write_text(run_sh, encoding="utf-8")
        if requirements is not None:
            (svc / "requirements.txt").write_text(requirements, encoding="utf-8")
        if env_content is not None:
            (svc / ".env").write_text(env_content, encoding="utf-8")
        if with_venv:
            (svc / ".venv" / "bin").mkdir(parents=True, exist_ok=True)
        return svc

    def test_streamlit_service_parsing_and_dockerfile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            svc = self._create_service(
                root,
                "analytics-ui",
                "#!/bin/bash\nsource .venv/bin/activate\nnohup streamlit run src/dashboard.py --server.port 8502 &\n",
                requirements="streamlit==1.38.0\n",
            )
            spec = inspect_service(svc)
            self.assertIsNotNone(spec)
            assert spec is not None
            self.assertEqual(spec.service_type, "streamlit")
            self.assertEqual(spec.port, 8502)
            self.assertEqual(
                spec.cmd,
                [
                    "streamlit",
                    "run",
                    "src/dashboard.py",
                    "--server.port=8502",
                    "--server.address=0.0.0.0",
                    "--server.headless=true",
                ],
            )
            df = render_dockerfile(spec)
            self.assertIn("FROM python:3.12-slim", df)
            self.assertIn("EXPOSE 8502", df)
            self.assertIn("/_stcore/health", df)

    def test_gunicorn_flask_parsing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            svc = self._create_service(
                root,
                "orders-api",
                "#!/usr/bin/env bash\n.venv/bin/gunicorn -w 4 -b 127.0.0.1:5005 wsgi:app\n",
            )
            spec = inspect_service(svc)
            self.assertIsNotNone(spec)
            assert spec is not None
            self.assertEqual(spec.service_type, "gunicorn")
            self.assertEqual(spec.port, 5005)
            self.assertEqual(
                spec.cmd,
                ["gunicorn", "--bind", "0.0.0.0:5005", "-w", "4", "wsgi:app"],
            )

    def test_flask_cli_with_env_port(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            svc = self._create_service(
                root,
                "auth-api",
                "#!/bin/bash\n. .venv/bin/activate && flask run\n",
                env_content="FLASK_APP=app.py\nPORT=5010\n",
            )
            spec = inspect_service(svc)
            self.assertIsNotNone(spec)
            assert spec is not None
            self.assertEqual(spec.service_type, "flask")
            self.assertEqual(spec.port, 5010)
            self.assertIn("--app", spec.cmd)
            self.assertIn("app.py", spec.cmd)
            self.assertIn("--host=0.0.0.0", spec.cmd)
            self.assertIn("--port=5010", spec.cmd)

    def test_compose_and_nginx_generation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._create_service(
                root,
                "svc-a",
                ".venv/bin/gunicorn -b 127.0.0.1:5001 app:app\n",
            )
            self._create_service(
                root,
                "svc-b",
                ".venv/bin/streamlit run app.py --server.port=8501\n",
                requirements="streamlit\n",
                env_content=None,
            )
            specs = discover_services(root)
            self.assertEqual(len(specs), 2)

            compose = render_compose(specs, root)
            self.assertIn('"127.0.0.1:5001:5001"', compose)
            self.assertIn('"127.0.0.1:8501:8501"', compose)
            self.assertIn("./svc-a/.env", compose)
            self.assertNotIn("./svc-b/.env", compose)

            nginx = render_nginx_snippet(specs)
            self.assertIn("proxy_pass http://127.0.0.1:5001/;", nginx)
            self.assertIn("Upgrade $http_upgrade;", nginx)

    def test_dry_run_and_force_behavior(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            svc = self._create_service(root, "web", ".venv/bin/flask run -p 5000\n")

            rc = main(["--root", str(root), "--dry-run"])
            self.assertEqual(rc, 0)
            self.assertFalse((svc / "Dockerfile").exists())
            self.assertFalse((root / "docker-compose.yml").exists())

            rc = main(["--root", str(root), "--nginx-snippet"])
            self.assertEqual(rc, 0)
            self.assertTrue((svc / "Dockerfile").is_file())
            self.assertEqual((svc / ".dockerignore").read_text(encoding="utf-8"), DOCKERIGNORE_CONTENT)
            self.assertTrue((root / "docker-compose.yml").is_file())
            self.assertTrue((root / "nginx-upstreams.conf").is_file())

            # Without --force, existing Dockerfile is preserved
            (svc / "Dockerfile").write_text("# custom\n", encoding="utf-8")
            rc = main(["--root", str(root)])
            self.assertEqual(rc, 0)
            self.assertEqual((svc / "Dockerfile").read_text(encoding="utf-8"), "# custom\n")

            # With --force, existing Dockerfile is overwritten
            rc = main(["--root", str(root), "--force"])
            self.assertEqual(rc, 0)
            self.assertIn("FROM python:3.12-slim", (svc / "Dockerfile").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
