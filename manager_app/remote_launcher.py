import faulthandler
from pathlib import Path
import sys
import traceback
from datetime import datetime


def main():
    log_dir = Path(__file__).resolve().parents[1] / "manager_data"
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        log = (log_dir / "remote_manager_startup.log").open("a", encoding="utf-8", buffering=1)
    except OSError:
        log = sys.stderr
    if log is None:
        from manager_app.remote_main import main as run_manager

        return run_manager()

    sys.stdout = log
    sys.stderr = log
    print(f"{datetime.now().isoformat(timespec='seconds')} Starting Warehouse Remote Manager.", flush=True)
    try:
        if sys.platform != "win32":
            faulthandler.enable(file=log)
        from manager_app.remote_main import main as run_manager

        result = run_manager()
        print(f"Manager exited with code {result}.", flush=True)
        return result
    except Exception:
        traceback.print_exc(file=log)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
