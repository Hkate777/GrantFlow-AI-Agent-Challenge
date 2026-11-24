#!/usr/bin/env python3
"""獨立通知 worker：不經 Web 程序，單獨處理通知佇列。

兩種用法：長時間執行的 daemon（每 ``GRANTFLOW_WORKER_INTERVAL`` 秒跑一輪，Ctrl+C
結束），或排程以 ``--once`` 跑一輪。寄送參數（重試上限、退避、逾時）沿用與
``app.py`` 內建 worker 相同的環境變數，兩者行為一致。

``--transport file`` 一律直接建檔案型 outbox，不經環境選擇：外殼若殘留
``GRANTFLOW_NOTICE_TRANSPORT=smtp`` 與 ``GRANTFLOW_OUTBOUND=1``，乾跑也不能真的
寄信給申請人（與瀏覽器 E2E 固定 file 的理由相同）。
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from kkg.delivery import DeliveryWorker, process_due
from kkg.notice import FileTransport, select_transport
from kkg.serve import RuntimeConfig

DEFAULT_FROM = "grantflow@localhost"


def _number(env: dict, key: str, default: float) -> float:
    """讀數字環境變數；空白或非數字沿用預設，避免一個錯字令 daemon 起不來。"""
    raw = (env.get(key) or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _limits(env: dict) -> dict:
    """與 app.py 相同的寄送參數：重試上限、退避基數與上限、單次寄送逾時（秒）。"""
    return {
        "max_attempts": max(1, int(_number(env, "GRANTFLOW_NOTICE_MAX_ATTEMPTS", 5))),
        "backoff_base": int(_number(env, "GRANTFLOW_NOTICE_BACKOFF_BASE", 30)),
        "backoff_cap": int(_number(env, "GRANTFLOW_NOTICE_BACKOFF_CAP", 3600)),
        "send_timeout": max(1, int(_number(env, "GRANTFLOW_NOTICE_SEND_TIMEOUT", 120))),
    }


def _transport(args, env: dict, outbox: Path) -> tuple[object, str]:
    """決定傳送端並回傳（transport, 寄件人）。

    ``--transport file`` 直接建 outbox，完全不查環境變數——這是冒煙測試與真正的
    本機乾跑都需要的保證；其餘情況才交回 ``select_transport`` 的環境規則
    （smtp 需 ``GRANTFLOW_OUTBOUND=1`` 與完整設定，遠端設定不全即拋 ValueError）。
    """
    from_address = (env.get("GRANTFLOW_NOTICE_FROM") or "").strip()
    if args.transport == "file":
        print(f"[notice] 檔案型 outbox：{outbox}（--transport file 已固定，不查 smtp 環境）",
              flush=True)
        return FileTransport(outbox, from_address or DEFAULT_FROM), from_address
    if args.transport:
        env = dict(env, GRANTFLOW_NOTICE_TRANSPORT=args.transport)
    runtime = RuntimeConfig.from_env()
    transport, notes = select_transport(env, remote_access=runtime.remote_access,
                                        outbox_dir=outbox)
    for note in notes:
        print(f"[notice] {note}", flush=True)
    return transport, from_address


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="GrantFlow 通知投遞 worker")
    parser.add_argument("--db", required=True, help="cases.sqlite3 路徑")
    parser.add_argument("--once", action="store_true", help="只跑一輪即結束")
    parser.add_argument("--transport", choices=["file", "smtp"], default=None,
                        help="固定傳送端；未指定時依環境變數（預設 file）")
    parser.add_argument("--outbox", default=None,
                        help="檔案型 outbox 目錄；預設 GRANTFLOW_OUTBOX_DIR 或資料庫同目錄 outbox")
    args = parser.parse_args(argv)

    env = dict(os.environ)
    database = Path(args.db)
    outbox = Path(args.outbox or env.get("GRANTFLOW_OUTBOX_DIR")
                  or database.parent / "outbox")
    try:
        transport, from_address = _transport(args, env, outbox)
    except ValueError as exc:
        print(f"[notice] 無法決定傳送端：{exc}", file=sys.stderr, flush=True)
        return 2

    limits = _limits(env)
    if args.once:
        results = process_due(database, transport, from_address=from_address, **limits)
        print(f"[notice] --once 完成：處理 {len(results)} 則到期通知。", flush=True)
        return 0

    interval = max(0.1, _number(env, "GRANTFLOW_WORKER_INTERVAL", 2.0))
    worker = DeliveryWorker(database, transport, interval=interval,
                            from_address=from_address, **limits)
    # 常駐模式的日誌會被重導到檔案或容器輸出：逐行 flush，起停訊息才不會卡在緩衝區。
    print(f"[notice] worker 啟動：每 {interval:g} 秒一輪，Ctrl+C 結束。", flush=True)
    try:
        worker.run()
    except KeyboardInterrupt:
        worker.stop()
        print("[notice] 已停止 worker。", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
