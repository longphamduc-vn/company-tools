"""Entry point.

    KingCleaner.exe                     tray app (same as ``run``)
    KingCleaner.exe run [--smoke N]     tray app; --smoke quits after N seconds
    KingCleaner.exe scan <file> [--json]  offline read-only scan
    KingCleaner.exe restore-vbom        put AccessVBOM / VBAWarnings back after a crash
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict


def _print_report(report) -> None:
    from .signatures import summarize
    print(f"File   : {report.path}")
    print(f"Format : {report.fmt}")
    for s in report.snapshot.sheets:
        extra = "" if s.has_part else "  [ORPHAN: no sheet part]"
        print(f"  sheet  {s.name!r:<24} {s.visibility}{extra}")
    if report.vba:
        for m in report.vba.modules:
            print(f"  module {m.name!r:<24} {m.kind:<9} {m.status}")
        if report.vba.pcode_markers:
            print(f"  p-code markers: {', '.join(report.vba.pcode_markers)}")
    if report.vba_error:
        print(f"  VBA error: {report.vba_error}")
    for e in report.errors:
        print(f"  error: {e}")
    if report.findings:
        print(f"KING   : FOUND — {summarize(report.findings)}")
        for f in report.findings:
            print(f"  - {f.kind.value}: {f.target} ({f.detail})")
    else:
        print("KING   : clean")


def _scan(files, as_json: bool) -> int:
    from .filescan import scan_file
    infected = 0
    for path in files:
        report = scan_file(path)
        infected += bool(report.findings)
        if as_json:
            data = asdict(report)
            data["findings"] = [{"kind": f.kind.value, "target": f.target, "detail": f.detail}
                                for f in report.findings]
            if data.get("vba"):
                for m in data["vba"]["modules"]:
                    m.pop("source", None)
            print(json.dumps(data, ensure_ascii=False, indent=2))
        else:
            _print_report(report)
    return 1 if infected else 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="kingcleaner")
    sub = parser.add_subparsers(dest="cmd")
    p_run = sub.add_parser("run", help="tray app (default)")
    p_run.add_argument("--smoke", type=float, default=None, help=argparse.SUPPRESS)
    p_scan = sub.add_parser("scan", help="scan workbook files offline (read only)")
    p_scan.add_argument("files", nargs="+")
    p_scan.add_argument("--json", action="store_true")
    sub.add_parser("restore-vbom", help="restore the original AccessVBOM and VBAWarnings values")
    args = parser.parse_args(argv)

    if sys.stdout and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    if args.cmd == "scan":
        return _scan(args.files, args.json)
    if args.cmd == "restore-vbom":
        from . import vbom
        vbom.restore()
        vbom.restore_macros()
        return 0

    from .app import KingCleanerApp, prepare_win32com, setup_logging
    setup_logging()
    prepare_win32com()
    return KingCleanerApp(smoke_seconds=getattr(args, "smoke", None)).run()


if __name__ == "__main__":
    sys.exit(main())
