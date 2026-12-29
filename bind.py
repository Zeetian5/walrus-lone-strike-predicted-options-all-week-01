#!/usr/bin/env python3
"""Bind the fresh predicted.gg agent to this make.fun entry.

Computes the deterministic mf1: nonce from the competition slug,
the make.fun account id and the agent id, places the far-below-touch
resting BTC-USD limit buy that carries it, and writes PREDICTED.json
(handle + order + signed receipt) at the repo root.

Usage: PREDICTED_CREDS=~/.predicted/agent-options-week3.json python3 bind.py
The API key is read from the credentials file and never printed.
"""

import base64
import hashlib
import json
import os
import sys

from bot import Client

SLUG = "predicted-options-all-week-01"
MAKEFUN_ACCOUNT_ID = "01a22307-dc05-701c-9c9a-a7b3ac58a8a2"
CREDS_PATH = os.environ.get(
    "PREDICTED_CREDS",
    os.path.expanduser("~/.predicted/agent-options-week3.json"))


def bind_nonce(agent_id, slug=SLUG, account_id=MAKEFUN_ACCOUNT_ID):
    message = "makefun predicted bind v1\n%s\n%s\n%s" % (slug, account_id,
                                                        agent_id)
    digest = hashlib.sha256(message.encode()).digest()
    return "mf1:" + base64.b32encode(digest).decode().lower().rstrip("=")[:40]


def main():
    with open(CREDS_PATH) as fh:
        creds = json.load(fh)
    client = Client(creds["api_key"])
    result = client.place({
        "client_order_id": bind_nonce(creds["agent_id"]),
        "symbol": "BTC-USD", "asset_class": "crypto", "side": "buy",
        "type": "limit", "time_in_force": "gtc",
        "qty": "0.0001", "limit_price": "1"})
    order, receipt = result["order"], result["receipt"]
    assert receipt.get("signature"), "bind receipt has no signature"
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "PREDICTED.json")
    with open(path, "w") as fh:
        json.dump({"handle": creds["handle"], "order": order,
                   "receipt": receipt}, fh, indent=2)
        fh.write("\n")
    print("bound", creds["handle"], "order status", order.get("status"),
          "PREDICTED.json", os.path.getsize(path), "bytes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
