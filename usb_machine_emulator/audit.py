"""Confere capturas concluídas sem abrir o dispositivo USB."""

from __future__ import annotations

import argparse
from collections import Counter, deque
import json
from pathlib import Path
from typing import Iterable

from m231pro.hardware.m231 import decode_telemetry_frame, motion_frames
from usb_machine_emulator.protocol import (
    CommandDecoder,
    MOTION_MIRRORS,
    MOTION_PRIMARY,
    TELEMETRY_COMMAND,
    decode_7bit_block,
    encode_frame,
    legacy_identify_reply,
    legacy_info_reply,
)


def audit(lines: Iterable[str]) -> dict:
    decoder = CommandDecoder()
    commands = Counter()
    pairs = Counter()
    replies = deque()
    pending = None
    errors = Counter()
    telemetry = 0
    matched = 0
    speeds = set()
    masks = []
    blocks = Counter()
    for number, line in enumerate(lines, 1):
        row = json.loads(line)
        event = row["event"]
        if event == "status":
            continue
        data = bytes.fromhex(row["hex"])
        if event == "queued":
            if data.startswith(bytes([TELEMETRY_COMMAND])):
                try:
                    if len(data) != 37 or not data.endswith(b"\r"):
                        raise ValueError
                    decode_telemetry_frame(data, m223_layout=True)
                except ValueError:
                    errors["telemetry"] += 1
                else:
                    raw = b"".join(decode_7bit_block(data[i:i + 5]) for i in range(1, 36, 5))
                    if raw[24] != sum(raw[:24]) % 256:
                        errors["checksum"] += 1
                    else:
                        telemetry += 1
            elif replies and replies.popleft() == data:
                matched += 1
            else:
                errors["reply"] += 1
            continue
        if event != "host":
            raise ValueError(f"Evento desconhecido na linha {number}")
        for cmd in decoder.feed_frames(data):
            channel = cmd.channel
            commands[channel] += 1
            if pending is not None:
                if (channel, cmd.payload) == pending:
                    pairs[cmd.primary] += 1
                else:
                    errors["mirror"] += 1
                pending = None
            elif channel in MOTION_PRIMARY:
                errors["orphan"] += 1
            if channel in MOTION_MIRRORS:
                pending = MOTION_MIRRORS[channel], cmd.payload
            if channel == "A":
                replies.append(legacy_identify_reply(cmd.payload))
            elif channel == "F" and len(cmd.payload) == 16:
                replies.append(legacy_info_reply(cmd.payload))
            elif channel == "B":
                blocks[cmd.payload[0]] += 1
            elif channel == "@":
                masks.append(int(cmd.value))
            elif cmd.primary == "0":
                speeds.add(cmd.value)
                frame = motion_frames(cmd.value)[0 if channel == "0" else 1]
                if frame != encode_frame(ord(channel), cmd.payload):
                    errors["speed"] += 1
    if pending:
        errors["missing_mirror"] += 1
    if decoder.rejected:
        errors["invalid"] = decoder.rejected
    if decoder.pending_bytes:
        errors["truncated_bytes"] = decoder.pending_bytes
    if replies:
        errors["missing_reply"] = len(replies)
    if not commands or not telemetry:
        errors["incomplete"] += 1
    return dict(commands=dict(commands), pairs=dict(pairs), speeds=sorted(speeds),
                masks=masks, blocks=dict(blocks), telemetry=telemetry,
                matched_replies=matched, errors=dict(errors))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", nargs="+", type=Path)
    failed = False
    for path in parser.parse_args().files:
        with path.open(encoding="utf-8") as stream:
            result = audit(stream)
        print(json.dumps({"file": path.name, **result}, ensure_ascii=False))
        failed |= bool(result["errors"])
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
