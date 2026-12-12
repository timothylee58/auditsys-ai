"""Browser regression against a disposable local Supabase project and the real app.

Install the backend dev dependencies, npm workspace dependencies, Python playwright,
and its Chromium browser. Export the values from `supabase status -o env` and run
`AUDITSYS_DASHBOARD_INTEGRATION=1 pytest backend/tests/test_dashboard_session.py`.
"""

import os
import signal
import socket
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import urlopen
from uuid import uuid4

import pytest
from supabase import create_client

ROOT = Path(__file__).resolve().parents[2]


def _app_ports():
    with socket.socket() as web, socket.socket() as api:
        web.bind(("127.0.0.1", 0))
        api.bind(("127.0.0.1", 0))
        return web.getsockname()[1], api.getsockname()[1]


@contextmanager
def _server(command, *, cwd, env, ready_url, log_path):
    with log_path.open("w") as log:
        proc = subprocess.Popen(
            command, cwd=cwd, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True
        )
        try:
            deadline = time.monotonic() + 120
            while proc.poll() is None and time.monotonic() < deadline:
                try:
                    with urlopen(ready_url, timeout=3):
                        break
                except OSError:
                    time.sleep(0.25)
            else:
                pytest.fail(f"{ready_url} did not become ready. See {log_path}")
            yield
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGTERM)
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait()


@pytest.mark.skipif(
    os.environ.get("AUDITSYS_DASHBOARD_INTEGRATION") != "1",
    reason="requires Chromium and a disposable local Supabase stack",
)
def test_login_lands_on_documents_and_restores_session_on_audit_log(tmp_path):
    from playwright.sync_api import expect, sync_playwright

    supabase_url = os.environ["API_URL"]
    assert urlparse(supabase_url).hostname in {"localhost", "127.0.0.1", "::1"}
    admin = create_client(supabase_url, os.environ["SERVICE_ROLE_KEY"])
    run_id = str(uuid4())
    email = f"dashboard-{run_id}@example.com"
    password = str(uuid4())
    filename = f"Evidence-{run_id}.pdf"
    audit_query = f"Audit question {run_id}"
    web_port, api_port = _app_ports()
    web_url = f"http://127.0.0.1:{web_port}"
    api_url = f"http://127.0.0.1:{api_port}"

    with ExitStack() as stack:
        user = admin.auth.admin.create_user(
            {
                "email": email,
                "password": password,
                "email_confirm": True,
            }
        ).user
        stack.callback(admin.auth.admin.delete_user, user.id)
        admin.table("documents").insert(
            {
                "filename": filename,
                "content_hash": run_id,
                "uploaded_by": user.id,
                "status": "indexed",
            }
        ).execute()
        stack.callback(
            lambda: admin.table("documents").delete().eq("uploaded_by", user.id).execute()
        )
        # Audit records are append-only and disappear with the disposable database.
        admin.table("audit_log").insert(
            {
                "session_id": run_id,
                "user_id": user.id,
                "query": audit_query,
                "status": "answered",
            }
        ).execute()

        api_env = {
            **os.environ,
            "ALLOWED_ORIGINS": web_url,
            "SUPABASE_URL": supabase_url,
            "SUPABASE_SERVICE_KEY": os.environ["SERVICE_ROLE_KEY"],
            "SUPABASE_JWT_SECRET": os.environ["JWT_SECRET"],
        }
        stack.enter_context(
            _server(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "app.main:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(api_port),
                ],
                cwd=ROOT / "backend",
                env=api_env,
                ready_url=api_url + "/health",
                log_path=tmp_path / "api.log",
            )
        )
        web_env = {
            **os.environ,
            "NEXT_PUBLIC_SUPABASE_URL": supabase_url,
            "NEXT_PUBLIC_SUPABASE_ANON_KEY": os.environ["ANON_KEY"],
            "NEXT_PUBLIC_API_BASE_URL": api_url,
            "NEXT_TELEMETRY_DISABLED": "1",
        }
        stack.enter_context(
            _server(
                [
                    str(ROOT / "node_modules/.bin/next"),
                    "dev",
                    "--hostname",
                    "127.0.0.1",
                    "--port",
                    str(web_port),
                ],
                cwd=ROOT / "frontend",
                env=web_env,
                ready_url=web_url + "/login",
                log_path=tmp_path / "frontend.log",
            )
        )

        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch()
        stack.callback(browser.close)
        page = browser.new_page()
        page.set_default_timeout(30_000)
        page.goto(web_url + "/")
        expect(page).to_have_url(web_url + "/login", timeout=30_000)
        page.get_by_label("Email", exact=True).fill(email)
        page.get_by_label("Password", exact=True).fill(password)
        page.get_by_role("button", name="Continue").click()
        expect(page).to_have_url(web_url + "/documents", timeout=30_000)
        expect(page.get_by_text(filename, exact=True)).to_be_visible(timeout=30_000)

        page.get_by_role("link", name="Audit Log", exact=True).click()
        expect(page.get_by_text(audit_query, exact=True)).to_be_visible(timeout=30_000)
        page.reload()
        expect(page.get_by_text(audit_query, exact=True)).to_be_visible(timeout=30_000)

        page.goto(web_url + "/")
        expect(page).to_have_url(web_url + "/documents", timeout=30_000)
        expect(page.get_by_text(filename, exact=True)).to_be_visible(timeout=30_000)
