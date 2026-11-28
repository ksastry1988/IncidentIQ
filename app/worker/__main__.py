"""Run an investigation against the MCP tools and print the results as JSON.

Example: python -m app.worker --service payments --environment production
"""
import argparse
import json
from datetime import datetime

import anyio

from app.worker.client import InvestigationToolClient


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


async def run(args: argparse.Namespace) -> int:
    async with InvestigationToolClient() as client:
        result = await client.investigate(args.service, args.environment, args.start, args.end)
    print(
        json.dumps(
            {
                "envelopes": {n: e.model_dump(mode="json") for n, e in result.envelopes.items()},
                "errors": {
                    n: {"error": e.error, "source": e.source, "field": e.field}
                    for n, e in result.errors.items()
                },
            },
            indent=2,
        )
    )
    return 0 if result.complete else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--service", default="payments")
    parser.add_argument("--environment", default="production")
    parser.add_argument("--start", type=_parse, default=_parse("2026-11-17T11:00:00Z"))
    parser.add_argument("--end", type=_parse, default=_parse("2026-11-17T13:00:00Z"))
    return anyio.run(run, parser.parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
