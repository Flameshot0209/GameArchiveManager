"""Explicit generated-only launch using the ordinary library interface.

This storage-placement pilot is not an installer or production startup.
"""
import argparse
from pathlib import Path

from ..core.runtime_root import RuntimeConfig, RuntimeRoot
from ..core.runtime_run import RuntimeFixtureRun
from ..core.runtime_workload_gate import RuntimeWorkloadGate


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--development-mode", action="store_true", required=True)
    parser.add_argument("--runtime-root", required=True)
    parser.add_argument("--runtime-mode", choices=("standard", "portable"), required=True)
    parser.add_argument("--runtime-profile", choices=("conservative", "balanced", "performance"), required=True)
    parser.add_argument("--runtime-id", help="Expected UUID of an existing checked generated runtime")
    parser.add_argument("--workload-receipt", help="Exact independently retained workload receipt for an existing runtime")
    parser.add_argument("--confirm-runtime-run", action="store_true", required=True)
    parser.add_argument("--smoke", action="store_true", help="Open and close with no sample database created")
    args = parser.parse_args(argv)
    try:
        config = RuntimeConfig(args.runtime_mode, args.runtime_profile)
        if config.profile == "performance":
            raise ValueError("Performance profile is not qualified for the generated library workspace.")
        dev = {"development_mode": True}
        path = Path(args.runtime_root)
        if args.runtime_id is None:
            if args.workload_receipt is not None:
                raise ValueError("Do not supply a prior workload receipt for a new runtime.")
            runtime = RuntimeRoot.create(path, config, confirmed=True, **dev)
            gate = RuntimeWorkloadGate.create(runtime, confirmed=True, **dev)
        else:
            if args.workload_receipt is None:
                raise ValueError("Existing runtime requires its independent workload receipt. No gate will be adopted or reset.")
            runtime = RuntimeRoot.open(path, args.runtime_id, config, **dev)
            gate = RuntimeWorkloadGate.open(runtime, args.workload_receipt, confirmed=True, **dev)
        # Preserve independent evidence before allocating a new run.
        print("GENERATED_WORKLOAD_RECEIPT=" + gate.receipt(), end="", flush=True)
        run = RuntimeFixtureRun.create(runtime, confirmed=True, resource_gate=gate, **dev)
    except (ValueError, OSError, RuntimeError, TypeError) as exc:
        parser.error("Generated runtime refused: " + str(exc))

    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication
    from ..app import MainWindow

    print("GENERATED_RUNTIME_RECEIPT=" + run.receipt(), flush=True)
    from ..startup import configure_windows_identity, application_icon
    configure_windows_identity()
    app = QApplication([])
    app.setApplicationName("Game Archive Manager")
    app.setWindowIcon(application_icon())
    window = MainWindow(generated_library_runtime_run=run, generated_library_resource_gate=gate)
    print("GENERATED_LIBRARY_PATH=" + str(window.generated_library_placement.path), flush=True)
    window.show()
    if args.smoke:
        QTimer.singleShot(0, window.close)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
