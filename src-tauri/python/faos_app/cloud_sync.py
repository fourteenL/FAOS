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
    def __init__(self, host: str, port: int = 6379, password: str = "", db: int = 0):
        # 分离字段（不用 URL：密码含 #/% 等字符会被 URL 解析截断，2026-10-27 实证）
        self._host = (host or "").strip()
        self._port = int(port or 6379)
        self._password = password or ""
        self._db = int(db or 0)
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
        """拉取该账号的云端策略数据。返回 dict（strategies 数组 payload）；
        键不存在 → None（首次使用）；未配置/不可达/数据损坏 → None 且记日志。"""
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
        if not isinstance(data, list):
            from faos_app.log import log

            log(f"FAOS_CLOUD_CORRUPT 云端数据顶层非数组，忽略（保持本地）")
            return None
        from faos_app.log import log

        log(f"FAOS_CLOUD_PULL {self.key} {len(data)} 条")
        return data

    # -- 写入 ----------------------------------------------------------------

    def upload_local(self, payload: str) -> bool:
        """同步上传（云端首次引导/覆盖回写）：成功返回 True。"""
        client = self._get_client()
        if client is None or self.key is None:
            return False
        try:
            client.set(self.key, payload)
            from faos_app.log import log

            log(f"FAOS_CLOUD_PUSHED {self.key}（同步）")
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
        try:
            client.set(self.key, payload)
            return True
        except Exception as e:
            from faos_app.log import log

            log(f"FAOS_CLOUD_PUSH_ERROR {e}")
            return False
