#!/usr/bin/env python3
"""Browser regression for roadmap A6 using Chrome DevTools Protocol (no extra Python deps).

Starts an isolated SQLite-backed FastAPI/Uvicorn server, a deterministic mock
model endpoint, a local TLS SMTP sink and a standalone worker process. Drives
the real React workbench in headless Chrome and retains a JSON report,
screenshots and truncated server/worker/SMTP/model logs.

Run from the repository root:

    python3 tools/browser_e2e.py

Requires Google Chrome (override with ``SALES_CHROME_BIN``) and ``websockets``.
No real email or external model endpoint is contacted; all customer data is
synthetic.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import json
import os
import platform
import shutil
import signal
import socket
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


def urlparse_str(url: str):
    return urlparse(str(url or ""))


ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ai_sales import __version__ as APP_VERSION  # noqa: E402
from ai_sales.core.security import make_unsubscribe_token  # noqa: E402
from websockets.sync.client import connect  # noqa: E402

SECRET = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
ENC_KEY = "fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210"
MODEL_ID = "qwen3.8-omni-flash"
TENANT_EMAIL = "admin@example.org"
TENANT_PASSWORD = "test-only-123"
OTHER_EMAIL = "other-admin@example.org"
OTHER_PASSWORD = "test-only-456"


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_until(predicate, *, timeout: float = 15.0, interval: float = 0.1, desc: str = ""):
    deadline = time.time() + timeout
    last_error: Exception | None = None
    while time.time() < deadline:
        try:
            value = predicate()
            if value:
                return value
        except Exception as exc:  # noqa: BLE001 - probing a starting process/browser
            last_error = exc
        time.sleep(interval)
    raise AssertionError(f"timed out waiting for {desc or 'condition'} ({last_error or 'no match'})")


# --------------------------------------------------------------------------
# Local deterministic services
# --------------------------------------------------------------------------


class MockModel:
    """First request stalls past the configured model timeout; later ones succeed."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:  # noqa: D401 - quiet server
                return None

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length).decode("utf-8") if length else ""
                with outer._lock:
                    index = len(outer.requests)
                    outer.requests.append({"at": time.time(), "path": self.path, "body": body[:200]})
                if index == 0:
                    time.sleep(2.2)
                draft = {
                    "subject": "AI 生成主题",
                    "body": "AI 生成正文内容",
                    "summary": "需求分析",
                    "recommendation": "下一步建议",
                }
                payload = json.dumps(
                    {
                        "choices": [{"message": {"content": json.dumps(draft, ensure_ascii=False)}}],
                        "usage": {"prompt_tokens": 20, "completion_tokens": 18, "total_tokens": 38},
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
                with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self.server.server_address[1])
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1/chat/completions"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class LocalTLSSMTP:
    """Minimal SSL SMTP sink used only to validate the real-worker delivery path."""

    def __init__(self, directory: Path) -> None:
        import warnings

        warnings.filterwarnings("ignore", category=DeprecationWarning)
        import asyncore
        import smtpd

        cert = directory / "smtp-cert.pem"
        key = directory / "smtp-key.pem"
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-keyout",
                str(key),
                "-out",
                str(cert),
                "-days",
                "1",
                "-subj",
                "/CN=localhost",
                "-addext",
                "subjectAltName=DNS:localhost",
            ],
            check=True,
            capture_output=True,
        )
        self.cert = cert
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(cert), str(key))
        self.messages: list[dict[str, Any]] = []

        outer = self

        class Server(smtpd.SMTPServer):
            def process_message(self, peer, mailfrom, rcpttos, data, **kwargs):  # noqa: ANN001
                outer.messages.append(
                    {
                        "peer": list(peer),
                        "from": mailfrom,
                        "to": list(rcpttos),
                        "subject": _email_header(data, "Subject"),
                        "message_id": _email_header(data, "Message-ID"),
                        "bytes": len(data) if isinstance(data, bytes) else len(str(data)),
                    }
                )
                return None

        class TLSServer(Server):
            def handle_accept(self) -> None:
                pair = self.accept()
                if pair is None:
                    return
                conn, addr = pair
                try:
                    conn = context.wrap_socket(conn, server_side=True)
                except Exception:
                    with contextlib.suppress(Exception):
                        conn.close()
                    return
                self.handle_accepted(conn, addr)

        self.server = TLSServer(("127.0.0.1", 0), None)
        self.port = int(self.server.socket.getsockname()[1])

        def loop_guard() -> None:
            with contextlib.suppress(OSError):
                asyncore.loop(timeout=0.1)

        self.thread = threading.Thread(target=loop_guard, daemon=True)
        self.thread.start()

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.server.close()


def _email_header(data: Any, name: str) -> str:
    text = data.decode("utf-8", "replace") if isinstance(data, bytes) else str(data)
    for line in text.splitlines():
        if line.lower().startswith(name.lower() + ":"):
            return line.split(":", 1)[1].strip()
    return ""


class ProcessLogs:
    def __init__(self, directory: Path, name: str) -> None:
        self.path = directory / f"{name}.log"
        self.file = self.path.open("w", encoding="utf-8")

    def write(self, stream, data: bytes) -> None:
        text = data.decode("utf-8", "replace")
        with contextlib.suppress(Exception):
            self.file.write(text)
            self.file.flush()
        with contextlib.suppress(Exception):
            stream.write(text)
            stream.flush()

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.file.close()

    def excerpt(self, limit: int = 4000) -> str:
        text = self.path.read_text(encoding="utf-8", errors="replace") if self.path.exists() else ""
        if len(text) <= limit:
            return text
        return text[: limit // 2] + "\n... (truncated) ...\n" + text[-limit // 2 :]


class ManagedProcess:
    def __init__(self, cmd: list[str], env: dict[str, str], logs: ProcessLogs, cwd: Path) -> None:
        self.cmd = cmd
        self.logs = logs
        self.proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=False,
        )
        self.reader = threading.Thread(target=self._pump, daemon=True)
        self.reader.start()

    def _pump(self) -> None:
        assert self.proc.stdout is not None
        while True:
            chunk = self.proc.stdout.readline()
            if not chunk:
                break
            self.logs.write(sys.stdout, chunk)

    def stop(self, timeout: float = 10.0) -> int:
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        self.reader.join(timeout=2)
        return int(self.proc.returncode or 0)


# --------------------------------------------------------------------------
# Chrome DevTools Protocol automation
# --------------------------------------------------------------------------


class Browser:
    def __init__(self, chrome: str, profile_dir: Path, report_dir: Path) -> None:
        self.port = free_port()
        self.profile_dir = profile_dir
        self.report_dir = report_dir
        self.shots = report_dir / "screenshots"
        self.shots.mkdir(parents=True, exist_ok=True)
        self.proc = subprocess.Popen(
            [
                chrome,
                "--headless=new",
                "--disable-gpu",
                "--disable-background-networking",
                "--disable-component-update",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-sync",
                "--disable-extensions",
                f"--remote-debugging-port={self.port}",
                "--remote-allow-origins=*",
                f"--user-data-dir={profile_dir}",
                "--window-size=1440,1000",
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        info = wait_until(self._devtools_targets, timeout=20, desc="Chrome DevTools endpoint")
        self.ws = connect(info["webSocketDebuggerUrl"], max_size=64 * 1024 * 1024)
        self._id = 0
        self.call("Page.enable")
        self.call("Runtime.enable")
        self.call("DOM.enable")
        self.call(
            "Emulation.setDeviceMetricsOverride",
            {
                "width": 1440,
                "height": 1000,
                "deviceScaleFactor": 1,
                "mobile": False,
            },
        )
        self.call(
            "Page.addScriptToEvaluateOnNewDocument",
            {"source": "window.confirm = () => true;"},
        )

    def _devtools_targets(self) -> dict[str, Any]:
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/json/list", timeout=2) as res:
            pages = json.loads(res.read().decode("utf-8"))
        for page in pages:
            if page.get("type") == "page":
                return page
        raise RuntimeError("no page target")

    def call(self, method: str, params: dict[str, Any] | None = None, timeout: float = 30.0):
        self._id += 1
        mid = self._id
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        deadline = time.time() + timeout
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise TimeoutError(f"CDP timeout: {method}")
            raw = self.ws.recv(timeout=remaining)
            msg = json.loads(raw)
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"CDP error {method}: {msg['error']}")
                return msg.get("result", {})

    def eval(self, expression: str, *, await_promise: bool = False) -> Any:
        res = self.call(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": await_promise,
            },
        )
        if "exceptionDetails" in res:
            details = res["exceptionDetails"]
            raise RuntimeError(f"JS exception: {details}")
        return res.get("result", {}).get("value")

    def navigate(self, url: str) -> None:
        self.call("Page.navigate", {"url": url})
        target_path = urlparse(url).path
        wait_until(
            lambda: (
                self.eval("document.readyState") == "complete"
                and urlparse_str(self.eval("location.href")).path == target_path
            ),
            timeout=15,
            desc=f"page load {url}",
        )
        # Let the SPA's initial fetch/hash routing settle before manipulating it.
        time.sleep(0.25)

    def wait(self, expression: str, *, timeout: float = 15.0, desc: str = "") -> Any:
        return wait_until(lambda: self.eval(expression), timeout=timeout, desc=desc or expression)

    def wait_text(self, needle: str, *, timeout: float = 15.0) -> None:
        self.wait(
            f"document.body && document.body.innerText.includes({json.dumps(needle)})",
            timeout=timeout,
            desc=f"text {needle!r}",
        )

    def text(self) -> str:
        return str(self.eval("document.body ? document.body.innerText : ''") or "")

    def hash(self, route: str) -> None:
        self.eval(f"location.hash = {json.dumps('#' + route)}")

    def js_click_button(self, text: str, *, exact: bool = False) -> str:
        expression = """(() => {{
          const needle = {};
          const btn = Array.from(document.querySelectorAll('button')).find((b) =>
            ({} ? b.innerText.trim() === needle : b.innerText.includes(needle)) && !b.disabled);
          if (!btn) return {{
            ok: false,
            seen: Array.from(document.querySelectorAll('button')).map(b => b.innerText.trim())
          }};
          btn.scrollIntoView();
          btn.click();
          return {{ok: true, text: btn.innerText.trim()}};
        }})()""".format(
            json.dumps(text),
            "true" if exact else "false",
        )
        res = self.eval(expression)
        if not res or not res.get("ok"):
            raise AssertionError(f"button {text!r} not clickable; seen={res}")
        return str(res["text"])

    def set_labeled(self, label: str, value: str) -> None:
        expression = f"""(() => {{
          const label = Array.from(document.querySelectorAll('label')).find((l) =>
            (l.innerText || '').includes({json.dumps(label)}));
          if (!label) return {{ok: false, reason: 'label'}};
          const el = label.querySelector('input, textarea, select');
          if (!el) return {{ok: false, reason: 'control'}};
          const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype
            : el.tagName === 'SELECT' ? HTMLSelectElement.prototype
            : HTMLInputElement.prototype;
          const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
          setter.call(el, {json.dumps(value)});
          el.dispatchEvent(new Event('input', {{bubbles: true}}));
          el.dispatchEvent(new Event('change', {{bubbles: true}}));
          return {{ok: true}};
        }})()"""
        res = self.eval(expression)
        if not res or not res.get("ok"):
            raise AssertionError(f"could not fill label {label!r}: {res}")

    def value_of_labeled(self, label: str) -> str:
        expression = f"""(() => {{
          const label = Array.from(document.querySelectorAll('label')).find((l) =>
            (l.innerText || '').includes({json.dumps(label)}));
          if (!label) return null;
          const el = label.querySelector('input, textarea, select');
          return el ? el.value : null;
        }})()"""
        return str(self.eval(expression) or "")

    def set_search(self, value: str, *, aria_label: str | None = None) -> None:
        selector = (
            f"input[aria-label={json.dumps(aria_label, ensure_ascii=False)}]"
            if aria_label
            else 'input[type="search"]'
        )
        expression = f"""(() => {{
          const el = document.querySelector({json.dumps(selector)});
          if (!el) return false;
          const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
          setter.call(el, {json.dumps(value)});
          el.dispatchEvent(new Event('input', {{bubbles: true}}));
          el.dispatchEvent(new Event('change', {{bubbles: true}}));
          return true;
        }})()"""
        if not self.eval(expression):
            raise AssertionError(f"search input not found: {selector}")

    def set_file_input(self, path: Path) -> None:
        doc = self.call("DOM.getDocument")
        node = self.call(
            "DOM.querySelector",
            {"nodeId": doc["root"]["nodeId"], "selector": 'input[type="file"]'},
        )
        if not node.get("nodeId"):
            raise AssertionError("file input not found")
        self.call("DOM.setFileInputFiles", {"files": [str(path)], "nodeId": node["nodeId"]})

    def open_details(self) -> None:
        self.eval("document.querySelectorAll('details').forEach((d) => { d.open = true; });")

    def click_checkbox_in_label(self, label_text: str) -> None:
        expression = f"""(() => {{
          const label = Array.from(document.querySelectorAll('label')).find((l) =>
            (l.innerText || '').includes({json.dumps(label_text)}));
          if (!label) return {{ok: false, reason: 'label'}};
          const box = label.querySelector('input[type="checkbox"]');
          if (!box) return {{ok: false, reason: 'checkbox'}};
          if (!box.checked) box.click();
          return {{ok: true, checked: box.checked}};
        }})()"""
        res = self.eval(expression)
        if not res or not res.get("ok"):
            raise AssertionError(f"checkbox for {label_text!r} not found: {res}")

    def click_approve_checkbox(self) -> None:
        res = self.eval(
            """(() => {
              const box = document.querySelector('label.inline-check input[type="checkbox"]');
              if (!box) return false;
              if (!box.checked) box.click();
              return box.checked;
            })()"""
        )
        if not res:
            raise AssertionError("approval confirmation checkbox not found")

    def screenshot(self, name: str) -> str:
        data = self.call("Page.captureScreenshot", {"format": "png", "captureBeyondViewport": False})
        target = self.shots / f"{name}.png"
        target.write_bytes(base64.b64decode(data["data"]))
        return str(target.relative_to(ROOT)) if target.is_relative_to(ROOT) else str(target)

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.ws.close()
        with contextlib.suppress(Exception):
            self.proc.terminate()
            self.proc.wait(timeout=5)
        if self.proc.poll() is None:
            with contextlib.suppress(Exception):
                self.proc.kill()


# --------------------------------------------------------------------------
# E2E scenario
# --------------------------------------------------------------------------


class E2E:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.report_dir = Path(args.report_dir).resolve()
        self.report_dir.mkdir(parents=True, exist_ok=True)
        self.cases: list[dict[str, Any]] = []
        self.started_at = now_iso()
        self.tmp = Path(tempfile.mkdtemp(prefix="ai-sales-e2e-"))
        self.db_path = self.tmp / "browser.sqlite3"
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.env = os.environ.copy()
        self.env.update(
            {
                "SALES_ENV": "development",
                "SALES_DB_URL": f"sqlite:///{self.db_path}",
                "SALES_SECRET": SECRET,
                "SALES_ENC_KEY": ENC_KEY,
                "SALES_DEMO": "0",
                "SALES_ALLOW_SELF_REGISTER": "1",
                "SALES_REDIS_URL": "",
                "SALES_MODEL_RETRIES": "0",
                "SALES_MODEL_TIMEOUT": "1",
                "SALES_MODEL_MAX_OUTPUT": json.dumps({MODEL_ID: 512}),
                "SALES_SMTP_TENANT": "3",
                "SALES_SMTP_HOST": "localhost",
                "SALES_SMTP_FROM": "test@example.org",
                "SALES_PUBLIC_BASE_URL": self.base,
                "PYTHONUNBUFFERED": "1",
                "PYTHONPATH": str(ROOT),
            }
        )
        self.server_logs = ProcessLogs(self.report_dir, "uvicorn")
        self.worker_logs: list[ProcessLogs] = []
        self.server: ManagedProcess | None = None
        self.workers: list[ManagedProcess] = []
        self.model: MockModel | None = None
        self.smtp: LocalTLSSMTP | None = None
        self.browser: Browser | None = None
        self._case_index = 0

    # -- case/evidence helpers ---------------------------------------------
    def record_case(self, case_id: str, name: str, fn) -> dict[str, Any]:
        self._case_index += 1
        started = time.time()
        entry: dict[str, Any] = {"id": case_id, "name": name, "started_at": now_iso()}
        try:
            details = fn() or {}
            entry.update(
                {
                    "status": "passed",
                    "details": details,
                    "duration_seconds": round(time.time() - started, 3),
                }
            )
        except Exception as exc:  # noqa: BLE001
            entry.update(
                {
                    "status": "failed",
                    "error": f"{type(exc).__name__}: {exc}",
                    "duration_seconds": round(time.time() - started, 3),
                }
            )
            if self.browser is not None:
                with contextlib.suppress(Exception):
                    entry["browser_url"] = self.browser.eval("location.href")
                    entry["body_text_excerpt"] = self.browser.text()[:1500]
            self.cases.append(entry)
            raise
        self.cases.append(entry)
        return entry

    def sql(self, query: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
        with sqlite3.connect(self.db_path) as conn:
            return list(conn.execute(query, params).fetchall())

    def start_services(self) -> None:
        self.env["SSL_CERT_FILE"] = str(self.smtp.cert) if self.smtp else ""
        self.env["SALES_SMTP_PORT"] = str(self.smtp.port)
        self.env["SALES_MODEL_URL"] = self.model.url
        self.env["SALES_MODEL_KEY"] = "test-key"
        self.env["SALES_MODELS"] = MODEL_ID
        self.server = ManagedProcess(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "ai_sales.app:create_app",
                "--factory",
                "--host",
                "127.0.0.1",
                "--port",
                str(self.port),
                "--log-level",
                "info",
            ],
            self.env,
            self.server_logs,
            ROOT,
        )

        def ready() -> bool:
            try:
                with urllib.request.urlopen(self.base + "/api/v1/livez", timeout=1) as res:
                    return res.status == 200
            except Exception:
                return False

        wait_until(ready, timeout=30, desc="uvicorn readiness")
        self.browser = Browser(self.args.chrome, self.tmp / "chrome-profile", self.report_dir)
        self.browser.navigate(self.base + "/studio/")

    def spawn_worker(self, label: str) -> ManagedProcess:
        logs = ProcessLogs(self.report_dir, label)
        self.worker_logs.append(logs)
        worker = ManagedProcess([sys.executable, "-m", "ai_sales.worker"], self.env, logs, ROOT)
        wait_until(
            lambda: "后台任务进程已启动" in logs.excerpt(limit=100000),
            timeout=15,
            desc=f"{label} startup",
        )
        self.workers.append(worker)
        return worker

    def stop_worker(self, worker: ManagedProcess) -> int:
        code = worker.stop()
        wait_until(lambda: worker.proc.poll() is not None, timeout=5, desc="worker exit")
        return code

    # -- scenario steps -----------------------------------------------------
    def run(self) -> None:
        self.model = MockModel()
        self.smtp = LocalTLSSMTP(self.tmp)
        self.start_services()
        assert self.browser is not None
        b = self.browser

        def register_and_model():
            b.hash("register")
            b.wait_text("开通企业工作空间")
            b.set_labeled("企业名称", "验收企业")
            b.set_labeled("管理员姓名", "验收管理员")
            b.set_labeled("工作邮箱", TENANT_EMAIL)
            b.set_labeled("登录密码", TENANT_PASSWORD)
            b.js_click_button("创建企业并进入工作台")
            b.wait_text("跟进工作台")
            b.wait_text("验收企业")
            b.hash("models")
            b.wait_text("切换默认模型")
            b.set_labeled("切换默认模型", MODEL_ID)
            b.js_click_button("应用选择")
            b.wait_text("企业模型已更新")
            tenant_id = int(self.sql("SELECT id FROM workspace WHERE name = '验收企业'")[0][0])
            assert tenant_id == 3, tenant_id
            return {"tenant_id": tenant_id, "model": MODEL_ID, "screenshot": b.screenshot("01-registered")}

        self.record_case("A6-01", "注册企业并配置模型", register_and_model)

        csv_file = self.tmp / "customers.csv"
        csv_file.write_text(
            "\n".join(
                [
                    "公司,联系人,邮箱,跟进日期,沟通摘要",
                    "星云科技,张总,zhang@example.com,2020-01-01,希望安排产品演示，关注权限管理",
                    "海风贸易,李经理,li@example.com,2020-01-02,想了解报价和试用",
                    "星云科技,张总,zhang@example.com,2020-01-01,重复行",
                    "无效行,缺邮箱,not-an-email,2020-01-01,错误行",
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        def import_customers():
            b.hash("customers")
            b.wait_text("批量导入客户")
            b.open_details()
            b.set_file_input(csv_file)
            b.js_click_button("确认导入")
            b.wait_text("新增 2，重复 1，错误 1")
            b.wait_text("星云科技")
            b.wait_text("海风贸易")
            first = b.screenshot("02-imported")
            b.open_details()
            b.set_file_input(csv_file)
            b.js_click_button("确认导入")
            b.wait_text("新增 0，重复 3，错误 1")
            rows = self.sql("SELECT company, email FROM customer ORDER BY id")
            return {
                "first_import": "新增 2，重复 1，错误 1",
                "reimport": "新增 0，重复 3，错误 1",
                "customers": rows,
                "screenshot": first,
            }

        self.record_case("A6-02", "CSV 导入、重复文件与无效行", import_customers)

        def search_customers():
            b.set_search("海风")
            b.wait_text("海风贸易")
            b.wait(
                "!document.body.innerText.includes('星云科技')",
                desc="customer search filters out non-matching customer",
            )
            b.set_search("")
            b.wait_text("星云科技")
            b.wait_text("海风贸易")
            b.js_click_button("扫描到期客户")
            b.wait_text("扫描完成，新增 2 条草稿")
            b.hash("desk")
            b.wait_text("待办队列")
            b.wait_text("星云科技")
            b.wait_text("海风贸易")
            b.set_search("海风", aria_label="搜索")
            b.wait(
                "document.querySelectorAll('.queue-list button').length === 1 && "
                "document.querySelector('.queue-list').innerText.includes('海风贸易') && "
                "Array.from(document.querySelectorAll('label')).some(l => "
                "l.innerText.includes('邮件主题') && l.querySelector('input')?.value.includes('海风贸易'))",
                desc="workbench queue search filters tasks AND switches editor target (F2)",
            )
            # Empty search result must hide stale editor (F2).
            b.set_search("不存在客户XYZ", aria_label="搜索")
            b.wait(
                "document.querySelectorAll('.queue-list button').length === 0 && "
                "document.body.innerText.includes('未找到匹配任务') && "
                "!Array.from(document.querySelectorAll('label')).some(l => l.innerText.includes('邮件主题'))",
                desc="empty search hides stale editor (F2)",
            )
            b.set_search("", aria_label="搜索")
            b.wait(
                "document.querySelectorAll('.queue-list button').length === 2",
                desc="workbench queue search clears",
            )
            # Ensure 星云科技 is selected again for subsequent A6-04 assertions.
            b.eval(
                """(() => {
                  const btn = Array.from(document.querySelectorAll('.queue-list button'))
                    .find((el) => el.innerText.includes('星云科技'));
                  if (btn) btn.click();
                })()"""
            )
            b.wait(
                "Array.from(document.querySelectorAll('label')).some(l => "
                "l.innerText.includes('邮件主题') && l.querySelector('input')?.value.includes('星云科技'))",
                desc="re-select 星云科技",
            )
            return {
                "customer_search": "海风 filters to 海风贸易, clear restores both",
                "scan": "新增 2 条草稿",
                "queue_search": "1 matching task + editor switched; empty search hides editor; 2 restored",
                "screenshot": b.screenshot("03-desk-queue"),
            }

        self.record_case("A6-03", "查找客户与待办队列、扫描生成草稿", search_customers)

        def workbench_consistency_and_batch_preview():
            # 1. Unsaved edit guard prompts on switching tasks and keeps edits when declined.
            b.set_labeled("邮件主题", "未保存草稿测试主题")
            b.eval(
                """(() => {
                  window.__confirmMsgs = [];
                  window.confirm = (msg) => { window.__confirmMsgs.push(String(msg)); return false; };
                })()"""
            )
            b.eval(
                """(() => {
                  const btn = Array.from(document.querySelectorAll('.queue-list button'))
                    .find((el) => el.innerText.includes('海风贸易'));
                  if (!btn) throw new Error('海风贸易 button not found');
                  btn.click();
                })()"""
            )
            msgs = b.eval("window.__confirmMsgs")
            assert msgs and any("未保存" in m for m in msgs), msgs
            assert b.value_of_labeled("邮件主题") == "未保存草稿测试主题"
            # Accept discard and switch back to 星云科技.
            b.eval("window.confirm = () => true;")
            b.eval(
                """(() => {
                  const btn = Array.from(document.querySelectorAll('.queue-list button'))
                    .find((el) => el.innerText.includes('海风贸易'));
                  if (btn) btn.click();
                })()"""
            )
            b.wait(
                "Array.from(document.querySelectorAll('label')).some(l => "
                "l.innerText.includes('邮件主题') && l.querySelector('input')?.value.includes('海风贸易'))",
                desc="switched to 海风贸易 after confirming discard",
            )

            # 2. Failed queue search shows error state and NEVER leaves stale editor visible.
            b.eval(
                """(() => {
                  window.__origFetch = window.fetch;
                  window.fetch = (input, init) => {
                    const url = typeof input === 'string' ? input : (input?.url || '');
                    if (url.includes('priority-queue') && url.includes('failcase')) {
                      return Promise.reject(new Error('模拟搜索接口故障'));
                    }
                    if (url.includes('priority-queue') && url.includes('slowcase')) {
                      return new Promise((resolve) =>
                        setTimeout(() => resolve(window.__origFetch(input, init)), 600)
                      );
                    }
                    return window.__origFetch(input, init);
                  };
                })()"""
            )
            b.set_search("failcase", aria_label="搜索")
            b.wait_text("队列加载失败")
            assert not b.eval(
                "Array.from(document.querySelectorAll('label')).some(l => l.innerText.includes('邮件主题'))"
            )

            # 3. Slow out-of-order response must not overwrite a newer search result.
            b.set_search("slowcase", aria_label="搜索")
            time.sleep(0.22)
            b.set_search("海风", aria_label="搜索")
            b.wait(
                "document.querySelectorAll('.queue-list button').length === 1 && "
                "document.querySelector('.queue-list').innerText.includes('海风贸易')",
                desc="fast search resolves to 海风贸易",
            )
            time.sleep(0.75)
            assert b.eval("document.querySelectorAll('.queue-list button').length === 1")
            assert "海风贸易" in b.eval("document.querySelector('.queue-list').innerText")
            b.eval("window.fetch = window.__origFetch; delete window.__origFetch;")

            # 4. Batch local plan preview across 2 tasks (strictly read-only).
            b.set_search("", aria_label="搜索")
            b.wait("document.querySelectorAll('.queue-list button').length === 2", desc="2 tasks visible")
            b.js_click_button("选前 2 项")
            b.js_click_button("批量预览本地计划 (2/20)")
            b.wait_text("批量本地规划预览（2 条）")
            assert self.sql("SELECT count(*) FROM message")[0][0] == 0
            b.js_click_button("关闭预览")
            b.eval(
                """(() => {
                  const btn = Array.from(document.querySelectorAll('.queue-list button'))
                    .find((el) => el.innerText.includes('星云科技'));
                  if (btn) btn.click();
                })()"""
            )
            b.wait(
                "Array.from(document.querySelectorAll('label')).some(l => "
                "l.innerText.includes('邮件主题') && l.querySelector('input')?.value.includes('星云科技'))",
                desc="星云科技 selected after batch preview",
            )
            return {
                "unsaved_guard": True,
                "failed_search_clears_editor": True,
                "slow_response_race_safe": True,
                "batch_preview_count": 2,
                "screenshot": b.screenshot("03b-consistency-batch"),
            }

        self.record_case(
            "R03-01",
            "工作台未保存提醒、失败/慢响应隔离与批量预览",
            workbench_consistency_and_batch_preview,
        )

        def model_timeout_then_generate():
            assert self.model is not None
            before = len(self.model.requests)
            b.js_click_button("重新生成")
            b.wait_text("生成失败，已保留原稿")
            wait_until(
                lambda: len(self.model.requests) > before,
                timeout=10,
                desc="mock model saw timeout request",
            )
            still = b.value_of_labeled("邮件主题")
            assert "星云科技" in still, still
            b.wait("document.querySelector('.approve-bar input')?.disabled === false", desc="queue refreshed")
            b.js_click_button("重新生成")
            b.wait(
                "Array.from(document.querySelectorAll('label')).some(l => "
                "l.innerText.includes('邮件主题') && "
                f"l.querySelector('input')?.value === {json.dumps('AI 生成主题')})",
                timeout=15,
                desc="AI generated subject",
            )
            body = b.value_of_labeled("邮件正文")
            assert "AI 生成正文内容" in body, body
            return {
                "timeout": "first model call exceeded SALES_MODEL_TIMEOUT=1 and kept draft",
                "requests": len(self.model.requests),
                "generated_subject": "AI 生成主题",
                "screenshot": b.screenshot("04-generated"),
            }

        self.record_case("A6-04", "模型超时保留原稿，随后生成成功", model_timeout_then_generate)

        def edit_and_approve_simulated():
            b.set_labeled("邮件主题", "人工修改主题")
            b.set_labeled("邮件正文", "人工修改后的正文内容")
            # Hold the post-save queue response to exercise stale approval protection.
            b.eval(
                """(() => {
                  const original = window.fetch;
                  window.fetch = (input, init) => {
                    const url = typeof input === 'string' ? input : (input?.url || '');
                    if (!url.includes('priority-queue')) return original(input, init);
                    window.fetch = original;
                    return new Promise(resolve => {
                      window.releaseSavedQueue = () => resolve(original(input, init));
                    });
                  };
                })()"""
            )
            b.js_click_button("保存草稿")
            b.wait_text("草稿已保存")
            b.wait("typeof window.releaseSavedQueue === 'function'", desc="queue refresh after save")
            assert b.eval("document.querySelector('.approve-bar input')?.disabled"), "stale approval editor"
            b.eval("window.releaseSavedQueue(); delete window.releaseSavedQueue;")
            b.wait("document.querySelector('.approve-bar input')?.disabled === false", desc="fresh editor")
            b.wait(
                "Array.from(document.querySelectorAll('label')).some(l => "
                "l.innerText.includes('邮件主题') && "
                f"l.querySelector('input')?.value === {json.dumps('人工修改主题')})",
                desc="saved draft subject persisted",
            )
            b.click_approve_checkbox()
            b.js_click_button("批准并模拟发送")
            b.wait_text("已模拟发送并写入档案")
            b.hash("outbox")
            b.wait_text("发件记录")
            b.wait_text("模拟发送")
            b.wait_text("人工修改主题")
            b.open_details()
            b.wait_text("zhang@example.com")
            shot = b.screenshot("05-outbox-simulated")
            rows = self.sql("SELECT state, version, subject FROM task WHERE customer_id = 1")
            message = self.sql(
                "SELECT subject, recipient, approver, invalidated_at FROM message WHERE task_id = 1"
            )
            assert rows and rows[0][0] == "simulated", rows
            assert message and message[0][0] == "人工修改主题", message
            assert message[0][1] == "zhang@example.com" and message[0][3] is None, message
            return {
                "draft_edit": "人工修改主题",
                "task": rows,
                "message": message,
                "screenshot": shot,
            }

        self.record_case("A6-05", "修改草稿、审批并模拟投递", edit_and_approve_simulated)

        def unsubscribe_and_audit():
            token = make_unsubscribe_token(ENC_KEY, 3, "zhang@example.com")
            b.navigate(f"{self.base}/unsubscribe/{token}")
            b.wait_text("退订已完成")
            unsub_shot = b.screenshot("06-unsubscribed")
            b.navigate(f"{self.base}/studio/#customers")
            b.wait_text("客户档案")
            b.wait_text("已禁联")
            b.wait_text("星云科技")
            b.hash("governance")
            b.wait_text("企业安全审计日志")
            b.wait_text("task_approve")
            b.wait_text("task_draft_edit")
            b.wait_text("customer_unsubscribe")
            b.wait_text("模型用量待核账")
            b.open_details()
            b.set_labeled("输入 Token", "20")
            b.set_labeled("输出 Token", "18")
            b.js_click_button("确认核账")
            b.wait_text("usage_reconcile")
            assert self.sql("SELECT total_tokens FROM llm_usage WHERE status='reconciled'")[0][0] == 38
            audit_shot = b.screenshot("07-audit")
            set_placeholder = """(() => {
              const el = document.querySelector('input[placeholder*="按动作过滤"]');
              if (!el) return false;
              const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
              setter.call(el, 'task_approve');
              el.dispatchEvent(new Event('input', {bubbles: true}));
              el.dispatchEvent(new Event('change', {bubbles: true}));
              return true;
            })()"""
            assert b.eval(set_placeholder)
            b.js_click_button("筛选")
            b.wait_text("共 1 条记录")
            assert "task_approve" in b.text()
            actions = self.sql("SELECT action FROM audit_log WHERE tenant_id = 3 ORDER BY id")
            return {
                "unsubscribe": "退订页显示退订已完成，客户标记已禁联",
                "audit_actions": [row[0] for row in actions],
                "screenshots": [unsub_shot, audit_shot],
            }

        self.record_case("A6-06", "退订与审计日志查看", unsubscribe_and_audit)

        def worker_restart_live_delivery():
            # Enable live sending for tenant 3 (bound to local TLS SMTP sink).
            b.hash("workflow")
            b.wait_text("允许销售审批后通过")
            b.wait_text("真实发送")
            b.click_checkbox_in_label("允许销售审批后通过")
            b.js_click_button("保存设置")
            b.wait_text("流程已更新")
            flow = self.sql("SELECT live FROM flow WHERE tenant_id = 3")
            assert flow and int(flow[0][0]) == 1, flow

            # R02 / F1: Empty whitelist MUST block live approval before any delivery is queued!
            b.hash("desk")
            b.wait_text("海风贸易")
            b.click_approve_checkbox()
            b.js_click_button("批准并提交真实邮件")
            b.wait_text("白名单")
            assert self.sql("SELECT count(*) FROM delivery")[0][0] == 0

            # Configure pilot allowlist (@example.com, daily_limit=20) on Workflow screen.
            b.hash("workflow")
            b.wait_text("真实邮件发送控制")
            b.set_labeled("收件人白名单", "@example.com")
            b.js_click_button("保存外发控制策略")
            b.wait_text("企业外发策略已保存")

            # P0-01: Even with non-empty allowlist, live approval MUST STILL be blocked
            # until explicit single-tenant pilot authorization is granted!
            b.hash("desk")
            b.wait_text("海风贸易")
            b.click_approve_checkbox()
            b.js_click_button("批准并提交真实邮件")
            b.wait_text("试点放行授权")
            assert self.sql("SELECT count(*) FROM delivery")[0][0] == 0

            # Grant explicit audited single-tenant pilot authorization via CLI.
            auth_proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "ai_sales.cli",
                    "pilot-authorize",
                    "--tenant-id",
                    "3",
                    "--mode",
                    "blind_review_approved",
                    "--actor",
                    "e2e-operator",
                    "--reason",
                    "浏览器 E2E 单租户试点授权",
                ],
                cwd=str(ROOT),
                env=self.env,
                capture_output=True,
                text=True,
                check=True,
            )
            assert '"approved": true' in auth_proc.stdout, auth_proc.stdout

            # Start then stop worker #1 before approval, proving the committed
            # approval is recovered by a fresh worker process.
            worker1 = self.spawn_worker("worker-1")
            worker1_code = self.stop_worker(worker1)

            b.hash("desk")
            b.wait_text("海风贸易")
            b.eval(
                """(() => {
                  const btn = Array.from(document.querySelectorAll('.queue-list button'))
                    .find((el) => el.innerText.includes('海风贸易'));
                  if (!btn) throw new Error('task button not found');
                  btn.click();
                })()"""
            )
            b.wait(
                "Array.from(document.querySelectorAll('label')).some(l => "
                "l.innerText.includes('邮件主题') && l.querySelector('input')?.value.includes('海风贸易'))",
                desc="live task editor selected",
            )
            b.click_approve_checkbox()
            b.js_click_button("批准并提交真实邮件")
            b.wait_text("发件记录")
            b.wait_text("等待发送")
            b.wait_text("海风贸易")
            assert len(self.smtp.messages) == 0, "worker down: message must not be sent yet"
            queued = self.sql("SELECT status FROM delivery ORDER BY task_id DESC LIMIT 1")
            assert queued and queued[0][0] == "queued", queued

            b.open_details()
            b.js_click_button("撤销并改稿")
            b.wait_text("批准并提交真实邮件")
            assert "海风贸易" in b.value_of_labeled("邮件主题")
            assert self.sql("SELECT status FROM delivery")[0][0] == "cancelled"
            b.set_labeled("邮件主题", "海风贸易二次确认")
            b.click_approve_checkbox()
            b.js_click_button("批准并提交真实邮件")
            b.wait_text("等待发送")
            b.wait_text("海风贸易二次确认")
            assert self.sql("SELECT count(*) FROM delivery WHERE status='queued'")[0][0] == 1

            worker2 = self.spawn_worker("worker-2")
            wait_until(
                lambda: len(self.smtp.messages) == 1,
                timeout=20,
                desc="restarted worker delivered queued email to local SMTP",
            )
            # Refresh the outbox UI until accepted status is rendered.
            for _ in range(20):
                if "渠道已受理" in b.text():
                    break
                with contextlib.suppress(Exception):
                    b.js_click_button("刷新投递状态")
                time.sleep(0.4)
            b.wait_text("渠道已受理")
            b.wait_text("海风贸易")
            accepted = self.sql("SELECT status, resolution FROM delivery ORDER BY task_id DESC LIMIT 1")
            assert accepted and accepted[0][0] == "accepted", accepted
            shot = b.screenshot("08-outbox-live-accepted")
            worker2_code = self.stop_worker(worker2)
            return {
                "worker1_exit": worker1_code,
                "worker2_exit": worker2_code,
                "queued_while_worker_down": True,
                "smtp_messages": self.smtp.messages,
                "delivery": accepted,
                "screenshot": shot,
            }

        self.record_case("A6-07", "Worker 重启后恢复已提交的真实投递", worker_restart_live_delivery)

        def feedback_review():
            assert self.model is not None and self.smtp is not None
            before = len(self.model.requests)
            customer_file = self.tmp / "review.csv"
            customer_file.write_text(
                "公司,联系人,邮箱,跟进日期,沟通摘要\n"
                "远山科技,王总,review@example.com,2020-01-03,希望了解权限管理\n",
                encoding="utf-8",
            )
            b.hash("customers")
            b.wait_text("批量导入客户")
            b.open_details()
            b.set_file_input(customer_file)
            b.js_click_button("确认导入")
            b.wait_text("远山科技")
            b.js_click_button("扫描到期客户")
            b.wait_text("扫描完成，新增 1 条草稿")
            b.hash("desk")
            b.wait_text("生成跟进计划")
            b.wait_text("远山科技")
            b.js_click_button("生成跟进计划")
            b.wait_text("确认记住")
            b.js_click_button("确认记住")
            b.wait_text("客户记忆 · 1")
            b.open_details()
            b.set_labeled("反馈类型", "needs_time")
            b.js_click_button("标记已采纳")
            b.wait_text("反馈已记录")
            b.js_click_button("生成跟进计划")
            b.wait(
                "Array.from(document.querySelectorAll('label')).some(l => "
                "l.innerText.includes('复查日期') && l.querySelector('input[type=\"date\"]')?.value)",
                desc="review date input rendered",
            )
            assert "将建议插入正文" not in b.text()
            due = b.value_of_labeled("复查日期")
            assert due
            shot = b.screenshot("feedback-review")
            b.js_click_button("确认改期", exact=True)
            b.wait_text("已改至 " + due)
            assert self.sql("SELECT due FROM customer WHERE email='review@example.com'")[0][0] == due
            assert self.sql("SELECT count(*) FROM task WHERE state='pending'")[0][0] == 0
            assert len(self.model.requests) == before and len(self.smtp.messages) == 1
            return {"review_on": due, "external_calls": 0, "screenshot": shot}

        self.record_case("AG-01", "本地规划、确认记忆与客户反馈改期", feedback_review)

        def idor_cross_tenant():
            b.js_click_button("退出登录")
            b.wait_text("登录企业工作空间")
            b.hash("register")
            b.wait_text("开通企业工作空间")
            b.set_labeled("企业名称", "第二企业")
            b.set_labeled("管理员姓名", "第二管理员")
            b.set_labeled("工作邮箱", OTHER_EMAIL)
            b.set_labeled("登录密码", OTHER_PASSWORD)
            b.js_click_button("创建企业并进入工作台")
            b.wait_text("第二企业")
            b.wait_text("跟进工作台")
            other_tenant = int(self.sql("SELECT id FROM workspace WHERE name = '第二企业'")[0][0])
            assert other_tenant == 4, other_tenant
            b.hash("profile/1")
            b.wait_text("服务访问受限")
            assert "星云科技" not in b.text(), "cross-tenant profile leaked first tenant data"
            idor_shot = b.screenshot("09-idor-profile-blocked")
            result = b.eval(
                """(async () => {
                  const ws = await fetch('/api/v1/workspace').then((r) => r.json());
                  const body = new URLSearchParams({
                    token: ws.csrf,
                    version: '1',
                    subject: '越权主题',
                    body: '越权正文',
                    confirm: 'yes',
                    sender: 'test@example.org',
                  });
                  const res = await fetch('/api/v1/tasks/1/approve', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/x-www-form-urlencoded'},
                    body,
                  });
                  return {status: res.status, body: await res.text()};
                })()""",
                await_promise=True,
            )
            assert result["status"] in (403, 404), result
            cross = self.sql("SELECT subject, approver, tenant_id FROM message WHERE task_id = 1")
            assert len(cross) == 1 and cross[0][0] == "人工修改主题", cross
            return {
                "other_tenant": other_tenant,
                "profile_idor": "服务访问受限, first tenant data absent",
                "approve_idor_status": result["status"],
                "first_tenant_message_unchanged": cross,
                "screenshot": idor_shot,
            }

        self.record_case("A6-08", "跨租户越权访问与代批拒绝", idor_cross_tenant)

    def build_report(self, error: str | None = None) -> dict[str, Any]:
        git_commit = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True
        ).stdout.strip()
        # Ignore evidence output generated by this run; report whether product
        # source/tests/migrations were dirty at execution time.
        git_dirty = bool(
            subprocess.run(
                [
                    "git",
                    "status",
                    "--porcelain",
                    "--",
                    ".",
                    ":(exclude)docs/evidence/iteration1/browser",
                ],
                cwd=ROOT,
                capture_output=True,
                text=True,
            ).stdout.strip()
        )
        chrome_version = ""
        if self.browser is not None:
            with contextlib.suppress(Exception):
                chrome_version = self.browser.call("Browser.getVersion").get("product", "")
        return {
            "suite": "A6 browser release regression",
            "status": "failed" if error else "passed",
            "error": error,
            "started_at": self.started_at,
            "finished_at": now_iso(),
            "version": {
                "app": APP_VERSION,
                "git_commit": git_commit,
                "git_dirty": git_dirty,
                "python": platform.python_version(),
                "platform": platform.platform(),
                "chrome": chrome_version,
            },
            "scope": {
                "tenant": "隔离 SQLite 测试库；第一企业 tenant_id=3，第二企业 tenant_id=4",
                "data": "全部为合成客户与摘要，不含真实企业或个人信息",
                "network": "仅本机回环：Uvicorn、Chrome CDP、Mock 模型、本地 TLS SMTP；无外部投递",
                "owner": "AI Sales 研发与测试（本地自动化验收）",
            },
            "cases": self.cases,
            "model_requests": len(self.model.requests) if self.model else 0,
            "log_excerpts": {
                "uvicorn": self.server_logs.excerpt(),
                "workers": [log.excerpt() for log in self.worker_logs],
            },
        }

    def cleanup(self) -> None:
        if self.browser is not None:
            self.browser.close()
        for worker in [*self.workers, self.server]:
            if worker is not None:
                with contextlib.suppress(Exception):
                    worker.stop()
        if self.model is not None:
            with contextlib.suppress(Exception):
                self.model.close()
        if self.smtp is not None:
            with contextlib.suppress(Exception):
                self.smtp.close()
        for log in [self.server_logs, *self.worker_logs]:
            log.close()
        if not self.args.keep_tmp:
            shutil.rmtree(self.tmp, ignore_errors=True)
        else:
            print(f"kept temp directory: {self.tmp}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--chrome",
        default=os.getenv(
            "SALES_CHROME_BIN",
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        ),
    )
    parser.add_argument(
        "--report-dir",
        default=str(ROOT / "docs" / "evidence" / "iteration1" / "browser"),
    )
    parser.add_argument("--keep-tmp", action="store_true")
    args = parser.parse_args()
    if not Path(args.chrome).exists():
        print(f"Chrome binary not found: {args.chrome}", file=sys.stderr)
        return 2

    e2e = E2E(args)
    error: str | None = None
    try:
        e2e.run()
    except Exception as exc:  # noqa: BLE001
        error = f"{type(exc).__name__}: {exc}"
        import traceback

        traceback.print_exc()
    finally:
        report = e2e.build_report(error)
        report_path = e2e.report_dir / "report.json"
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        e2e.cleanup()
    print(f"browser e2e {'FAILED' if error else 'PASSED'}: {report_path}")
    return 1 if error else 0


if __name__ == "__main__":
    raise SystemExit(main())
