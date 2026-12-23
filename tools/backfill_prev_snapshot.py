"""从旧配置文件（如 config.py.bak）自动补建指定历史日期的参考持仓快照（标注未经交割单确认）。"""
from __future__ import annotations

import argparse
import importlib.machinery
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from aaa_core.position_history import DEFAULT_HISTORY_PATH, _load_history_with_status


def load_module_from_file(py_path: Path) -> Any:
    loader = importlib.machinery.SourceFileLoader("_bak_config_mod", str(py_path))
    spec = importlib.util.spec_from_loader("_bak_config_mod", loader)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载配置文件: {py_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def backfill_snapshot_from_config_file(
    target_date: str,
    config_file: Path | str,
    history_path: Path | str | None = None,
    *,
    force: bool = False,
) -> tuple[bool, str]:
    """从备份 config.py.bak 提取 HOLDINGS/POSITION_SHARES/POSITION_WEIGHTS 补建参考快照。"""
    cfg_p = Path(config_file)
    if not cfg_p.exists():
        return False, f"未找到备份配置文件: {cfg_p}"
    hp = Path(history_path) if history_path else DEFAULT_HISTORY_PATH
    hist, corrupted = _load_history_with_status(hp)
    if corrupted:
        return False, f"持仓历史文件损坏，拒绝写入: {hp}"
    if (target_date in hist) and not force:
        return False, f"{target_date} 快照已存在（如需覆盖请加 --force）"

    mod = load_module_from_file(cfg_p)
    holdings = getattr(mod, "HOLDINGS", None) or []
    pos_shares = getattr(mod, "POSITION_SHARES", None) or {}
    pos_weights = getattr(mod, "POSITION_WEIGHTS", None) or {}

    positions: dict[str, dict[str, Any]] = {}
    for h in holdings:
        tx = str(h.get("tx_code") or "").strip().lower()
        if not tx:
            continue
        sh = int(pos_shares.get(tx) or h.get("shares") or 0)
        if sh <= 0:
            continue
        wt = float(pos_weights.get(tx, h.get("weight_pct", 10.0)))
        positions[tx] = {
            "name": str(h.get("name") or tx),
            "shares": sh,
            "weight_pct": wt,
            "unverified_by_statement": True,
        }

    # 也收录仅出现在 POSITION_SHARES 中但未在 HOLDINGS 的标的
    for raw_k, raw_v in pos_shares.items():
        tx = str(raw_k or "").strip().lower()
        sh = int(raw_v or 0)
        if tx and sh > 0 and tx not in positions:
            positions[tx] = {
                "name": tx,
                "shares": sh,
                "weight_pct": float(pos_weights.get(tx, 0.0)),
                "unverified_by_statement": True,
            }

    if not positions:
        return False, f"{cfg_p.name} 中未读取到有效持仓数量"

    hist[target_date] = {
        "source": "historical_config_ref",
        "unverified_by_statement": True,
        "note": f"由 {cfg_p.name} 自动补建的历史配置参考快照（数量未经交割单确认）",
        "position_pct": round(sum(float(v.get("weight_pct") or 0.0) for v in positions.values()), 2),
        "positions": positions,
    }
    ordered = {k: hist[k] for k in sorted(hist.keys())}
    hp.write_text(json.dumps(ordered, ensure_ascii=False, indent=2), encoding="utf-8")
    summary = "、".join(f"{v['name']}({v['shares']})" for v in positions.values())
    return True, f"已补建 {target_date} 参考快照（共 {len(positions)} 只：{summary}）"


def main() -> None:
    parser = argparse.ArgumentParser(description="从 config.py.bak 自动补建历史持仓参考快照")
    parser.add_argument("--date", default="2026-12-21", help="补建快照日期 YYYY-MM-DD（默认 2026-12-21）")
    backup = BASE_DIR / "backups" / "config.py.bak"
    if not backup.is_file():
        backup = BASE_DIR / "config.py.bak"
    parser.add_argument("--from-config", default=str(backup), help="旧配置文件路径")
    parser.add_argument("--history", default=str(DEFAULT_HISTORY_PATH), help="position_history.json 路径")
    parser.add_argument("--force", action="store_true", help="覆盖已存在的同日期快照")
    args = parser.parse_args()

    ok, msg = backfill_snapshot_from_config_file(
        args.date, args.from_config, args.history, force=args.force
    )
    print(f"[{'OK' if ok else 'SKIP'}] {msg}", flush=True)


if __name__ == "__main__":
    main()
