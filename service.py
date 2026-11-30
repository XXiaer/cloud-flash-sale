"""
腾讯云秒杀 · 直接打接口版

来源：https://github.com/liyu-1028/TencentCloud （MIT 未声明，无协议，自用）
改造：参数从「写死」改成「启动时自动查」，不用每天改 ID。

抢购接口：POST https://act-api.cloud.tencent.com/dianshi/do-goods
场次查询：POST https://act-api.cloud.tencent.com/dianshi/query-seckill-by-date

用法：
    python service.py                    # 按 TARGET_TIME 定时抢
    python service.py --dry-run          # 只校准时间和解析场次，不发抢购请求
    python service.py --now              # 立即抢（TARGET_TIME 置空）
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import socket
import struct
import sys
import time
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime

import aiohttp

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass

HERE = os.path.dirname(os.path.abspath(__file__))

# ===================== 只用改这里 =====================

# 活动 ID。11.11 大促 = 166111704417621
# 换活动时改：跑 python get_params.py 会告诉你新的
ACTIVITY_ID = 166111704417621

# 目标场次开始时间。上午场 "10:00:00"，下午场 "15:00:00"
TARGET_TIME = "15:00:00"

# 地域优先级：4=上海 8=北京 1=广州
REGION_IDS = [4, 8, 1]

# 商品名里用来定位的关键词。留空则取第一个商品
GOODS_KEYWORD = "4核4G3M"

# 镜像 ID
#   lhbp-lf6jlx98 = 宝塔Linux面板（腾讯云专享版），来自腾讯云官方文档 DescribeBlueprints 示例
#   上游作者用的是 lhbp-eqora508，来路不明
#   如果下单报镜像相关错误（通常是 code 非 0 且 msg 提到镜像/blueprint），
#   换成 lhbp-eqora508 再试；也可以去 buy.cloud.tencent.com/lighthouse 选好镜像后重抓
IMAGE_ID = "lhbp-lf6jlx98"

# 平台类型。宝塔是 Linux，所以 LINUX_UNIX
BLUEPRINT_TYPE = "LINUX_UNIX"

# 提前多少毫秒开火
ADVANCE_MS = 1000

# 派发间隔（毫秒）。100 = 每秒 10 轮 × 3 地域
INTERVAL_MS = 100

# 活动页地址，拼进 payload 的 fromUrl
FROMURL = "https://cloud.tencent.com/act/pro/double11-202611?from=30434&Is=sdk-topnav"

# 开火后最多打多久（秒）。打完自动停，不会无限跑
MAX_DURATION = 120

# =====================================================

API_BASE = "https://act-api.cloud.tencent.com/dianshi"
COOKIE_FILE = os.path.join(HERE, "cookie.txt")

_server_offset = 0.0
_region_cooldown: dict[int, float] = {}
_region_backoff: dict[int, float] = {}
_BASE_BACKOFF = 0.15
_MAX_BACKOFF = 0.5

_stop = False          # 抢到就置 True，主循环自己收工
_results: list[str] = []

# 单实例锁。用 Windows 命名互斥量，进程死掉系统自动释放，
# 不会像"看日志时间"那样被上一次的残留骗到。
MUTEX_NAME = "Local\\TC_Seckill_38"
_mutex_handle = None


def acquire_single_instance() -> bool:
    """拿不到锁说明已经有一个在跑。返回 True 表示可以继续。"""
    global _mutex_handle
    if sys.platform != "win32":
        return True
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.restype = wintypes.HANDLE
        k32.CreateMutexW.argtypes = [wintypes.LPCVOID, wintypes.BOOL, wintypes.LPCWSTR]
        h = k32.CreateMutexW(None, False, MUTEX_NAME)
        if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            return False
        _mutex_handle = h
        return True
    except Exception:  # noqa: BLE001
        return True  # 拿不到锁机制就别挡自己


def mutex_exists() -> bool:
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenMutexW.restype = wintypes.HANDLE
        k32.OpenMutexW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
        h = k32.OpenMutexW(0x00100000, False, MUTEX_NAME)  # SYNCHRONIZE
        if h:
            k32.CloseHandle(h)
            return True
        return False
    except Exception:  # noqa: BLE001
        return False


def alert(times: int = 6, freq: int = 1200) -> None:
    """抢到了要让人听见。后台跑的时候没人盯着屏幕。"""
    try:
        import winsound

        for _ in range(times):
            winsound.Beep(freq, 160)
            time.sleep(0.06)
    except Exception:  # noqa: BLE001
        for _ in range(times):
            print("\a", end="", flush=True)


def compute_csrf(skey: str) -> str:
    """腾讯那套 djb2 变体：n = n*33 + c，最后取低 31 位。"""
    if not skey:
        return ""
    n = 5381
    for ch in skey:
        n += (n << 5) + ord(ch)
    return str(2147483647 & n)


def load_cookies() -> str:
    if not os.path.isfile(COOKIE_FILE):
        return ""
    with open(COOKIE_FILE, "r", encoding="utf-8") as f:
        return f.read().strip()


def parse_cookies(s: str) -> dict:
    out = {}
    for item in s.split(";"):
        item = item.strip()
        if "=" in item:
            k, v = item.split("=", 1)
            out[k.strip()] = v.strip()
    return out


async def sync_server_time(session: aiohttp.ClientSession, csrf: str, samples: int = 8) -> float:
    """
    兜底方案：用 HTTP Date 头校准。

    Date 只精确到秒，而且只会往下截断，所以测量值一定偏小。
    取多次采样里最大的那个能靠近真实值，但误差仍有 ±1 秒。
    只有在 NTP 完全不通的时候才用这条退路。
    """
    global _server_offset
    url = f"{API_BASE}/query-seckill-by-date"
    best = float("-inf")

    for _ in range(samples):
        t0 = time.time()
        try:
            async with session.post(
                url,
                json={"activity_id": ACTIVITY_ID, "preview": 0,
                      "seckill_type": "block", "goods_type": "goods", "days": 2},
                headers={"X-Csrf-Token": csrf},
                timeout=aiohttp.ClientTimeout(total=4),
            ) as resp:
                t1 = time.time()
                d = resp.headers.get("Date") or resp.headers.get("date")
                if d:
                    server_ts = parsedate_to_datetime(d).timestamp()
                    offset = server_ts - (t0 + t1) / 2
                    best = max(best, offset)
        except Exception:  # noqa: BLE001
            pass
        await asyncio.sleep(0.1)

    if best != float("-inf"):
        _server_offset = best
        print(f"[*] 时间校准（HTTP Date）：本机偏移 {_server_offset * 1000:+.0f} ms")
        print("    ⚠ 这个方案精度只有 ±1 秒，NTP 通的时候别用")
    else:
        _server_offset = 0.0
        print("[!] 校准失败，用本机时间")
    return _server_offset


# ---------------- NTP 校准（首选）----------------

NTP_DELTA = 2208988800  # 1900-01-01 到 1970-01-01 的秒数
NTP_SERVERS = [
    "ntp.tencent.com",
    "ntp.aliyun.com",
    "cn.pool.ntp.org",
    "time.windows.com",
    "ntp.ntsc.ac.cn",
]


def _sntp_once(host: str, timeout: float = 1.0) -> tuple[float, float]:
    """发一个 SNTP 包，返回 (偏移, 往返延迟)。偏移 = 真实时间 - 本机时间。"""
    pkt = b"\x1b" + 47 * b"\x00"
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(timeout)
        t1 = time.time()
        s.sendto(pkt, (host, 123))
        data, _ = s.recvfrom(48)
        t4 = time.time()
    if len(data) < 48:
        raise ValueError("回包太短")

    def ts(b: bytes) -> float:
        sec, frac = struct.unpack("!II", b)
        return sec + frac / 2**32 - NTP_DELTA

    t2, t3 = ts(data[32:40]), ts(data[40:48])
    return ((t2 - t1) + (t3 - t4)) / 2, (t4 - t1) - (t3 - t2)


def sync_ntp(samples: int = 4) -> float | None:
    """
    多服务器、多次采样，取往返最快的那一次。
    往返 50ms 时单次误差上限约 ±25ms，挑最快的样本能压到 ±5ms 以内。
    """
    best = None
    for host in NTP_SERVERS:
        for _ in range(samples):
            try:
                off, delay = _sntp_once(host)
            except Exception:  # noqa: BLE001
                continue
            if best is None or delay < best[0]:
                best = (delay, off, host)
    if best is None:
        print("[!] NTP 全部不通，退回 HTTP Date 校准")
        return None

    delay, off, host = best
    print(f"[*] NTP 校准：{host} 往返 {delay * 1000:.0f} ms")
    print(f"[*] 本机时钟{'快' if off > 0 else '慢'} {abs(off) * 1000:.1f} ms")
    return off


def now_server() -> datetime:
    return datetime.now() + timedelta(seconds=_server_offset)


async def calibrate(session: aiohttp.ClientSession, csrf: str, samples: int = 4) -> float:
    """先试 NTP，通了就用它；不通才退回 HTTP Date。"""
    global _server_offset
    off = await asyncio.to_thread(sync_ntp, samples)
    if off is not None:
        _server_offset = off
    else:
        await sync_server_time(session, csrf, samples=max(5, samples))
    return _server_offset


async def query_sessions(session: aiohttp.ClientSession, csrf: str) -> dict:
    async with session.post(
        f"{API_BASE}/query-seckill-by-date",
        json={"activity_id": ACTIVITY_ID, "preview": 0,
              "seckill_type": "block", "goods_type": "goods", "days": 2},
        headers={"X-Csrf-Token": csrf},
        timeout=aiohttp.ClientTimeout(total=8),
    ) as resp:
        return await resp.json()


def pick_target(data: dict, target_time: str, keyword: str) -> tuple[int, str, dict] | None:
    """
    从场次数据里挑出「今天 target_time 那场」+「商品名含 keyword 的那个」。

    上游版本把 bussId 和 act_id 写死在代码里，每期活动都得手改，
    改晚了就是 400。这里每次启动现查，不会过期。
    """
    flash = (data.get("data") or {}).get("flashResult") or {}
    today = now_server().strftime("%Y-%m-%d")

    for date, sessions in flash.items():
        for s in sessions:
            if s.get("start_time") != target_time:
                continue
            if date != today:
                continue
            for sale in (s.get("sales") or []):
                name = sale.get("goods_name") or ""
                if keyword and keyword not in name:
                    continue
                return int(s["id"]), str(sale["act_id"]), {
                    "date": date,
                    "start": s.get("start_time"),
                    "end": s.get("end_time"),
                    "bussId": s.get("id"),
                    "goods": name,
                    "act_id": sale.get("act_id"),
                }
    return None


async def warm(session: aiohttp.ClientSession, csrf: str) -> None:
    """预热 TCP+TLS，省掉开火时第一次握手的 ~100ms。"""
    try:
        async with session.post(
            f"{API_BASE}/query-seckill-by-date",
            json={"activity_id": ACTIVITY_ID, "preview": 0,
                  "seckill_type": "block", "goods_type": "goods", "days": 1},
            headers={"X-Csrf-Token": csrf},
            timeout=aiohttp.ClientTimeout(total=5),
        ):
            pass
    except Exception:  # noqa: BLE001
        pass


async def countdown(target_time: str, session: aiohttp.ClientSession, csrf: str) -> bool:
    now = now_server()
    try:
        target = datetime.strptime(target_time, "%H:%M:%S").replace(
            year=now.year, month=now.month, day=now.day)
    except ValueError:
        print(f"[x] TARGET_TIME 格式不对：{target_time}")
        return False

    fire_at = target - timedelta(milliseconds=ADVANCE_MS)
    if now >= target:
        print(f"[x] {target_time} 已经过了。改 TARGET_TIME 或者用 --now")
        return False

    print(f"[*] 目标 {target.strftime('%Y-%m-%d %H:%M:%S')}，提前 {ADVANCE_MS}ms 开火")
    warmed = False
    resynced = False

    while True:
        left = (fire_at - now_server()).total_seconds()
        if left <= 0:
            break
        if not resynced and left <= 30:
            resynced = True
            print("\n[*] 开火前复校时间…")
            await calibrate(session, csrf, samples=3)
        if not warmed and left <= 3:
            warmed = True
            print("\n[*] 预热连接…")
            for _ in range(3):
                asyncio.create_task(warm(session, csrf))
        if left <= 10:
            print(f"\r[*] 倒计时 {left:6.3f}s  ", end="", flush=True)
            await asyncio.sleep(0.01)
        else:
            print(f"\r[*] 倒计时 {int(left):5d}s  ", end="", flush=True)
            await asyncio.sleep(0.4)

    print(f"\n[!] 开火 {now_server().strftime('%H:%M:%S.%f')[:-3]}")
    return True


def build_payload(region_id: int, buss_id: int, goods_act_id: str) -> dict:
    return {
        "activity_id": ACTIVITY_ID,
        "agent_channel": {
            "fromChannel": "", "fromSales": "", "isAgentClient": False, "fromUrl": FROMURL,
        },
        "business": {"id": buss_id, "from": "lightningDeals"},
        "goods": [{
            "act_id": goods_act_id,
            "type": "bundle_budget_mc_lg4_01",
            "goods_param": {
                "BlueprintId": BLUEPRINT_TYPE,
                "area": 1,
                "ddocUnionConnect": 0,
                "goodsNum": 1,
                "imageId": IMAGE_ID,
                "scenario": "0",
                "timeSpanUnit": "12m",
                "zone": "",
                "regionId": region_id,
                "type": "bundle_budget_mc_lg4_01",
            },
        }],
        "preview": 0,
    }


async def fire(session: aiohttp.ClientSession, region_id: int, csrf: str,
               req_id: int, buss_id: int, goods_act_id: str) -> None:
    global _stop
    payload = build_payload(region_id, buss_id, goods_act_id)
    headers = {
        "X-Csrf-Token": csrf,
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
        "Referer": FROMURL,
        "Origin": "https://cloud.tencent.com",
        "Content-Type": "application/json;charset=UTF-8",
    }
    region_map = {1: "广州", 4: "上海", 8: "北京"}
    name = region_map.get(region_id, str(region_id))
    ts = now_server().strftime("%H:%M:%S.%f")[:-3]

    try:
        async with session.post(
            f"{API_BASE}/do-goods",
            json=payload, headers=headers,
            timeout=aiohttp.ClientTimeout(total=5),
        ) as resp:
            r = await resp.json()
            code = r.get("code")
            msg = (r.get("msg") or "")[:80]

            if code == 0:
                print(f"\n[{ts}] [任务#{req_id}] 🎉 抢到了！地域 {name}")
                print(json.dumps(r, ensure_ascii=False, indent=2))
                _results.append(name)
                _stop = True
                alert()
            elif code == 1100110:
                # 服务端在处理上一笔，先停这个地域 500ms
                _region_cooldown[region_id] = time.time() + 0.5
                print(f"[{ts}] #{req_id} {name} 处理中… (停500ms)")
            elif code == 408:
                cur = _region_backoff.get(region_id, _BASE_BACKOFF)
                nxt = min(cur * 2, _MAX_BACKOFF)
                _region_backoff[region_id] = nxt
                _region_cooldown[region_id] = time.time() + nxt
                print(f"[{ts}] #{req_id} {name} 被限频 (退避{nxt*1000:.0f}ms)")
            else:
                _region_backoff[region_id] = _BASE_BACKOFF
                print(f"[{ts}] #{req_id} {name} code={code} {msg}")
    except Exception as e:  # noqa: BLE001
        cur = _region_backoff.get(region_id, _BASE_BACKOFF)
        nxt = min(cur * 2, _MAX_BACKOFF)
        _region_backoff[region_id] = nxt
        _region_cooldown[region_id] = time.time() + nxt
        print(f"[{ts}] #{req_id} {name} 异常 {type(e).__name__} (退避{nxt*1000:.0f}ms)")


async def bombard(session: aiohttp.ClientSession, csrf: str, buss_id: int,
                  goods_act_id: str, max_seconds: float) -> None:
    print(f"\n{'=' * 54}")
    print(f"[*] 每 {INTERVAL_MS}ms 一轮，地域 {REGION_IDS}，最长 {max_seconds:.0f} 秒")
    print(f"{'=' * 54}\n")

    started = time.time()
    n = 0
    interval = INTERVAL_MS / 1000.0

    while not _stop and (time.time() - started) < max_seconds:
        n += 1
        ts = time.time()
        for rid in REGION_IDS:
            if ts < _region_cooldown.get(rid, 0):
                continue
            asyncio.create_task(fire(session, rid, csrf, n, buss_id, goods_act_id))
        spent = time.time() - ts
        await asyncio.sleep(max(0.0, interval - spent))

    # 给还在飞的请求一点时间收尾
    await asyncio.sleep(1.5)


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只校准+解析场次，不发抢购")
    ap.add_argument("--now", action="store_true", help="立刻开火，不等 TARGET_TIME")
    ap.add_argument("--duration", type=float, default=None, help="覆盖 MAX_DURATION")
    args = ap.parse_args()

    if not acquire_single_instance():
        print("[!] 已经有一个 service.py 在跑了，这个退出。")
        print("    两个一起跑只会让风控把两个都拒了。")
        return 0

    raw = load_cookies()
    if not raw:
        print("[x] 没有 cookie.txt。跑 python get_cookie.py 生成")
        return 2
    cookies = parse_cookies(raw)
    skey = cookies.get("skey") or cookies.get("p_skey") or ""
    if not skey:
        print("[x] cookie 里没有 skey，重新抓")
        return 2
    csrf = compute_csrf(skey)
    print(f"[*] csrf = {csrf}")

    connector = aiohttp.TCPConnector(limit=500, limit_per_host=500)
    async with aiohttp.ClientSession(cookies=cookies, connector=connector) as session:
        await calibrate(session, csrf)

        print("[*] 查场次…")
        try:
            data = await query_sessions(session, csrf)
        except Exception as e:  # noqa: BLE001
            print(f"[x] 查场次失败：{e}")
            return 3
        if data.get("code") != 0:
            print(f"[x] 接口返回 {data.get('code')} {data.get('msg')}")
            print("    cookie 可能过期了，跑 python get_cookie.py 重抓")
            return 3

        picked = pick_target(data, TARGET_TIME, GOODS_KEYWORD)
        if not picked:
            print(f"[x] 没找到今天 {TARGET_TIME} 的场次 / 商品「{GOODS_KEYWORD}」")
            print("    可用场次：")
            for date, lst in ((data.get("data") or {}).get("flashResult") or {}).items():
                for s in lst:
                    names = "、".join((x.get("goods_name") or "")[:20] for x in (s.get("sales") or []))
                    print(f"      {date} {s.get('start_time')}-{s.get('end_time')} "
                          f"id={s.get('id')} {s.get('dynamic_status_cn')}  {names}")
            return 4

        buss_id, goods_act_id, info = picked
        print(f"[*] 场次 {info['date']} {info['start']}-{info['end']}  bussId={buss_id}")
        print(f"[*] 商品 {info['goods']}")
        print(f"[*] act_id={goods_act_id}  activity_id={ACTIVITY_ID}")
        names = {1: "广州", 4: "上海", 8: "北京"}
        print(f"[*] 地域 {', '.join(f'{r}={names.get(r, r)}' for r in REGION_IDS)}")
        print(f"[*] 镜像 {IMAGE_ID}  平台 {BLUEPRINT_TYPE}")

        if args.dry_run:
            print("\n[*] dry-run：不发射。参数都齐了，正式跑把 --dry-run 去掉。")
            return 0

        if not args.now:
            if not await countdown(TARGET_TIME, session, csrf):
                return 5

        dur = args.duration if args.duration is not None else MAX_DURATION
        await bombard(session, csrf, buss_id, goods_act_id, dur)

    if _results:
        print(f"\n{'=' * 54}")
        print(f"  🎉 抢到了：{', '.join(_results)}")
        print("  去 https://console.cloud.tencent.com/ 待付款里付款，通常 1 小时内有效")
        print(f"{'=' * 54}")
        return 0

    print("\n[*] 结束，没抢到。库存按秒清空，正常。")
    return 1


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        print("\n中断")
        sys.exit(130)
