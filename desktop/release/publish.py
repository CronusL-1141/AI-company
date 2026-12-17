"""Prepare an offline desktop release, rehearse it, publish it or withdraw a channel's offer."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from . import feeds
from .credentials import CredentialsError, r2_credentials
from .publication import SYSTEMS, PublicationError, Publisher
from .readback import ReadbackError, Website
from .s3 import S3, S3Error

_BUCKET = "ai-team-os-desktop"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="command", required=True)
    prepare = actions.add_parser("prepare", help="从四平台候选离线生成清单")
    prepare.add_argument("candidate", type=Path)
    prepare.add_argument("--output", type=Path, required=True)
    prepare.add_argument("--minimum-installer", required=True)
    prepare.add_argument("--notes-file", type=Path, required=True)

    stage = actions.add_parser("rehearse", help="上传、回读并更新演练清单")
    stage.add_argument("candidate", type=Path)
    stage.add_argument("--manifest", type=Path, required=True)

    promote = actions.add_parser("promote", help="三系统实测通过后发布原演练清单")
    promote.add_argument("manifest", type=Path)
    promote.add_argument("--tested", nargs="+", choices=SYSTEMS, required=True)

    rollback = actions.add_parser("rollback", help="把一条通道的清单退回它的上一版")
    rollback.add_argument("channel", choices=feeds.PUBLIC)
    rollback.add_argument("version")
    return parser


def _online(args: argparse.Namespace) -> None:
    invite = os.environ.get("AITEAM_DESKTOP_INVITE")
    if not invite:
        raise CredentialsError("请用环境变量 AITEAM_DESKTOP_INVITE 提供有效的邀请码。")
    site = Website(invite)
    endpoint, access, secret = r2_credentials()
    with S3(endpoint, _BUCKET, access, secret) as store:
        publisher = Publisher(store, site)
        if args.command == "rollback":
            publisher.rollback(args.channel, args.version)
        elif args.command == "rehearse":
            publisher.rehearse(args.candidate, args.manifest.read_bytes())
        else:
            publisher.promote(args.manifest.read_bytes(), tested=args.tested)


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "prepare":
            feeds.prepare(
                args.candidate, args.output, minimum_installer=args.minimum_installer,
                notes=args.notes_file.read_text(encoding="utf-8").strip(),
            )
        else:
            _online(args)
    except (CredentialsError, PublicationError, ReadbackError, S3Error) as error:
        print(f"{args.command} 失败。{error}", file=sys.stderr)
        return 1
    except (OSError, ValueError, RecursionError) as error:
        # External diagnostics and malformed input may include a private path or value.
        print(f"{args.command} 失败（{type(error).__name__}），请检查候选文件、清单和版本。", file=sys.stderr)
        return 1
    print(f"{args.command} 已完成。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
