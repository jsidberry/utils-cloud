#!/usr/bin/env python3
"""
aws_cost_report.py - Pull AWS Cost Explorer data via boto3 and write a CSV pivot.

Layout of the CSV:
    Service | <TimePeriod 1> | <TimePeriod 2> | ... | Total
    one row per AWS service (highest spend first), plus a final TOTAL row.
    Periods AWS still reports as estimated (e.g. the current month) get an
    " (estimated)" suffix in their column header.

Progressive weekly use:
    Each run queries from a FIXED start date up to today, so the report always
    covers the full range and grows over time. Each run writes:
      - <output-dir>/aws_cost_latest.csv          (overwritten every run)
      - <output-dir>/aws_cost_YYYY-MM-DD.csv      (dated snapshot, kept)

Configuration (CLI flag, or environment variable fallback):
    --start        COST_START_DATE   Start of range, YYYY-MM-DD   (default: 2026-08-28)
    --end          COST_END_DATE     End of range, exclusive      (default: today)
    --output-dir   COST_OUTPUT_DIR   Where CSVs are written       (default: ./cost_reports)
    --decimals     COST_DECIMALS     Decimal places in the CSV    (default: 2)
    --metric       COST_METRIC       Cost metric to report        (default: UnblendedCost)
    --profile      AWS_PROFILE       AWS credentials profile      (default: boto3 default chain)
    --log-level    LOG_LEVEL         DEBUG / INFO / WARNING       (default: INFO)

Usage:
    ./aws_cost_report.py
    ./aws_cost_report.py --start 2026-01-01 --metric AmortizedCost
    ./aws_cost_report.py --save-json raw.json         # also keep the raw API response
    ./aws_cost_report.py --from-json raw.json         # offline, no AWS call (no boto3 needed)

Requires: boto3, and credentials allowed `ce:GetCostAndUsage`.
Note: each Cost Explorer API request is billed (~$0.01), so weekly is negligible.
"""
import argparse
import csv
import json
import logging
import os
import sys
import tempfile
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

log = logging.getLogger("aws_cost_report")

DEFAULT_START = "2026-08-28"
# Cost Explorer is a global service served only from us-east-1.
CE_REGION = "us-east-1"
METRICS = (
    "UnblendedCost", "BlendedCost", "AmortizedCost",
    "NetUnblendedCost", "NetAmortizedCost",
)


class ReportError(Exception):
    """A fatal, user-facing error; main() logs it and exits non-zero."""


@dataclass
class Report:
    labels: list          # column headers, chronological
    services: list        # [(service, [Decimal per label], row_total)], highest spend first
    column_totals: list   # [Decimal per label]
    grand_total: Decimal


# --------------------------------------------------------------------------- fetch

def fetch_cost_and_usage(start: str, end: str, metric: str, profile: str | None) -> list:
    """
    Call ce:GetCostAndUsage via boto3, following NextPageToken, and return the
    concatenated ResultsByTime entries from every page.

    Note that one time period's groups can be split across pages, so the same
    TimePeriod may appear more than once in the returned list.
    """
    # Imported here so --from-json works on machines without boto3 installed.
    import boto3
    from botocore.exceptions import BotoCoreError, ClientError

    try:
        session = boto3.Session(profile_name=profile)
        client = session.client("ce", region_name=CE_REGION)
        request = {
            "TimePeriod": {"Start": start, "End": end},
            "Granularity": "MONTHLY",
            "Metrics": [metric],
            "GroupBy": [{"Type": "DIMENSION", "Key": "SERVICE"}],
        }
        results = []
        page = 0
        while True:
            page += 1
            log.info("Calling ce:GetCostAndUsage %s..%s (%s), page %d", start, end, metric, page)
            resp = client.get_cost_and_usage(**request)
            results.extend(resp.get("ResultsByTime", []))
            token = resp.get("NextPageToken")
            if not token:
                return results
            request["NextPageToken"] = token
    except ClientError as exc:
        err = exc.response.get("Error", {})
        raise ReportError(f"Cost Explorer API error {err.get('Code')}: {err.get('Message')}") from exc
    except BotoCoreError as exc:  # no credentials, unknown profile, network, ...
        raise ReportError(f"AWS SDK error: {exc}") from exc


def load_results_json(path: Path) -> list:
    """
    Load a saved response: either a raw API/CLI document ({"ResultsByTime": [...]})
    or the plain list written by --save-json.
    """
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise ReportError(f"Could not read {path}: {exc}") from exc
    return data["ResultsByTime"] if isinstance(data, dict) else data


# --------------------------------------------------------------------------- transform

def build_report(results: list, metric: str) -> Report:
    """Pivot ResultsByTime into per-service rows with row/column/grand totals."""
    periods = {}   # label -> estimated flag; dict keeps first-seen (chronological) order
    amounts = {}   # service -> {label: Decimal}
    for result in results:
        tp = result["TimePeriod"]
        label = f"{tp['Start']} to {tp['End']}"
        periods[label] = periods.get(label, False) or result.get("Estimated", False)
        for group in result.get("Groups", []):
            service = group["Keys"][0]
            amount = Decimal(group["Metrics"][metric]["Amount"])
            per_service = amounts.setdefault(service, {})
            per_service[label] = per_service.get(label, Decimal(0)) + amount

    keys = list(periods)
    services = []
    for service, by_label in amounts.items():
        values = [by_label.get(k, Decimal(0)) for k in keys]
        services.append((service, values, sum(values, Decimal(0))))
    services.sort(key=lambda s: s[2], reverse=True)

    column_totals = [sum((s[1][i] for s in services), Decimal(0)) for i in range(len(keys))]
    labels = [f"{k} (estimated)" if periods[k] else k for k in keys]
    return Report(labels, services, column_totals, sum(column_totals, Decimal(0)))


# --------------------------------------------------------------------------- output

def to_rows(report: Report, decimals: int) -> list:
    """Render the report as CSV rows; totals keep full precision and are rounded only here."""
    quant = Decimal(1).scaleb(-decimals)  # e.g. decimals=2 -> Decimal('0.01')

    def fmt(x: Decimal) -> str:
        return str(x.quantize(quant, rounding=ROUND_HALF_UP))

    rows = [["Service", *report.labels, "Total"]]
    for service, values, total in report.services:
        rows.append([service, *map(fmt, values), fmt(total)])
    rows.append(["TOTAL", *map(fmt, report.column_totals), fmt(report.grand_total)])
    return rows


def write_csv_atomic(path: Path, rows: list) -> None:
    """Write via a temp file + rename so readers never see a half-written CSV."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", newline="") as fh:
            csv.writer(fh).writerows(rows)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


# --------------------------------------------------------------------------- CLI

def iso_date(value: str) -> str:
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a YYYY-MM-DD date: {value!r}")


def non_negative_int(value: str) -> int:
    try:
        n = int(value)
    except ValueError:
        n = -1
    if n < 0:
        raise argparse.ArgumentTypeError(f"must be a non-negative integer: {value!r}")
    return n


def parse_args(argv=None) -> argparse.Namespace:
    env = os.environ.get
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--start", type=iso_date, default=env("COST_START_DATE", DEFAULT_START),
                   help="start date, inclusive (YYYY-MM-DD)")
    p.add_argument("--end", type=iso_date, default=env("COST_END_DATE", date.today().isoformat()),
                   help="end date, exclusive (YYYY-MM-DD)")
    p.add_argument("--output-dir", type=Path, default=Path(env("COST_OUTPUT_DIR", "./cost_reports")))
    p.add_argument("--decimals", type=non_negative_int, default=env("COST_DECIMALS", "2"))
    p.add_argument("--metric", choices=METRICS, default=env("COST_METRIC", "UnblendedCost"))
    p.add_argument("--profile", default=env("AWS_PROFILE"), help="AWS credentials profile")
    p.add_argument("--log-level", default=env("LOG_LEVEL", "INFO"),
                   type=str.upper, choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    source = p.add_mutually_exclusive_group()
    source.add_argument("--from-json", type=Path, help="read a saved API response instead of calling AWS")
    source.add_argument("--save-json", type=Path, help="also save the raw API results to this file")
    args = p.parse_args(argv)
    if args.start >= args.end:  # safe: both are normalised ISO dates
        p.error(f"start ({args.start}) must be before end ({args.end})")
    return args


def main(argv=None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=args.log_level, format="%(asctime)s %(levelname)s %(message)s")

    try:
        if args.from_json:
            results = load_results_json(args.from_json)
        else:
            results = fetch_cost_and_usage(args.start, args.end, args.metric, args.profile)
            if args.save_json:
                args.save_json.parent.mkdir(parents=True, exist_ok=True)
                args.save_json.write_text(json.dumps(results, indent=2))
                log.info("Saved raw results to %s", args.save_json)

        report = build_report(results, args.metric)
        if not report.labels:
            raise ReportError("API returned no time periods; nothing to write.")

        rows = to_rows(report, args.decimals)
        for name in (f"aws_cost_{date.today().isoformat()}.csv", "aws_cost_latest.csv"):
            write_csv_atomic(args.output_dir / name, rows)
        log.info("Wrote %s (%d services, %d periods, grand total $%s)",
                 args.output_dir, len(report.services), len(report.labels), rows[-1][-1])
    except ReportError as exc:
        log.error("%s", exc)
        return 1
    except OSError as exc:
        log.error("File error: %s", exc)
        return 1
    except KeyError as exc:
        log.error("Unexpected response shape, missing key %s (wrong --metric for this data?)", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
