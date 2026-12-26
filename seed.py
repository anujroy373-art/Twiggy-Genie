"""Transfer just the three official JSON files to a private runtime. No network."""

import base64
import hashlib
import json
import os
import sys
import zlib
from pathlib import Path
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parent / "data"
HASH = {
    "dishes.json": "c83e1dea36bc499cc46e5b01205694a7c3315d16720ab6caea08b3ed15b15c23",
    "intents.json": "9135aee90a94cc974c912253203610d96d07e3c94f9afa4b1b42bd012df0a2bc",
    "restaurants.json": "4b5456c2fc5d90e8f641a93bf0ed376503597e3eab25f3b7b5b1142235eaed08",
}


def validate(data):
    for key, digest in HASH.items():
        if hashlib.sha256(data[key]).hexdigest() != digest:
            raise SystemExit("Unexpected dataset version or file contents in " + key)


def main():
    arg = sys.argv[1] if len(sys.argv) > 1 else ""
    if arg and arg != "--export":
        with ZipFile(arg) as z:
            data = {}
            for k in HASH:
                info = z.getinfo("twiggy_genie_v1/" + k)
                if info.file_size > 4_000_000:
                    raise SystemExit("Unexpected file size")
                data[k] = z.read(info)
    elif all((ROOT / k).exists() for k in HASH):
        data = {k: (ROOT / k).read_bytes() for k in HASH}
        validate(data)
        if arg == "--export":
            encoded = base64.b64encode(zlib.compress(json.dumps({k: v.decode() for k, v in data.items()}).encode(), 9))
            mid = len(encoded) // 2
            for suffix, part in zip("AB", (encoded[:mid], encoded[mid:])):
                Path(".env.seed" + suffix).write_bytes(part)
            print("Keep .env.seedA and .env.seedB private. Set DATA_A and DATA_B respectively.")
        return
    else:
        if not all(os.getenv("DATA_" + x) for x in "AB"):
            raise SystemExit("Missing catalogue. Run python seed.py path-to-official-zip or set DATA_A and DATA_B.")
        blob = base64.b64decode("".join(os.environ["DATA_" + x].strip() for x in "AB"), validate=True)
        raw = zlib.decompressobj().decompress(blob, 4_000_000)
        data = {k: v.encode() for k, v in json.loads(raw).items() if k in HASH}
    validate(data)
    ROOT.mkdir(exist_ok=True)
    for k in HASH:
        (ROOT / k).write_bytes(data[k])
    print("Verified and installed the official v1 catalogue.")


if __name__ == "__main__":
    main()
