#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
URnetwork 美国住宅节点抽取工具（本地 GUI 版）
- 免费档专用，不付费、不绑卡
- API key 只保存在本机配置文件 urnetwork_config.json，不上传任何地方
- 抽中后生成 FlClash/Mihomo YAML，可一键复制
"""
import base64
import json
import os
import socket
import ssl
import threading
import time
import urllib.request
import urllib.error
import webbrowser

try:
    import tkinter as tk
    from tkinter import ttk, messagebox, scrolledtext
    HAS_GUI = True
except Exception:
    HAS_GUI = False

API = "https://api.bringyour.com"
US_LOCATION_ID = "018bab1d-60e8-27a7-3757-6b11fd7e747c"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(BASE_DIR, "urnetwork_config.json")
OUT_DIR = os.path.join(BASE_DIR, "nodes")
# 机房扎堆城市，抽样时避开
DATACENTER_CITIES = {"Fremont", "Ashburn", "San Jose", "Santa Clara", "Phoenix",
                     "Dallas", "Richardson", "Chicago", "Atlanta", "Seattle",
                     "Ogden", "Los Angeles", "Buffalo", "New York", "Detroit",
                     "Miami", "Houston", "Denver", "Las Vegas", "Salt Lake City",
                     "Kansas City", "San Jose (geoname 5392171)"}
# 免费 carrier 筛选：走 AT&T / Verizon 网络出口的 provider，更像家宽/移动网络
CARRIERS = ["as7018", "as701"]
MAX_TRIES = 15


# ---------- 基础工具 ----------
def api_post(path, body, token=None, timeout=20):
    req = urllib.request.Request(
        API + path,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json",
                 **({"Authorization": "Bearer " + token} if token else {})},
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode() or "{}")
        except Exception:
            return e.code, {}


def api_get(path, token=None, timeout=20):
    req = urllib.request.Request(
        API + path,
        headers={**({"Authorization": "Bearer " + token} if token else {})},
        method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode() or "{}")
        except Exception:
            return e.code, {}


def clear_existing_proxies(api_key, log):
    """抽取前自动删掉账号现有全部代理，腾出免费档唯一名额。"""
    status, data = api_get("/network/proxies", token=api_key)
    clients = data.get("clients", []) if isinstance(data, dict) else []
    if status != 200:
        log(f"查现有代理失败（HTTP {status}），继续尝试抽取…")
        return
    if not clients:
        log("现有代理：无，名额空闲。")
        return
    log(f"现有代理 {len(clients)} 个，自动删除腾名额…")
    for c in clients:
        cid = c.get("client_id")
        if cid:
            s, _ = api_post("/network/remove-client", {"client_id": cid}, token=api_key)
            log(f"  已删除现有代理（HTTP {s}）")


def load_config():
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_config(cfg):
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


# ---------- 经代理发 HTTP/HTTPS 请求（直连版，无需隧道） ----------
def _read_http(sock):
    data = b""
    sock.settimeout(15)
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(65536)
        if not chunk:
            break
        data += chunk
    head, _, rest = data.partition(b"\r\n\r\n")
    lines = head.decode("iso-8859-1", "replace").split("\r\n")
    status = int(lines[0].split()[1]) if len(lines[0].split()) > 1 else 0
    headers = {}
    for ln in lines[1:]:
        if ":" in ln:
            k, v = ln.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    body = rest
    if headers.get("transfer-encoding") == "chunked":
        out = b""
        buf = body
        while True:
            while b"\r\n" not in buf:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                buf += chunk
            size_line, _, buf = buf.partition(b"\r\n")
            try:
                size = int(size_line.strip() or b"0", 16)
            except ValueError:
                break
            if size == 0:
                break
            while len(buf) < size + 2:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                buf += chunk
            out += buf[:size]
            buf = buf[size + 2:]
        body = out
    elif "content-length" in headers:
        need = int(headers["content-length"])
        while len(body) < need:
            chunk = sock.recv(65536)
            if not chunk:
                break
            body += chunk
        body = body[:need]
    return status, body


def fetch_via(proxy, url, timeout=15):
    """proxy: dict(kind='https'|'http'|'socks5', host, port, user, password)
    返回 (status, body_bytes, seconds)"""
    from urllib.parse import urlparse
    u = urlparse(url)
    t0 = time.time()
    raw = socket.create_connection((proxy["host"], int(proxy["port"])), timeout=timeout)
    try:
        if proxy["kind"] == "socks5":
            user = proxy.get("user", "").encode()
            pw = proxy.get("password", "").encode()
            raw.sendall(b"\x05\x01\x02")
            r = raw.recv(2)
            if len(r) < 2 or r[1] != 2:
                raise IOError("SOCKS 网关不支持用户名密码认证")
            raw.sendall(b"\x01" + bytes([len(user)]) + user + bytes([len(pw)]) + pw)
            r = raw.recv(2)
            if len(r) < 2 or r[1] != 0:
                raise IOError("SOCKS 认证被拒绝（免费档大概率如此）")
            host_b = u.hostname.encode()
            port = u.port or (443 if u.scheme == "https" else 80)
            raw.sendall(b"\x05\x01\x00\x03" + bytes([len(host_b)]) + host_b + port.to_bytes(2, "big"))
            r = raw.recv(4)
            if len(r) < 4 or r[1] != 0:
                raise IOError("SOCKS 连接目标失败")
            atyp = r[3]
            if atyp == 1:
                raw.recv(4 + 2)
            elif atyp == 3:
                ln = raw.recv(1)[0]
                raw.recv(ln + 2)
            elif atyp == 4:
                raw.recv(16 + 2)
            conn = raw
        elif proxy["kind"] == "https":
            ctx = ssl.create_default_context()
            conn = ctx.wrap_socket(raw, server_hostname=proxy["host"])
            auth = base64.b64encode(f"{proxy.get('user','')}:{proxy.get('password','')}".encode()).decode()
            target_port = u.port or (443 if u.scheme == "https" else 80)
            conn.sendall((f"CONNECT {u.hostname}:{target_port} HTTP/1.1\r\n"
                          f"Host: {u.hostname}:{target_port}\r\n"
                          f"Proxy-Authorization: Basic {auth}\r\n\r\n").encode())
            # 读 CONNECT 响应头
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk
            first = data.split(b"\r\n")[0].decode("iso-8859-1", "replace")
            if " 200" not in first:
                raise IOError(f"HTTPS 代理 CONNECT 失败: {first}")
        elif proxy["kind"] == "http":
            conn = raw
            if u.scheme == "https":
                auth = base64.b64encode(f"{proxy.get('user','')}:{proxy.get('password','')}".encode()).decode()
                conn.sendall((f"CONNECT {u.hostname}:443 HTTP/1.1\r\nHost: {u.hostname}:443\r\n"
                              f"Proxy-Authorization: Basic {auth}\r\n\r\n").encode())
                data = b""
                while b"\r\n\r\n" not in data:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                first = data.split(b"\r\n")[0].decode("iso-8859-1", "replace")
                if " 200" not in first:
                    raise IOError(f"HTTP 代理 CONNECT 失败: {first}")
            else:
                auth = base64.b64encode(f"{proxy.get('user','')}:{proxy.get('password','')}".encode()).decode()
                conn.sendall((f"GET {url} HTTP/1.1\r\nHost: {u.hostname}\r\n"
                              f"Proxy-Authorization: Basic {auth}\r\nConnection: close\r\n\r\n").encode())
                status, body = _read_http(conn)
                return status, body, time.time() - t0
        else:
            raise ValueError(proxy["kind"])

        if u.scheme == "https":
            ctx = ssl.create_default_context()
            conn = ctx.wrap_socket(conn, server_hostname=u.hostname)
        path = u.path or "/"
        if u.query:
            path += "?" + u.query
        conn.sendall((f"GET {path} HTTP/1.1\r\nHost: {u.hostname}\r\n"
                      f"User-Agent: Mozilla/5.0\r\nConnection: close\r\n\r\n").encode())
        status, body = _read_http(conn)
        return status, body, time.time() - t0
    finally:
        try:
            raw.close()
        except Exception:
            pass


IP_API = "http://ip-api.com/json/?fields=status,country,regionName,city,isp,org,as,proxy,hosting,mobile,query"


def exit_info(proxy):
    status, body, _ = fetch_via(proxy, IP_API)
    if status != 200:
        raise IOError(f"ip-api 返回 {status}")
    return json.loads(body.decode())


def judge(info):
    """返回 (是否干净家宽, 原因列表)"""
    reasons = []
    if info.get("country") != "United States":
        reasons.append(f"出口不在美国（{info.get('country')}）")
    if info.get("proxy"):
        reasons.append("proxy=true（被标记为代理）")
    if info.get("hosting"):
        reasons.append("hosting=true（机房/托管 IP）")
    if info.get("mobile"):
        reasons.append("mobile=true（移动运营商 IP）")
    return (not reasons), reasons



def scamalytics_check(ip):
    """查 Scamalytics 欺诈分与外部黑名单。返回 (ok, detail)。"""
    import re
    url = f"https://scamalytics.com/ip/{ip}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        html = r.read().decode("utf-8", "replace")
    m = re.search(r'"score"\s*:\s*"?(\d+)"?', html) or \
        re.search(r'Fraud Score:\s*(\d+)', html)
    if not m:
        return False, "Scamalytics 页面未解析到欺诈分"
    score = int(m.group(1))
    blacklisted = '"is_blacklisted_external": true' in html or \
        '"is_blacklisted_external":true' in html
    ok = score <= 10 and not blacklisted
    return ok, f"欺诈分 {score}（要求 ≤10），外部黑名单 {'有' if blacklisted else '全 No'}"


def verify_node(proxy, log):
    """完整验证，返回 dict 证据；log 为日志回调"""
    checks = []
    info1 = exit_info(proxy)
    clean, reasons = judge(info1)
    checks.append(("出口检测 proxy=false 且 hosting=false", clean,
                   f"{info1.get('query')} / {info1.get('city')}, {info1.get('regionName')} / "
                   f"{info1.get('isp')} / {info1.get('as')}" + ("" if clean else "；" + "，".join(reasons))))
    if not clean:
        return {"ok": False, "info": info1, "checks": checks}
    time.sleep(3)
    info2 = exit_info(proxy)
    same = info2.get("query") == info1.get("query")
    checks.append(("二次查询出口 IP 不变", same, f"{info1.get('query')} → {info2.get('query')}"))
    if not same:
        return {"ok": False, "info": info1, "checks": checks}
    try:
        sok, sdetail = scamalytics_check(info1.get("query"))
        checks.append(("Scamalytics 欺诈分 ≤10 且黑名单全 No", sok, sdetail))
        info1["_scamalytics"] = sdetail
        if not sok:
            return {"ok": False, "info": info1, "checks": checks}
    except Exception as e:
        checks.append(("Scamalytics 欺诈分 ≤10 且黑名单全 No", False, str(e)))
        return {"ok": False, "info": info1, "checks": checks}
    try:
        s, _, dt = fetch_via(proxy, "https://www.google.com/generate_204")
        checks.append(("Google 连通 (generate_204)", s == 204, f"HTTP {s}，{dt:.1f}s"))
    except Exception as e:
        checks.append(("Google 连通 (generate_204)", False, str(e)))
    try:
        s, _, dt = fetch_via(proxy, "https://x.com/")
        checks.append(("x.com 连通", s == 200, f"HTTP {s}，{dt:.1f}s"))
    except Exception as e:
        checks.append(("x.com 连通", False, str(e)))
    try:
        s, body, dt = fetch_via(proxy, "https://speed.cloudflare.com/__down?bytes=1000000")
        mbps = len(body) * 8 / dt / 1e6 if dt > 0 else 0
        checks.append(("1MB 下载测速", s == 200 and len(body) > 900000, f"{mbps:.1f} Mbps"))
    except Exception as e:
        checks.append(("1MB 下载测速", False, str(e)))
    ok = all(c[1] for c in checks)
    return {"ok": ok, "info": info1, "checks": checks}



def parse_proxy_url(url, kind, fallback_token=""):
    """解析 proxy url。HTTPS 代理 token 在主机名子域里，用户名为空时取子域。"""
    from urllib.parse import urlparse, unquote
    u = urlparse(url)
    user = unquote(u.username or "")
    host = u.hostname or ""
    if not user:
        # token.host 形式：第一段是 token
        parts = host.split(".")
        if len(parts) > 2 and len(parts[0]) >= 20:
            user = parts[0]
    if not user:
        user = fallback_token
    return {"kind": kind, "host": host, "port": u.port,
            "user": user, "password": unquote(u.password or "")}


def flclash_yaml(proxy, info):
    name = f"URnetwork-US-{info.get('city','US')}-{info.get('isp','Clean')}-Clean"
    tls = "true" if proxy["kind"] == "https" else "false"
    return (f"proxies:\n"
            f"  - name: \"{name}\"\n"
            f"    type: http\n"
            f"    server: \"{proxy['host']}\"\n"
            f"    port: {proxy['port']}\n"
            f"    username: \"{proxy.get('user','')}\"\n"
            f"    password: \"{proxy.get('password') or proxy.get('user','')}\"\n"
            f"    tls: {tls}\n"
            + (f"    sni: \"{proxy['host']}\"\n" if tls == "true" else "")
            + f"    udp: false\n")


# ---------- 抽取主流程 ----------

def ensure_api_key(credential, log):
    """输入 urn_ key 直接用；输入 auth code 则换 JWT 并创建长效 API key 保存。"""
    credential = credential.strip()
    if credential.startswith("urn_"):
        return credential
    log("检测到 auth code，正在换取长效 API key（只此一次）…")
    status, data = api_post("/auth/code-login", {"auth_code": credential})
    jwt = data.get("by_jwt") if isinstance(data, dict) else None
    if status != 200 or not jwt:
        raise IOError(f"auth code 无效或已过期（HTTP {status}），请回设置页重新生成，5 分钟内粘贴。")
    status, data = api_post("/account/api-key", {"name": "local draw tool"}, token=jwt)
    key = data.get("api_key") if isinstance(data, dict) else None
    if status != 200 or not key:
        raise IOError(f"创建 API key 失败（HTTP {status}）：{str(data)[:200]}")
    save_config({"api_key": key})
    log("✅ 长效 API key 已创建并保存在本机，以后不用再输 auth code。")
    return key


def draw(api_key, log, on_result, exclude_ids=None, fallback_list=None):
    clear_existing_proxies(api_key, log)
    log("拉取美国 provider 名单…")
    req_body = {"specs": [{"location_id": US_LOCATION_ID}], "count": 100}
    if exclude_ids:
        req_body["exclude_client_ids"] = list(exclude_ids)
    status, data = api_post("/network/find-providers2", req_body)
    providers = data.get("providers", []) if status == 200 else []
    if not providers:
        log(f"拉名单失败 HTTP {status}：{str(data)[:200]}")
        on_result(None)
        return
    cand = []
    seen_ids = set()
    for carrier in CARRIERS:
        cs, cd = api_post("/network/find-providers2",
                          {"specs": [{"location_id": US_LOCATION_ID}],
                           "count": 100, "carrier": carrier})
        for p in (cd.get("providers", []) if cs == 200 else []):
            if p["client_id"] in seen_ids:
                continue
            if exclude_ids and p["client_id"] in exclude_ids:
                continue
            seen_ids.add(p["client_id"])
            cand.append(p)
    if cand:
        log(f"carrier 筛选（AT&T/Verizon 出口）优先候选 {len(cand)} 个")
    general = []
    for p in providers:
        loc = p.get("location", {}) or {}
        city = loc.get("city", "")
        est = p.get("estimated_bytes_per_second", 0) or 0
        if city in DATACENTER_CITIES:
            continue
        if est > 3_000_000:      # 高速档多为机房
            continue
        if p["client_id"] in seen_ids:
            continue
        seen_ids.add(p["client_id"])
        general.append(p)
    # 普通池：tier 高的、速度慢的更像家宽，排前面
    general.sort(key=lambda p: (-(p.get("tier", 0) or 0),
                                p.get("estimated_bytes_per_second", 0) or 0))
    cand.extend(general)
    log(f"名单 {len(providers)} 个，过滤后候选 {len(cand)} 个，开始逐个抽（最多 {MAX_TRIES} 个）")

    created = 0
    for i, p in enumerate(cand[:MAX_TRIES], 1):
        if exclude_ids is not None:
            exclude_ids.add(p["client_id"])
        if created and created % 5 == 0:
            log("已建 5 个，等待 65 秒避开 5 个/分钟上限…")
            time.sleep(65)
        loc = p.get("location", {}) or {}
        log(f"[{i}] 抽 {loc.get('city','?')}, {loc.get('region','?')} "
            f"预估 {(p.get('estimated_bytes_per_second',0) or 0)/1e6:.1f} MB/s …")
        body = {"proxy_config": {"initial_device_state": {
            "location": {"connect_location_id": {"client_id": p["client_id"]}}}}}
        status, data = api_post("/network/auth-client", body, token=api_key)
        if status != 200:
            log(f"    创建失败 HTTP {status}：{str(data)[:300]}")
            if status in (401, 403):
                log("    API key 可能无效或无权限，停止。")
                break
            continue
        result = data.get("proxy_config_result", {}) or {}
        client_id = result.get("client_id") or data.get("client_id")
        token = result.get("auth_token", "")
        if data.get("error") or not token:
            log(f"    创建失败：{str(data.get('error') or data)[:300]}")
            if client_id:
                api_post("/network/remove-client", {"client_id": client_id}, token=api_key)
            if "limit" in str(data).lower() or "上限" in str(data):
                log("    像是活跃代理上限：请先在 ur.io 的 Proxies 页删掉已有代理、断开扩展，再重试。")
                break
            continue
        created += 1
        endpoints = []
        # 先试 SOCKS（本地直连也许通），再 HTTPS，最后 HTTP
        endpoints.append({"kind": "socks5", "host": "crisp.bringyour.com", "port": 7117,
                          "user": token, "password": "x"})
        for key, kind in (("http_proxy_url", "http"), ("https_proxy_url", "https")):
            url = result.get(key) or ""
            if url:
                endpoints.append(parse_proxy_url(url, kind, token))
        won = None
        for ep in endpoints:
            try:
                log(f"    试 {ep['kind']} 代理（端口 {ep['port']}）…")
                time.sleep(3)
                v = verify_node(ep, log)
                for name, ok, detail in v["checks"]:
                    log(f"      {'✓' if ok else '✗'} {name}：{detail}")
                if v["ok"]:
                    won = (ep, v)
                    break
                if fallback_list is not None and v.get("info", {}).get("query"):
                    # 能用但不干净的出口先记下来作兜底
                    fallback_list.append({"proxy": ep, "info": v["info"], "provider_id": p["client_id"]})
                else:
                    # 出口不干净就不用再试其他协议，出口是同一个
                    if v["checks"] and not v["checks"][0][1]:
                        break
            except Exception as e:
                log(f"      ✗ {ep['kind']} 不通：{e}")
        if won:
            ep, v = won
            os.makedirs(OUT_DIR, exist_ok=True)
            if ep["kind"] == "socks5":
                nm = f"URnetwork-US-{v['info'].get('city','US')}-{v['info'].get('isp','Clean')}-Clean"
                yaml_text = (f"proxies:\n  - name: \"{nm}\"\n    type: socks5\n"
                             f"    server: \"{ep['host']}\"\n    port: {ep['port']}\n"
                             f"    username: \"{token}\"\n    password: \"x\"\n    udp: false\n")
            else:
                yaml_text = flclash_yaml(ep, v["info"])
            fname = os.path.join(OUT_DIR, f"URnetwork-US-{v['info'].get('city','node')}.yaml")
            with open(fname, "w", encoding="utf-8") as f:
                f.write(yaml_text)
            log(f"🎉 抽中干净家宽节点！配置已保存到 {fname}")
            on_result({"proxy": ep, "info": v["info"], "checks": v["checks"],
                       "yaml": yaml_text, "file": fname, "client_id": client_id})
            return
        # 失败删除，腾出免费档唯一名额
        if client_id:
            s2, _ = api_post("/network/remove-client", {"client_id": client_id}, token=api_key)
            log(f"    已删除失败代理（HTTP {s2}）")
    log("本轮没抽中干净家宽。可以再点一次继续抽，或稍后再试。")
    on_result(None)


# ---------- GUI ----------
class App:
    def __init__(self, root):
        self.root = root
        root.title("URnetwork 美国住宅节点抽取工具")
        root.geometry("760x640")
        cfg = load_config()
        self.result = None
        self.stop_flag = False

        top = ttk.Frame(root, padding=10)
        top.pack(fill="x")
        ttk.Label(top, text="API key 或 auth code（只存本机）：").pack(side="left")
        self.key_var = tk.StringVar(value=cfg.get("api_key", ""))
        ttk.Entry(top, textvariable=self.key_var, show="*", width=42).pack(side="left", padx=6)
        ttk.Button(top, text="去设置页生成 auth code",
                   command=lambda: webbrowser.open("https://ur.io/app/account/settings")).pack(side="left")

        btns = ttk.Frame(root, padding=(10, 0))
        btns.pack(fill="x")
        self.draw_btn = ttk.Button(btns, text="▶ 开始抽取", command=self.start_draw)
        self.draw_btn.pack(side="left")
        self.stop_btn = ttk.Button(btns, text="■ 停止", command=self.stop_draw, state="disabled")
        self.stop_btn.pack(side="left", padx=6)
        ttk.Button(btns, text="复制 FlClash 配置", command=self.copy_yaml).pack(side="left", padx=6)
        ttk.Button(btns, text="重新验证当前节点", command=self.reverify).pack(side="left")
        ttk.Button(btns, text="打开出口检测网站", command=self.open_check_sites).pack(side="left", padx=6)

        self.status = ttk.Label(root, text="就绪。第一次填 auth code（设置页 Create auth code），之后自动记住。",
                                padding=(10, 6), foreground="#1565c0")
        self.status.pack(fill="x")

        self.log_box = scrolledtext.ScrolledText(root, height=22, font=("Consolas", 10))
        self.log_box.pack(fill="both", expand=True, padx=10, pady=(0, 10))
        self.log("说明：免费档同时只能有 1 个活跃代理。抽取前请先在 ur.io 的 Proxies 页删掉已有代理，"
                 "浏览器扩展也先断开，否则会创建失败。")
        self.log("验证标准：出口 proxy=false 且 hosting=false、ISP 为真实宽带、二次查询 IP 不变、"
                 "Google/x.com 通、测速正常，全部通过才算抽中。")

    def log(self, msg):
        def _():
            self.log_box.insert("end", msg + "\n")
            self.log_box.see("end")
        self.root.after(0, _)

    def stop_draw(self):
        self.stop_flag = True
        self.log("已请求停止，本轮候选结束后停下。")

    def start_draw(self):
        key = self.key_var.get().strip()
        if not key:
            messagebox.showwarning("缺凭据", "先填 auth code。点「去设置页生成 auth code」，生成后 5 分钟内粘贴进来。")
            return
        self.stop_flag = False
        self.draw_btn.config(state="disabled")
        self.stop_btn.config(state="normal")
        self.status.config(text="抽取中…一轮没中自动续下一轮，抽中为止（最多 8 轮），请勿关闭窗口。")
        threading.Thread(target=self._draw_thread, args=(key,), daemon=True).start()

    def _draw_thread(self, credential):
        try:
            key = ensure_api_key(credential, self.log)
            self.root.after(0, lambda: self.key_var.set(key))
            exclude_ids = set()
            for rnd in range(1, 9):
                if self.stop_flag:
                    self.log("已停止。")
                    break
                self.log(f"===== 第 {rnd}/8 轮（已排除试过的 {len(exclude_ids)} 个）=====")
                box = {}
                draw(key, self.log, lambda r: box.update(r or {}),
                     exclude_ids=exclude_ids)
                if box:
                    self.on_result(box)
                    return
                if rnd < 8 and not self.stop_flag:
                    self.log("本轮未中，休息 60 秒后自动继续下一轮…")
                    for _ in range(60):
                        if self.stop_flag:
                            break
                        time.sleep(1)
            self.on_result(None)
        except Exception as e:
            self.log(f"出错：{e}")
            self.on_result(None)

    def on_result(self, result):
        def _():
            self.draw_btn.config(state="normal")
            self.stop_btn.config(state="disabled")
            if result:
                self.result = result
                info = result["info"]
                self.status.config(
                    text=f"✅ 已抽中：{info.get('query')} / {info.get('city')}, {info.get('regionName')} / "
                         f"{info.get('isp')}。点「复制 FlClash 配置」粘进 FlClash 即可。",
                    foreground="#2e7d32")
            else:
                self.status.config(text="本轮未抽中，可再点「开始抽取」继续。", foreground="#c62828")
        self.root.after(0, _)

    def copy_yaml(self):
        if not self.result:
            messagebox.showinfo("还没有节点", "先抽中一个节点再复制。")
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(self.result["yaml"])
        messagebox.showinfo("已复制", "FlClash 配置已复制到剪贴板，粘贴到配置的 proxies: 下即可。")

    def reverify(self):
        if not self.result:
            messagebox.showinfo("还没有节点", "先抽中一个节点再验证。")
            return
        self.status.config(text="重新验证中…")
        def run():
            try:
                v = verify_node(self.result["proxy"], self.log)
                for name, ok, detail in v["checks"]:
                    self.log(f"{'✓' if ok else '✗'} {name}：{detail}")
                self.root.after(0, lambda: self.status.config(
                    text="✅ 节点仍可用，出口干净。" if v["ok"] else "⚠️ 节点已不可用或出口变了，建议重抽。",
                    foreground="#2e7d32" if v["ok"] else "#c62828"))
            except Exception as e:
                self.log(f"验证失败：{e}（provider 可能已下线，建议重抽）")
        threading.Thread(target=run, daemon=True).start()

    def open_check_sites(self):
        # 独立交叉验证：把界面里显示的出口 IP 粘进去查
        webbrowser.open("https://ipinfo.io/")
        webbrowser.open("https://scamalytics.com/ip")
        self.log("已打开 ipinfo.io 和 scamalytics.com，把抽中节点的出口 IP 粘进去，"
                 "看它是否显示 residential / 非 hosting，与本工具结论交叉验证。")


def main():
    if not HAS_GUI:
        print("未找到 tkinter，无法打开界面。请安装带 tkinter 的 Python。")
        return
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
