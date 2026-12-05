from __future__ import annotations


def to_gate_contract(inst_id: str) -> str:
    raw = (inst_id or "").strip().upper()
    if not raw:
        return ""
    if raw.endswith("-USDT-SWAP"):
        return f"{raw[: -len('-USDT-SWAP')]}_USDT"
    if raw.endswith("_USDT"):
        return raw
    return raw.replace("-", "_")


def from_gate_contract(contract: str) -> str:
    raw = (contract or "").strip().upper()
    if raw.endswith("_USDT"):
        return f"{raw[: -len('_USDT')]}-USDT-SWAP"
    return raw.replace("_", "-")


def gate_client_text(cl_ord_id: str | None) -> str | None:
    raw = (cl_ord_id or "").strip()
    if not raw:
        return None
    if raw.startswith("t-"):
        return raw[:30]
    return f"t-{raw}"[:30]


def from_gate_text(text: str | None) -> str:
    raw = (text or "").strip()
    if raw.startswith("t-"):
        return raw[2:]
    return raw
