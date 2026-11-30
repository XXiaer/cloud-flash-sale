"""
setup.py —— 初始化。抓 cookie + 查活动 ID + 验证接口。

什么时候跑：
- 第一次用
- cookie 过期（service.py 报 code != 0）
- 换活动（11.11 结束了，下个活动换 ACTIVITY_ID）

前置：浏览器要开着调试端口，并且已登录腾讯云。
     如果没开，本脚本会帮你启动（用 .browser-profile，登录态在里面）。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import cdp  # noqa: E402

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass

HERE = os.path.dirname(os.path.abspath(__file__))
PROFILE = os.path.join(HERE, ".browser-profile")
PORT = 9222
URL = "https://cloud.tencent.com/act/pro/double11-202611?from=30434&Is=sdk-topnav"

EXE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
if not os.path.isfile(EXE):
    EXE = r"C:\Program Files\Google\Chrome\Application\chrome.exe"


def djb2(s: str) -> str:
    n = 5381
    for ch in s:
        n += (n << 5) + ord(ch)
    return str(2147483647 & n)


def ensure_browser() -> int | None:
    if cdp.probe_port(PORT):
        print(f"  ✓ 端口 {PORT} 在，直接接")
        return PORT
    if not os.path.isfile(EXE):
        print("  [x] 没找到 Edge / Chrome")
        return None
    os.makedirs(PROFILE, exist_ok=True)
    print(f"  启动 {os.path.basename(EXE)}")
    subprocess.Popen(
        [EXE, f"--remote-debugging-port={PORT}", f"--user-data-dir={PROFILE}",
         "--no-first-run", "--no-default-browser-check",
         "--disable-popup-blocking", "--start-maximized", URL],
        creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
        close_fds=True,
    )
    for _ in range(200):
        if cdp.probe_port(PORT):
            return PORT
        time.sleep(0.15)
    print("  [x] 端口起不来")
    return None


def main() -> int:
    print("=" * 58)
    print("  初始化：抓 cookie + 查场次")
    print("=" * 58)

    print("\n[1/4] 浏览器")
    port = ensure_browser()
    if port is None:
        return 2

    tabs = [t for t in cdp.list_targets(port) if "cloud.tencent" in (t.get("url") or "")]
    if not tabs:
        print("  没有腾讯云标签页，开一个…")
        cdp.new_tab(port, URL)
        time.sleep(5)
        tabs = [t for t in cdp.list_targets(port) if "cloud.tencent" in (t.get("url") or "")]
    if not tabs:
        print("  [x] 打不开活动页")
        return 2
    tab = cdp.attach(port, tabs[0])

    print("\n[2/4] 检查登录")
    st = tab.js("""() => {
      const body = document.body ? document.body.innerText : '';
      const loginLink = Array.from(document.querySelectorAll('a.pls-nav-top-link'))
        .find(a => (a.innerText || '').trim() === '登录');
      const reg = document.querySelector('a.pls-nav-top-btn');
      return {loggedIn: !(loginLink || reg || /免费注册/.test(body))};
    }""") or {}
    if not st.get("loggedIn"):
        print("  ⚠ 没登录。去浏览器窗口点右上角「登录」，登完重跑这个脚本。")
        tab.close()
        return 3
    print("  ✓ 已登录")

    print("\n[3/4] 导出 cookie")
    ck = tab.call("Network.getCookies",
                  {"urls": ["https://cloud.tencent.com", "https://act-api.cloud.tencent.com"]})
    pairs = []
    for c in (ck or {}).get("cookies", []):
        if "tencent.com" not in c.get("domain", ""):
            continue
        pairs.append(f'{c["name"]}={c["value"]}')
    line = "; ".join(pairs)
    with open(os.path.join(HERE, "cookie.txt"), "w", encoding="utf-8") as f:
        f.write(line)
    has_skey = any(p.startswith("skey=") for p in pairs)
    print(f"  ✓ {len(pairs)} 个 cookie，{len(line)} 字符，skey={'有' if has_skey else '没有'}")
    if not has_skey:
        print("  [x] 没有 skey，登录态不对。重新登录再试。")
        tab.close()
        return 3

    print("\n[4/4] 查活动 ID 和场次")
    act_ids = tab.js("""() => {
      const html = document.documentElement.outerHTML;
      return [...new Set((html.match(/"activity_id"\\s*:\\s*"?\\d+"?/g) || [])
              .map(s => s.replace(/\\D/g, '')))];
    }""") or []
    if not act_ids:
        print("  [x] 页面里没找到 activity_id，是不是不在活动页？")
        tab.close()
        return 4
    activity_id = int(act_ids[0])
    print(f"  activity_id = {activity_id}")

    skey = next(p.split("=", 1)[1] for p in pairs if p.startswith("skey="))
    csrf = djb2(skey)

    js = """async (aid, csrf) => {
      const r = await fetch('https://act-api.cloud.tencent.com/dianshi/query-seckill-by-date', {
        method: 'POST', credentials: 'include',
        headers: {'Content-Type': 'application/json;charset=UTF-8', 'X-Csrf-Token': csrf},
        body: JSON.stringify({activity_id: aid, preview: 0, seckill_type: 'block',
                              goods_type: 'goods', days: 3})
      });
      return await r.text();
    }"""
    raw = tab.js(f"({js})({activity_id}, {json.dumps(csrf)})")
    try:
        data = json.loads(raw)
    except Exception:  # noqa: BLE001
        print("  [x] 返回不是 JSON：", str(raw)[:200])
        tab.close()
        return 4

    if data.get("code") != 0:
        print(f"  [x] 接口返回 code={data.get('code')} msg={data.get('msg')}")
        tab.close()
        return 4

    flash = (data.get("data") or {}).get("flashResult") or {}
    print("\n  场次：")
    for date, lst in flash.items():
        for s in lst:
            print(f"    {date}  {s.get('start_time')}-{s.get('end_time')}  "
                  f"bussId={s.get('id')}  {s.get('dynamic_status_cn')}")
            for sale in (s.get("sales") or []):
                print(f"        act_id={sale.get('act_id')}  {sale.get('goods_name')}")

    print("\n" + "=" * 58)
    print(f"  service.py 里的 ACTIVITY_ID 应该是：{activity_id}")
    if activity_id != 166111704417621:
        print("  和你代码里写的不一样，去改。")
    else:
        print("  和代码里一致，不用改。")
    print("  bussId 和 act_id 不用填，service.py 每次启动自己查。")
    print("=" * 58)

    tab.close()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n中断")
        sys.exit(130)
