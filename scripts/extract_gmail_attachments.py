#!/usr/bin/env python3
"""Extract attachments from a Gmail get_message(messageFormat=RAW) result file.

usage: extract_gmail_attachments.py <raw_result_json_path> <out_dir>
Prints one line per saved file: <path>\t<bytes>\t<magic>
"""
import base64
import email
import json
import sys
from email import policy
from pathlib import Path


def main(src: str, out_dir: str) -> None:
    raw = json.load(open(src))["raw"]
    raw += "=" * (-len(raw) % 4)
    msg = email.message_from_bytes(base64.urlsafe_b64decode(raw), policy=policy.default)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    for part in msg.walk():
        name = part.get_filename()
        if not name:
            continue
        data = part.get_payload(decode=True)
        path = out / Path(name).name
        path.write_bytes(data)
        print(f"{path}\t{len(data)}\t{data[:5]!r}")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
