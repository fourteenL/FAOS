"""柜台持仓快照（2026-11-20）：首次登录对账的证据源。

干净退出/每次对账后落盘柜台实际持仓（按 CTP 账号隔离）；下次首次登录对账
时，柜台相对快照的**桶级增减**（某合约某方向某桶减少 N 手=该仓在两次运行
之间被外部（无限易/其他终端）平掉 N 手）用于把多策略超认的削减落到证据上
——只有唯一持有该桶的策略被削减，消除「削最小认领」启发式误削真实仓的风险
（2026-11-20 用户质询）。
"""

import json

_SNAPSHOT_NAME = "counter_snapshot.json"  # 固定文件名（防路径注入）


def _snapshot_path(data_dir):
    """数据目录下的固定快照文件（内部常量名，显式防穿越校验）。"""
    from pathlib import Path

    base = Path(data_dir).resolve()
    path = (base / _SNAPSHOT_NAME).resolve()
    if ".." in path.parts or base not in path.parents:
        raise ValueError("快照路径非法（防路径穿越）")
    return path


def save_snapshot(data_dir, account: str, positions) -> None:
    """落盘柜台持仓簿（按账号）。失败静默——快照只是证据，不影响退出/对账。"""
    from faos_app.leg_ops import account_position_book

    try:
        payload = {"account": str(account or ""),
                   "positions": account_position_book(positions)}
        _snapshot_path(data_dir).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass  # 快照只是证据：落盘失败不影响退出/对账


def load_snapshot(data_dir, account: str):
    """读取同账号快照；账号不符/损坏/缺失 → None（无证据，回落启发式）。"""
    try:
        path = _snapshot_path(data_dir)
        if not path.exists():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        if str(data.get("account") or "") != str(account or ""):
            return None  # 换过 CTP 账号：快照不可比
        pos = data.get("positions")
        return pos if isinstance(pos, dict) else None
    except Exception:
        return None
