#!/usr/bin/env python3
import argparse
import csv
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from urllib.parse import urljoin

import requests


@dataclass
class Result:
    idx: int
    name: str
    url: str
    status: str          # OK/BAD
    detail: str
    m3u8_http: str = ""
    m3u8_time_s: str = ""
    seg_http: str = ""
    seg_time_s: str = ""


def parse_m3u(m3u_text: str) -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = []
    name = None
    for raw in m3u_text.splitlines():
        line = raw.strip().replace("\r", "")
        if not line:
            continue
        if line.startswith("#EXTINF:"):
            if "," in line:
                name = line.split(",", 1)[1].strip() or "NONAME"
            else:
                name = "NONAME"
            continue
        if line.startswith("#"):
            continue
        items.append((name or "NONAME", line))
        name = None
    return items


def is_m3u8(text: str) -> bool:
    return text.lstrip().startswith("#EXTM3U")


def first_uri_line(text: str) -> str | None:
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        return line
    return None


def with_retries(fn, retries: int, retry_sleep: float):
    last = None
    for attempt in range(retries + 1):
        try:
            return fn()
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
            last = e
            if attempt < retries:
                time.sleep(retry_sleep * (attempt + 1))  # backoff
            else:
                raise last


def fetch_text(session: requests.Session, url: str, connect_timeout: float, read_timeout: float, headers: dict):
    start = time.time()
    r = session.get(url, timeout=(connect_timeout, read_timeout), headers=headers, allow_redirects=True)
    dt = time.time() - start
    return r.status_code, r.text, dt


def fetch_range(session: requests.Session, url: str, connect_timeout: float, read_timeout: float, headers: dict, range_header: str):
    h = dict(headers)
    if range_header:
        h["Range"] = range_header

    start = time.time()
    r = session.get(url, timeout=(connect_timeout, read_timeout), headers=h, allow_redirects=True, stream=True)
    _ = r.raw.read(1024, decode_content=False)  # read a little to ensure body arrives
    dt = time.time() - start
    return r.status_code, dt


def ffprobe_check(url: str, timeout_s: float) -> tuple[bool, str]:
    """
    Возвращает (ok, detail)
    Проверяет, что ffprobe видит хотя бы один поток.
    """
    cmd = [
        "ffprobe",
        "-v", "error",
        "-show_entries", "stream=codec_type,codec_name",
        "-of", "default=noprint_wrappers=1:nokey=0",
        "-rw_timeout", str(int(timeout_s * 1_000_000)),  # microseconds
        url
    ]
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout_s + 2)
        out = (p.stdout or "").strip()
        err = (p.stderr or "").strip()
        if p.returncode == 0 and ("codec_type=" in out):
            return True, "ffprobe ok"
        return False, f"ffprobe bad: {err[:200] or 'no streams'}"
    except subprocess.TimeoutExpired:
        return False, "ffprobe timeout"
    except FileNotFoundError:
        return False, "ffprobe not found (install ffmpeg)"
    except Exception as e:
        return False, f"ffprobe error: {type(e).__name__}: {e}"


def check_one(idx: int, name: str, url: str, args) -> Result:
    session = requests.Session()
    headers = {"User-Agent": args.user_agent}
    if args.referer:
        headers["Referer"] = args.referer

    # small jitter so workers don't hit LB at the exact same moment
    if args.jitter > 0:
        time.sleep((idx % 10) * args.jitter)

    try:
        # Step 1: fetch channel m3u8
        st1, m3u8_text, dt1 = with_retries(
            lambda: fetch_text(session, url, args.connect_timeout, args.read_timeout, headers),
            args.retries,
            args.retry_sleep
        )
        res = Result(
            idx=idx, name=name, url=url,
            status="BAD", detail="",
            m3u8_http=str(st1), m3u8_time_s=f"{dt1:.3f}"
        )

        if not (200 <= st1 < 300):
            res.detail = f"m3u8 http {st1}"
            return res
        if not is_m3u8(m3u8_text):
            res.detail = "not m3u8 (#EXTM3U missing)"
            return res

        if args.mode == "m3u8":
            res.status = "OK"
            res.detail = "m3u8 ok"
            return res

        # Step 2: resolve first URI (master->variant OR media)
        first = first_uri_line(m3u8_text)
        if not first:
            res.detail = "m3u8 has no URI lines"
            return res

        next_url = urljoin(url, first)

        # if variant playlist
        if next_url.split("?", 1)[0].lower().endswith(".m3u8"):
            st2, m3u8_text2, dt2 = with_retries(
                lambda: fetch_text(session, next_url, args.connect_timeout, args.read_timeout, headers),
                args.retries,
                args.retry_sleep
            )
            if not (200 <= st2 < 300) or not is_m3u8(m3u8_text2):
                res.detail = f"variant m3u8 bad (http {st2})"
                return res

            first2 = first_uri_line(m3u8_text2)
            if not first2:
                res.detail = "variant m3u8 has no URI lines"
                return res
            media_url = urljoin(next_url, first2)
        else:
            media_url = next_url

        if args.mode == "seg":
            st3, dt3 = with_retries(
                lambda: fetch_range(session, media_url, args.connect_timeout, args.read_timeout, headers, args.range),
                args.retries,
                args.retry_sleep
            )
            res.seg_http = str(st3)
            res.seg_time_s = f"{dt3:.3f}"
            if 200 <= st3 < 400:
                res.status = "OK"
                res.detail = "m3u8 + segment ok"
            else:
                res.detail = f"segment http {st3}"
            return res

        # mode == ffprobe
        ok, detail = ffprobe_check(url, args.ffprobe_timeout)
        if ok:
            res.status = "OK"
        res.detail = detail
        return res

    except requests.exceptions.Timeout:
        return Result(idx, name, url, "BAD", "timeout")
    except Exception as e:
        return Result(idx, name, url, "BAD", f"error: {type(e).__name__}: {e}")


def main():
    ap = argparse.ArgumentParser(description="IPTV playlist scanner v2 (parallel + retries + modes)")
    ap.add_argument("--playlist", required=True, help="M3U playlist URL")
    ap.add_argument("--out-prefix", default="results", help="Output prefix (default: results)")

    ap.add_argument("--workers", type=int, default=8, help="Parallel workers (default: 8)")
    ap.add_argument("--sleep", type=float, default=0.03, help="Sleep between scheduling tasks (default: 0.03)")
    ap.add_argument("--jitter", type=float, default=0.0, help="Jitter per worker (default: 0)")

    ap.add_argument("--mode", choices=["m3u8", "seg", "ffprobe"], default="seg",
                    help="Check mode: m3u8 / seg / ffprobe (default: seg)")

    ap.add_argument("--connect-timeout", type=float, default=3.0, help="Connect timeout seconds (default: 3)")
    ap.add_argument("--read-timeout", type=float, default=10.0, help="Read timeout seconds (default: 10)")
    ap.add_argument("--retries", type=int, default=2, help="Retries per step (default: 2)")
    ap.add_argument("--retry-sleep", type=float, default=0.8, help="Sleep between retries (default: 0.8)")

    ap.add_argument("--range", default="bytes=0-1023", help='Range for segment check (default: "bytes=0-1023"; set "" to disable)')
    ap.add_argument("--user-agent", default="iptv-check/2.0", help="User-Agent header")
    ap.add_argument("--referer", default="", help="Referer header (optional)")
    ap.add_argument("--ffprobe-timeout", type=float, default=12.0, help="ffprobe timeout seconds (default: 12)")
    args = ap.parse_args()

    # Download playlist
    session = requests.Session()
    headers = {"User-Agent": args.user_agent}
    if args.referer:
        headers["Referer"] = args.referer

    try:
        st, txt, dt = fetch_text(session, args.playlist, args.connect_timeout, args.read_timeout, headers)
    except Exception as e:
        print(f"[FATAL] cannot download playlist: {e}", file=sys.stderr)
        sys.exit(2)

    if not (200 <= st < 300):
        print(f"[FATAL] playlist HTTP {st}", file=sys.stderr)
        sys.exit(2)

    items = parse_m3u(txt)
    if not items:
        print("[FATAL] playlist parsed empty. Is it a valid M3U?", file=sys.stderr)
        sys.exit(2)

    csv_path = f"{args.out_prefix}.csv"
    ok_path = "ok.txt"
    bad_path = "bad.txt"

    ok_urls: list[str] = []
    bad_urls: list[str] = []

    with open(csv_path, "w", newline="", encoding="utf-8") as fcsv:
        w = csv.writer(fcsv)
        w.writerow(["idx", "name", "url", "status", "detail", "m3u8_http", "m3u8_time_s", "seg_http", "seg_time_s"])

        futures = []
        with ThreadPoolExecutor(max_workers=args.workers) as ex:
            for idx, (name, url) in enumerate(items, start=1):
                futures.append(ex.submit(check_one, idx, name, url, args))
                if args.sleep > 0:
                    time.sleep(args.sleep)

            done = 0
            total = len(futures)
            for fut in as_completed(futures):
                r: Result = fut.result()
                done += 1

                # print progress
                print(f"[{done}/{total}] {r.status} | {r.name} | {r.url} | {r.detail}")

                # save
                w.writerow([r.idx, r.name, r.url, r.status, r.detail, r.m3u8_http, r.m3u8_time_s, r.seg_http, r.seg_time_s])

                if r.status == "OK":
                    ok_urls.append(r.url)
                else:
                    bad_urls.append(r.url)

    with open(ok_path, "w", encoding="utf-8") as f:
        f.write("\n".join(ok_urls) + ("\n" if ok_urls else ""))
    with open(bad_path, "w", encoding="utf-8") as f:
        f.write("\n".join(bad_urls) + ("\n" if bad_urls else ""))

    print("\nDone.")
    print(f"CSV: {csv_path}")
    print(f"OK:  {ok_path} ({len(ok_urls)})")
    print(f"BAD: {bad_path} ({len(bad_urls)})")


if __name__ == "__main__":
    main()
