"""股票代码在行情接口与本地数据库之间的转换。"""


def to_tx_code(symbol: str) -> str:
    code, exch = symbol.split(".")
    return exch.lower() + code


def tx_to_symbol(tx: str) -> str:
    s = str(tx or "").strip().lower()
    if s.startswith("sh") and len(s) == 8:
        return f"{s[2:]}.SH"
    if s.startswith("sz") and len(s) == 8:
        return f"{s[2:]}.SZ"
    return s.upper()
