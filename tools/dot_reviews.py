"""Local command interface for Dot. Never print the access token."""

import argparse
import json
import sys
from pathlib import Path
from uuid import UUID

import httpx


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    default_dir = Path(__file__).resolve().parents[1] / ".local"
    parser.add_argument("--token-file", type=Path, default=default_dir / "dot-access.key")
    operations = parser.add_subparsers(dest="operation", required=True)
    listing = operations.add_parser("list")
    listing.add_argument("--project", type=UUID)
    listing.add_argument("--all", action="store_true", help="Include already reviewed and resolved cards")
    listing.add_argument("--summary", action="store_true", help="Only print card identity, revision and title")
    listing.add_argument("--page", type=int, default=1)
    listing.add_argument("--limit", type=int, default=20)
    detail = operations.add_parser("get")
    detail.add_argument("family", type=UUID)
    detail.add_argument("source", type=UUID)
    detail.add_argument("revision")
    write = operations.add_parser("submit")
    write.add_argument("family", type=UUID)
    args = parser.parse_args()
    try:
        value = args.token_file.read_text(encoding="ascii").strip()
        with httpx.Client(base_url="http://127.0.0.1:8813/dot/", trust_env=False, timeout=40,
                          headers={"Authorization": f"Bearer {value}"}) as client:
            if args.operation == "list":
                params = {"pending": not args.all, "page": args.page, "limit": args.limit}
                if args.project:
                    params["project"] = str(args.project)
                response = client.get("reviews", params=params)
            elif args.operation == "get":
                response = client.get(f"reviews/{args.family}", params={"source": str(args.source),
                                                                        "revision": args.revision})
            else:
                body = json.load(sys.stdin)
                response = client.post(f"reviews/{args.family}", json=body)
            response.raise_for_status()
            data = response.json()
            if args.operation == "list" and args.summary:
                data["items"] = [
                    {key: item[key] for key in ("id", "source", "project_id", "project", "title", "state", "revision")}
                    for item in data["items"]
                ]
            print(json.dumps(data, ensure_ascii=False))
    except httpx.HTTPStatusError as exc:
        print(f"Second Brain returned HTTP {exc.response.status_code}; re-list on 409.", file=sys.stderr)
        raise SystemExit(1) from None
    except (OSError, httpx.RequestError, ValueError):
        print("Second Brain connector unavailable or invalid input.", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stdin.reconfigure(encoding="utf-8")
    main()
