#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GitHub Actions 无头版：循环抽取直到抽中干净家宽，结果发钉钉。
环境变量（放 GitHub Secrets）：
  URNETWORK_API_KEY   urn_ 开头的长效 key
  DINGTALK_WEBHOOK    钉钉机器人 webhook 完整地址
  SEND_CONFIG         可选，=1 时把 FlClash 配置也发到钉钉（默认不发）
  MAX_ROUNDS          可选，最多抽几轮，默认 999（实际由时间上限控制）
  MAX_MINUTES         可选，最长跑多少分钟，默认 340（约 5.8 小时）
  NOTIFY_AT_CST       可选，北京时间几点没结果先发钉钉告知，默认 8
"""
import json
import os
import sys
import time
import re
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import urnetwork_tool as tool


def masked_print(*args):
    """日志打码出口 IP，避免结果外泄。"""
    text = " ".join(str(a) for a in args)
    text = re.sub(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", "***.***.***.***", text)
    print(text)


def dingtalk(text, title="URnetwork 节点通知"):
    hook = os.environ.get("DINGTALK_WEBHOOK", "").strip()
    if not hook:
        print("未配置 DINGTALK_WEBHOOK，跳过通知")
        return
    payload = {"msgtype": "markdown",
               "markdown": {"title": title, "text": text}}
    req = urllib.request.Request(
        hook,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST")
    with urllib.request.urlopen(req, timeout=20) as r:
        print("钉钉返回：", r.read().decode()[:200])


def node_message(heading, info, extra_lines=None, yaml_text=""):
    lines = [f"## {heading}", "",
             f"- **出口**：{info.get('query')} / {info.get('city')}, {info.get('regionName')}",
             f"- **ISP**：{info.get('isp')} / {info.get('as')}"]
    if extra_lines:
        lines += extra_lines
    if info.get("_scamalytics"):
        lines.append(f"- **Scamalytics**：{info['_scamalytics']}")
    if info.get("query"):
        lines.append(f"- **ping0 复核**：https://ping0.cc/ip/{info['query']}")
        lines.append(f"- **IPPure 复核**：https://ippure.com/?ip={info['query']}")
    # 纯净度条（按 Scamalytics 欺诈分，越低越纯净）
    import re as _re
    m = _re.search(r"欺诈分 (\d+)", info.get("_scamalytics", ""))
    if m:
        score = int(m.group(1))
        filled = max(1, round(score / 10))
        bar = "🟩" * (10 - filled) + "⬜" * filled
        label = "极度纯净" if score <= 10 else ("纯净" if score <= 25 else "有风险")
        lines += ["", f"**纯净度** {bar} 欺诈分 {score}% · {label}"]
    url = subscription_url()
    if url:
        lines += ["", f"**FlClash 固定订阅**（内容已自动更新，刷新即可）：",
                  f"[{url}]({url})"]
    if yaml_text:
        lines += ["", "**FlClash 配置**：", "```yaml", yaml_text.strip(), "```"]
    return "\n".join(lines)



def _find_proxy_urls(obj):
    """在 /network/proxies 返回里递归找 https/http proxy url。"""
    found = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in ("https_proxy_url", "http_proxy_url") and v:
                found[k] = v
            else:
                found.update(_find_proxy_urls(v))
    elif isinstance(obj, list):
        for item in obj:
            found.update(_find_proxy_urls(item))
    return found



def _find_auth_token(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == "auth_token" and v:
                return v
            r = _find_auth_token(v)
            if r:
                return r
    elif isinstance(obj, list):
        for item in obj:
            r = _find_auth_token(item)
            if r:
                return r
    return ""


def check_existing(key):
    """验证现有节点是否仍干净可用；可用返回 info，否则 None。"""
    status, data = tool.api_get("/network/proxies", token=key)
    clients = data.get("clients", []) if isinstance(data, dict) else []
    if status != 200 or not clients:
        print("无现有节点，需要抽取。")
        return None
    urls = _find_proxy_urls(clients[0])
    for key_name, kind in (("http_proxy_url", "http"), ("https_proxy_url", "https")):
        url = urls.get(key_name)
        if not url:
            continue
        ep = tool.parse_proxy_url(url, kind, _find_auth_token(clients[0]))
        for attempt in range(1, 4):
            try:
                v = tool.verify_node(ep, masked_print)
                for name, ok, detail in v["checks"]:
                    print(f"{'✓' if ok else '✗'} {name}：{detail}")
                if v["ok"]:
                    v["info"]["_yaml"] = tool.flclash_yaml(ep, v["info"])
                    return v["info"]
                info = v.get("info") or {}
                if info.get("proxy") or info.get("hosting"):
                    print("现有节点已不干净，将重抽。")
                    return None
                print(f"现有节点第 {attempt} 次验证未全过，稍后重试。")
            except Exception as e:
                print(f"现有节点第 {attempt} 次验证失败：{e}")
            if attempt < 3:
                time.sleep(5)
        print("现有节点多次验证未通过，将重抽。")
        return None
    print("现有节点无可用代理地址，将重抽。")
    return None

FALLBACKS = []
FALLBACK_DUE = False


def fallback_text(limit=3):
    """挑最好的几个可用但不干净的节点，生成兜底配置文本。"""
    seen, items = set(), []
    def score(f):
        info = f["info"]
        s = 0
        if not info.get("proxy"): s += 2
        if not info.get("hosting"): s += 2
        return s
    for f in sorted(FALLBACKS, key=score, reverse=True):
        ip = f["info"].get("query")
        if ip in seen:
            continue
        seen.add(ip)
        items.append(f)
        if len(items) >= limit:
            break
    if not items:
        return "目前连可用的兜底节点都还没有，正在继续抽。"
    lines = [f"先给你 {len(items)} 个可用兜底节点将就用（注意：不是干净家宽，"
             "多为机房出口，注册重要账号别用）："]
    for f in items:
        info = f["info"]
        lines.append(f"- {info.get('query')} / {info.get('city')}, {info.get('regionName')} / "
                     f"{info.get('isp')}（proxy={str(info.get('proxy')).lower()}, "
                     f"hosting={str(info.get('hosting')).lower()}）")
        if f["proxy"]["kind"] != "socks5":
            lines.append(tool.flclash_yaml(f["proxy"], info).replace(
                "URnetwork-US-", "URnetwork-Fallback-", 1))
    return "\n".join(lines)



def recreate_best_fallback(key):
    """把最好的兜底 provider 重新建活（保持不删），返回 (info, yaml) 或 None。"""
    if not FALLBACKS:
        return None
    def score(f):
        info = f["info"]
        return (0 if info.get("proxy") else 2) + (0 if info.get("hosting") else 2)
    best = sorted(FALLBACKS, key=score, reverse=True)[0]
    tool.clear_existing_proxies(key, masked_print)
    body = {"proxy_config": {"initial_device_state": {
        "location": {"connect_location_id": {"client_id": best["provider_id"]}}}}}
    status, data = tool.api_post("/network/auth-client", body, token=key)
    result = data.get("proxy_config_result", {}) or {}
    token = result.get("auth_token", "")
    if status != 200 or not token:
        print(f"兜底节点重建失败 HTTP {status}")
        return None
    from urllib.parse import urlparse, unquote
    for key_name, kind in (("http_proxy_url", "http"), ("https_proxy_url", "https")):
        url = result.get(key_name) or ""
        if not url:
            continue
        u = urlparse(url)
        ep = {"kind": kind, "host": u.hostname, "port": u.port,
              "user": unquote(u.username or token), "password": unquote(u.password or "")}
        try:
            time.sleep(3)
            info = tool.exit_info(ep)
            yaml_text = tool.flclash_yaml(ep, info).replace(
                "URnetwork-US-", "URnetwork-Fallback-", 1)
            return info, yaml_text
        except Exception as e:
            print(f"兜底节点验证失败：{e}")
    return None

def run_until_success(key, max_rounds, max_minutes):
    """一轮没中自动下一轮，跨轮排除已试 provider，直到抽中或达到上限。"""
    exclude_ids = set()
    deadline = time.time() + max_minutes * 60
    for rnd in range(1, max_rounds + 1):
        if time.time() > deadline:
            print(f"已达时间上限 {max_minutes} 分钟，停止。")
            break
        print(f"===== 第 {rnd}/{max_rounds} 轮（已排除试过的 {len(exclude_ids)} 个）=====")
        result_box = {}
        tool.draw(key, masked_print, lambda r: result_box.update(r or {}),
                  exclude_ids=exclude_ids, fallback_list=FALLBACKS)
        if result_box:
            return result_box, rnd
        if FALLBACK_DUE:
            print("已到兜底时间，停止抽取，建兜底节点。")
            return "fallback", rnd
        if rnd < max_rounds:
            print("本轮未中，休息 60 秒后继续下一轮…")
            time.sleep(60)
    return None, max_rounds


def start_interim_notifier():
    """北京时间 NOTIFY_AT_CST 点时若还没出结果，先发钉钉告知并继续抽。"""
    import threading
    from datetime import datetime, timedelta, timezone
    hour = int(os.environ.get("NOTIFY_AT_CST", "8"))
    cst = timezone(timedelta(hours=8))
    now = datetime.now(cst)
    target = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    if target <= now:
        return
    delay = (target - now).total_seconds()
    def notify():
        global FALLBACK_DUE
        FALLBACK_DUE = True
        dingtalk(f"【URnetwork】到 {hour}:00 暂时还没有抽中干净家宽。"
                 "本轮结束后我会把最好的可用兜底节点建好发你先用，"
                 "干净家宽明晚继续抽。")
    threading.Timer(delay, notify).start()
    print(f"已设定 {hour}:00 北京时间未出结果先行告知（{delay/60:.0f} 分钟后）。")


def write_status(status):
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write(f"status={status}\n")



def full_profile(node_yaml):
    """把单个节点配置包成 FlClash 可订阅的完整 profile。"""
    proxies = node_yaml.strip()
    if proxies.startswith("proxies:"):
        proxies = proxies[len("proxies:"):].strip("\n")
    # 取节点名
    import re
    names_all = re.findall(r'name:\s*"([^"]+)"', proxies)
    name = names_all[0] if names_all else "URnetwork"
    # 可选：RELAY_PROXY_YAML 为单个中转节点配置（- name: ... 多行），
    # 插入后 URnetwork 节点经中转拨号（dialer-proxy），解决本地直连网关不通。
    relay = os.environ.get("RELAY_PROXY_YAML", "").strip()
    relay_group = ""
    if relay:
        names = [n.strip() for n in
                 re.findall(r'-\s*name:\s*"?([^"\n]+)"?', relay)]
        if not names:
            names = ["Relay"]
        if not relay.startswith("-"):
            relay = "- " + relay.replace("\n", "\n  ")
        relay = "\n".join("  " + ln if ln.strip() else ln
                          for ln in relay.splitlines())
        if len(names) == 1:
            dialer = names[0]
        else:
            dialer = "RelayAuto"
            relay_group = ("  - name: RelayAuto\n"
                           "    type: url-test\n"
                           "    url: https://www.gstatic.com/generate_204\n"
                           "    interval: 300\n"
                           "    tolerance: 50\n"
                           f"    proxies: {names!r}\n")
        proxies = proxies.rstrip() + f"\n    dialer-proxy: \"{dialer}\"\n" + relay + "\n"
    return ("mixed-port: 7890\n"
            "allow-lan: false\n"
            "mode: rule\n"
            "log-level: info\n"
            "proxies:\n" + proxies + "\n"
            "proxy-groups:\n" + relay_group +
            "  - name: URnetwork\n"
            "    type: select\n"
            f"    proxies: {names_all + ['DIRECT']!r}\n"
            "rules:\n"
            "  - MATCH,URnetwork\n")


def update_gist(node_yaml):
    """更新 Secret Gist 订阅内容。需环境变量 GIST_ID、GH_GIST_TOKEN。"""
    gist_id = os.environ.get("GIST_ID", "").strip()
    token = os.environ.get("GH_GIST_TOKEN", "").strip()
    if not gist_id or not token:
        print("未配置 GIST_ID/GH_GIST_TOKEN，跳过订阅更新")
        return
    body = json.dumps({"files": {
        "urnetwork.yaml": {"content": full_profile(node_yaml)},
        "urnetwork-payload.yaml": {"content": payload_yaml(node_yaml)},
    }}).encode()
    req = urllib.request.Request(
        f"https://api.github.com/gists/{gist_id}",
        data=body, method="PATCH",
        headers={"Authorization": "Bearer " + token,
                 "Accept": "application/vnd.github+json",
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            print("订阅 Gist 更新成功", r.status)
    except Exception as e:
        print(f"订阅 Gist 更新失败：{e}")


def payload_yaml(node_yaml):
    """payload：每个节点都加 dialer-proxy 中转。"""
    lines = []
    for ln in node_yaml.rstrip().splitlines():
        lines.append(ln)
        if ln.strip().startswith("udp:"):
            lines.append('    dialer-proxy: "URnetwork中转"')
    return "\n".join(lines) + "\n"


def merge_yamls(yamls):
    """多个单节点 yaml 合并成一个 proxies 列表，重名加序号。"""
    import re
    entries, seen = [], {}
    for y in yamls:
        body = y.strip()
        if body.startswith("proxies:"):
            body = body[len("proxies:"):].strip("\n")
        m = re.search(r'name:\s*"([^"]+)"', body)
        if m:
            name = m.group(1)
            seen[name] = seen.get(name, 0) + 1
            if seen[name] > 1:
                body = body.replace(f'"{name}"', f'"{name} #{seen[name]}"', 1)
        entries.append(body)
    return "proxies:\n" + "\n".join(entries) + "\n"


FAST_COUNTRIES = [("Japan", "日本", "018bab1d-602c-3952-cc71-7573a687fe34"),
                  ("South Korea", "韩国", "018bab1d-7a47-a10d-1f45-a2b4e6459a4a"),
                  ("Hong Kong", "香港", "018bab1d-7f43-4aa4-662e-fc393d0546a6"),
                  ("Singapore", "新加坡", "018bab1d-72ce-3373-16b8-99bb0c4a4fea"),
                  ("Taiwan", "台湾", "018bab1d-5794-57ff-bc30-f35d2b9b5df3")]

def _fast_yaml(proxy, info, label):
    import re as _re
    y = tool.flclash_yaml(proxy, info)
    y = _re.sub(r'name: ".*?"',
                f'name: "URnetwork{label}高速 · {info.get("city","")}"', y, count=1)
    return y

def check_existing_fast(key):
    status, data = tool.api_get("/network/proxies", token=key)
    clients = data.get("clients", []) if isinstance(data, dict) else []
    if status != 200 or not clients:
        return None
    urls = _find_proxy_urls(clients[0])
    url = urls.get("http_proxy_url")
    if not url:
        return None
    ep = tool.parse_proxy_url(url, "http", _find_auth_token(clients[0]))
    try:
        info = tool.exit_info(ep)
        code = info.get("countryCode")
        label = dict((c, l) for c, l, _ in FAST_COUNTRIES).get(info.get("country"))
        if not label:
            return None
        st, _, _ = tool.fetch_via(ep, "https://www.google.com/generate_204")
        if st != 204:
            return None
        info["_yaml"] = _fast_yaml(ep, info, label)
        print(f"现有{label}高速节点仍可用，保留。")
        return info
    except Exception as e:
        print(f"现有高速节点验证失败：{e}")
        return None

def draw_fast(key, max_minutes):
    """日韩高速模式：不要求家宽，出口在日/韩、Google 通、测速>=1Mbps 即保留。"""
    deadline = time.time() + max_minutes * 60
    created = 0
    while time.time() < deadline:
        for code, label, loc_id in FAST_COUNTRIES:
            st, data = tool.api_post("/network/find-providers2",
                {"specs": [{"location_id": loc_id}], "count": 100})
            provs = data.get("providers", []) if isinstance(data, dict) else []
            provs.sort(key=lambda p: -(p.get("estimated_bytes_per_second", 0) or 0))
            print(f"{label} providers {len(provs)}")
            for p in provs:
                if time.time() >= deadline:
                    break
                if created and created % 5 == 0:
                    print("已建 5 个，等待 65 秒避开上限…")
                    time.sleep(65)
                body = {"proxy_config": {"initial_device_state": {"location":
                    {"connect_location_id": {"client_id": p["client_id"]}}}}}
                st, data = tool.api_post("/network/auth-client", body, token=key)
                res = (data or {}).get("proxy_config_result", {}) or {}
                cid = res.get("client_id") or (data or {}).get("client_id")
                token = res.get("auth_token", "")
                if st != 200 or not token:
                    print(f"{label} 创建失败 {st} {str(data)[:150]}")
                    if "limit" in str(data).lower():
                        time.sleep(65)
                    continue
                created += 1
                proxy = tool.parse_proxy_url(res.get("http_proxy_url", ""), "http", token)
                try:
                    info = tool.exit_info(proxy)
                    gst, _, gdt = tool.fetch_via(proxy, "https://www.google.com/generate_204")
                    sst, sbody, sdt = tool.fetch_via(proxy, "https://speed.cloudflare.com/__down?bytes=1000000")
                    mbps = len(sbody) * 8 / sdt / 1e6 if sdt else 0
                    print(f"{label} {info.get('country')} {info.get('city')} {info.get('isp')} "
                          f"hosting={info.get('hosting')} google={gst} {gdt:.2f}s speed={mbps:.1f}Mbps")
                    if info.get("country") == code and gst == 204 and mbps >= 1:
                        return info, _fast_yaml(proxy, info, label)
                except Exception as e:
                    print(f"{label} 验证失败：{str(e)[:150]}")
                tool.api_post("/network/remove-client", {"client_id": cid}, token=key)
        print("本轮日韩未抽中，休息 60 秒再试…")
        time.sleep(60)
    return None


def account_keys():
    keys = []
    for suffix in ["", "_2", "_3", "_4", "_5", "_6", "_7", "_8"]:
        k = os.environ.get("URNETWORK_API_KEY" + suffix, "").strip()
        if k:
            keys.append((suffix, k))
    return keys


def subscription_url():
    """固定 FlClash 订阅地址（Secret Gist raw）。"""
    gist_id = os.environ.get("GIST_ID", "").strip()
    owner = os.environ.get("GITHUB_REPOSITORY_OWNER", "fc653074701").strip()
    if not gist_id:
        return ""
    return f"https://gist.githubusercontent.com/{owner}/{gist_id}/raw/urnetwork.yaml"


def sub_line():
    return ""

def main():
    keys = account_keys()
    if not keys:
        print("缺 URNETWORK_API_KEY")
        dingtalk("【URnetwork】抽取失败：未配置 URNETWORK_API_KEY")
        return 1
    print(f"共 {len(keys)} 个账号参与维护。")
    max_rounds = int(os.environ.get("MAX_ROUNDS", "999"))
    max_minutes = int(os.environ.get("MAX_MINUTES", "340"))
    start_interim_notifier()
    deadline = time.time() + max_minutes * 60
    collected = []  # (info, yaml)
    for idx, (suffix, key) in enumerate(keys, 1):
        print(f"===== 账号 {idx}/{len(keys)} =====")
        global FALLBACKS
        FALLBACKS = []
        status, _ = tool.api_get("/network/proxies", token=key)
        if status in (401, 403):
            print(f"账号 {idx} API key 无效（HTTP {status}），跳过。")
            continue
        if suffix == "_8":
            info = check_existing_fast(key)
            if info and info.get("_yaml"):
                collected.append((info, info["_yaml"]))
                continue
            remaining_min = max(5, int((deadline - time.time()) / 60))
            per_account_min = max(5, remaining_min // max(1, len(keys) - idx + 1))
            fb = draw_fast(key, min(per_account_min, 15))
            if fb:
                collected.append(fb)
            continue
        info = check_existing(key) if os.environ.get("KEEP_IF_OK", "1") == "1" else None
        if info and info.get("_yaml"):
            collected.append((info, info["_yaml"]))
            continue
        remaining_min = max(5, int((deadline - time.time()) / 60))
        per_account_min = max(5, remaining_min // max(1, len(keys) - idx + 1))
        result, rounds = run_until_success(key, max_rounds, per_account_min)
        if result == "fallback":
            fb = recreate_best_fallback(key)
            if fb:
                collected.append(fb)
            continue
        if result:
            collected.append((result["info"], result["yaml"]))
    if collected:
        merged = merge_yamls([y for _, y in collected])
        update_gist(merged)
        lines = [f"## ✅ URnetwork 家宽节点（{len(collected)}/{len(keys)} 个账号可用）", ""]
        for info, _ in collected:
            lines.append(f"- **{info.get('city')}, {info.get('regionName')}** · {info.get('isp')}"
                         f" · 出口 {info.get('query')}"
                         + (f" · Scamalytics {info.get('scam_score')} 分"
                            if info.get("scam_score") is not None else ""))
        lines += ["", f"**固定订阅地址**（FlClash 订阅用这个，内容自动更新）：\n{subscription_url()}",
                  "", "刷新 FlClash 配置即可看到全部节点。",
                  "", "```yaml", merged.strip(), "```"]
        dingtalk("\n".join(lines), title="URnetwork 节点汇总")
        with open("node.flclash.yaml", "w", encoding="utf-8") as f:
            f.write(merged)
        write_status("success" if len(collected) == len(keys) else "fallback")
        return 0
    dingtalk("【URnetwork】本 job 已跑满时长仍未抽中，将自动触发下一个 job 继续抽，"
             "不用你操作。")
    write_status("notfound")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
