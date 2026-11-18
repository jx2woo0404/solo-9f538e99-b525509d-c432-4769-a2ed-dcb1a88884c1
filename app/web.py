"""FastAPI operations UI: publish full zone versions, view the current
version, configure HTTP /health probes per A address, toggle the local
example target, and issue real DNS queries against the running UDP server."""

import html
import sys

import dnslib
from fastapi import FastAPI, Form
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from .deps import runtime
from .health import HEALTHY, UNHEALTHY, UNKNOWN
from .zone import Snapshot, ZONE, ZoneError, flatten_records, fqdn, parse_zone_text

app = FastAPI(title="svc.test. zone publisher", docs_url=None, redoc_url=None)

DEMO_NAME = "demo." + ZONE  # demo.svc.test.
DEMO_IP = "127.0.0.1"       # the web process itself is the example target

PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>{title}</title>
<style>
 body {{ font-family: system-ui, sans-serif; margin: 2rem auto; max-width: 1000px; color: #222; }}
 h1 {{ font-size: 1.4rem; }} h2 {{ font-size: 1.1rem; margin-top: 2rem; }}
 table {{ border-collapse: collapse; }} td, th {{ border: 1px solid #ccc; padding: 4px 10px; }}
 textarea {{ width: 100%; font-family: ui-monospace, monospace; }}
 input[type=text] {{ width: 24rem; }}
 .ok {{ background: #e6f7e6; border: 1px solid #8c8; padding: .6rem; }}
 .err {{ background: #fde8e8; border: 1px solid #c88; padding: .6rem; white-space: pre-wrap; }}
 .muted {{ color: #777; font-size: .9rem; }}
 code {{ background: #f2f2f2; padding: 0 4px; }}
 .pill {{ display: inline-block; padding: 1px 8px; border-radius: 10px; font-size: .85rem; }}
 .healthy {{ background: #d8f5d0; }} .unhealthy {{ background: #f8d0d0; }}
 .unknown {{ background: #eee; }}
 form.inline {{ display: inline; }}
</style></head><body>
<h1>svc.test. 区域发布 <span class="muted">zone publisher + health probes</span></h1>
{body}
</body></html>"""

STATE_CN = {
    HEALTHY: ("健康", "healthy"),
    UNHEALTHY: ("失败", "unhealthy"),
    UNKNOWN: ("待确认", "unknown"),
}


def esc(s):
    return html.escape(str(s), quote=True)


def page(body, title="svc.test. zone publisher", status_code=200):
    return HTMLResponse(PAGE.format(title=esc(title), body=body), status_code=status_code)


def current_snapshot():
    return runtime.holder.get()


def versions_table():
    rows = []
    for v in runtime.store.list_versions():
        mark = " ✅ current" if v["current"] else ""
        rows.append(
            f"<tr><td>{v['id']}</td><td>{esc(v['created_at'])}</td>"
            f"<td>{v['records']}</td><td>{esc(v['note'])}{mark}</td></tr>"
        )
    if not rows:
        return "<p class='muted'>尚未发布任何版本。</p>"
    return ("<table><tr><th>版本</th><th>发布时间 (UTC)</th><th>记录数</th><th>备注</th></tr>"
            + "".join(rows) + "</table>")


def records_table(snap):
    if snap is None:
        return "<p class='muted'>当前没有已发布版本。</p>"
    rows = []
    for name in sorted(snap.records):
        rec = snap.records[name]
        for ip in rec["A"]:
            rows.append(f"<tr><td>{esc(name)}</td><td>A</td><td>{esc(ip)}</td><td>{rec['ttl']}</td></tr>")
        if rec["CNAME"]:
            rows.append(
                f"<tr><td>{esc(name)}</td><td>CNAME</td><td>{esc(rec['CNAME'])}</td><td>{rec['ttl']}</td></tr>"
            )
    body = "".join(rows) or "<tr><td colspan=4 class='muted'>(空区域)</td></tr>"
    return ("<table><tr><th>名称</th><th>类型</th><th>值</th><th>TTL</th></tr>" + body + "</table>")


def _state_pill(state):
    label, cls = STATE_CN[state]
    return f"<span class='pill {cls}'>{label}</span>"


def probes_table(snap):
    """One row per A address of the current version + probe status."""
    if snap is None:
        return "<p class='muted'>发布版本后才能配置探测。</p>"
    config = runtime.health.get_config()
    rows = []
    for name in sorted(snap.records):
        rec = snap.records[name]
        for ip in rec["A"]:
            port = config.get((name, ip))
            if port is None:
                status = "<span class='muted'>未配置（照旧返回）</span>"
                action = (
                    f"<form class='inline' method='post' action='/probes'>"
                    f"<input type='hidden' name='name' value='{esc(name)}'>"
                    f"<input type='hidden' name='ip' value='{esc(ip)}'>"
                    f"<input type='text' name='port' placeholder='HTTP 端口' required"
                    f" style='width:7rem'> <button type='submit'>配置探测</button></form>"
                )
            else:
                status = _probe_status(name, ip, port)
                action = (
                    f"<form class='inline' method='post' action='/probes'>"
                    f"<input type='hidden' name='name' value='{esc(name)}'>"
                    f"<input type='hidden' name='ip' value='{esc(ip)}'>"
                    f"<input type='text' name='port' value='{port}' style='width:7rem'>"
                    f" <button type='submit'>改端口</button></form> "
                    f"<form class='inline' method='post' action='/probes/clear'>"
                    f"<input type='hidden' name='name' value='{esc(name)}'>"
                    f"<input type='hidden' name='ip' value='{esc(ip)}'>"
                    f"<button type='submit'>清除</button></form>"
                )
            rows.append(
                f"<tr><td>{esc(name)}</td><td>{esc(ip)}</td>"
                f"<td>{esc(port) if port is not None else '—'}</td>"
                f"<td>{status}</td><td>{action}</td></tr>"
            )
    if not rows:
        return "<p class='muted'>当前版本没有 A 地址。</p>"
    extra = _stale_probe_rows(snap)
    return (
        "<table><tr><th>名称</th><th>A 地址</th><th>探测端口</th><th>当前状态</th><th>操作</th></tr>"
        + "".join(rows) + extra + "</table>"
    )


def _probe_status(name, ip, port):
    state = UNKNOWN
    for row in runtime.health.status_rows():
        if row["name"] == name and row["ip"] == ip and row["port"] == port:
            state = row["state"]
    return _state_pill(state)


def _stale_probe_rows(snap):
    """Configs whose name+IP is not an A address in the current version."""
    out = []
    for row in runtime.health.status_rows():
        if row["in_current_version"]:
            continue
        out.append(
            f"<tr><td>{esc(row['name'])}</td><td>{esc(row['ip'])}</td>"
            f"<td>{esc(row['port'])}</td><td>{_state_pill(row['state'])}"
            " <span class='muted'>(不在当前版本)</span></td><td>"
            f"<form class='inline' method='post' action='/probes/clear'>"
            f"<input type='hidden' name='name' value='{esc(row['name'])}'>"
            f"<input type='hidden' name='ip' value='{esc(row['ip'])}'>"
            "<button type='submit'>清除</button></form></td></tr>"
        )
    return "".join(out)


def demo_panel():
    healthy = runtime.demo_healthy
    state = _state_pill(HEALTHY if healthy else UNHEALTHY)
    return f"""
<h2>本机示例目标（可切换健康状态）</h2>
<p class='muted'>示例目标就是本网页进程自身：<code>GET http://{DEMO_IP}:{runtime.demo_port}/health</code>，
健康时返回 200，切换为故障后返回 503。点击“一键配置”会在当前区域发布
<code>{DEMO_NAME} A {DEMO_IP}</code> 并为其配置探测端口 {runtime.demo_port}。</p>
<p>当前示例目标状态：{state}</p>
<form class='inline' method='post' action='/demo/toggle'>
  <button type='submit'>{'切换为故障 (503)' if healthy else '切换为健康 (200)'}</button>
</form>
<form class='inline' method='post' action='/demo/setup'>
  <button type='submit'>一键配置示例区域与探测</button>
</form>
"""


def index_body(msg="", err=""):
    snap = current_snapshot()
    banner = ""
    if msg:
        banner += f"<div class='ok'>{esc(msg)}</div>"
    if err:
        banner += f"<div class='err'>{esc(err)}</div>"
    if snap is None:
        version_info = "<p><b>当前版本:</b> 无（DNS 对区域内查询返回 SERVFAIL）</p>"
        prefill = "web A 10.0.0.1 60\napp CNAME web\n"
    else:
        version_info = (
            f"<p><b>当前版本:</b> v{snap.version_id} "
            f"<span class='muted'>发布于 {esc(snap.created_at)}</span></p>"
        )
        prefill = snap.zone_text()
    return f"""
{banner}
<h2>当前版本记录</h2>
{version_info}
{records_table(snap)}

{demo_panel()}

<h2>HTTP 探测配置（按 A 地址配置端口，探测 GET /health，200 才算健康）</h2>
<p class='muted'>后台探测不阻塞 UDP 查询；确认失败后的新查询只返回健康地址，
经 CNAME 指向的名称同样筛选，全部不可用时返回无地址的 SERVFAIL。
未配置探测的名称照旧返回。重发区域、改端口或重启后均须重新确认健康。</p>
{probes_table(snap)}

<h2>发起真实查询（UDP → 本机权威 DNS）</h2>
<form method="get" action="/query">
  <input type="text" name="name" placeholder="web 或 web.svc.test." required>
  <select name="qtype">
    <option>A</option><option>CNAME</option><option>ANY</option>
  </select>
  <button type="submit">查询</button>
</form>

<h2>发布新版（整版提交，校验/写入任一失败则整版拒绝）</h2>
<form method="post" action="/publish">
  <p class='muted'>每行一条：<code>名称 A|CNAME 值 [TTL]</code>，# 为注释。
  CNAME 只能指向本区域内已定义的名称，循环或悬空将整版拒绝。</p>
  <textarea name="zone_text" rows="12">{esc(prefill)}</textarea>
  <p><input type="text" name="note" placeholder="备注（可选）"></p>
  <button type="submit">校验并发布</button>
</form>

<h2>版本历史</h2>
{versions_table()}
"""


def do_publish(zone_text, note):
    """Validate + atomically publish + swap snapshot + reset health state.

    Returns (status_code, payload). On validation failure 400; on write
    failure 500 and the old version/configuration keep serving.
    """
    try:
        parsed = parse_zone_text(zone_text)
    except ZoneError as exc:
        return 400, ("校验失败，整版已拒绝，当前版本不受影响：\n"
                     + "\n".join(exc.errors))
    rows = flatten_records(parsed)
    with runtime.publish_lock:
        try:
            vid, created = runtime.store.publish(rows, note=note.strip())
        except Exception as exc:  # sqlite3.Error or IO failure
            print(f"publish write failed: {exc!r}", file=sys.stderr)
            return 500, (f"写入失败（{type(exc).__name__}: {exc}），"
                        "整版未提交，当前版本与探测应答继续生效。")
        runtime.holder.set(Snapshot(vid, created, parsed))
    # new version: every (name, ip) must be re-confirmed, old results cannot
    # be looked up because state keys carry the new version id
    runtime.health.on_snapshot_swapped()
    return 303, vid


@app.get("/", response_class=HTMLResponse)
def index(msg: str = "", err: str = ""):
    if err:
        return page(index_body(err=err), status_code=400)
    return page(index_body(msg=msg))


@app.post("/publish", response_class=HTMLResponse)
def publish(zone_text: str = Form(...), note: str = Form("")):
    code, payload = do_publish(zone_text, note)
    if code == 303:
        return RedirectResponse(url=f"/?msg=已发布版本+v{payload}", status_code=303)
    status = 400 if code == 400 else 500
    title = "校验失败" if code == 400 else "写入失败"
    body = (f"<div class='err'>{esc(payload)}</div><p><a href='/'>返回</a></p>")
    return page(body, title=title, status_code=status)


# ------------------------------------------------------------- health probes
def _validate_probe_target(name_raw, ip_raw, port_raw):
    """A probe may only target an A address existing in the current version."""
    snap = current_snapshot()
    if snap is None:
        raise ValueError("当前没有已发布版本，无法配置探测")
    try:
        name = fqdn(name_raw)
    except ValueError as exc:
        raise ValueError(f"名称无效: {exc}")
    rec = snap.records.get(name)
    if rec is None or ip_raw not in rec["A"]:
        raise ValueError(f"{name} 的当前版本中不存在 A 地址 {ip_raw}")
    try:
        port = int(port_raw)
        if not (1 <= port <= 65535):
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError(f"端口必须是 1-65535 的整数，收到: {port_raw!r}")
    return name, ip_raw, port


@app.post("/probes", response_class=HTMLResponse)
def set_probe(name: str = Form(...), ip: str = Form(...), port: str = Form(...)):
    try:
        fqdn_name, addr, probe_port = _validate_probe_target(name, ip, port)
    except ValueError as exc:
        body = f"<div class='err'>{esc(exc)}</div><p><a href='/'>返回</a></p>"
        return page(body, title="探测配置无效", status_code=400)
    try:
        # write first: on failure the old config (and DNS answers) are kept
        runtime.health.set_port(fqdn_name, addr, probe_port)
    except Exception as exc:
        print(f"probe config write failed: {exc!r}", file=sys.stderr)
        body = (f"<div class='err'>探测配置写入失败（{esc(type(exc).__name__)}: {esc(exc)}），"
                "原配置与应答保持不变。</div><p><a href='/'>返回</a></p>")
        return page(body, title="写入失败", status_code=500)
    return RedirectResponse(
        url=f"/?msg=已配置探测+{fqdn_name}+{addr}+:+{probe_port}+(须重新确认健康)",
        status_code=303,
    )


@app.post("/probes/clear", response_class=HTMLResponse)
def clear_probe(name: str = Form(...), ip: str = Form(...)):
    try:
        fqdn_name = fqdn(name)
    except ValueError as exc:
        body = f"<div class='err'>{esc(exc)}</div><p><a href='/'>返回</a></p>"
        return page(body, title="探测配置无效", status_code=400)
    try:
        runtime.health.clear(fqdn_name, ip)
    except Exception as exc:
        print(f"probe config delete failed: {exc!r}", file=sys.stderr)
        body = (f"<div class='err'>删除失败（{esc(type(exc).__name__)}: {esc(exc)}），"
                "原配置与应答保持不变。</div><p><a href='/'>返回</a></p>")
        return page(body, title="写入失败", status_code=500)
    return RedirectResponse(url=f"/?msg=已清除探测+{fqdn_name}+{ip}", status_code=303)


# --------------------------------------------------------- local demo target
@app.get("/health")
def health_endpoint():
    """The local example target. 200 only while toggled healthy."""
    if runtime.demo_healthy:
        return JSONResponse({"status": "ok", "target": DEMO_NAME}, status_code=200)
    return JSONResponse({"status": "fail", "target": DEMO_NAME}, status_code=503)


@app.post("/demo/toggle")
def demo_toggle():
    runtime.demo_healthy = not runtime.demo_healthy
    state = "健康 (200)" if runtime.demo_healthy else "故障 (503)"
    return RedirectResponse(url=f"/?msg=示例目标已切换为{state}", status_code=303)


@app.post("/demo/setup")
def demo_setup():
    """Publish demo A record (merged into the current zone) + its probe."""
    snap = current_snapshot()
    text = (snap.zone_text() + "\n") if snap is not None else ""
    text += f"{DEMO_NAME} A {DEMO_IP} 30\n"
    code, payload = do_publish(text, note="add local demo target")
    if code != 303:
        status = 400 if code == 400 else 500
        body = f"<div class='err'>{esc(payload)}</div><p><a href='/'>返回</a></p>"
        return page(body, title="示例配置失败", status_code=status)
    try:
        runtime.health.set_port(DEMO_NAME, DEMO_IP, runtime.demo_port)
    except Exception as exc:
        print(f"demo probe write failed: {exc!r}", file=sys.stderr)
        body = (f"<div class='err'>示例区域已发布，但探测写入失败（{esc(type(exc).__name__)}: "
                f"{esc(exc)}），原探测配置保持不变。</div><p><a href='/'>返回</a></p>")
        return page(body, title="写入失败", status_code=500)
    return RedirectResponse(
        url=f"/?msg=示例目标已发布并配置探测+({DEMO_NAME}+{DEMO_IP}:{runtime.demo_port})",
        status_code=303,
    )


@app.get("/query", response_class=HTMLResponse)
def query(name: str = "", qtype: str = "A"):
    qtype = qtype.upper()
    if qtype not in ("A", "CNAME", "ANY"):
        return page("<div class='err'>仅支持 A / CNAME / ANY 查询</div><p><a href='/'>返回</a></p>",
                    status_code=400)
    try:
        qname = fqdn(name)
    except ValueError:
        qname = name.strip().lower().rstrip(".") + "."  # let the server REFUSE it
    try:
        pkt = dnslib.DNSRecord.question(qname, qtype).send(
            runtime.dns_query_host, runtime.dns_query_port, timeout=3
        )
        resp = dnslib.DNSRecord.parse(pkt)
    except Exception as exc:
        body = f"<div class='err'>查询失败: {esc(exc)}</div><p><a href='/'>返回</a></p>"
        return page(body, title="查询失败", status_code=502)

    rcode = dnslib.RCODE[resp.header.rcode]
    lines = [f";; ->>HEADER<<- rcode: {rcode}, aa: {resp.header.aa}"]
    for rr in resp.rr:
        lines.append(f"{rr.rname} {rr.ttl} IN {dnslib.QTYPE[rr.rtype]} {rr.rdata}")
    if not resp.rr:
        lines.append(";; (no answer records)")
    body = (f"<h2>查询 {esc(qname)} {qtype}</h2><pre>{esc(chr(10).join(lines))}</pre>"
            "<p><a href='/'>返回</a></p>")
    return page(body, title=f"query {qname}")


@app.get("/api/current")
def api_current():
    snap = current_snapshot()
    if snap is None:
        return {"version": None, "records": []}
    records = []
    for name in sorted(snap.records):
        rec = snap.records[name]
        for ip in rec["A"]:
            records.append({"name": name, "type": "A", "value": ip, "ttl": rec["ttl"]})
        if rec["CNAME"]:
            records.append({"name": name, "type": "CNAME", "value": rec["CNAME"], "ttl": rec["ttl"]})
    return {"version": snap.version_id, "created_at": snap.created_at, "records": records}


@app.get("/api/versions")
def api_versions():
    return runtime.store.list_versions()


@app.get("/api/probes")
def api_probes():
    """Probe configuration plus live confirmed state for the current version."""
    return {"probes": runtime.health.status_rows()}


@app.post("/api/probes/gate")
def api_probe_gate(blocked: str = "false"):
    """Test-only: block/release background probe cycles for deterministic
    assertions of the unconfirmed state. Production never calls this.

    Query param is a literal string so 'true'/'false' cannot be silently
    coerced by FastAPI's boolean parsing.
    """
    is_blocked = blocked.lower() in ("1", "true", "yes")
    runtime.health.set_gate(is_blocked)
    return {"blocked": is_blocked}
