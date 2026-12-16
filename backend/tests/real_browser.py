"""UI companion for scripts.real_llm --local --docker --browser feature.

Run from backend with python -m tests.real_browser feature. Only the form
submission mutates state. Review every approval independently in Workspace.
Requires an installed Chrome/Edge and websockets 15+ (uvicorn[standard]).
"""
from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
import time
from urllib.request import build_opener, ProxyHandler
from uuid import uuid4

from websockets.sync.client import connect

from scripts.real_llm import REQUESTS, SEEDS

ORIGIN = "http://127.0.0.1:8000"


@contextmanager
def browser():
    candidates = [
        Path(os.environ.get("ProgramFiles", "")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("ProgramFiles(x86)", "")) / "Microsoft/Edge/Application/msedge.exe",
    ]
    executable = next((str(p) for p in candidates if p.is_file()), None) or shutil.which("chromium")
    if not executable:
        raise RuntimeError("Chrome, Edge or Chromium is required")
    with TemporaryDirectory(dir="data", prefix="browser_", ignore_cleanup_errors=True) as temp:
        profile = Path(temp).resolve()
        process = subprocess.Popen([
            executable, "--headless=new", "--disable-gpu", "--disable-background-networking",
            "--no-first-run", "--no-default-browser-check", "--disable-sync", "--no-proxy-server",
            "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
            f"--user-data-dir={profile}", "--remote-debugging-address=127.0.0.1",
            "--remote-debugging-port=0", "--window-size=1600,1000", "about:blank",
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            port = profile / "DevToolsActivePort"
            for _ in range(150):
                if process.poll() is not None:
                    raise RuntimeError("Browser startup failed")
                if port.exists() and port.stat().st_size:
                    break
                time.sleep(0.1)
            host = "127.0.0.1:" + str(int(port.read_text().splitlines()[0]))
            opener = build_opener(ProxyHandler({}))
            with opener.open("http://" + host + "/json/list", timeout=5) as response:
                page = next(p for p in json.load(response) if p["type"] == "page" and p["url"] == "about:blank")
            with connect(f"ws://{host}/devtools/page/{page['id']}", proxy=None, max_size=8_000_000) as ws:
                yield Tab(ws)
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=10)


class Tab:
    """Drive the isolated test window and retain only method, path and HTTP status."""

    def __init__(self, ws):
        self.ws = ws
        self.seq = 0
        self.methods = {}
        self.api = []
        self.call("Network.enable")

    def call(self, method, **params):
        self.seq += 1
        self.ws.send(json.dumps({"id": self.seq, "method": method, "params": params}))
        while True:
            message = json.loads(self.ws.recv(timeout=10))
            if message.get("id") == self.seq:
                if "error" in message:
                    raise RuntimeError(message["error"]["message"])
                return message["result"]
            data = message.get("params", {})
            if message.get("method") == "Network.requestWillBeSent":
                self.methods[data["requestId"]] = data["request"]["method"]
            elif message.get("method") == "Network.responseReceived":
                r = data["response"]
                if r["url"].startswith(ORIGIN + "/api/v1/"):
                    self.api.append(dict(method=self.methods.get(data["requestId"]),
                                         path=r["url"][len(ORIGIN):].split("?")[0],
                                         status=r["status"], type=r["mimeType"]))

    def js(self, expression):
        data = self.call("Runtime.evaluate", expression=expression, returnByValue=True)
        if "exceptionDetails" in data:
            raise RuntimeError(data["exceptionDetails"]["text"])
        return data["result"].get("value")

    def wait(self, expression, timeout=12):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            result = self.js(expression)
            if result:
                return result
            time.sleep(0.2)
        raise TimeoutError(expression[:100])

    def visit(self, path, title):
        self.call("Page.navigate", url=ORIGIN + path)
        self.wait("document.querySelector('h1')?.innerText === " + json.dumps(title))

    def capture(self, destination):
        image = self.call("Page.captureScreenshot", format="png")
        destination.write_bytes(base64.b64decode(image["data"]))


def submit(tab, case):
    tab.visit("/workspace", "Agent Workspace")
    tab.wait("document.body.innerText.includes('本地模型') && document.querySelector('[aria-label=研发需求]') !== null")
    tab.js("""Array.from(document.querySelectorAll('button')).find(el =>
        el.innerText.trim() === '粘贴项目 JSON').click()""")
    tab.wait("""!!document.querySelector('[aria-label="项目文件 JSON"]')""")
    for label, text in (("研发需求", REQUESTS[case]), ("项目文件 JSON", json.dumps(SEEDS[case], ensure_ascii=False))):
        tab.js("""((name, text) => {
            const field = document.querySelector('[aria-label="' + name + '"]')
            Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set.call(field, text)
            field.dispatchEvent(new Event('input', {bubbles: true}))
        })(""" + json.dumps(label) + "," + json.dumps(text) + ")")
    tab.wait(f"document.body.innerText.includes('将提交 {len(SEEDS[case])} 个文件')")
    tab.js("""Array.from(document.querySelectorAll('button:not(:disabled)')).find(el =>
        el.innerText.trim() === '开始执行').click()""")
    task = tab.wait("location.pathname.split('/')[2]")
    if not re.fullmatch(r"task_[0-9A-Z]+", task):
        raise ValueError("Unexpected task identifier")
    return task


def observe(tab, case, dest, report):
    task = submit(tab, case)
    report.update(taskId=task, statuses=[])
    print("Review manually at", ORIGIN + "/workspace/" + task, flush=True)
    end = time.monotonic() + 1800
    while time.monotonic() < end:
        status = tab.js("document.querySelector('header h1[title]')?.parentElement.firstElementChild.innerText.trim()")
        if status and status not in report["statuses"][-1:]:
            report["statuses"].append(status)
            print(status, flush=True)
            if status == "等待审批":
                tab.capture(dest / "approval.png")
            if status in {"已完成", "失败", "已取消"}:
                break
        time.sleep(0.5)
    else:
        raise TimeoutError("Task did not finish")
    tab.wait("document.body.innerText.includes('导出任务记录')")
    tab.capture(dest / "terminal.png")
    run_link = tab.js("document.querySelector('a[href^=\"/workflow/run_\"]')?.pathname")
    if not run_link or not re.fullmatch(r"/workflow/run_[0-9A-Z]+", run_link):
        raise ValueError("Missing workflow link")
    run = run_link.split("/")[-1]
    report["runId"] = run
    content = tab.js("document.body.innerText")
    report["checks"] = checks = {
        "submitted": sum(r["method"] == "POST" and r["path"] == "/api/v1/tasks"
                         and 200 <= r["status"] < 300 for r in tab.api) == 1,
        "stream": any(r["path"] == f"/api/v1/runs/{run}/events" and r["status"] == 200
                      and r["type"] == "text/event-stream" for r in tab.api),
        "approval": "等待审批" in report["statuses"] and "已批准" in content,
        "plan": tab.js("""!!document.querySelector('ol[aria-label^="任务计划"] li')"""),
        "models": all(role + " · " in content for role in ["planner", "executor", "reviewer"]),
        "tools": all(tool in content for tool in ["read_file", "write_file", "run_tests"]),
        "diff": "+++" in content and "下载本轮补丁" in content,
        "test": "退出码 0" in content and "pytest 输出" in content,
        "review": "复核结论：pass" in content,
        "report": status == "已完成" and "最近 pytest 退出码" in content,
    }
    tab.visit("/workspace", "Agent Workspace")
    title = json.dumps(REQUESTS[case][:120])
    tab.wait("document.body.innerText.includes(" + title + ")")
    tab.js("Array.from(document.querySelectorAll('button')).find(el => el.innerText.includes(" + title + ")).click()")
    tab.wait("location.pathname === '/workspace/" + task + "' && document.body.innerText.includes('导出任务记录')")
    checks["history"] = bool(tab.wait("document.body.innerText.includes('复核结论：')"))
    for path, heading, endpoint in [
        ("/", "Dashboard", "/dashboard/summary"),
        ("/skills", "Skill Center", "/skills"),
        ("/context", "Context Center", "/context/sessions"),
        (run_link, "Workflow Center", f"/workflow/runs/{run}/graph"),
        ("/evaluation", "Evaluation Center", "/eval/overview"),
        ("/settings/models", "Settings", "/settings/models"),
    ]:
        start = len(tab.api)
        tab.visit(path, heading)
        for _ in range(30):
            time.sleep(0.15)
            tab.js("document.readyState")
            if any(r["path"] == "/api/v1" + endpoint and r["status"] == 200 for r in tab.api[start:]):
                break
        else:
            checks[heading] = False
            continue
        checks[heading] = True
    checks["http"] = all(r["status"] < 400 for r in tab.api)
    return all(checks.values())


def main(case):
    dest = Path("data") / ("ui_" + uuid4().hex[:10])
    dest.mkdir(parents=True)
    print("UI evidence", dest, flush=True)
    with browser() as tab:
        report = {"case": case, "status": "FAIL", "http": tab.api}
        try:
            if observe(tab, case, dest, report):
                report["status"] = "PASS"
        finally:
            (dest / "browser.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf8")
            print(report["status"], report.get("checks"), flush=True)
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("case", choices=REQUESTS)
    raise SystemExit(main(parser.parse_args().case))
