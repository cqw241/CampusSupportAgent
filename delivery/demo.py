"""Start an isolated synthetic rehearsal. Restart the command to reset it."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from tempfile import TemporaryDirectory

import uvicorn

from app.config import load_settings
from app.service import CampusSupportService
from delivery.evaluate import prepare_contender


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario", choices=("leader", "interview"))
    parser.add_argument("--mock", action="store_true", help="rehearse with local rules")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    mock = args.mock or args.scenario == "interview"
    if not mock and not load_settings().dashscope_api_key:
        parser.error("the live leader scenario requires a DashScope API key")

    with TemporaryDirectory(prefix=f"campus-demo-{args.scenario}-") as directory:
        path = Path(directory) / "demo.db"
        os.environ["CAMPUS_DB_PATH"] = str(path)
        os.environ["MOCK_LLM"] = "1" if mock else "0"
        os.environ["CAMPUS_BOOKING_TIMEOUT_AFTER_COMMIT"] = "1" if args.scenario == "interview" else "0"
        base = f"http://127.0.0.1:{args.port}"
        print(f"学生端 {base}/\n工作人员端 {base}/staff\nSQLite {path}", flush=True)
        if args.scenario == "leader":
            service = CampusSupportService(load_settings())
            contender = prepare_contender(service)
            print(f"冲突辅助页 {base}/?caseId={contender}", flush=True)
        uvicorn.run("app.main:app", host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
