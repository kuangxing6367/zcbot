"""入站可靠性守卫：断线重连重放去重 + 消息流限流。

为什么放在这里（而不是在 ops / 运维层）：
成熟 IM 框架（OneBot / Koishi / dsh / 各类生产级 bot）的一致结论——
生产环境机器人先挂的往往是「限流没做」和「重连重放重复回复」，
不是命令逻辑。这些是「基础设施先建」的核心能力，不是可延后的运维项。

- 去重（dedup）：WebSocket 断线重连、客户端升级重推，同一 message_id 会被重复
  推送。在事件入队前用 (bot, message_id) 滑动窗口拦掉重放，避免对同一条消息
  回复两次 / 重复触发业务。notice / meta / request 类事件本身幂等，不做去重。
- 多源去重（multisource_dedup，默认关）：一份适配器配多实例 / 多个 bot 收到同一条
  真实消息时，是否按「内容 + 发送者 + 群」合并。与上面的重放去重正交；默认关，
  因为内容相同的两条消息完全可能是两次独立真实发送，误判会静默丢真实消息。
- 限流（rate_limit）：per-user / per-group / global 三级滑动窗口，挡住刷屏与
  DoS。可配置 skip（静默丢弃）或 notify（每窗口至多回复一条限流提示）。

设计约束：
- 纯内存、零依赖、线程安全（适配器线程与 worker 协程都会调用）。
- 入队前执行：被拦掉的事件不占用分层缓冲槽。
- 失败安全：守卫自身异常绝不能让事件丢失——外层 try 包住，异常时放行。
- 配置缺省安全：重放去重默认开（dedup_window=300，纯收益）；多源去重默认关
  （会按内容猜重，有误伤）；限流默认关（阈值带业务属性，由部署方按场景开启）。
"""
import hashlib
import threading
import time
from collections import deque


class InboundGuard:
    """入站事件去重 + 限流。无状态配置，状态全在内存。"""
    # 【踩坑保佑】v1.20.1 入站去重与限流
    # 坑：判定分属两个with lock块，限流污染去重表  →  InboundGuard
    #                    _ooOoo_
    #                   o8888888o
    #                   88" . "88
    #                   (| -_- |)
    #                    O\ = /O
    #                ____/`---'\____
    #              .   ' \\| |// `.
    #               / \\||| : |||// \
    #             / _||||| -:- |||||- \
    #               | | \\\ - /// | |
    #             | \_| ''\---/'' | |
    #              \ .-\__ `-` ___/-. /
    #           ___`. .' /--.--\ `. . __
    #        ."" '< `.___\_<|>_/___.' >'"".
    #       | | : `- \`.;`\ _ /`;.`/ - ` : | |
    #         \ \ `-. \_ __\ /__ _/ .-` / /
    # ======`-.____`-.___\_____/___.-`____.-'======
    #                    `=---='
    #
    # .............................................
    #          佛祖保佑             永无BUG


    # 内存占用硬上限：超过则清掉已过期条目；仍超限再清最旧的，防失控。
    _SEEN_CAP = 20000
    _HITS_CAP = 5000
    # 限流提示去重表与 _hits 同量级：每出现一个新桶就留一个条目，
    # 没有上限会让常驻进程内存随用户基数单调增长。
    _NOTIFIED_CAP = 5000

    def __init__(self, config: dict = None):
        cfg = config or {}
        dedup = cfg.get('dedup_window', 300)
        self.dedup_window = int(dedup) if dedup else 0

        # 多源去重：与上面的「同 bot 重放去重」正交、默认关。
        # 场景：一份适配器配多实例 / 多个 bot 收到同一条真实消息时，是否合并成一条。
        # 默认逐个处理（关），因为内容相同的两条消息完全可能是两个用户各自真实发出的，
        # 误判会静默丢弃真实消息。开启前务必读 docs/进阶/可靠性与限流.md 的风险说明。
        ms = cfg.get('multisource_dedup') or {}
        if not isinstance(ms, dict):
            ms = {}
        self.ms_enabled = bool(ms.get('enabled', False))
        msw = ms.get('window', 5)
        self.ms_window = max(0, int(msw)) if msw is not None else 5
        self.ms_include_sender = bool(ms.get('include_sender', True))

        rl = cfg.get('rate_limit') or {}
        self.rl_enabled = bool(rl.get('enabled', False))
        self.rl_window = int(rl.get('window', 60)) or 60
        self.rl_global = int(rl.get('global_per_min', 0) or 0)
        self.rl_group = int(rl.get('group_per_min', 0) or 0)
        self.rl_user = int(rl.get('user_per_min', 0) or 0)
        self.rl_action = rl.get('action', 'skip')
        self.rl_notify = rl.get('notify_text', '消息过于频繁，请稍后再试。')

        self._lock = threading.Lock()
        self._seen = {}          # (bot, message_id) -> expire_at（去重，独立表）
        # 限流计数：group/user 桶带 bot 隔离，global 桶跨端共享（整机上限）。
        # 与 _seen 是两份完全独立的状态，互不读写、各自有容量上限与清理逻辑。
        self._hits = {}          # ('global',) 或 (bot, kind, ident) -> deque(timestamps)
        self._notified = {}      # ('notify',) + bucket -> expire_at
        self._ms_seen = {}       # 多源去重：内容指纹 -> expire_at（跨 bot，独立表）

    # ── 主入口 ───────────────────────────────────────────────
    def check(self, event: dict, bot_name: str = 'default'):
        """返回 (allowed, reason, should_notify)。

        allowed:      False 表示事件应在入队前被丢弃。
        reason:       'dedup' / 'rate_limit:<scope>' / ''。
        should_notify: 仅限流且 action=notify 时，提示本窗口内尚未发过才为 True。
        """
        now = time.time()
        # 接入端优先取事件自带（归一化后必存在），参数仅作兜底
        bn = event.get('bot_name') or bot_name

        # 去重检查、限流判定、去重登记必须在同一把锁内完成：
        # - 两段判定原本分属两个 with 块，中间会释放锁；合并后整条判定对并发原子。
        # - 只有「最终放行」的事件才写 _seen。被限流丢弃的消息并未被处理，
        #   若提前占用 (bot, message_id) 槽位，其重放会在 dedup_window 内被
        #   误判成 dedup 静默吞掉（限流污染去重表的真实成因不是共用表，而是时序）。
        with self._lock:
            # 1) 去重：只对消息类事件、且 message_id 真实存在
            dedup_key = None
            if self.dedup_window > 0:
                mid = event.get('message_id')
                post = event.get('post_type')
                if mid and post == 'message':
                    dedup_key = (bn, str(mid))
                    exp = self._seen.get(dedup_key)
                    if exp is not None and exp > now:
                        return (False, 'dedup', False)

            # 2) 限流：三级滑动窗口。bucket 按接入端隔离（global 除外，见下），
            #    与去重键 (bot, message_id) 及出站闸门 (bot, kind, ident) 对齐，
            #    避免一个接入端刷屏耗尽另一个接入端在同一群/用户上的配额。
            #    global 是「整机/全接入端合计」上限，刻意保持跨端共享。
            if self.rl_enabled:
                uid = event.get('user_id')
                gid = event.get('group_id')
                scopes = []
                if self.rl_global > 0:
                    scopes.append((('global',), 'global', self.rl_global))
                if self.rl_group > 0 and gid:
                    scopes.append(((bn, 'group', str(gid)), 'group', self.rl_group))
                if self.rl_user > 0 and uid:
                    scopes.append(((bn, 'user', str(uid)), 'user', self.rl_user))
                if scopes:
                    win_start = now - self.rl_window
                    for key, kind, limit in scopes:
                        dq = self._hits.setdefault(key, deque())
                        while dq and dq[0] <= win_start:
                            dq.popleft()
                        if len(dq) >= limit:
                            notify = False
                            if self.rl_action == 'notify':
                                nkey = ('notify',) + key
                                nexp = self._notified.get(nkey, 0)
                                if nexp <= now:
                                    self._notified[nkey] = now + min(self.rl_window, 60)
                                    if len(self._notified) > self._NOTIFIED_CAP:
                                        self._sweep_notified(now)
                                    notify = True
                            return (False, 'rate_limit:%s' % kind, notify)
                        dq.append(now)
                    if len(self._hits) > self._HITS_CAP:
                        self._sweep_hits(now)

            # 3) 全部判定通过才登记去重，并做容量惰性淘汰
            if dedup_key is not None:
                self._seen[dedup_key] = now + self.dedup_window
                if len(self._seen) > self._SEEN_CAP:
                    self._sweep_seen(now)

        return (True, '', False)

    # ── 多源去重（可选、默认关、跨 bot）────────────────────────
    def multisource_fingerprint(self, event: dict):
        """构造跨实例/跨 bot 的内容指纹；无法可靠构造时返回 None（放行）。

        只用消息内容 + 可选 sender/group，**刻意不含 bot_name / message_id**：
        多源场景正是同一条消息被不同配置/不同 bot 各收到一次，message_id 往往不同。

        内容先归一化再取 16 字节 blake2b：既能稳定比较，又避免一条超长消息把
        内存去重表按字符串整体撑大。缺 sender 且要求包含 sender 时返回 None——
        宁可漏去重，也不把「身份不明的两条消息」误判成同一条。
        """
        if event.get('post_type') != 'message':
            return None
        text = event.get('raw_message')
        if text is None:
            text = event.get('message')
        if text is None:
            return None
        text = str(text).strip()
        if not text:
            return None
        parts = [text]
        if self.ms_include_sender:
            uid = event.get('user_id')
            sender = event.get('sender')
            if uid is None and isinstance(sender, dict):
                uid = sender.get('user_id')
            if not uid:
                return None
            parts.append('u:' + str(uid))
        gid = event.get('group_id')
        parts.append('g:' + str(gid) if gid else 'direct')
        payload = '\x1f'.join(parts).encode('utf-8', 'replace')
        return hashlib.blake2b(payload, digest_size=16).digest()

    def check_multisource(self, event: dict):
        """多源去重检查：返回 True=放行，False=重复丢弃。

        默认关（ms_enabled=False）时恒放行。失败安全：任何异常都放行。
        """
        if not self.ms_enabled or self.ms_window <= 0:
            return True
        try:
            fp = self.multisource_fingerprint(event)
            if fp is None:
                return True
            now = time.time()
            with self._lock:
                exp = self._ms_seen.get(fp)
                if exp is not None and exp > now:
                    return False
                self._ms_seen[fp] = now + self.ms_window
                if len(self._ms_seen) > self._SEEN_CAP:
                    expired = [k for k, v in self._ms_seen.items() if v <= now]
                    for k in expired:
                        self._ms_seen.pop(k, None)
                    while len(self._ms_seen) > self._SEEN_CAP:
                        self._ms_seen.pop(next(iter(self._ms_seen)), None)
            return True
        except Exception:
            return True

    # ── 周期清理（可选，由框架在空闲时调用；不调用也靠惰性淘汰兜底）──
    def sweep(self):
        now = time.time()
        with self._lock:
            self._sweep_seen(now)
            self._sweep_hits(now)
            self._sweep_notified(now)
            for _k in [k for k, v in self._ms_seen.items() if v <= now]:
                self._ms_seen.pop(_k, None)

    def _sweep_notified(self, now):
        """提示去重表：先删逻辑过期的，仍超限再按插入序清最旧的。"""
        expired = [k for k, v in self._notified.items() if v <= now]
        for k in expired:
            self._notified.pop(k, None)
        while len(self._notified) > self._NOTIFIED_CAP:
            self._notified.pop(next(iter(self._notified)), None)

    def _sweep_seen(self, now):
        expired = [k for k, v in self._seen.items() if v <= now]
        for k in expired:
            self._seen.pop(k, None)
        # 仍超限：清掉最早插入的（dict 3.7+ 保持插入序；注意 dict.popitem 不接受
        # 参数，只有 OrderedDict 才有 last=False，这里必须显式取首个键）
        while len(self._seen) > self._SEEN_CAP:
            self._seen.pop(next(iter(self._seen)), None)

    def _sweep_hits(self, now):
        win_start = now - self.rl_window
        for key in list(self._hits.keys()):
            dq = self._hits[key]
            while dq and dq[0] <= win_start:
                dq.popleft()
            if not dq:
                self._hits.pop(key, None)
        while len(self._hits) > self._HITS_CAP:
            self._hits.pop(next(iter(self._hits)), None)
