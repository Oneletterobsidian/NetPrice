"""测量 Steam 市场 priceoverview 接口在当前网络下的可用请求频率。

做法（见 docs/design.md D2「待验证」第 1 条）：
  1. 只查 1 件饰品，从保守的间隔开始（默认 60 秒），每档跑一段时间（默认 60 分钟）；
  2. 这一档没被限流，就换下一档更短的间隔（默认 60 → 30 → 15 秒）；
  3. 一旦遇到 429 就不再往下试，改为低频试探（默认每 5 分钟一次），记录多久恢复；
  4. 每次请求都写一行 CSV，作为原始测量数据。

只用 Python 标准库，不用装任何依赖。

用法示例（在你自己的电脑、家里的网络上运行）：
  python tools/probe_steam_rate.py --item "从 Steam 市场网址里复制的物品英文名"

物品名就是 Steam 市场页面网址里 /market/listings/570/ 后面那一段（网址里的 %20 是空格，
直接写空格或保留 %20 都可以）。

查 CS2 物品时加 --appid 730，例如：
  python tools/probe_steam_rate.py --appid 730 --item "Fever Case"
"""

from __future__ import annotations

import argparse
import csv
import gzip
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

ENDPOINT = "https://steamcommunity.com/market/priceoverview/"
APPID_DOTA2 = 570
CURRENCY_CNY = 23  # Steam 的币种编号：1=USD，23=CNY
# 如实标明是脚本，不伪装成浏览器（2026-12-09 实测：只要带 Accept-Language，如实的 UA 也能返回 200）
USER_AGENT = "NetPrice/0.1 (personal research; low-frequency)"
# 2026-12-09 对照实验：不带 Accept-Language 时 priceoverview 稳定返回 429，带上就返回 200。
# 详见 docs/design.md D1「更正」。
ACCEPT_LANGUAGE = "en-US,en;q=0.9"
REQUEST_TIMEOUT_S = 20

CSV_FIELDS = [
    "ts_utc",         # 请求发出的时间（UTC，ISO 格式）
    "phase",          # step = 正常测量档位；recovery = 429 之后的低频试探
    "interval_s",     # 当前档位的请求间隔
    "seq",            # 本次运行的请求序号
    "http_status",    # HTTP 状态码；网络错误时为空
    "latency_ms",     # 从发出请求到读完响应的耗时
    "api_success",    # 返回 JSON 里的 success 字段
    "lowest_price",   # 原样保存 Steam 返回的字符串，例如 "¥ 1.23"；先不解析，避免丢信息
    "median_price",
    "volume",         # Steam 返回的成交量（社区说法是 24 小时成交量，未验证）
    "error",          # 网络错误或解析错误的说明
]


@dataclass
class ProbeResult:
    http_status: int | None
    latency_ms: int
    api_success: bool | None = None
    lowest_price: str | None = None
    median_price: str | None = None
    volume: str | None = None
    error: str | None = None

    @property
    def rate_limited(self) -> bool:
        return self.http_status == 429


def decode_body(raw: bytes, content_encoding: str | None) -> bytes:
    """Steam 即使没要求压缩也可能返回 gzip（本机 curl 实测见过），这里统一解压。"""
    enc = (content_encoding or "").lower()
    if "gzip" in enc or raw[:2] == b"\x1f\x8b":
        return gzip.decompress(raw)
    if "deflate" in enc:
        return zlib.decompress(raw)
    return raw


def parse_body(body: bytes) -> dict:
    """解析 priceoverview 的返回。429 时返回体是字面量 null，这里返回空 dict。"""
    data = json.loads(body.decode("utf-8")) if body.strip() else None
    return data if isinstance(data, dict) else {}


def probe_once(item: str, currency: int, appid: int = APPID_DOTA2) -> ProbeResult:
    query = urllib.parse.urlencode(
        {"appid": appid, "currency": currency, "market_hash_name": item}
    )
    req = urllib.request.Request(
        f"{ENDPOINT}?{query}",
        headers={
            "User-Agent": USER_AGENT,
            "Accept-Language": ACCEPT_LANGUAGE,
            "Accept-Encoding": "gzip",
        },
    )
    start = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_S) as resp:
            raw = resp.read()
            status = resp.status
            encoding = resp.headers.get("Content-Encoding")
    except urllib.error.HTTPError as e:  # 4xx / 5xx 会走到这里，429 也是
        latency = int((time.monotonic() - start) * 1000)
        return ProbeResult(http_status=e.code, latency_ms=latency)
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        latency = int((time.monotonic() - start) * 1000)
        return ProbeResult(http_status=None, latency_ms=latency, error=repr(e))
    latency = int((time.monotonic() - start) * 1000)

    try:
        data = parse_body(decode_body(raw, encoding))
    except (ValueError, OSError, EOFError) as e:
        return ProbeResult(http_status=status, latency_ms=latency, error=f"parse: {e!r}")

    return ProbeResult(
        http_status=status,
        latency_ms=latency,
        api_success=data.get("success"),
        lowest_price=data.get("lowest_price"),
        median_price=data.get("median_price"),
        volume=data.get("volume"),
        # 物品名不存在（或从没有成交）时，Steam 也返回 {"success": true}，只是没有价格字段
        error=None if data.get("lowest_price") or data.get("median_price") else "no_price_fields",
    )


class CsvLog:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        is_new = not path.exists()
        # utf-8-sig：文件开头带 BOM，Excel 直接打开时「¥」等字符不会乱码；追加时不会重复写 BOM
        self._f = path.open("a", newline="", encoding="utf-8-sig")
        self._w = csv.DictWriter(self._f, fieldnames=CSV_FIELDS)
        if is_new:
            self._w.writeheader()

    def write(self, phase: str, interval_s: int, seq: int, ts: datetime, r: ProbeResult) -> None:
        self._w.writerow({
            "ts_utc": ts.isoformat(timespec="seconds"),
            "phase": phase,
            "interval_s": interval_s,
            "seq": seq,
            "http_status": r.http_status if r.http_status is not None else "",
            "latency_ms": r.latency_ms,
            "api_success": "" if r.api_success is None else r.api_success,
            "lowest_price": r.lowest_price or "",
            "median_price": r.median_price or "",
            "volume": r.volume or "",
            "error": r.error or "",
        })
        self._f.flush()  # 每行立刻落盘：中途断电或 Ctrl+C 也不丢已测到的数据

    def close(self) -> None:
        self._f.close()


def sleep_until(deadline: float) -> None:
    remaining = deadline - time.monotonic()
    if remaining > 0:
        time.sleep(remaining)


def fmt(r: ProbeResult) -> str:
    if r.http_status == 200:
        return f"200 low={r.lowest_price} median={r.median_price} vol={r.volume} ({r.latency_ms}ms)"
    return f"{r.http_status} {r.error or ''} ({r.latency_ms}ms)".strip()


def run(args: argparse.Namespace) -> int:
    log = CsvLog(Path(args.out))
    seq = 0
    hit_429_at: float | None = None
    hit_429_interval: int | None = None

    def do_probe(phase: str, interval_s: int) -> ProbeResult:
        nonlocal seq
        seq += 1
        ts = datetime.now(timezone.utc)
        r = probe_once(args.item, args.currency, args.appid)
        log.write(phase, interval_s, seq, ts, r)
        print(f"[{ts.astimezone():%H:%M:%S}] #{seq} {phase} every {interval_s}s -> {fmt(r)}", flush=True)
        return r

    try:
        # 阶段一：一档一档缩短间隔
        for interval in args.intervals:
            print(f"\n== 档位：每 {interval} 秒请求一次，持续 {args.step_minutes} 分钟", flush=True)
            step_end = time.monotonic() + args.step_minutes * 60
            next_at = time.monotonic()
            while time.monotonic() < step_end:
                sleep_until(next_at)
                # 固定节拍：下一次的时间从「本次发出时刻」算，不受响应耗时影响
                next_at = time.monotonic() + interval
                r = do_probe("step", interval)
                if r.rate_limited:
                    hit_429_at, hit_429_interval = time.monotonic(), interval
                    break
            if hit_429_at is not None:
                break

        # 阶段二：遇到 429 后低频试探，看多久恢复
        if hit_429_at is not None:
            print(f"\n== 在「每 {hit_429_interval} 秒」档位遇到 429，停止加速；"
                  f"改为每 {args.recovery_interval} 秒试探一次，最多 {args.recovery_max_minutes} 分钟",
                  flush=True)
            give_up = hit_429_at + args.recovery_max_minutes * 60
            next_at = hit_429_at + args.recovery_interval
            while True:
                if next_at > give_up:
                    print("\n== 到达试探时长上限，仍未恢复。", flush=True)
                    break
                sleep_until(next_at)
                next_at = time.monotonic() + args.recovery_interval
                r = do_probe("recovery", args.recovery_interval)
                if r.http_status == 200:
                    waited = int(time.monotonic() - hit_429_at)
                    print(f"\n== 已恢复：距首次 429 约 {waited} 秒（精度受试探间隔限制，"
                          f"真实恢复时间在 {max(0, waited - args.recovery_interval)}～{waited} 秒之间）",
                          flush=True)
                    break
        else:
            print("\n== 所有档位都跑完了，没有遇到 429。", flush=True)
    except KeyboardInterrupt:
        print("\n== 手动停止（Ctrl+C），已测到的数据都在 CSV 里。", flush=True)
    finally:
        log.close()

    print(f"原始数据：{Path(args.out).resolve()}")
    return 0


def parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="测量 Steam priceoverview 在当前网络下的可用请求频率")
    p.add_argument("--item", required=True,
                   help="物品的 market_hash_name（Steam 市场网址里 /570/ 后面那一段）")
    p.add_argument("--appid", type=int, default=APPID_DOTA2, help="游戏 appid，默认 570（Dota 2）；730 是 CS2")
    p.add_argument("--currency", type=int, default=CURRENCY_CNY, help="Steam 币种编号，默认 23（人民币）")
    p.add_argument("--intervals", type=lambda s: [int(x) for x in s.split(",")], default=[60, 30, 15],
                   help="要依次测试的请求间隔（秒），逗号分隔，从慢到快。默认 60,30,15")
    p.add_argument("--step-minutes", type=float, default=60, help="每档持续多少分钟，默认 60")
    p.add_argument("--recovery-interval", type=int, default=300, help="429 后每隔多少秒试探一次，默认 300")
    p.add_argument("--recovery-max-minutes", type=float, default=360, help="429 后最多试探多少分钟，默认 360")
    p.add_argument("--out", default=None, help="CSV 输出路径，默认 data/raw/steam_probe_<时间>.csv")
    args = p.parse_args(argv)

    args.item = urllib.parse.unquote(args.item)  # 允许直接粘贴带 %20 的网址片段
    if any(i <= 0 for i in args.intervals):
        p.error("--intervals 里的每个值都必须大于 0")
    if args.intervals != sorted(args.intervals, reverse=True):
        p.error("--intervals 要从慢到快排列，例如 60,30,15")
    if args.out is None:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        args.out = f"data/raw/steam_probe_{stamp}.csv"
    return args


if __name__ == "__main__":
    # Windows 中文系统的控制台或重定向输出默认是 GBK，GBK 里没有「¥」（U+00A5），
    # 直接 print 会抛出 UnicodeEncodeError，脚本在第一次拿到人民币价格时就会退出（2026-12-09 实测）。
    # 控制台里无法显示的字符用 ? 代替；CSV 用 UTF-8 写入，不受影响。
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="replace")
    sys.exit(run(parse_args(sys.argv[1:])))
