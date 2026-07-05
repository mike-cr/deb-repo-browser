from __future__ import annotations

import argparse
from pathlib import Path

from .generator import SiteConfig, generate_site


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="deb-repo-browser",
        description="Generate a static package browser for a reprepro Debian repository.",
    )
    parser.add_argument("repo", type=Path, help="Path to the Debian repository root")
    parser.add_argument("output", type=Path, help="Directory where the static site is written")
    parser.add_argument(
        "--title",
        default=None,
        help="Site title. Defaults to the first Origin field in conf/distributions.",
    )
    parser.add_argument(
        "--base-url",
        default="",
        help="Public URL for the repository root, used to link package files",
    )
    parser.add_argument(
        "--clean",
        action="store_true",
        help="Remove previously generated files from the output directory first",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    config = SiteConfig(
        repo_root=args.repo,
        output_dir=args.output,
        title=args.title,
        base_url=args.base_url,
        clean=args.clean,
    )
    result = generate_site(config)
    print(
        f"Generated {result.package_count} package entries "
        f"across {result.suite_count} suite(s) in {result.output_dir}"
    )
    return 0
