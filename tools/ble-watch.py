#!/usr/bin/env python3
"""
跑步机 BLE 断连取证器 —— 常驻订阅 ESP32 web_server 的 /events 日志流

用途：
  ESPHome 的日志流只有"连着的时候"才推送，HA 也不保存历史日志，
  所以跑步机断连的现场（GATTC DISCONNECT + reason code）永远看不到。
  本脚本常驻抓取，把「非数据帧」的日志全部落盘（量很小），
  NOTIFY 数据帧只做计数。

落盘内容：
  日志目录/ble-YYYY-MM-DD.log

  每行格式： 时间 类别 原文

  记录的东西：
    - 连接/断开事件（含 ESP_GATTC_DISCONNECT_EVT 的 reason 码）
    - 服务发现、订阅结果
    - ble_client / bluetooth_proxy / esp32_ble / wifi / rssi 相关一切
    - 每分钟一行 HEARTBEAT：notify 帧数、最后帧原始字节
    - 脚本自身的重连（ESP32 不可达、OTA 重启等）
    - 连续重复行会被去重（每 20 次报一条）

  日志按天切分，默认保留 30 天（KEEP_DAYS）。

用法：
  python3 ble-watch.py                 # 前台跑，Ctrl-C 退出
  ESP_HOST=192.168.199.123 python3 ble-watch.py
"""

import os
import re
import sys
import time
import json
import urllib.request
import urllib.error
from datetime import datetime

ESP_HOST = os.environ.get("ESP_HOST", "192.168.199.123")
ESP_PORT = os.environ.get("ESP_PORT", "80")
LOG_DIR = os.environ.get(
    "LOG_DIR", os.path.expanduser("~/treadmill-web/logs")
)
KEEP_DAYS = int(os.environ.get("KEEP_DAYS", "30"))

# 数据帧日志（量大，默认不落盘，只计数）
NOTIFY_PAT = "NOTIFY"

# 策略：除了 NOTIFY 数据帧，其余日志一律落盘（非帧日志量本来就很小：
# 实测 40 秒内 90 条日志里 89 条是 NOTIFY）。宁可多记，不能漏掉断连现场。
# 连续重复的相同行合并成 "x N"，避免断连风暴时刷爆磁盘。
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
LEVEL_RE = re.compile(r"\[(\w)\]\[([^\]:]+):(\d+)\]")


def today_path():
    return os.path.join(LOG_DIR, "ble-%s.log" % datetime.now().strftime("%Y-%m-%d"))


class Writer:
    def __init__(self):
        os.makedirs(LOG_DIR, exist_ok=True)
        self._fh = None
        self._day = None

    def write(self, text):
        day = datetime.now().strftime("%Y-%m-%d")
        if day != self._day:
            if self._fh:
                self._fh.close()
            self._day = day
            self._fh = open(today_path(), "a", encoding="utf-8", buffering=1)
            self._fh.write("===== 会话开始 %s =====\n" % datetime.now().isoformat(" ", "seconds"))
            self._prune()
        self._fh.write(text if text.endswith("\n") else text + "\n")

    def _prune(self):
        """删掉超过 KEEP_DAYS 的旧日志"""
        try:
            cutoff = time.time() - KEEP_DAYS * 86400
            for f in os.listdir(LOG_DIR):
                if not f.startswith("ble-") or not f.endswith(".log"):
                    continue
                p = os.path.join(LOG_DIR, f)
                if os.path.getmtime(p) < cutoff:
                    os.unlink(p)
        except OSError:
            pass


def now():
    return datetime.now().strftime("%m-%d %H:%M:%S")


def stream_once(w: Writer, stats):
    """连一次 SSE，一直读到断。返回时说明连接结束。"""
    url = "http://%s:%s/events" % (ESP_HOST, ESP_PORT)
    req = urllib.request.Request(
        url, headers={"Accept": "text/event-stream", "Cache-Control": "no-cache"}
    )
    started = time.time()
    w.write("%s  CONN  订阅 %s" % (now(), url))

    with urllib.request.urlopen(req, timeout=60) as resp:
        event = None
        data_lines = []
        last_hb = time.time()
        last_frame = ""
        # 去重：连续相同的日志行只在第 1 次和第二十次(1/20 报一次)落盘
        dedup = {"text": None, "n": 0}

        def emit(line):
            if line == dedup["text"]:
                dedup["n"] += 1
                if dedup["n"] % 20 == 0:
                    w.write("%s  LOG    (上一行重复 x%d) %s" % (now(), dedup["n"], line))
                return
            if dedup["n"] > 0 and dedup["text"]:
                pass
            dedup["text"] = line
            dedup["n"] = 0
            w.write("%s  LOG    %s" % (now(), line))

        def flush_event():
            nonlocal last_frame, event, data_lines
            if event is None:
                return
            raw = "\n".join(data_lines)
            if event == "log":
                line = ANSI_RE.sub("", raw).strip()
                if NOTIFY_PAT in line:
                    stats["notify"] += 1
                    m = re.search(r"data=\[([^\]]*)\]", line)
                    if m:
                        last_frame = m.group(1).strip()
                elif line:
                    emit(line)
            elif event == "ping":
                stats["ping"] += 1
            event = None
            data_lines = []

        while True:
            raw = resp.readline()
            if not raw:
                flush_event()
                break
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if line == "":
                flush_event()
            elif line.startswith("event:"):
                flush_event()
                event = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].lstrip())

            # 每分钟心跳
            if time.time() - last_hb >= 60:
                flush_event()
                dt = time.time() - last_hb
                rate = stats["notify"] / dt if dt else 0
                w.write(
                    "%s  HEARTBEAT 帧 %d (%.2f/s) 最后帧=[%s]"
                    % (now(), stats["notify"], rate, last_frame)
                )
                stats["notify"] = 0
                last_hb = time.time()

    w.write("%s  CONN  SSE 结束（持续 %d 秒）" % (now(), time.time() - started))


def main():
    w = Writer()
    stats = {"notify": 0, "ping": 0}
    backoff = 3
    w.write(
        "%s  BOOT  取证器启动 pid=%d 目标=%s:%s 目录=%s"
        % (now(), os.getpid(), ESP_HOST, ESP_PORT, LOG_DIR)
    )
    while True:
        try:
            stream_once(w, stats)
            backoff = 3
            w.write("%s  CONN  正常结束，3 秒后重连" % now())
            time.sleep(3)
        except KeyboardInterrupt:
            w.write("%s  BOOT  手动停止" % now())
            return
        except Exception as e:
            w.write("%s  ERR   连接失败：%s（%d 秒后重试）" % (now(), e, backoff))
            time.sleep(backoff)
            backoff = min(backoff * 2, 60)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
