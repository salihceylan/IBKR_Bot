"""Read-only identity check for an authenticated local IB Gateway Paper session.

Note: Unlike Alpaca API keys, IBKR Paper vs Live is selected on the IB Gateway login screen
(Paper Trading -> 127.0.0.1:4002 + DU... account; Live Trading -> 127.0.0.1:4001 + U... account).
"""

import re
import threading


def check_paper_account(expected: str) -> None:
    if not re.fullmatch(r"DU[A-Z]?[0-9]+", expected):
        raise ValueError("IBKR_PAPER_ACCOUNT must identify a DU/DUR paper account")
    try:
        from ibapi.client import EClient
        from ibapi.wrapper import EWrapper
    except ImportError as exc:
        raise RuntimeError("Official TWS Python API required in the IBKR environment") from exc

    class Probe(EWrapper, EClient):
        def __init__(self):
            EWrapper.__init__(self)
            EClient.__init__(self, self)
            self.done = threading.Event()
            self.ready = False
            self.accounts = None

        def nextValidId(self, orderId):
            self.ready = True
            self.reqManagedAccts()
            if self.accounts is not None:
                self.done.set()

        def managedAccounts(self, accountsList):
            self.accounts = {value.strip() for value in accountsList.split(",") if value.strip()}
            if self.ready:
                self.done.set()

        def connectionClosed(self):
            self.done.set()

    def _safe_run() -> None:
        try:
            client.run()
        except TypeError:
            # ibapi 10.50.1 may reset serverVersion() to None while reader thread unwinds on disconnect
            if client.isConnected():
                raise

    client = Probe()
    try:
        client.connect("127.0.0.1", 4002, clientId=71)
        if not client.isConnected():
            raise RuntimeError("Paper Gateway unavailable")
        reader = threading.Thread(target=_safe_run, daemon=True)
        reader.start()
        if not client.done.wait(10) or not client.ready or not client.isConnected():
            raise RuntimeError("Paper Gateway handshake incomplete")
        if client.accounts != {expected}:
            raise RuntimeError("Paper account mismatch")
    finally:
        client.disconnect()
