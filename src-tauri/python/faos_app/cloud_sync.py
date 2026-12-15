"""云端策略同步（Redis，2026-10-27 用户需求）：strategies.json 全量双写、换机接管。

- 键按 CTP 账号隔离：faos:strategies:{账号}（实盘/SimNow 账号名不同，天然隔离）
- 时序（main._on_ctp_ready）：CTP 就绪拿到账号 → pull——云端有数据 → **云端优先**
  覆盖本地 strategies.json 并重载运行态；云端无该键（首次使用）→ 上传本地为初始
- 双写：StrategyStore 每次落盘后经后台线程异步 SET（写失败只记日志，绝不阻塞
  本地交易链路）；覆盖/引导写入为同步（登录早期，无交易进行）
- 凭据：settings.cloud.redis_url（随包分发 settings.dist → 安装机
  settings.local.json；不进 git 仓库）。未配置/Redis 不可达 → 云同步静默降级，
  本地行为与旧版完全一致
"""

import json
import queue
import threading
from typing import Optional


class CloudSync:
    def __init__(self, host: str, port: int = 6379, password: str = "", db: int = 0,
                 state_path=None):
        # 分离字段（不用 URL：密码含 #/% 等字符会被 URL 解析截断，2026-10-27 实证）
        self._host = (host or "").strip()
        self._port = int(port or 6379)
        self._password = password or ""
        self._db = int(db or 0)
        # 同步锚点文件（2026-11-11 定稿：记「上次与云端同步时的 updated_at」，
        # 判定云端是否被其他机器更新过——摆脱两机时钟差/mtime 精度依赖）
        self._state_path = state_path
        self._account: Optional[str] = None
        self._client = None  # 懒建（首次网络操作时连接）
        self._client_lock = threading.Lock()
        self._disabled_warned = False
        self._queue: "queue.Queue[str]" = queue.Queue(maxsize=64)
        self._worker_started = False
        self._worker_lock = threading.Lock()

    # -- 账号与键 ------------------------------------------------------------

    def set_account(self, account: str) -> None:
        """CTP 登录成功后设置（键隔离依据）。"""
        self._account = (account or "").strip()

    @property
    def key(self) -> Optional[str]:
        if not self._account:
            return None
        return f"faos:strategies:{self._account}"

    @property
    def enabled(self) -> bool:
        return bool(self._host)

    # -- 连接（懒建） ----------------------------------------------------------

    def _get_client(self):
        """懒连接：redis 库缺失/未配置/连接失败 → None（调用方降级）。"""
        if not self._host:
            if not self._disabled_warned:
                self._disabled_warned = True  # 未配置只提醒一次
            return None
        if self._client is not None:
            return self._client
        with self._client_lock:
            if self._client is not None:
                return self._client
            try:
                import redis

                client = redis.Redis(
                    host=self._host, port=self._port, password=self._password,
                    db=self._db, socket_timeout=3, socket_connect_timeout=3,
                    decode_responses=True)
                client.ping()
                self._client = client
                from faos_app.log import log

                log("FAOS_CLOUD_CONNECTED Redis 云端同步已连接")
                return client
            except Exception as e:
                from faos_app.log import log

                log(f"FAOS_CLOUD_CONNECT_FAIL {e}")
                return None

    # -- 读取（同步，登录早期调用） ----------------------------------------------

    def pull(self) -> Optional[dict]:
        """拉取该账号的云端策略数据。返回 {"updated_at": iso|None, "strategies": [...]}
        （云端包装格式，updated_at=None=旧版纯数组格式）；键不存在 → None（首次使用）；
        未配置/不可达/数据损坏 → None 且记日志。"""
        client = self._get_client()
        if client is None or self.key is None:
            return None
        try:
            raw = client.get(self.key)
        except Exception as e:
            from faos_app.log import log

            log(f"FAOS_CLOUD_PULL_FAIL {e}")
            return None
        if raw is None:
            from faos_app.log import log

            log(f"FAOS_CLOUD_EMPTY {self.key} 云端无该账号数据（首次使用）")
            return None
        try:
            data = json.loads(raw)
        except Exception as e:
            from faos_app.log import log

            log(f"FAOS_CLOUD_CORRUPT 云端数据非法 JSON（{e}），忽略（保持本地）")
            return None
        if isinstance(data, list):  # 旧版格式（beta.26 前的纯数组）：无时间戳
            from faos_app.log import log

            log(f"FAOS_CLOUD_PULL {self.key} 旧格式 {len(data)} 条（无时间戳，视为较旧）")
            return {"updated_at": None, "strategies": data}
        if isinstance(data, dict) and isinstance(data.get("strategies"), list):
            from faos_app.log import log

            log(f"FAOS_CLOUD_PULL {self.key} {len(data['strategies'])} 条"
                f"（云端时间 {data.get('updated_at')}）")
            return data
        from faos_app.log import log

        log("FAOS_CLOUD_CORRUPT 云端数据结构非预期，忽略（保持本地）")
        return None

    # -- 写入 ----------------------------------------------------------------

    @staticmethod
    def _wrap(payload: str):
        """数组 payload → 云端包装格式 {updated_at, strategies}。
        返回 (存储文本, updated_at)。时间戳秒级。解析失败原样存（防御分支，
        store 产出的 payload 恒为合法 JSON）。"""
        try:
            strategies = json.loads(payload)
        except Exception:
            return payload, None
        from datetime import datetime

        updated_at = datetime.now().isoformat(timespec="seconds")
        return json.dumps({"updated_at": updated_at, "strategies": strategies},
                          ensure_ascii=False), updated_at

    def _read_state(self) -> Optional[str]:
        """上次与云端同步时的 updated_at 锚点（None=这台机从未同步过）。"""
        if self._state_path is None:
            return None
        try:
            raw = self._state_path.read_text(encoding="utf-8")
            return json.loads(raw).get("last_seen")
        except Exception:
            return None

    def _write_state(self, updated_at: Optional[str]) -> None:
        """锚点落盘（每次成功上传/覆盖后记录）。"""
        if self._state_path is None or updated_at is None:
            return
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            self._state_path.write_text(
                json.dumps({"last_seen": updated_at}, ensure_ascii=False),
                encoding="utf-8")
        except Exception as e:
            from faos_app.log import log

            log(f"FAOS_CLOUD_STATE_FAIL {e}")

    def remember_applied(self, updated_at: Optional[str]) -> None:
        """云端覆盖本地后记录锚点（2026-12-15 修复：apply_cloud 分支旧未写锚点，
        且 main 从未传 state_path——锚点恒 None 导致每次登录都重复 apply_cloud）。"""
        self._write_state(updated_at)

    def upload_local(self, payload: str) -> bool:
        """同步上传（云端首次引导/本机较新覆盖）：成功返回 True 并记录锚点。"""
        client = self._get_client()
        if client is None or self.key is None:
            return False
        wrapped, updated_at = self._wrap(payload)
        try:
            client.set(self.key, wrapped)
            self._write_state(updated_at)
            from faos_app.log import log

            log(f"FAOS_CLOUD_PUSHED {self.key}（同步，锚点 {updated_at}）")
            return True
        except Exception as e:
            from faos_app.log import log

            log(f"FAOS_CLOUD_PUSH_FAIL {e}")
            return False

    def push_async(self, payload: str) -> None:
        """落盘双写入口（StrategyStore.save_hook）：后台线程异步 SET，
        绝不阻塞交易链路；失败重试一次后丢弃。"""
        if not self.enabled or self.key is None:
            return
        self._ensure_worker()
        try:
            self._queue.put_nowait(payload)
        except queue.Full:
            from faos_app.log import log

            log("FAOS_CLOUD_QUEUE_FULL 丢弃一次云端同步（写入过快）")

    def _ensure_worker(self) -> None:
        if self._worker_started:
            return
        with self._worker_lock:
            if self._worker_started:
                return
            self._worker_started = True
            t = threading.Thread(target=self._worker, name="faos-cloud-sync", daemon=True)
            t.start()

    def _worker(self) -> None:
        from faos_app.log import log

        while True:
            payload = self._queue.get()
            for attempt in (1, 2):  # 失败重试一次
                if self._worker_set(payload):
                    break
                log(f"FAOS_CLOUD_PUSH_FAIL 第 {attempt} 次尝试失败（稍后重试或丢弃）")

    def _worker_set(self, payload: str) -> bool:
        client = self._get_client()
        if client is None or self.key is None:
            return True  # 未配置/不可达：放弃（不空转），本地交易不受影响
        wrapped, updated_at = self._wrap(payload)
        try:
            client.set(self.key, wrapped)
            self._write_state(updated_at)  # 锚点=本机最新上传（别机更新检测基准）
            return True
        except Exception as e:
            from faos_app.log import log

            log(f"FAOS_CLOUD_PUSH_ERROR {e}")
            return False


def _parse_iso(value):
    """ISO 时间戳解析；失败返回 None。"""
    from datetime import datetime

    try:
        return datetime.fromisoformat(str(value))
    except Exception:
        return None


def decide_sync(cloud: Optional[dict], last_seen: Optional[str],
                local_count: int) -> str:
    """云端/本地覆盖方向决策（2026-11-11 定稿：**锚点判定**，摆脱两机时钟差
    与 mtime 精度依赖——2026-11-10 日志实证秒级时间戳恒输给亚秒 mtime，跨机
    接管失效互相覆盖「订阅不一样」）。

    依据「云端是否被其他机器更新过」（last_seen=本机上次与云端同步时的锚点）：
    - 云端无数据/损坏 → push_local（本机有则上传作基线；本地空写空基线）
    - 本机空且云端有内容 → apply_cloud（空本地接收云端，无论时间）
    - 本机从未与云端同步过（last_seen=None，新机首次接入）→ 云端有内容即
      apply_cloud（换机接管）
    - last_seen == 云端 updated_at → 云端自上次同步后无人动过 → 本机改动
      为新 → push_local（上传覆盖云端）
    - last_seen != 云端 updated_at → 云端被其他机器更新过 → apply_cloud
      （云端覆盖本地）
    （两台机同时在线会被 CTP 单会话互踢，正常不会并发写。）
    """
    if cloud is None:
        return "push_local"
    cloud_count = len(cloud.get("strategies") or [])
    cloud_at = str(cloud.get("updated_at") or "")
    if cloud_count > 0 and local_count <= 0:
        return "apply_cloud"  # 本地空：云端有内容就接收
    if local_count <= 0:
        return "push_local"  # 双方皆空：写空基线
    if last_seen is None:
        return "apply_cloud" if cloud_count > 0 else "push_local"
    if cloud_at and cloud_at == last_seen:
        return "push_local"  # 云端没被别机动过：本机改动上传
    if not cloud_at:
        return "push_local"  # 旧格式（无时间戳）：无法判定来源，保守保本地
    return "apply_cloud"  # 云端被别机更新过：云端覆盖本地
