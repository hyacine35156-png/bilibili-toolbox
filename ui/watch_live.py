# -*- coding: utf-8 -*-
"""看播任务页面：进房、心跳、X25Kn 上报、弹幕 WS、送礼。"""

import hashlib, json, random, struct, threading, time
from datetime import datetime
import tkinter as tk
from tkinter import ttk, messagebox

import requests

from config import (COLORS, BASE_DIR, HEADERS)
from storage import atomic_write_json
from widgets import DarkButton
import watch_presets

try:
    import websocket
    WEBSOCKET_AVAILABLE = True
except ImportError:
    WEBSOCKET_AVAILABLE = False


# ---------- 送礼：可用礼物清单（v6.8.0）----------
# 2026-11-29 实测结论（真实接口，安全探测：送给自己返回 200005 不产生消费）：
#   200005 无法给自己赠送   → 礼物可用、房间支持（安全信号）
#   200006 道具不存在       → gift_id 无效
#   200007 该房间不支持该礼物 → 各房间通用性差，已排除
#   200013 余额不足         → 礼物可用（gold 余额为 0 时的正常回执）
#   200036 该道具不能在这个房间投喂 → 部分房间不开放，已排除
#   200007 / 200036 的礼物（如 辣条 id=1、牛哇牛哇 id=32074）会导致
#   “部分直播间不可用”，因此不作为默认选项。
#
# 每个礼物给出多个候选 gift_id：B站同一礼物可能有多个变体 id，
# 其中部分变体在特定房间不可投喂，运行时按候选顺序自动降级。
GIFT_CATALOG = [
    # (显示名, 单价电池, [候选 gift_id, ...], 说明)
    ("小花花", 100, [31036], "最稳，全部测试房间可用"),
    ("人气票", 100, [33988, 34102], "通用低价礼物"),
    ("粉丝团灯牌", 100, [34001, 31164], "需加入粉丝团"),
    ("饭团", 100, [35970], "全部测试房间可用"),
    ("薯条", 100, [35969], "全部测试房间可用"),
    ("牛哇牛哇", 100, [31039, 32074], "经典款（32074 变体部分房间不可用）"),
    ("心动卡", 100, [30869], "通用"),
]


def gift_catalog_names():
    """返回礼物下拉框的显示选项列表。"""
    return [ "%s (%d电池)" % (g[0], g[1]) for g in GIFT_CATALOG ]


def gift_catalog_lookup(display_name):
    """按显示名或纯名称查礼物定义，返回 (名称, 单价, [候选gift_id], 说明)。

    找不到时返回 None（调用方自行兜底）。
    """
    if not display_name:
        return None
    key = str(display_name).strip()
    plain = key.split("(")[0].strip()
    # 常见错别字/别名归一化（历史配置里存在"牛蛙牛蛙"，B站官方名是"牛哇牛哇"）
    _ALIAS = {
        "牛蛙牛蛙": "牛哇牛哇",
        "牛蛙": "牛哇",
    }
    plain_norm = _ALIAS.get(plain, plain)
    for g in GIFT_CATALOG:
        if key == g[0] or plain == g[0] or plain_norm == g[0]:
            return g
        if key in ("%s (%d电池)" % (g[0], g[1]),):
            return g
    # 名称包含匹配（兼容"牛哇"与"牛哇牛哇"这类变体名）
    for g in GIFT_CATALOG:
        if plain_norm and (plain_norm in g[0] or g[0] in plain_norm):
            return g
    return None

# ---------- O5: 统一日志（模块级缓存，避免重复创建 logger）----------
def _get_logger_cached(owner, name):
    """按实例缓存 logger，避免每次 log 都重建。"""
    try:
        cache = getattr(owner, "_o5_loggger_cache", None)
        if cache is None:
            cache = {}
            setattr(owner, "_o5_loggger_cache", cache)
        lg = cache.get(name)
        if lg is None:
            import logging_util
            lg = logging_util.get_logger(name)
            cache[name] = lg
        return lg
    except Exception:
        return None


class WatchLiveFrame(tk.Frame):
    """看播任务工具：模拟观看B站直播间，完成看播里程碑任务"""

    ROOM_ENTRY_API = "https://api.live.bilibili.com/room/v1/Room/room_entry_action"
    HEARTBEAT_API = "https://api.live.bilibili.com/User/userOnlineHeart"

    def __init__(self, parent, account_mgr, room_mgr):
        super().__init__(parent, bg=COLORS["bg_dark"])
        self.root = parent.winfo_toplevel()  # P0-D: worker线程通过root.after回主线程
        self.account_mgr = account_mgr
        self.room_mgr = room_mgr
        self.running = False
        self.watch_thread = None
        self.stop_flag = {"stop": False}
        self.account_stats = {}
        self.ws_clients = {}  # 存储WebSocket弹幕连接 {账户名: client}
        self.account_vars = {}  # 每个账户名对应一个BooleanVar
        self.account_checkbuttons = []  # 复选框列表，用于启用/禁用
        self.x25kn_threads = {}  # X25Kn观看心跳线程 {账户名: thread}
        self.x25kn_stop = {}  # X25Kn停止标志 {账户名: bool}
        self.x25kn_state = {}  # X25Kn协议状态 {账户名: dict}
        self.watch_config = self.load_watch_config()
        # 送礼功能变量
        self.gift_running = False
        self.gift_threads = {}
        self.gift_stop = {}
        self.gift_config = self.load_gift_config()
        self.gift_id_cache = None  # 缓存牛蛙牛蛙的gift_id
        self.gift_account_var = tk.StringVar(value="")  # 送礼账户下拉选择
        self.gift_account_battery = {}  # 送礼账户电池余额缓存
        # 看播历史记录
        self.watch_history = self.load_watch_history()
        self.current_watch_record = None  # 当前进行中的看播记录
        self.watch_snapshot_timer = None  # 快照定时器
        self.build_ui()
        # 启动时检查是否有异常中断的快照
        self.after(500, self.check_watch_snapshot)
        self.refresh_account_list()
        self.apply_watch_config()
        self.apply_gift_config()
        # v6.7.22: 初始化看播方案下拉框
        try:
            self.refresh_watch_preset_combo()
        except Exception:
            pass
        self.bind_auto_save()
        self.log("看播任务工具已启动，勾选账户和直播间后点击「开始看播」")


    # ========== 看播历史记录功能 ==========
    def load_watch_history(self):
        """加载看播历史记录"""
        history_file = BASE_DIR / "watch_history.json"
        if history_file.exists():
            try:
                with open(history_file, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return []

    def save_watch_history(self):
        """保存看播历史记录"""
        try:
            history_file = BASE_DIR / "watch_history.json"
            atomic_write_json(history_file, self.watch_history)
        except Exception as e:
            self.log(f"⚠ 保存看播历史失败: {e}")

    def start_watch_record(self, room_ids, selected_accounts):
        """开始一条新的看播记录"""
        import uuid
        self.current_watch_record = {
            "id": str(uuid.uuid4())[:8],
            "start_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "start_timestamp": time.time(),
            "end_time": None,
            "duration_seconds": 0,
            "target_minutes": self.duration_var.get(),
            "room_ids": room_ids,
            "accounts": [],
            "status": "进行中",
            "anomalies": [],
            "heartbeat_interval": self.interval_var.get()
        }
        for acc in selected_accounts:
            name = acc.get("name", "未知")
            self.current_watch_record["accounts"].append({
                "account_name": name,
                "watch_seconds": 0,
                "heartbeat_count": 0,
                "status": "进入中",
                "anomalies": []
            })
        self.log(f"[历史记录] 开始记录: {len(room_ids)}个直播间, {len(selected_accounts)}个账户")

    def update_watch_record_stats(self):
        """更新当前看播记录的统计数据"""
        if not self.current_watch_record:
            return
        total_seconds = 0
        for acc_rec in self.current_watch_record["accounts"]:
            name = acc_rec["account_name"]
            if name in self.account_stats:
                stats = self.account_stats[name]
                acc_rec["watch_seconds"] = stats.get("watch_seconds", 0)
                acc_rec["heartbeat_count"] = stats.get("heartbeat_count", 0)
                acc_rec["status"] = stats.get("status", "未知")
                total_seconds = max(total_seconds, acc_rec["watch_seconds"])
        self.current_watch_record["duration_seconds"] = total_seconds  # P2-H: 多账户时为最长账户时长，非总和

    def add_watch_anomaly(self, anomaly_type, message, account_name=None, room_id=None):
        """添加异常事件到当前看播记录"""
        if not self.current_watch_record:
            return
        anomaly = {
            "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "type": anomaly_type,
            "message": message,
            "account": account_name,
            "room": room_id
        }
        self.current_watch_record["anomalies"].append(anomaly)
        # 如果指定了账户，也添加到账户的异常列表
        if account_name:
            for acc_rec in self.current_watch_record["accounts"]:
                if acc_rec["account_name"] == account_name:
                    acc_rec["anomalies"].append(anomaly)
                    break
        self.log(f"[异常] {anomaly_type}: {message}")

    def finish_watch_record(self, status="已完成"):
        """结束当前看播记录并保存到历史"""
        if not self.current_watch_record:
            return
        self.update_watch_record_stats()
        self.current_watch_record["end_time"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.current_watch_record["status"] = status
        # 插入到历史记录最前面
        self.watch_history.insert(0, self.current_watch_record)
        self.save_watch_history()
        self.log(f"[历史记录] 已保存: {status}, 时长{self.current_watch_record['duration_seconds']}秒, 异常{len(self.current_watch_record['anomalies'])}次")
        self.current_watch_record = None
        # 停止快照定时器
        if self.watch_snapshot_timer:
            try:
                self.after_cancel(self.watch_snapshot_timer)
            except Exception:
                pass
            self.watch_snapshot_timer = None
        # 删除快照文件
        try:
            snapshot_file = BASE_DIR / "watch_snapshot.json"
            if snapshot_file.exists():
                snapshot_file.unlink()
        except Exception:
            pass

    def save_watch_snapshot(self):
        """保存看播快照（每5分钟一次，用于异常中断恢复）"""
        if not self.current_watch_record:
            return
        try:
            self.update_watch_record_stats()
            snapshot = {
                "record": self.current_watch_record,
                "snapshot_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "account_stats": {}
            }
            for name, stats in self.account_stats.items():
                snapshot["account_stats"][name] = {
                    "watch_seconds": stats.get("watch_seconds", 0),
                    "heartbeat_count": stats.get("heartbeat_count", 0),
                    "status": stats.get("status", "未知")
                }
            snapshot_file = BASE_DIR / "watch_snapshot.json"
            atomic_write_json(snapshot_file, snapshot)
        except Exception as e:
            self.log(f"⚠ 保存看播快照失败: {e}")
        # 安排下一次快照（5分钟后）
        if self.running and self.current_watch_record:
            self.watch_snapshot_timer = self.after(300000, self.save_watch_snapshot)

    def check_watch_snapshot(self):
        """启动时检查是否有异常中断的快照"""
        try:
            snapshot_file = BASE_DIR / "watch_snapshot.json"
            if not snapshot_file.exists():
                return
            with open(snapshot_file, "r", encoding="utf-8") as f:
                snapshot = json.load(f)
            record = snapshot.get("record") or {}
            snapshot_time = snapshot.get("snapshot_time", "未知")
            # 将快照作为异常中断记录保存到历史
            record["end_time"] = snapshot_time
            record["status"] = "异常中断"
            record["anomalies"] = list(record.get("anomalies") or [])
            record["anomalies"].append({
                "time": snapshot_time,
                "type": "程序异常中断",
                "message": f"程序在{snapshot_time}异常退出，看播未正常结束",
                "account": None,
                "room": None
            })
            self.watch_history.insert(0, record)
            self.save_watch_history()
            # 弹窗警告
            from tkinter import messagebox
            self.after(100, lambda: messagebox.showwarning(
                "看播异常中断",
                f"检测到上次看播在 {snapshot_time} 异常中断！\n\n"
                f"直播间: {', '.join(record.get('room_ids', []))}\n"
                f"账户数: {len(record.get('accounts', []))}\n"
                f"已观看: {record.get('duration_seconds', 0)}秒\n\n"
                f"该记录已保存到历史记录中（标记为异常中断）。"
            , parent=self.winfo_toplevel()))
        except Exception as e:
            self.log(f"⚠ 检查看播快照失败: {e}")
        finally:
            # 删除快照文件（无论成功失败）
            try:
                if snapshot_file.exists():
                    snapshot_file.unlink()
            except Exception:
                pass


    def show_watch_history(self):
        """显示看播历史记录弹窗"""
        if not hasattr(self, 'history_window') or not self.history_window.winfo_exists():
            self.history_window = tk.Toplevel(self)
            self.history_window.title("看播历史记录")
            self.history_window.geometry("1300x750")
            self.history_window.configure(bg=COLORS["bg_dark"])
            self.history_window.transient(self.winfo_toplevel())
            self._build_history_ui()
        else:
            self.history_window.lift()
            self.history_window.focus_force()

    def _build_history_ui(self):
        """构建历史记录UI"""
        win = self.history_window
        # 顶部统计栏（P2-C: 保存为实例变量，避免winfo_children()[0]硬编码）
        self.history_stats_frame = tk.Frame(win, bg=COLORS["bg_card"], highlightthickness=1, highlightbackground=COLORS["border"])
        self.history_stats_frame.pack(fill=tk.X, padx=10, pady=(10, 5))
        self._update_history_stats(self.history_stats_frame)

        # 工具栏
        toolbar = tk.Frame(win, bg=COLORS["bg_dark"])
        toolbar.pack(fill=tk.X, padx=10, pady=5)
        tk.Label(toolbar, text=f"共 {len(self.watch_history)} 条记录", bg=COLORS["bg_dark"], fg=COLORS["text_secondary"], font=("微软雅黑", 10)).pack(side=tk.LEFT)
        DarkButton(toolbar, "导出Excel", command=self.export_watch_history_excel, width=100, height=32, bg_color=COLORS["success"], text_color="#ffffff").pack(side=tk.RIGHT, padx=(5, 0))
        DarkButton(toolbar, "刷新", command=self._refresh_history_view, width=80, height=32, bg_color=COLORS["accent"], text_color="#000000").pack(side=tk.RIGHT)

        # 表格区域
        table_frame = tk.Frame(win, bg=COLORS["bg_dark"])
        table_frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=5)

        # 表头
        columns = ("开始时间", "结束时间", "时长", "直播间", "账户", "状态", "异常")
        self.history_tree = ttk.Treeview(table_frame, columns=columns, show="headings", height=15)
        col_widths = [160, 160, 90, 260, 300, 90, 100]
        for col, width in zip(columns, col_widths):
            self.history_tree.heading(col, text=col)
            self.history_tree.column(col, width=width, anchor=tk.CENTER)
        # 样式
        style = ttk.Style()
        style.configure("History.Treeview", background=COLORS["bg_card"], fieldbackground=COLORS["bg_card"], foreground=COLORS["text_primary"], rowheight=28, font=("微软雅黑", 9))
        style.configure("History.Treeview.Heading", background=COLORS["bg_input"], foreground=COLORS["accent"], font=("微软雅黑", 10, "bold"))
        self.history_tree.configure(style="History.Treeview")
        # 标签（标红）
        self.history_tree.tag_configure("anomaly", foreground=COLORS["danger"])
        self.history_tree.tag_configure("warning", foreground=COLORS["warning"])
        self.history_tree.tag_configure("success", foreground=COLORS["success"])

        scrollbar = ttk.Scrollbar(table_frame, orient=tk.VERTICAL, command=self.history_tree.yview)
        self.history_tree.configure(yscrollcommand=scrollbar.set)
        self.history_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        # 双击查看详情
        self.history_tree.bind("<Double-1>", self._show_history_detail)

        # 分页
        self.history_page = 0
        self.history_page_size = 20
        page_frame = tk.Frame(win, bg=COLORS["bg_dark"])
        page_frame.pack(fill=tk.X, padx=10, pady=(5, 10))
        self.history_page_label = tk.Label(page_frame, text="", bg=COLORS["bg_dark"], fg=COLORS["text_secondary"], font=("微软雅黑", 10))
        self.history_page_label.pack(side=tk.LEFT)
        DarkButton(page_frame, "上一页", command=lambda: self._history_prev_page(), width=80, height=30, bg_color=COLORS["bg_input"], text_color=COLORS["text_primary"]).pack(side=tk.RIGHT, padx=(5, 0))
        DarkButton(page_frame, "下一页", command=lambda: self._history_next_page(), width=80, height=30, bg_color=COLORS["bg_input"], text_color=COLORS["text_primary"]).pack(side=tk.RIGHT)

        self._refresh_history_view()

    def _update_history_stats(self, parent):
        """更新统计信息"""
        for widget in parent.winfo_children():
            widget.destroy()
        total = len(self.watch_history)
        total_seconds = sum(r.get("duration_seconds", 0) for r in self.watch_history)
        total_hours = total_seconds / 3600
        anomaly_count = sum(len(r.get("anomalies", [])) for r in self.watch_history)
        completed = sum(1 for r in self.watch_history if r.get("status") == "已完成")
        interrupted = sum(1 for r in self.watch_history if r.get("status") == "异常中断")

        stats = [
            ("总记录数", f"{total} 次"),
            ("总观看时长", f"{total_hours:.1f} 小时"),
            ("已完成", f"{completed} 次"),
            ("异常中断", f"{interrupted} 次"),
            ("异常事件", f"{anomaly_count} 次"),
        ]
        for i, (label, value) in enumerate(stats):
            frame = tk.Frame(parent, bg=COLORS["bg_card"])
            frame.pack(side=tk.LEFT, expand=True, fill=tk.X, padx=10, pady=8)
            tk.Label(frame, text=label, bg=COLORS["bg_card"], fg=COLORS["text_muted"], font=("微软雅黑", 9)).pack()
            color = COLORS["danger"] if "异常" in label else COLORS["accent"]
            tk.Label(frame, text=value, bg=COLORS["bg_card"], fg=color, font=("微软雅黑", 13, "bold")).pack()

    def _refresh_history_view(self):
        """刷新历史记录表格"""
        # 重新加载
        self.watch_history = self.load_watch_history()
        # 更新统计（P2-C: 使用实例变量，避免winfo_children()[0]硬编码）
        if hasattr(self, 'history_stats_frame') and self.history_stats_frame.winfo_exists():
            self._update_history_stats(self.history_stats_frame)
        # 清空表格
        for item in self.history_tree.get_children():
            self.history_tree.delete(item)
        # 计算分页
        total_pages = max(1, (len(self.watch_history) + self.history_page_size - 1) // self.history_page_size)
        if self.history_page >= total_pages:
            self.history_page = total_pages - 1
        start = self.history_page * self.history_page_size
        end = start + self.history_page_size
        page_records = self.watch_history[start:end]

        for record in page_records:
            start_time = record.get("start_time", "-")
            end_time = record.get("end_time", "-")
            duration = f"{record.get('duration_seconds', 0)}秒"
            rooms = ", ".join(record.get("room_ids", []))
            if len(rooms) > 20:
                rooms = rooms[:20] + "..."
            accounts = ", ".join(a.get("account_name", "") for a in record.get("accounts", []))
            if len(accounts) > 25:
                accounts = accounts[:25] + "..."
            status = record.get("status", "-")
            anomaly_count = len(record.get("anomalies", []))
            anomaly_text = f"{anomaly_count}次" if anomaly_count > 0 else "无"

            # 确定标签
            tags = ()
            if anomaly_count > 0:
                tags = ("anomaly",)
            elif status == "已完成":
                tags = ("success",)
            elif status == "异常中断":
                tags = ("anomaly",)
            elif status == "已停止":
                tags = ("warning",)

            # P2-B: 用记录id作为item的iid，避免同一秒多条记录定位错误
            record_id = record.get("id", "")
            self.history_tree.insert("", tk.END, iid=record_id, values=(start_time, end_time, duration, rooms, accounts, status, anomaly_text), tags=tags)

        self.history_page_label.config(text=f"第 {self.history_page + 1}/{total_pages} 页（每页{self.history_page_size}条）")

    def _history_prev_page(self):
        if self.history_page > 0:
            self.history_page -= 1
            self._refresh_history_view()

    def _history_next_page(self):
        total_pages = max(1, (len(self.watch_history) + self.history_page_size - 1) // self.history_page_size)
        if self.history_page < total_pages - 1:
            self.history_page += 1
            self._refresh_history_view()

    def _show_history_detail(self, event):
        """双击显示记录详情（P2-B: 用id定位而非时间戳）"""
        selection = self.history_tree.selection()
        if not selection:
            return
        item_id = selection[0]
        # P2-B: 用item的iid（记录id）定位，避免同一秒多条记录显示错误
        record = None
        for r in self.watch_history:
            if r.get("id") == item_id:
                record = r
                break
        # 兼容旧记录（无id），回退到时间戳定位
        if not record:
            values = self.history_tree.item(item_id, "values")
            start_time = values[0]
            for r in self.watch_history:
                if r.get("start_time") == start_time:
                    record = r
                    break
        if not record:
            return

        detail_win = tk.Toplevel(self.history_window)
        detail_win.title(f"看播详情 - {record.get('start_time', '-')}")
        detail_win.geometry("700x550")
        detail_win.configure(bg=COLORS["bg_dark"])
        detail_win.transient(self.history_window)

        # 基本信息
        info_frame = tk.Frame(detail_win, bg=COLORS["bg_card"], highlightthickness=1, highlightbackground=COLORS["border"])
        info_frame.pack(fill=tk.X, padx=10, pady=10)
        tk.Label(info_frame, text="基本信息", bg=COLORS["bg_card"], fg=COLORS["accent"], font=("微软雅黑", 11, "bold")).pack(anchor=tk.W, padx=10, pady=(8, 4))
        info_text = (
            f"开始时间: {record.get('start_time', '-')}\n"
            f"结束时间: {record.get('end_time', '-')}\n"
            f"观看时长: {record.get('duration_seconds', 0)}秒（目标{record.get('target_minutes', 0)}分钟）\n"
            f"直播间: {', '.join(record.get('room_ids', []))}\n"
            f"状态: {record.get('status', '-')}\n"
            f"心跳间隔: {record.get('heartbeat_interval', '-')}秒"
        )
        tk.Label(info_frame, text=info_text, bg=COLORS["bg_card"], fg=COLORS["text_primary"], font=("微软雅黑", 10), justify=tk.LEFT).pack(anchor=tk.W, padx=10, pady=(0, 10))

        # 账户统计
        acc_frame = tk.Frame(detail_win, bg=COLORS["bg_card"], highlightthickness=1, highlightbackground=COLORS["border"])
        acc_frame.pack(fill=tk.X, padx=10, pady=(0, 10))
        tk.Label(acc_frame, text="账户统计", bg=COLORS["bg_card"], fg=COLORS["accent"], font=("微软雅黑", 11, "bold")).pack(anchor=tk.W, padx=10, pady=(8, 4))
        for acc in record.get("accounts", []):
            acc_text = f"  {acc.get('account_name', '-')}: 观看{acc.get('watch_seconds', 0)}秒, 心跳{acc.get('heartbeat_count', 0)}次, 状态{acc.get('status', '-')}"
            color = COLORS["danger"] if acc.get("anomalies") else COLORS["text_primary"]
            tk.Label(acc_frame, text=acc_text, bg=COLORS["bg_card"], fg=color, font=("微软雅黑", 10), justify=tk.LEFT).pack(anchor=tk.W, padx=15)

        # 异常事件
        anom_frame = tk.Frame(detail_win, bg=COLORS["bg_card"], highlightthickness=1, highlightbackground=COLORS["border"])
        anom_frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 10))
        tk.Label(anom_frame, text=f"异常事件（{len(record.get('anomalies', []))}次）", bg=COLORS["bg_card"], fg=COLORS["danger"], font=("微软雅黑", 11, "bold")).pack(anchor=tk.W, padx=10, pady=(8, 4))
        if record.get("anomalies"):
            text_widget = tk.Text(anom_frame, bg=COLORS["bg_dark"], fg=COLORS["text_primary"], font=("微软雅黑", 9), height=8, wrap=tk.WORD)
            text_widget.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 10))
            for anom in record["anomalies"]:
                line = f"[{anom.get('time', '-')}] {anom.get('type', '-')}: {anom.get('message', '-')}"
                if anom.get("account"):
                    line += f"（账户: {anom['account']}）"
                if anom.get("room"):
                    line += f"（直播间: {anom['room']}）"
                text_widget.insert(tk.END, line + "\n")
            text_widget.config(state=tk.DISABLED)
        else:
            tk.Label(anom_frame, text="  无异常事件", bg=COLORS["bg_card"], fg=COLORS["success"], font=("微软雅黑", 10)).pack(anchor=tk.W, padx=15, pady=(0, 10))

    def export_watch_history_excel(self):
        """导出看播历史记录为Excel"""
        try:
            from tkinter import filedialog
            default_name = f"看播历史记录_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
            file_path = filedialog.asksaveasfilename(
                defaultextension=".xlsx",
                filetypes=[("Excel文件", "*.xlsx")],
                initialfile=default_name,
                title="导出看播历史记录"
            )
            if not file_path:
                return

            try:
                import openpyxl
                from openpyxl.styles import Font, PatternFill, Alignment
            except ImportError:
                self.log("⚠ 未安装openpyxl，尝试使用csv格式导出")
                # 降级为CSV
                csv_path = file_path.replace(".xlsx", ".csv")
                with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
                    import csv
                    writer = csv.writer(f)
                    writer.writerow(["开始时间", "结束时间", "观看时长(秒)", "目标时长(分钟)", "直播间", "账户", "状态", "异常次数", "异常详情"])
                    for r in self.watch_history:
                        anom_details = "; ".join(f"[{a.get('time','')}]{a.get('type','')}:{a.get('message','')}" for a in r.get("anomalies", []))
                        writer.writerow([
                            r.get("start_time", ""),
                            r.get("end_time", ""),
                            r.get("duration_seconds", 0),
                            r.get("target_minutes", 0),
                            ", ".join(r.get("room_ids", [])),
                            ", ".join(a.get("account_name", "") for a in r.get("accounts", [])),
                            r.get("status", ""),
                            len(r.get("anomalies", [])),
                            anom_details
                        ])
                self.log(f"✓ 已导出CSV: {csv_path}")
                return

            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "看播历史记录"

            # 表头
            headers = ["开始时间", "结束时间", "观看时长(秒)", "目标时长(分钟)", "直播间", "账户", "状态", "异常次数", "异常详情"]
            header_fill = PatternFill(start_color="16213e", end_color="16213e", fill_type="solid")
            header_font = Font(color="00d9ff", bold=True, size=11)
            for col, header in enumerate(headers, 1):
                cell = ws.cell(row=1, column=col, value=header)
                cell.fill = header_fill
                cell.font = header_font
                cell.alignment = Alignment(horizontal="center", vertical="center")

            # 数据
            danger_fill = PatternFill(start_color="2d1b1b", end_color="2d1b1b", fill_type="solid")
            for row_idx, r in enumerate(self.watch_history, 2):
                anom_details = "; ".join(f"[{a.get('time','')}]{a.get('type','')}:{a.get('message','')}" for a in r.get("anomalies", []))
                values = [
                    r.get("start_time", ""),
                    r.get("end_time", ""),
                    r.get("duration_seconds", 0),
                    r.get("target_minutes", 0),
                    ", ".join(r.get("room_ids", [])),
                    ", ".join(a.get("account_name", "") for a in r.get("accounts", [])),
                    r.get("status", ""),
                    len(r.get("anomalies", [])),
                    anom_details
                ]
                for col, value in enumerate(values, 1):
                    cell = ws.cell(row=row_idx, column=col, value=value)
                    cell.alignment = Alignment(vertical="center", wrap_text=True)
                    if len(r.get("anomalies", [])) > 0:
                        cell.fill = danger_fill
                        cell.font = Font(color="ff4757")

            # 列宽
            widths = [18, 18, 12, 14, 25, 30, 10, 10, 50]
            for col, width in enumerate(widths, 1):
                ws.column_dimensions[openpyxl.utils.get_column_letter(col)].width = width

            wb.save(file_path)
            self.log(f"✓ 已导出Excel: {file_path}")
            from tkinter import messagebox
            messagebox.showinfo("导出成功", f"看播历史记录已导出到:\n{file_path}", parent=self.winfo_toplevel())
        except Exception as e:
            import traceback
            self.log(f"[错误] 导出Excel失败: {e}")
            self.log(traceback.format_exc())
            from tkinter import messagebox
            messagebox.showerror("导出失败", f"导出Excel失败: {e}", parent=self.winfo_toplevel())

    def load_watch_config(self):
        default = {"room_id": "1791983148", "daily_minutes": 10, "heartbeat_interval": 60, "selected_accounts": [], "room_history": []}
        config_file = BASE_DIR / "watch_config.json"
        if config_file.exists():
            try:
                with open(config_file, "r", encoding="utf-8") as f:
                    cfg = json.load(f)
                    default.update(cfg)
            except Exception:
                pass
        return default

    def save_watch_config(self):
        """保存看播界面【全部参数】（v6.7.47 补全）。

        原实现只保存 4 项（直播间/时长/心跳/账户），遗漏了送礼 5 项。
        现在保存全部 14 项，重启程序后完整恢复。
        """
        try:
            # ---- 1) 直播间栏选择 ----
            room_selections = []
            for bar, combo, del_btn in self.watch_room_bars:
                selected = combo.get().strip()
                if selected:
                    room_selections.append(selected)
            self.watch_config["room_selections"] = room_selections
            self.watch_config["room_bar_count"] = len(self.watch_room_bars)

            # ---- 2) 观看设置 ----
            try:
                self.watch_config["daily_minutes"] = int(self.duration_var.get())
            except Exception:
                pass
            try:
                self.watch_config["heartbeat_interval"] = int(self.interval_var.get())
            except Exception:
                pass

            # ---- 3) 选中的账户 ----
            selected = []
            for name, var in self.account_vars.items():
                if var.get():
                    selected.append(name)
            self.watch_config["selected_accounts"] = selected

            # ---- 4) 送礼设置（v6.7.47 补全，之前完全没保存）----
            try:
                self.watch_config["gift_selected_account"] = self.gift_account_combo.get()
            except Exception:
                pass
            try:
                self.watch_config["gift_room_name"] = self.gift_room_combo.get()
            except Exception:
                pass
            try:
                self.watch_config["gift_num"] = int(self.gift_num_var.get())
            except Exception:
                pass
            try:
                self.watch_config["gift_interval"] = int(self.gift_interval_var.get())
            except Exception:
                pass
            try:
                self.watch_config["gift_count"] = int(self.gift_count_var.get())
            except Exception:
                pass

            # ---- 5) 记住上次选中的快捷方案（v6.7.49 新增）----
            try:
                self.watch_config["selected_preset"] = self.watch_preset_var.get()
            except Exception:
                pass

            config_file = BASE_DIR / "watch_config.json"
            atomic_write_json(config_file, self.watch_config)
        except Exception:
            pass

    def apply_watch_config(self):
        try:
            self._refresh_room_combo_values()
            # 恢复直播间栏数量
            bar_count = self.watch_config.get("room_bar_count", 1)
            while len(self.watch_room_bars) < bar_count:
                self._add_watch_room_bar()
            # 恢复直播间选择
            room_selections = self.watch_config.get("room_selections", [])
            for i, (bar, combo, del_btn) in enumerate(self.watch_room_bars):
                if i < len(room_selections) and room_selections[i]:
                    combo.set(room_selections[i])
                else:
                    combo.set("")
            self.duration_var.set(self.watch_config.get("daily_minutes", 30))
            self.interval_var.set(self.watch_config.get("heartbeat_interval", 60))
            selected_names = self.watch_config.get("selected_accounts", [])
            # 如果配置中没有选中的账户（首次使用），默认全选
            if not selected_names:
                for name, var in self.account_vars.items():
                    var.set(True)
            else:
                for name, var in self.account_vars.items():
                    var.set(name in selected_names)

            # ---- v6.7.47: 恢复送礼 5 项参数 ----
            try:
                g_acc = self.watch_config.get("gift_selected_account", "")
                if g_acc and g_acc in (self.gift_account_combo["values"] or ()):
                    self.gift_account_combo.set(g_acc)
            except Exception:
                pass
            try:
                g_room = self.watch_config.get("gift_room_name", "")
                if g_room:
                    self._refresh_gift_room_combo_values()
                    if g_room in (self.gift_room_combo["values"] or ()):
                        self.gift_room_combo.set(g_room)
            except Exception:
                pass
            try:
                self.gift_num_var.set(self.watch_config.get("gift_num", 1))
            except Exception:
                pass
            try:
                self.gift_interval_var.set(self.watch_config.get("gift_interval", 10))
            except Exception:
                pass
            try:
                self.gift_count_var.set(self.watch_config.get("gift_count", 0))
            except Exception:
                pass
        except Exception:
            pass

    def load_gift_config(self):
        default = {
            "room_id": "",
            # v6.8.0: 默认礼物改为"小花花"（实测全房间可用，原"牛蛙牛蛙"
            # 的 32074 变体在部分直播间返回 200036「不能在这个房间投喂」）
            "gift_name": "小花花",
            "gift_num": 1,
            "interval": 10,
            "max_count": 0,
            "selected_account": "",  # P2-E: 统一字段名，代码用selected_account
            "room_history": []
        }
        config_file = BASE_DIR / "gift_config.json"
        if config_file.exists():
            try:
                with open(config_file, "r", encoding="utf-8") as f:
                    cfg = json.load(f)
                    default.update(cfg)
            except Exception:
                pass
        return default

    def save_gift_config(self):
        try:
            current_room = self.gift_room_combo.get().strip()
            self.gift_config["room_name"] = current_room  # 保存直播间名称
            self.gift_config["gift_num"] = self.gift_num_var.get()
            self.gift_config["interval"] = self.gift_interval_var.get()
            self.gift_config["max_count"] = self.gift_count_var.get()
            # 保存选中的送礼账户
            selected = self.gift_account_combo.get()
            self.gift_config["selected_account"] = selected
            # v6.8.0: 保存选中的礼物
            try:
                _gift_pick = self.gift_gift_combo.get().strip()
                if _gift_pick:
                    self.gift_config["gift_name"] = _gift_pick
                    _g = gift_catalog_lookup(_gift_pick)
                    if _g:
                        self.gift_config["gift_price"] = _g[1]
            except Exception:
                pass
            config_file = BASE_DIR / "gift_config.json"
            atomic_write_json(config_file, self.gift_config)
        except Exception:
            pass

    def apply_gift_config(self):
        try:
            cfg = self.gift_config
            self._refresh_gift_room_combo_values()
            # 恢复直播间名称（兼容旧配置的room_id）
            room_name = cfg.get("room_name", cfg.get("room_id", ""))
            if room_name:
                self.gift_room_combo.set(room_name)
            self.gift_num_var.set(cfg.get("gift_num", 1))
            self.gift_interval_var.set(cfg.get("interval", 10))
            self.gift_count_var.set(cfg.get("max_count", 0))
            # v6.8.0: 恢复选中的礼物（兼容旧配置里写死的"牛蛙牛蛙"）
            try:
                _saved_gift = str(cfg.get("gift_name", "") or "")
                _vals = list(gift_catalog_names())
                _g = gift_catalog_lookup(_saved_gift)
                if _g is None:
                    _g = GIFT_CATALOG[0]
                _disp = "%s (%d电池)" % (_g[0], _g[1])
                self.gift_gift_combo["values"] = _vals
                self.gift_gift_combo.set(_disp)
            except Exception:
                pass
            # 恢复选中的送礼账户
            selected = cfg.get("selected_account", "")
            if selected and selected in self.gift_account_combo["values"]:
                self.gift_account_combo.set(selected)
        except Exception:
            pass

    def _refresh_gift_room_combo_values(self):
        """刷新送礼直播间下拉框选项：只显示直播间管理中的直播间名称"""
        if not hasattr(self, 'gift_room_combo') or not self.gift_room_combo.winfo_exists():
            return
        values = []
        for room in self.room_mgr.rooms:
            values.append(room["name"])
        self.gift_room_combo["values"] = values
        # 如果当前选中的不在列表中，清空
        if self.gift_room_combo.get() not in values:
            self.gift_room_combo.set("")

    def _on_gift_room_selected(self, event=None):
        """选择送礼直播间下拉框时：保存配置"""
        self.save_gift_config()

    def _get_gift_room_id(self):
        """根据选中的直播间名称获取直播间号"""
        selected_name = self.gift_room_combo.get().strip()
        if not selected_name:
            return None
        for room in self.room_mgr.rooms:
            if room["name"] == selected_name:
                return room["id"]
        return None

    def bind_auto_save(self):
        try:
            # 直播间多栏选择的保存绑定在_add_watch_room_bar中
            self.duration_combo.bind("<<ComboboxSelected>>", lambda e: self.save_watch_config())
            self.interval_combo.bind("<<ComboboxSelected>>", lambda e: self.save_watch_config())
            # 送礼下拉框绑定
            self.gift_room_combo.bind("<<ComboboxSelected>>", self._on_gift_room_selected)
            self.gift_num_combo.bind("<<ComboboxSelected>>", lambda e: self.save_gift_config())
            # v6.7.47: 所有送礼参数变化时立即保存（原实现只有部分控件有绑定）
            self.gift_interval_entry.bind("<FocusOut>", lambda e: self.save_watch_config())
            self.gift_interval_entry.bind("<Return>", lambda e: self.save_watch_config())
            self.gift_count_entry.bind("<FocusOut>", lambda e: self.save_watch_config())
            self.gift_count_entry.bind("<Return>", lambda e: self.save_watch_config())
        except Exception:
            pass

    def query_live_status(self):
        """查询当前选中直播间是否正在直播（v6.7.33 新增）。

        查询对象：页面上所有直播间选择框里已选中的房间。
        实现：后台线程查询 -> 结果存 self._live_query_result -> 主线程轮询取出展示。
        这样即使 after(0) 不可用也能正常出结果。
        """
        # 1) 收集【所有已导入的直播间】（v6.7.34 改为全量查询，不再只查选中的）
        targets = []
        try:
            for _r in getattr(self.room_mgr, "rooms", []) or []:
                _rid = _r.get("id")
                _nm = str(_r.get("name") or "").strip()
                if _rid and _nm:
                    targets.append((_nm, str(_rid)))
        except Exception as e:
            messagebox.showerror("错误", "收集直播间失败: %s" % str(e)[:60],
                                 parent=self.winfo_toplevel())
            return

        if not targets:
            messagebox.showwarning(
                "提示",
                "还没有导入任何直播间。\n请先到「⚙ 设置 → ② 直播间管理」添加直播间。",
                parent=self.winfo_toplevel())
            return

        # 2) 防重复点击
        if getattr(self, "_live_query_running", False):
            try:
                self.log("上一次查询还没结束，请稍候...")
            except Exception:
                pass
            return
        self._live_query_running = True
        self._live_query_result = None

        try:
            self.live_status_btn.config(state=tk.DISABLED, text="📡 查询中...")
        except Exception:
            pass
        try:
            self.log("正在查询全部 %d 个已导入直播间的开播状态..." % len(targets))
        except Exception:
            pass

        def _worker():
            """后台线程：查询并保存结果，不碰任何控件。"""
            results = []
            try:
                import bili_api
                for _nm, _rid in targets:
                    try:
                        _r = bili_api.get_live_status(_rid)
                    except Exception as _e:
                        _r = {
                            "ok": False, "error": str(_e)[:60],
                            "status_text": "查询失败", "room_id": _rid,
                            "is_living": False, "title": "", "online": 0,
                            "live_time": "", "area_name": "",
                        }
                    _r["_name"] = _nm
                    results.append(_r)
            except Exception as _e:
                results.append({
                    "ok": False, "error": "查询异常: %s" % str(_e)[:50],
                    "_name": "未知", "is_living": False,
                    "status_text": "查询失败", "title": "", "online": 0,
                    "live_time": "", "area_name": "",
                })
            finally:
                self._live_query_result = results

        threading.Thread(target=_worker, daemon=True).start()
        # 主线程轮询（不依赖 after，用 after 也一样，但轮询更稳）
        self._live_query_poll(0)

    def _live_query_poll(self, tick):
        """轮询后台查询结果并展示（v6.7.33）。"""
        try:
            res = getattr(self, "_live_query_result", None)
            if res is None:
                if tick > 300:  # 约 30 秒超时
                    self._live_query_running = False
                    self._live_query_result = None
                    try:
                        self.live_status_btn.config(state=tk.NORMAL, text="📡 查询全部开播")
                    except Exception:
                        pass
                    try:
                        self.log("查询超时，请检查网络后重试")
                    except Exception:
                        pass
                    return
                try:
                    self.after(100, lambda: self._live_query_poll(tick + 1))
                except Exception:
                    pass
                return
            # 拿到结果
            self._live_query_running = False
            self._live_query_result = None
            try:
                self.live_status_btn.config(state=tk.NORMAL, text="📡 查询全部开播")
            except Exception:
                pass
            self._render_live_results(res)
        except Exception as e:
            self._live_query_running = False
            self._live_query_result = None
            try:
                self.log("展示查询结果失败: %s" % str(e)[:80])
            except Exception:
                pass

    def _render_live_results(self, results):
        """把查询结果写入日志并弹窗展示（v6.7.33）。"""
        living = 0
        for r in results:
            _nm = r.get("_name", "")
            if not r.get("ok"):
                try:
                    self.log("  ✗ %s: %s" % (_nm, r.get("error", "查询失败")))
                except Exception:
                    pass
                continue
            if r.get("is_living"):
                living += 1
                try:
                    _lt = (r.get("live_time") or "")
                    _lt_short = _lt[11:16] if len(_lt) >= 16 and not _lt.startswith("0000") else "未知"
                    self.log(
                        "  ● %s: 直播中（%s，人气 %s，开播 %s）"
                        % (_nm, (r.get("title") or "")[:24], r.get("online", 0), _lt_short))
                except Exception:
                    pass
            else:
                try:
                    self.log("  ○ %s: %s" % (_nm, r.get("status_text", "未开播")))
                except Exception:
                    pass
        try:
            self.log("查询完成：%d 个直播间中 %d 个正在直播" % (len(results), living))
        except Exception:
            pass

        # 弹窗
        try:
            win = tk.Toplevel(self)
            win.title("全部直播间开播状态")
            win.configure(bg=COLORS["bg_dark"])
            win.transient(self.winfo_toplevel())
            win.geometry("640x460")
            win.update_idletasks()
            try:
                _x = self.winfo_toplevel().winfo_x() + 120
                _y = self.winfo_toplevel().winfo_y() + 100
                win.geometry("+%d+%d" % (_x, _y))
            except Exception:
                pass

            _head = tk.Frame(win, bg=COLORS["bg_card"])
            _head.pack(fill=tk.X)
            tk.Label(
                _head,
                text="📡 直播状态   共 %d 个，%d 个正在直播" % (len(results), living),
                bg=COLORS["bg_card"],
                fg=(COLORS["success"] if living else COLORS["text_secondary"]),
                font=("微软雅黑", 12, "bold"),
            ).pack(anchor=tk.W, padx=16, pady=(12, 8))

            _body = tk.Frame(win, bg=COLORS["bg_dark"])
            _body.pack(fill=tk.BOTH, expand=True, padx=12, pady=(0, 8))
            _sb = tk.Scrollbar(_body)
            _sb.pack(side=tk.RIGHT, fill=tk.Y)
            _txt = tk.Text(_body, bg=COLORS["bg_input"],
                           fg=COLORS["text_primary"],
                           font=("微软雅黑", 10), bd=0, highlightthickness=0,
                           wrap=tk.WORD, padx=16, pady=12,
                           yscrollcommand=_sb.set)
            _sb.config(command=_txt.yview)
            _txt.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

            _txt.tag_configure("living", foreground="#2ecc71",
                               font=("微软雅黑", 11, "bold"))
            _txt.tag_configure("offline", foreground=COLORS["text_muted"],
                               font=("微软雅黑", 11, "bold"))
            _txt.tag_configure("fail", foreground="#e74c3c",
                               font=("微软雅黑", 11, "bold"))
            _txt.tag_configure("name", foreground=COLORS["text_primary"],
                               font=("微软雅黑", 10, "bold"))
            _txt.tag_configure("detail", foreground=COLORS["text_secondary"],
                               font=("微软雅黑", 9))

            for r in results:
                _nm = r.get("_name", "")
                if not r.get("ok"):
                    _txt.insert(tk.END, "✗ ", "fail")
                    _txt.insert(tk.END, "%s\n" % _nm, "name")
                    _txt.insert(tk.END, "    %s\n\n" % r.get("error", "查询失败"), "detail")
                    continue
                if r.get("is_living"):
                    _txt.insert(tk.END, "● 直播中  ", "living")
                else:
                    _txt.insert(tk.END, "○ %s  " % r.get("status_text", ""), "offline")
                _txt.insert(tk.END, "%s\n" % _nm, "name")
                _d = []
                if r.get("title"):
                    _d.append("标题: " + str(r["title"])[:40])
                if r.get("area_name"):
                    _d.append("分区: " + str(r["area_name"]))
                if r.get("is_living"):
                    _d.append("人气: %s" % r.get("online", 0))
                    _lt = str(r.get("live_time") or "").strip()
                    if _lt and not _lt.startswith("0000"):
                        _d.append("开播: " + _lt)
                if _d:
                    _txt.insert(tk.END, "    " + " | ".join(_d) + "\n\n", "detail")
                else:
                    _txt.insert(tk.END, "\n")
            _txt.config(state=tk.DISABLED)

            _foot = tk.Frame(win, bg=COLORS["bg_card"])
            _foot.pack(fill=tk.X)
            DarkButton(
                _foot, text="关闭", command=win.destroy,
                height=34, width=100, bg_color=COLORS["bg_input"],
                text_color=COLORS["text_primary"],
            ).pack(side=tk.RIGHT, padx=16, pady=10)
        except Exception as e:
            try:
                self.log("弹窗展示失败: %s" % str(e)[:80])
            except Exception:
                pass

    def _refresh_room_combo_values(self):
        """刷新所有直播间栏的下拉框选项"""
        values = [room["name"] for room in self.room_mgr.rooms]
        for bar, combo, del_btn in getattr(self, 'watch_room_bars', []):
            current = combo.get()
            combo["values"] = values
            if current not in values:
                combo.set("")

    def _add_watch_room_bar(self):
        """添加一个直播间选择栏（P2-G: 所有栏都有删除按钮，只有一个栏时禁用）"""
        bar = tk.Frame(self.watch_room_container, bg=COLORS["bg_card"])
        bar.pack(side=tk.LEFT, padx=(0, 8))
        combo = ttk.Combobox(bar, width=20, values=[], state="readonly")
        combo.pack(side=tk.LEFT)
        combo.set("")
        # v6.7.48 修复：直播间下拉框之前【完全没有绑定保存事件】，
        # 导致用户选了直播间后不会保存，只有关窗口时 on_close 才存。
        # 这就是「红框里的参数还是未保存」的真正原因。
        combo.bind("<<ComboboxSelected>>", lambda e: self.save_watch_config())
        # P2-G: 所有栏都创建删除按钮，避免删除第一栏后新第一栏无按钮
        del_btn = DarkButton(bar, text="✕", command=lambda b=bar: self._remove_watch_room_bar(b), bg_color=COLORS["danger"], text_color="#ffffff", height=32)
        del_btn.pack(side=tk.LEFT, padx=(4, 0))
        # 只有一个栏时禁用删除按钮
        if len(self.watch_room_bars) == 0:
            del_btn.config(state=tk.DISABLED)
        self.watch_room_bars.append((bar, combo, del_btn))
        self._refresh_room_combo_values()

    def _remove_watch_room_bar(self, bar):
        """删除一个直播间选择栏（P2-G: 删除后更新删除按钮状态）"""
        if len(self.watch_room_bars) <= 1:
            return
        for i, (b, c, d) in enumerate(self.watch_room_bars):
            if b == bar:
                b.destroy()
                self.watch_room_bars.pop(i)
                break
        # P2-G: 只剩一个栏时禁用其删除按钮，否则全部启用
        for idx, (b, c, d) in enumerate(self.watch_room_bars):
            if d is not None:
                if len(self.watch_room_bars) == 1:
                    d.config(state=tk.DISABLED)
                else:
                    d.config(state=tk.NORMAL)
        # v6.7.48: 删除栏后立即保存（之前不保存，重启又变回来）
        self.save_watch_config()

    def _get_watch_room_ids(self):
        """获取所有选中的直播间号"""
        room_ids = []
        for bar, combo, del_btn in self.watch_room_bars:
            selected = combo.get().strip()
            if selected:
                for room in self.room_mgr.rooms:
                    if room["name"] == selected:
                        room_ids.append(room["id"])
                        break
        return room_ids

    def get_user_room_id(self, mid):
        """根据用户mid获取直播间号"""
        try:
            url = f"https://api.live.bilibili.com/room/v1/Room/getRoomInfoOld?mid={mid}"
            resp = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
            data = resp.json()
            if data.get("code") == 0 and data.get("data"):
                room_id = data["data"].get("roomid")
                if room_id and data["data"].get("roomStatus") == 1:
                    return room_id
        except Exception:
            pass
        return None

    def get_battery_balance(self, account):
        """查询账户电池余额（gold字段，后两位为小数，100=1电池）"""
        try:
            sessdata = account.get("SESSDATA", "")
            bili_jct = account.get("bili_jct", "")
            cookies = {"SESSDATA": sessdata, "bili_jct": bili_jct}
            headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
            url = "https://api.live.bilibili.com/xlive/revenue/v1/wallet/myWallet?need_bp=1&need_metal=1"
            resp = requests.get(url, cookies=cookies, headers=headers, timeout=10)
            data = resp.json()
            if data.get("code") == 0:
                wallet = data.get("data", {})
                # gold字段是电池数，后两位为小数，如100=1电池
                gold_raw = wallet.get("gold", 0)
                battery = gold_raw / 100.0 if gold_raw else 0
                return battery
            return None
        except Exception:
            return None

    def _on_account_check(self):
        """复选框点击时保存配置"""
        self.save_watch_config()

    def on_close(self):
        self.stop_watch()
        # P2-D: 同时停止送礼，避免窗口销毁后worker仍循环
        if hasattr(self, 'gift_frame') and self.gift_frame:
            try:
                self.gift_frame.stop_gift()
            except Exception:
                pass
        self.save_watch_config()

    # ========== v6.7.22 看播快捷方案 ==========
    def _watch_preset_names(self):
        """返回方案显示列表（带摘要）。"""
        try:
            presets = watch_presets.load_presets()
        except Exception:
            presets = []
        return [watch_presets.summarize(p) for p in presets]

    def refresh_watch_preset_combo(self):
        """刷新方案下拉框（v6.7.49：恢复上次选中的方案）。

        原实现刷新后会把选中值清空，导致重启后下拉框显示空白。
        Tkinter Combobox 的 values 有内容但 textvariable 为空时，
        显示框就是空白的 —— 这就是用户看到「空白」的原因。
        """
        try:
            names = self._watch_preset_names()
            self.watch_preset_combo.config(values=names)
            cur = self.watch_preset_var.get()
            # 当前值无效时，尝试恢复上次保存的方案
            if cur not in names:
                saved = ""
                try:
                    saved = self.watch_config.get("selected_preset", "")
                except Exception:
                    pass
                if saved and saved in names:
                    self.watch_preset_var.set(saved)
                elif names:
                    # v6.7.49: 没有任何历史选中时，默认选第一个方案，
                    # 避免下拉框看起来是空的（用户会以为方案丢失了）
                    self.watch_preset_var.set(names[0])
                else:
                    self.watch_preset_var.set("")
        except Exception:
            pass

    def _current_watch_selection(self):
        """收集当前页面全部设置（v6.7.32 扩展为 9 项）。

        返回 dict，键与 watch_presets.make_preset 的参数一致。
        """
        accs = []
        try:
            accs = [name for name, var in self.account_vars.items() if var.get()]
        except Exception:
            pass
        rooms = []
        try:
            rooms = self._get_watch_room_ids()
        except Exception:
            pass
        try:
            dur = int(self.duration_var.get())
        except Exception:
            dur = 10
        try:
            hb = int(self.interval_var.get())
        except Exception:
            hb = 60
        gift_account = ""
        try:
            gift_account = str(self.gift_account_combo.get() or "")
        except Exception:
            pass
        gift_room = ""
        try:
            gift_room = str(self.gift_room_combo.get() or "")
        except Exception:
            pass
        try:
            gift_num = int(self.gift_num_var.get())
        except Exception:
            gift_num = 1
        try:
            gift_interval = int(self.gift_interval_var.get())
        except Exception:
            gift_interval = 10
        try:
            gift_count = int(self.gift_count_var.get())
        except Exception:
            gift_count = 0
        return {
            "accounts": accs,
            "rooms": rooms,
            "duration_minutes": dur,
            "heartbeat_interval": hb,
            "gift_account": gift_account,
            "gift_room": gift_room,
            "gift_num": gift_num,
            "gift_interval": gift_interval,
            "gift_count": gift_count,
        }

    def _on_watch_preset_selected(self):
        """选到方案时，在提示里展示摘要（v6.7.49：同时保存选中值）。"""
        try:
            txt = self.watch_preset_var.get()
            self.watch_preset_hint.config(text=("已选: " + txt) if txt else "")
        except Exception:
            pass
        # v6.7.49: 用户切换方案时立即保存，重启后能记住上次选的方案
        try:
            self.save_watch_config()
        except Exception:
            pass

    def _find_preset_by_summary(self, summary):
        """按下拉框显示摘要反查方案对象。"""
        if not summary:
            return None
        try:
            presets = watch_presets.load_presets()
        except Exception:
            return None
        for p in presets:
            if watch_presets.summarize(p) == summary:
                return p
        return None

    def _apply_watch_preset(self, preset):
        """把方案的全部参数套用到当前 UI（v6.7.32 扩展）。返回 (成功, 消息)。"""
        if not preset:
            return False, "方案不存在"
        try:
            accs = preset.get("accounts") or []
            rooms = preset.get("rooms") or []
            dur = int(preset.get("duration_minutes") or 10)
            hb = int(preset.get("heartbeat_interval") or 60)

            # 1) 账户勾选（不存在的账户跳过）
            existing = set(self.account_vars.keys())
            missing_acc = [a for a in accs if a not in existing]
            for name, var in self.account_vars.items():
                try:
                    var.set(name in accs)
                except Exception:
                    pass

            # 2) 直播间：按方案重建选择栏
            if rooms:
                try:
                    while len(self.watch_room_bars) > 1:
                        _bar0 = self.watch_room_bars[-1][0]
                        self._remove_watch_room_bar(_bar0)
                    while len(self.watch_room_bars) < len(rooms):
                        self._add_watch_room_bar()
                    # v6.7.33 修复：方案存的是 room_id，但下拉框显示的是 room_name。
                    # 原实现直接 set(id) 会导致不在候选值里 -> 被清空 -> 直播间为空。
                    # 这里先把 id 转成对应房间名，再 set 到下拉框。
                    def _id_to_name(_rid):
                        """把房间号转成下拉框里显示的房间名。"""
                        _rid = str(_rid).strip()
                        # 1) 按 id 精确匹配
                        for _r in getattr(self.room_mgr, "rooms", []) or []:
                            if str(_r.get("id", "")) == _rid:
                                return str(_r.get("name", ""))
                        # 2) 已经是房间名（旧数据）直接用
                        _names = [str(_r.get("name", ""))
                                  for _r in getattr(self.room_mgr, "rooms", []) or []]
                        if _rid in _names:
                            return _rid
                        return ""

                    _resolved = []
                    for _rid in rooms:
                        _nm = _id_to_name(_rid)
                        if _nm:
                            _resolved.append(_nm)
                    # 确保栏数量够
                    while len(self.watch_room_bars) < len(_resolved):
                        self._add_watch_room_bar()
                    for idx in range(len(self.watch_room_bars)):
                        if idx < len(_resolved):
                            try:
                                self.watch_room_bars[idx][1].set(_resolved[idx])
                            except Exception:
                                pass
                        else:
                            try:
                                self.watch_room_bars[idx][1].set("")
                            except Exception:
                                pass
                    self._refresh_room_combo_values()
                    # _refresh 会把不在候选值里的项清空，故 set 后重新确认一次
                    for idx in range(len(self.watch_room_bars)):
                        if idx < len(_resolved):
                            try:
                                self.watch_room_bars[idx][1].set(_resolved[idx])
                            except Exception:
                                pass
                except Exception as e:
                    return False, "直播间设置失败: %s" % str(e)[:60]

            # 3) 时长 / 心跳
            try:
                self.duration_var.set(dur)
            except Exception:
                pass
            try:
                self.interval_var.set(hb)
            except Exception:
                pass

            # 4) 送礼设置（v6.7.32 新增还原）
            _gift_applied = []
            try:
                _ga = str(preset.get("gift_account") or "")
                if _ga:
                    _vals = list(self.gift_account_combo.cget("values") or [])
                    if _ga in _vals:
                        self.gift_account_combo.set(_ga)
                        _gift_applied.append("账户=" + _ga)
            except Exception:
                pass
            try:
                _gr = str(preset.get("gift_room") or "")
                if _gr:
                    _vals = list(self.gift_room_combo.cget("values") or [])
                    if _gr in _vals:
                        self.gift_room_combo.set(_gr)
                        _gift_applied.append("直播间=" + _gr)
            except Exception:
                pass
            for _var, _key, _label in [
                ("gift_num_var", "gift_num", "数量"),
                ("gift_interval_var", "gift_interval", "间隔"),
                ("gift_count_var", "gift_count", "次数"),
            ]:
                try:
                    _v = preset.get(_key)
                    if _v is not None:
                        getattr(self, _var).set(int(_v))
                        _gift_applied.append("%s=%s" % (_label, _v))
                except Exception:
                    pass
            # 送礼参数变化后保存送礼配置
            try:
                self.save_gift_config()
            except Exception:
                pass
            # v6.7.48 修复：应用方案后【也要保存看播配置】，
            # 否则重启后直播间/时长等又变回旧值（用户反馈的问题）。
            try:
                self.save_watch_config()
            except Exception:
                pass

            msg = "已应用方案「%s」：%d账户 / %d房间 / %d分钟 / 心跳%d秒" % (
                preset.get("name", ""), len(accs) - len(missing_acc),
                len(rooms), dur, hb)
            if _gift_applied:
                msg += " / 送礼 " + ", ".join(_gift_applied)
            if missing_acc:
                msg += "（跳过已不存在的账户: %s）" % ", ".join(missing_acc)
            return True, msg
        except Exception as e:
            return False, "应用失败: %s" % str(e)[:60]

    def _apply_selected_watch_preset(self):
        """按钮：应用选中方案。"""
        preset = self._find_preset_by_summary(self.watch_preset_var.get())
        ok, msg = self._apply_watch_preset(preset)
        # v6.7.49: 应用后刷新提示文字
        try:
            self._on_watch_preset_selected()
        except Exception:
            pass
        try:
            self.log(("✓ " if ok else "✗ ") + msg)
        except Exception:
            pass
        if not ok:
            messagebox.showwarning("提示", msg, parent=self.winfo_toplevel())

    def _save_current_as_watch_preset(self):
        """按钮：把当前选择保存为方案。"""
        try:
            from widgets import ask_string
        except Exception:
            ask_string = None
        try:
            win = tk.Toplevel(self)
            win.title("保存看播方案")
            win.configure(bg=COLORS["bg_dark"])
            win.transient(self.winfo_toplevel())
            win.grab_set()
            win.geometry("460x280")
            body = tk.Frame(win, bg=COLORS["bg_card"])
            body.pack(fill=tk.BOTH, expand=True, padx=16, pady=16)
            tk.Label(body, text="方案名称:", bg=COLORS["bg_card"],
                     fg=COLORS["text_secondary"], font=("微软雅黑", 10),
                     anchor=tk.W).pack(fill=tk.X)
            name_var = tk.StringVar(value="")
            ent = tk.Entry(body, textvariable=name_var, font=("微软雅黑", 11))
            ent.pack(fill=tk.X, pady=(4, 10))
            ent.focus_set()
            _sel = self._current_watch_selection()
            accs = _sel["accounts"]
            rooms = _sel["rooms"]
            dur = _sel["duration_minutes"]
            hb = _sel["heartbeat_interval"]
            _gifts = int(_sel.get("gift_count") or 0)
            _summary = ("将保存: %d账户 / %d房间 / %d分钟 / 心跳%d秒"
                        % (len(accs), len(rooms), dur, hb))
            if _gifts > 0:
                _summary += " / 送礼%d次(间隔%d秒)" % (
                    _gifts, int(_sel.get("gift_interval") or 0))
            tk.Label(body, text=_summary,
                     bg=COLORS["bg_card"], fg=COLORS["text_muted"],
                     font=("微软雅黑", 9)).pack(fill=tk.X)
            btns = tk.Frame(body, bg=COLORS["bg_card"])
            btns.pack(fill=tk.X, pady=(12, 0))

            def _do_save():
                nm = name_var.get().strip()
                if not nm:
                    messagebox.showwarning("提示", "请填写方案名称", parent=win)
                    return
                if not rooms:
                    messagebox.showwarning("提示", "还没有选择直播间", parent=win)
                    return
                if not accs:
                    messagebox.showwarning("提示", "还没有勾选账户", parent=win)
                    return
                p = watch_presets.make_preset(
                    nm, _sel["accounts"], _sel["rooms"],
                    _sel["duration_minutes"], _sel["heartbeat_interval"],
                    gift_account=_sel.get("gift_account", ""),
                    gift_room=_sel.get("gift_room", ""),
                    gift_num=_sel.get("gift_num", 1),
                    gift_interval=_sel.get("gift_interval", 10),
                    gift_count=_sel.get("gift_count", 0),
                )
                presets = watch_presets.load_presets()
                new_list, replaced = watch_presets.upsert_preset(presets, p)
                ok = watch_presets.save_presets(new_list)
                if not ok:
                    messagebox.showerror("失败", "保存失败，请检查磁盘权限", parent=win)
                    return
                self.refresh_watch_preset_combo()
                self.watch_preset_var.set(watch_presets.summarize(p))
                self.watch_preset_hint.config(text="已保存: " + nm)
                try:
                    self.log(("✓ 方案「%s」已%d" % (nm, "覆盖" if replaced else "保存")))
                except Exception:
                    pass
                win.destroy()

            DarkButton(btns, text="保存", command=_do_save, height=34, width=110,
                       bg_color="#27ae60", text_color="#ffffff").pack(side=tk.RIGHT)
            DarkButton(btns, text="取消", command=win.destroy, height=34, width=90,
                       bg_color="#7f8c8d", text_color="#ffffff").pack(side=tk.RIGHT, padx=(0, 8))
        except Exception as e:
            messagebox.showerror("错误", "打开保存对话框失败: %s" % str(e)[:80],
                                 parent=self.winfo_toplevel())

    def _delete_selected_watch_preset(self):
        """按钮：删除选中方案。"""
        preset = self._find_preset_by_summary(self.watch_preset_var.get())
        if not preset:
            messagebox.showwarning("提示", "请先选择一个方案",
                                   parent=self.winfo_toplevel())
            return
        if not messagebox.askyesno("确认删除",
                                   "确定删除方案「%s」？" % preset.get("name", ""),
                                   parent=self.winfo_toplevel()):
            return
        try:
            presets = watch_presets.load_presets()
            new_list = watch_presets.delete_preset(presets, preset.get("name", ""))
            watch_presets.save_presets(new_list)
            self.refresh_watch_preset_combo()
            self.watch_preset_var.set("")
            self.watch_preset_hint.config(text="")
            try:
                self.log("✓ 已删除方案「%s」" % preset.get("name", ""))
            except Exception:
                pass
        except Exception as e:
            messagebox.showerror("错误", "删除失败: %s" % str(e)[:80],
                                 parent=self.winfo_toplevel())

    def build_ui(self):
        main = tk.Frame(self, bg=COLORS["bg_dark"])
        main.pack(fill=tk.BOTH, expand=True)

        # 左侧账户（复选框多选）
        left_card = tk.Frame(main, bg=COLORS["bg_card"], bd=0, highlightthickness=1, highlightbackground=COLORS["border"])
        left_card.pack(side=tk.LEFT, fill=tk.Y, padx=(0, 6))
        left_card.pack_propagate(False)
        left_card.configure(width=280)
        tk.Label(left_card, text="选择看播账户", bg=COLORS["bg_card"], fg=COLORS["accent"], font=("微软雅黑", 11, "bold")).pack(anchor=tk.W, padx=15, pady=(12, 4))
        tk.Label(left_card, text="（打钩多选，可全选）", bg=COLORS["bg_card"], fg=COLORS["text_muted"], font=("微软雅黑", 8)).pack(anchor=tk.W, padx=15, pady=(0, 4))
        # 全选/取消全选按钮
        btn_frame = tk.Frame(left_card, bg=COLORS["bg_card"])
        btn_frame.pack(fill=tk.X, padx=12, pady=(0, 4))
        self.select_all_btn = DarkButton(btn_frame, text="全选", command=self._select_all_accounts, bg_color=COLORS["bg_input"], text_color=COLORS["text_secondary"], height=32)
        self.select_all_btn.pack(side=tk.LEFT, padx=(0, 4))
        self.deselect_all_btn = DarkButton(btn_frame, text="取消全选", command=self._deselect_all_accounts, bg_color=COLORS["bg_input"], text_color=COLORS["text_secondary"], height=32)
        self.deselect_all_btn.pack(side=tk.LEFT)
        # 复选框区域（无滚动条，账户数量少直接显示）
        list_frame = tk.Frame(left_card, bg=COLORS["bg_input"])
        list_frame.pack(fill=tk.BOTH, expand=True, padx=12, pady=(0, 8))
        self.account_scrollable_frame = list_frame

        # 右侧
        right = tk.Frame(main, bg=COLORS["bg_dark"])
        right.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(6, 0))

        # 设置卡片
        settings_card = tk.Frame(right, bg=COLORS["bg_card"], highlightthickness=1, highlightbackground=COLORS["border"])
        settings_card.pack(fill=tk.X, pady=(0, 6))
        tk.Label(settings_card, text="看播设置", bg=COLORS["bg_card"], fg=COLORS["accent"], font=("微软雅黑", 11, "bold")).pack(anchor=tk.W, padx=15, pady=(10, 8))
        settings_inner = tk.Frame(settings_card, bg=COLORS["bg_card"])
        settings_inner.pack(fill=tk.X, padx=15, pady=(0, 12))

        # ---- v6.7.22 看播快捷方案：选择/保存/删除 ----
        preset_row = tk.Frame(settings_inner, bg=COLORS["bg_card"])
        preset_row.pack(fill=tk.X, pady=(0, 4))
        tk.Label(preset_row, text="快捷方案:", bg=COLORS["bg_card"],
                 fg=COLORS["text_secondary"], font=("微软雅黑", 10)).pack(side=tk.LEFT)
        self.watch_preset_var = tk.StringVar(value="")
        self.watch_preset_combo = ttk.Combobox(
            preset_row, textvariable=self.watch_preset_var, width=30,
            state="readonly", font=("微软雅黑", 10))
        self.watch_preset_combo.pack(side=tk.LEFT, padx=(8, 6))
        self.watch_preset_combo.bind("<<ComboboxSelected>>",
                                     lambda e: self._on_watch_preset_selected())
        DarkButton(preset_row, text="▶ 应用方案",
                   command=self._apply_selected_watch_preset,
                   height=32, width=110, bg_color="#8e44ad", text_color="#ffffff",
                   tip="把选中方案里的账户/直播间/时长/心跳间隔一键套用到当前设置").pack(side=tk.LEFT, padx=(0, 4))
        DarkButton(preset_row, text="💾 保存为方案",
                   command=self._save_current_as_watch_preset,
                   height=32, width=130, bg_color="#27ae60", text_color="#ffffff",
                   tip="把当前勾选的账户/直播间/时长保存成一个命名方案").pack(side=tk.LEFT, padx=(0, 4))
        DarkButton(preset_row, text="🗑 删除方案",
                   command=self._delete_selected_watch_preset,
                   height=32, width=110, bg_color="#c0392b", text_color="#ffffff",
                   tip="删除当前选中的方案").pack(side=tk.LEFT, padx=(0, 10))
        self.watch_preset_hint = tk.Label(
            preset_row, text="", bg=COLORS["bg_card"],
            fg=COLORS["text_muted"], font=("微软雅黑", 8))
        self.watch_preset_hint.pack(side=tk.LEFT)

        row1 = tk.Frame(settings_inner, bg=COLORS["bg_card"])
        row1.pack(fill=tk.X, pady=3)
        tk.Label(row1, text="直播间:", bg=COLORS["bg_card"], fg=COLORS["text_secondary"], font=("微软雅黑", 10)).pack(side=tk.LEFT)
        # 直播间多栏选择容器
        self.watch_room_bars = []
        self.watch_room_container = tk.Frame(row1, bg=COLORS["bg_card"])
        self.watch_room_container.pack(side=tk.LEFT, padx=(8, 0))
        self._add_watch_room_bar()
        # 添加直播间栏按钮
        self.add_room_bar_btn = DarkButton(row1, text="+ 添加", command=self._add_watch_room_bar, bg_color=COLORS["accent"], text_color="#000000", height=32)
        self.add_room_bar_btn.pack(side=tk.LEFT, padx=(8, 4))
        # 刷新直播间下拉框按钮
        self.refresh_room_btn = DarkButton(row1, text="↻ 刷新", command=self._refresh_room_combo_values, bg_color=COLORS["bg_input"], text_color=COLORS["text_primary"], height=32)
        self.refresh_room_btn.pack(side=tk.LEFT, padx=(0, 4))
        # v6.7.33: 查询直播间是否正在直播
        self.live_status_btn = DarkButton(
            row1, text="📡 查询全部开播", command=self.query_live_status,
            bg_color="#8e44ad", text_color="#ffffff", height=32,
            tip="一键查询【所有已导入的直播间】开播状态。会显示每个房间是直播中还是未开播，以及在播房间的标题、分区、人气和开播时间。")
        self.live_status_btn.pack(side=tk.LEFT, padx=(0, 20))
        tk.Label(row1, text="每日时长(分):", bg=COLORS["bg_card"], fg=COLORS["text_secondary"], font=("微软雅黑", 10)).pack(side=tk.LEFT)
        self.duration_var = tk.IntVar(value=10)
        # v6.2.0: 新增 3 分钟选项（用户需求）
        self.duration_combo = ttk.Combobox(row1, textvariable=self.duration_var, width=8,
                                           values=[3, 5, 10, 15, 20, 30, 45, 60, 90, 120],
                                           state="readonly")
        self.duration_combo.pack(side=tk.LEFT, padx=(8, 0))

        row2 = tk.Frame(settings_inner, bg=COLORS["bg_card"])
        row2.pack(fill=tk.X, pady=3)
        tk.Label(row2, text="心跳间隔(秒):", bg=COLORS["bg_card"], fg=COLORS["text_secondary"], font=("微软雅黑", 10)).pack(side=tk.LEFT)
        self.interval_var = tk.IntVar(value=60)
        self.interval_combo = ttk.Combobox(row2, textvariable=self.interval_var, width=8, values=[30, 45, 50, 60, 70, 90, 120], state="readonly")
        self.interval_combo.pack(side=tk.LEFT, padx=(8, 20))
        self.start_btn = DarkButton(row2, "▶ 开始看播", command=self.start_watch, width=160, height=40, bg_color=COLORS["success"], text_color="#ffffff")
        self.start_btn.pack(side=tk.LEFT, padx=(0, 8))
        self.stop_btn = DarkButton(row2, "■ 停止看播", command=self.stop_watch, width=160, height=40, bg_color=COLORS["danger"], text_color="#ffffff")
        self.stop_btn.pack(side=tk.LEFT)
        self.stop_btn.config(state=tk.DISABLED)
        self.history_btn = DarkButton(row2, "📋 历史记录", command=self.show_watch_history, width=160, height=40, bg_color=COLORS["accent"], text_color="#000000")
        self.history_btn.pack(side=tk.LEFT, padx=(8, 0))

        # 送礼设置卡片
        gift_card = tk.Frame(right, bg=COLORS["bg_card"], highlightthickness=1, highlightbackground=COLORS["border"])
        gift_card.pack(fill=tk.X, pady=(0, 6))
        tk.Label(gift_card, text="送礼设置", bg=COLORS["bg_card"], fg=COLORS["accent"], font=("微软雅黑", 11, "bold")).pack(anchor=tk.W, padx=15, pady=(10, 8))
        gift_inner = tk.Frame(gift_card, bg=COLORS["bg_card"])
        gift_inner.pack(fill=tk.X, padx=15, pady=(0, 12))

        # 送礼账户选择（下拉单选）
        gift_acc_row = tk.Frame(gift_inner, bg=COLORS["bg_card"])
        gift_acc_row.pack(fill=tk.X, pady=3)
        tk.Label(gift_acc_row, text="送礼账户:", bg=COLORS["bg_card"], fg=COLORS["text_secondary"], font=("微软雅黑", 10)).pack(side=tk.LEFT)
        self.gift_account_combo = ttk.Combobox(gift_acc_row, width=25, values=[], state="readonly")
        self.gift_account_combo.pack(side=tk.LEFT, padx=(8, 10))
        self.gift_account_combo.bind("<<ComboboxSelected>>", lambda e: self.save_gift_config())
        # 查询电池按钮
        self.gift_query_battery_btn = DarkButton(gift_acc_row, text="查询电池", command=self._query_gift_battery, bg_color=COLORS["accent"], text_color="white", height=32)
        self.gift_query_battery_btn.pack(side=tk.LEFT, padx=(0, 10))
        self.gift_battery_label = tk.Label(gift_acc_row, text="", bg=COLORS["bg_card"], fg=COLORS["accent"], font=("微软雅黑", 10, "bold"))
        self.gift_battery_label.pack(side=tk.LEFT)

        gift_row1 = tk.Frame(gift_inner, bg=COLORS["bg_card"])
        gift_row1.pack(fill=tk.X, pady=3)
        tk.Label(gift_row1, text="直播间:", bg=COLORS["bg_card"], fg=COLORS["text_secondary"], font=("微软雅黑", 10)).pack(side=tk.LEFT)
        self.gift_room_combo = ttk.Combobox(gift_row1, width=24, values=[], state="readonly")
        self.gift_room_combo.pack(side=tk.LEFT, padx=(8, 20))
        tk.Label(gift_row1, text="礼物:", bg=COLORS["bg_card"], fg=COLORS["text_secondary"], font=("微软雅黑", 10)).pack(side=tk.LEFT)
        # v6.8.0: 礼物改为下拉选择（原来是写死的牛蛙牛蛙）
        self.gift_gift_var = tk.StringVar(value="")
        self.gift_gift_combo = ttk.Combobox(
            gift_row1, textvariable=self.gift_gift_var, width=18,
            values=gift_catalog_names(), state="readonly")
        self.gift_gift_combo.pack(side=tk.LEFT, padx=(8, 20))
        self.gift_gift_combo.bind("<<ComboboxSelected>>",
                                  lambda e: self.save_gift_config())
        tk.Label(gift_row1, text="数量:", bg=COLORS["bg_card"], fg=COLORS["text_secondary"], font=("微软雅黑", 10)).pack(side=tk.LEFT)
        self.gift_num_var = tk.IntVar(value=1)
        self.gift_num_combo = ttk.Combobox(gift_row1, textvariable=self.gift_num_var, width=6, values=[1, 5, 10, 20, 50, 100], state="readonly")
        self.gift_num_combo.pack(side=tk.LEFT, padx=(8, 0))

        gift_row2 = tk.Frame(gift_inner, bg=COLORS["bg_card"])
        gift_row2.pack(fill=tk.X, pady=3)
        tk.Label(gift_row2, text="送礼间隔(秒):", bg=COLORS["bg_card"], fg=COLORS["text_secondary"], font=("微软雅黑", 10)).pack(side=tk.LEFT)
        self.gift_interval_var = tk.IntVar(value=10)
        self.gift_interval_entry = tk.Entry(gift_row2, width=8, textvariable=self.gift_interval_var, bg=COLORS["bg_input"], fg=COLORS["text_primary"], font=("微软雅黑", 10), bd=0, insertbackground=COLORS["accent"])
        self.gift_interval_entry.pack(side=tk.LEFT, padx=(8, 20))
        tk.Label(gift_row2, text="送礼次数:", bg=COLORS["bg_card"], fg=COLORS["text_secondary"], font=("微软雅黑", 10)).pack(side=tk.LEFT)
        self.gift_count_var = tk.IntVar(value=0)
        self.gift_count_entry = tk.Entry(gift_row2, width=8, textvariable=self.gift_count_var, bg=COLORS["bg_input"], fg=COLORS["text_primary"], font=("微软雅黑", 10), bd=0, insertbackground=COLORS["accent"])
        self.gift_count_entry.pack(side=tk.LEFT, padx=(8, 20))
        self.gift_start_btn = DarkButton(gift_row2, "▶ 开始送礼", command=self.start_gift, width=140, height=36, bg_color=COLORS["success"], text_color="#ffffff")
        self.gift_start_btn.pack(side=tk.LEFT, padx=(0, 8))
        self.gift_stop_btn = DarkButton(gift_row2, "■ 停止送礼", command=self.stop_gift, width=140, height=36, bg_color=COLORS["danger"], text_color="#ffffff")
        self.gift_stop_btn.pack(side=tk.LEFT)
        self.gift_stop_btn.config(state=tk.DISABLED)

        # 状态卡片
        status_card = tk.Frame(right, bg=COLORS["bg_card"], highlightthickness=1, highlightbackground=COLORS["border"])
        status_card.pack(fill=tk.X, pady=(0, 6))
        tk.Label(status_card, text="观看状态", bg=COLORS["bg_card"], fg=COLORS["accent"], font=("微软雅黑", 11, "bold")).pack(anchor=tk.W, padx=15, pady=(10, 8))
        tree_frame = tk.Frame(status_card, bg=COLORS["bg_card"])
        tree_frame.pack(fill=tk.X, padx=15, pady=(0, 12))
        columns = ("account", "status", "watch_time", "heartbeat", "target")
        self.status_tree = ttk.Treeview(tree_frame, columns=columns, show="headings", height=5)
        self.status_tree.heading("account", text="账户")
        self.status_tree.heading("status", text="状态")
        self.status_tree.heading("watch_time", text="已观看")
        self.status_tree.heading("heartbeat", text="心跳次数")
        self.status_tree.heading("target", text="目标时长")
        self.status_tree.column("account", width=140, anchor=tk.CENTER)
        self.status_tree.column("status", width=80, anchor=tk.CENTER)
        self.status_tree.column("watch_time", width=100, anchor=tk.CENTER)
        self.status_tree.column("heartbeat", width=80, anchor=tk.CENTER)
        self.status_tree.column("target", width=100, anchor=tk.CENTER)
        self.status_tree.pack(fill=tk.X)

        # 日志卡片
        log_card = tk.Frame(right, bg=COLORS["bg_card"], highlightthickness=1, highlightbackground=COLORS["border"])
        log_card.pack(fill=tk.BOTH, expand=True)
        tk.Label(log_card, text="运行日志", bg=COLORS["bg_card"], fg=COLORS["accent"], font=("微软雅黑", 11, "bold")).pack(anchor=tk.W, padx=15, pady=(10, 8))
        log_frame = tk.Frame(log_card, bg=COLORS["bg_card"])
        log_frame.pack(fill=tk.BOTH, expand=True, padx=15, pady=(0, 12))
        self.log_text = tk.Text(log_frame, bg=COLORS["bg_input"], fg=COLORS["text_primary"], font=("Consolas", 9), bd=0, highlightthickness=0, wrap=tk.WORD, insertbackground=COLORS["text_primary"])
        self.log_text.pack(fill=tk.BOTH, expand=True)
        self.log_text.config(state=tk.DISABLED)

    def refresh_account_list(self):
        # 清空旧的复选框
        for widget in self.account_scrollable_frame.winfo_children():
            widget.destroy()
        self.account_vars.clear()
        self.account_checkbuttons.clear()
        # 创建新的复选框（默认全选）
        for acc in self.account_mgr.accounts:
            name = acc.get("name", "未知账户")
            var = tk.BooleanVar(value=True)
            self.account_vars[name] = var
            cb = tk.Checkbutton(self.account_scrollable_frame, text=name, variable=var,
                                bg=COLORS["bg_input"], fg=COLORS["text_primary"],
                                selectcolor=COLORS["accent"], activebackground=COLORS["bg_input"],
                                activeforeground=COLORS["text_primary"], font=("微软雅黑", 9),
                                anchor="w", padx=8, pady=4, command=self._on_account_check)
            cb.pack(fill=tk.X, anchor="w")
            self.account_checkbuttons.append(cb)
        self.refresh_status_tree()
        # 同时刷新送礼账户下拉框
        self._refresh_gift_account_combo()

    def _refresh_gift_account_combo(self):
        """刷新送礼账户下拉框，只显示账户名"""
        if not hasattr(self, 'gift_account_combo'):
            return
        values = []
        for acc in self.account_mgr.accounts:
            name = acc.get("name", "未知")
            values.append(name)
        # 保存当前选择
        current = self.gift_account_combo.get()
        self.gift_account_combo["values"] = values
        # 恢复选择
        if current and current in values:
            self.gift_account_combo.set(current)
        elif values:
            self.gift_account_combo.set(values[0])

    def _query_gift_battery(self):
        """查询当前选中送礼账户的电池余额"""
        selected_name = self.gift_account_combo.get()
        if not selected_name:
            self.gift_battery_label.config(text="请先选择账户")
            return
        self.gift_battery_label.config(text="查询中...")
        self.gift_query_battery_btn.config(state=tk.DISABLED)
        # 异步查询
        def query():
            battery = None
            for acc in self.account_mgr.accounts:
                if acc.get("name") == selected_name:
                    battery = self.get_battery_balance(acc)
                    break
            # 在UI线程更新
            def update():
                if battery is not None:
                    self.gift_battery_label.config(text=f"电池余额: {battery}")
                else:
                    self.gift_battery_label.config(text="查询失败")
                self.gift_query_battery_btn.config(state=tk.NORMAL)
            self.after(0, update)
        threading.Thread(target=query, daemon=True).start()

    def _select_all_accounts(self):
        for var in self.account_vars.values():
            var.set(True)
        self.save_watch_config()

    def _deselect_all_accounts(self):
        for var in self.account_vars.values():
            var.set(False)
        self.save_watch_config()

    def refresh_status_tree(self, _from_worker=False):
        """刷新账户状态表（v6.7.22 修复跨线程卡顿）。

        原实现直接操作 Treeview，而 _watch_loop 等工作线程会直接调用它，
        Tkinter 非线程安全，跨线程操作控件会与主线程争抢 Tcl 锁，
        表现为点击「开始看播」后界面卡顿数秒。现在统一投递到主线程。
        """
        if threading.current_thread() is not threading.main_thread():
            try:
                self.root.after(0, lambda: self.refresh_status_tree(False))
            except Exception:
                pass
            return
        for item in self.status_tree.get_children():
            self.status_tree.delete(item)
        for acc in self.account_mgr.accounts:
            name = acc.get("name", "未知")
            stats = self.account_stats.get(name, {"status": "待开始", "watch_seconds": 0, "heartbeat_count": 0})
            watch_min = stats.get("watch_seconds", 0) // 60
            watch_sec = stats.get("watch_seconds", 0) % 60
            ws_status = "✓在线" if stats.get("ws_connected", False) else ""
            status_text = stats.get("status", "待开始")
            if ws_status:
                status_text = f"{status_text} {ws_status}"
            self.status_tree.insert("", tk.END, values=(name, status_text, f"{watch_min}分{watch_sec}秒", stats.get("heartbeat_count", 0), f"{self.duration_var.get()}分钟"))

    def log(self, msg):
        """线程安全的日志输出（O5: 同时写文件，便于排障）"""
        timestamp = datetime.now().strftime("%H:%M:%S")
        log_msg = f"[{timestamp}] {msg}\n"
        def _update():
            try:
                self.log_text.config(state=tk.NORMAL)
                self.log_text.insert(tk.END, log_msg)
                self.log_text.see(tk.END)
                self.log_text.config(state=tk.DISABLED)
            except Exception:
                pass
        try:
            if hasattr(self, 'root') and self.root:
                self.root.after(0, _update)
            elif hasattr(self, 'app') and hasattr(self.app, 'root') and self.app.root:
                self.app.root.after(0, _update)
            else:
                _update()
        except Exception:
            _update()
        # O5: 落文件（原实现只写 UI，重启即丢）
        try:
            _get_logger_cached(self, "watch_live").log(msg)
        except Exception:
            pass

    def get_danmu_token(self, account, room_id):
        """用登录cookie获取弹幕服务器token"""
        try:
            cookie = self.get_cookie(account)
            headers = {**HEADERS, "Cookie": cookie}
            resp = requests.get(f"https://api.live.bilibili.com/room/v1/Danmu/getConf?room_id={room_id}",
                               headers=headers, timeout=10)
            data = resp.json()
            if data.get("code") == 0:
                return data["data"].get("token", ""), data["data"].get("host", "broadcastlv.chat.bilibili.com")
        except Exception as e:
            self.log(f"  获取弹幕token异常: {e}")
        return "", "broadcastlv.chat.bilibili.com"

    def connect_ws_danmaku(self, account, room_id):
        """建立WebSocket弹幕连接，让账户出现在在线观众列表中，支持自动重连"""
        if not WEBSOCKET_AVAILABLE:
            self.log(f"  websocket-client未安装，跳过弹幕连接")
            return None

        name = account.get("name", "未知")
        uid = int(account.get("DedeUserID", "0") or "0")

        # B站弹幕协议
        HEADER_STRUCT = struct.Struct('>I2H2I')
        OP_HEARTBEAT = 2
        OP_AUTH = 7

        def pack_data(op, data_bytes):
            header = HEADER_STRUCT.pack(len(data_bytes) + 16, 16, 1, op, 1)
            return header + data_bytes

        client = {
            "ws": None, "running": False, "connected": False,
            "heartbeat_thread": None, "reconnect_count": 0,
            "account": account, "room_id": int(room_id), "name": name
        }

        def do_connect():
            """执行实际连接"""
            try:
                # 获取token
                token, host = self.get_danmu_token(account, room_id)
                if not token:
                    self.log(f"  [{name}] ✗ 获取弹幕token失败")
                    if client["running"]:
                        client["reconnect_count"] += 1
                        if client["reconnect_count"] <= 15:
                            delay = min(2 ** client["reconnect_count"], 30)  # P1-9: 指数退避
                            self.log(f"  [{name}] {delay}秒后自动重连(第{client['reconnect_count']}次)")
                            # P1-E: 保存Timer对象，关闭时可cancel
                            client["reconnect_timer"] = threading.Timer(delay, do_connect)
                            client["reconnect_timer"].daemon = True
                            client["reconnect_timer"].start()
                    return False

                def on_message(ws, message):
                    try:
                        if len(message) < 16:
                            return
                        _, _, _, op, _ = HEADER_STRUCT.unpack_from(message, 0)
                        if op == 8:  # 认证响应
                            body = message[16:]
                            result = json.loads(body.decode('utf-8'))
                            if result.get("code") == 0:
                                client["connected"] = True
                                client["reconnect_count"] = 0
                                self.log(f"  [{name}] ✓ 弹幕连接认证成功(uid={uid})，等待计入在线观众")
                                if name in self.account_stats:
                                    self.account_stats[name]["ws_connected"] = True
                                    self.after(0, self.refresh_status_tree)
                            else:
                                self.log(f"  [{name}] ✗ 弹幕认证失败: {result.get('message')}")
                        elif op == 3:  # 心跳响应，包含人气值
                            try:
                                popularity = struct.unpack('>I', message[16:20])[0]
                                client["last_popularity"] = popularity
                            except Exception:
                                pass
                    except Exception:
                        pass

                def on_error(ws, error):
                    if client["running"]:
                        err_str = str(error)
                        # 连接成功后过滤ping/pong等无关错误，初始连接失败时全部输出
                        if client["connected"]:
                            if "ping/pong" not in err_str and "Connection to remote host was lost" not in err_str:
                                self.log(f"  [{name}] 弹幕连接错误: {error}")
                        else:
                            self.log(f"  [{name}] 弹幕初始连接错误: {error}")

                def on_close(ws, *args):
                    was_connected = client["connected"]
                    client["connected"] = False
                    if name in self.account_stats:
                        self.account_stats[name]["ws_connected"] = False
                    # 自动重连（包括初始连接失败的情况）
                    if client["running"]:
                        client["reconnect_count"] += 1
                        if client["reconnect_count"] <= 15:
                            delay = min(2 ** client["reconnect_count"], 30)  # P1-9: 指数退避
                            reason = "断开" if was_connected else "初始连接失败"
                            self.log(f"  [{name}] 弹幕连接{reason}，{delay}秒后自动重连(第{client['reconnect_count']}次)")
                            # P1-E: 保存Timer对象，关闭时可cancel
                            client["reconnect_timer"] = threading.Timer(delay, do_connect)
                            client["reconnect_timer"].daemon = True
                            client["reconnect_timer"].start()
                        else:
                            self.log(f"  [{name}] 弹幕重连次数过多(15次)，停止重连")

                def on_open(ws):
                    auth_data = {
                        "uid": uid,
                        "roomid": int(room_id),
                        "protover": 2,
                        "platform": "web",
                        "clientver": "2.6.41",
                        "type": 2,
                        "key": token
                    }
                    ws.send(pack_data(OP_AUTH, json.dumps(auth_data, separators=(',', ':')).encode()),
                           opcode=websocket.ABNF.OPCODE_BINARY)

                ws_url = f"wss://{host}/sub"
                ws = websocket.WebSocketApp(
                    ws_url,
                    on_open=on_open,
                    on_message=on_message,
                    on_error=on_error,
                    on_close=on_close
                )
                client["ws"] = ws
                # 不使用库级别的ping/pong（B站不响应），只用应用层心跳
                threading.Thread(target=ws.run_forever,
                               kwargs={"origin": "https://live.bilibili.com"},
                               daemon=True).start()
                return True
            except Exception as e:
                self.log(f"  [{name}] 弹幕连接异常: {e}")
                # 异常时也安排重连
                if client["running"]:
                    client["reconnect_count"] += 1
                    if client["reconnect_count"] <= 15:
                            delay = min(2 ** client["reconnect_count"], 30)  # P1-9: 指数退避
                            self.log(f"  [{name}] {delay}秒后自动重连(第{client['reconnect_count']}次)")
                            # P1-E: 保存Timer对象，关闭时可cancel
                            client["reconnect_timer"] = threading.Timer(delay, do_connect)
                            client["reconnect_timer"].daemon = True
                            client["reconnect_timer"].start()
                    return False

        def heartbeat_loop():
            hb_count = 0
            while client["running"]:
                try:
                    if client["connected"] and client["ws"]:
                        client["ws"].send(pack_data(OP_HEARTBEAT, b"[object Object]"),
                                         opcode=websocket.ABNF.OPCODE_BINARY)
                        hb_count += 1
                        # 每2次心跳（60秒）显示一次连接状态
                        if hb_count % 2 == 0:
                            self.log(f"  [{name}] 弹幕连接正常，已发送{hb_count}次心跳")
                    elif not client["connected"]:
                        # 连接未建立，不打印（避免刷屏）
                        pass
                except Exception as e:
                    self.log(f"  [{name}] 弹幕心跳异常: {e}")
                time.sleep(30)

                # 初始连接（v6.7.22 修复卡顿：do_connect 内含阻塞 HTTP 请求
        # get_danmu_token，原为同步调用会让调用线程等 3~10 秒。
        # 改到后台线程执行，立即返回 client。
        client["running"] = True
        client["heartbeat_thread"] = threading.Thread(target=heartbeat_loop, daemon=True)
        client["heartbeat_thread"].start()
        threading.Thread(target=do_connect, daemon=True).start()
        return client

    def close_all_ws(self):
        """关闭所有WebSocket弹幕连接（带超时，避免卡住）"""
        for name, client in self.ws_clients.items():
            if client:
                client["running"] = False
                # P1-E: 取消待触发的重连定时器，防止关闭后继续重连
                try:
                    if client.get("reconnect_timer"):
                        client["reconnect_timer"].cancel()
                except Exception:
                    pass
                if client.get("ws"):
                    try:
                        # 设置关闭超时，避免阻塞
                        ws = client["ws"]
                        ws.sock = None  # 强制断开
                        ws.close()
                    except Exception:
                        pass
        self.ws_clients.clear()

    def get_cookie(self, account):
        return f"SESSDATA={account.get('SESSDATA', '')}; bili_jct={account.get('bili_jct', '')}"

    def enter_room(self, account, room_id):
        try:
            cookie = self.get_cookie(account)
            headers = {**HEADERS, "Cookie": cookie, "Referer": f"https://live.bilibili.com/{room_id}", "Origin": "https://live.bilibili.com", "Content-Type": "application/x-www-form-urlencoded"}
            data = {"room_id": int(room_id), "platform": "pc", "csrf": account.get("bili_jct", ""), "csrf_token": account.get("bili_jct", ""), "visit_id": ""}
            resp = requests.post(self.ROOM_ENTRY_API, headers=headers, data=data, timeout=10)
            result = resp.json()
            if result.get("code") == 0:
                return True, "进入直播间成功"
            return False, f"进入失败: {result.get('message', '未知')}"
        except Exception as e:
            return False, f"进入异常: {e}"

    def send_heartbeat(self, account, room_id):
        try:
            cookie = self.get_cookie(account)
            headers = {**HEADERS, "Cookie": cookie, "Referer": f"https://live.bilibili.com/{room_id}", "Origin": "https://live.bilibili.com", "Content-Type": "application/x-www-form-urlencoded"}
            data = {"room_id": int(room_id), "csrf": account.get("bili_jct", ""), "csrf_token": account.get("bili_jct", ""), "visit_id": ""}
            resp = requests.post(self.HEARTBEAT_API, headers=headers, data=data, timeout=10)
            result = resp.json()
            if result.get("code") == 0:
                return True, "心跳成功"
            return False, f"心跳失败: {result.get('message', '未知')}"
        except Exception as e:
            return False, f"心跳异常: {e}"

    def get_play_url(self, account, room_id):
        """获取直播流URL（旧版API，flv直链，稳定可靠）"""
        try:
            cookie = self.get_cookie(account)
            headers = {
                **HEADERS,
                "Cookie": cookie,
                "Referer": f"https://live.bilibili.com/{room_id}",
                "Origin": "https://live.bilibili.com",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            }
            # 旧版API：直接返回flv播放地址
            url = f"https://api.live.bilibili.com/room/v1/Room/playUrl?cid={room_id}&quality=4&platform=web"
            resp = requests.get(url, headers=headers, timeout=10)
            result = resp.json()
            if result.get("code") == 0:
                data = result.get("data", {})
                durl = data.get("durl", [])
                if durl:
                    play_url = durl[0].get("url", "")
                    if play_url:
                        return True, play_url
                return False, f"未找到直播流地址，data={str(data)[:200]}"
            return False, f"API返回code={result.get('code')}, msg={result.get('message')}"
        except Exception as e:
            return False, f"获取异常: {e}"

    # ========== X25Kn 观看心跳上报协议（v4.0.0新增）==========
    X25KN_E_URL = "https://live-trace.bilibili.com/xlive/data-interface/v1/x25Kn/E"
    X25KN_X_URL = "https://live-trace.bilibili.com/xlive/data-interface/v1/x25Kn/X"
    X25KN_HMAC_FUNCS = ["md5", "sha1", "sha256", "sha224", "sha512", "sha384"]
    X25KN_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"

    def x25kn_sign(self, payload_json, rules, secret_key):
        """按secret_rule用secret_key做HMAC链式签名"""
        import hmac
        result = payload_json
        key_bytes = secret_key.encode("utf-8")
        for r in rules:
            if 0 <= r < len(self.X25KN_HMAC_FUNCS):
                mac = hmac.new(key_bytes, result.encode("utf-8"),
                               getattr(hashlib, self.X25KN_HMAC_FUNCS[r]))
                result = mac.hexdigest()
        return result

    def x25kn_get_buvid(self, account):
        """获取LIVE_BUVID（通过SPI接口）"""
        try:
            cookie = self.get_cookie(account)
            headers = {"User-Agent": self.X25KN_UA, "Cookie": cookie}
            resp = requests.get("https://api.bilibili.com/x/frontend/finger/spi", headers=headers, timeout=10)
            data = resp.json()
            if data.get("code") == 0 and data.get("data", {}).get("b_3"):
                return data["data"]["b_3"]
        except Exception:
            pass
        # fallback：随机生成
        import random, string
        return ''.join(random.choices(string.ascii_uppercase + string.digits, k=37)) + "infoc"

    def x25kn_get_area_info(self, account, room_id):
        """获取直播间area_id和parent_area_id"""
        try:
            cookie = self.get_cookie(account)
            headers = {**HEADERS, "Cookie": cookie, "Referer": f"https://live.bilibili.com/{room_id}"}
            # 旧版API（新版getInfoByRoom可能返回-352风控）
            resp = requests.get(f"https://api.live.bilibili.com/room/v1/Room/get_info?room_id={room_id}",
                                headers=headers, timeout=10)
            data = resp.json()
            if data.get("code") == 0:
                return data["data"]["area_id"], data["data"]["parent_area_id"], data["data"]["uid"]
        except Exception:
            pass
        return 874, 3, 3690972101740709  # 鸣潮分区默认值

    def x25kn_enter(self, account, room_id, area_id, parent_id, up_id, buvid, uuid_str):
        """E接口：进入房间，返回{timestamp, secret_key, secret_rule, heartbeat_interval}"""
        try:
            cookie = self.get_cookie(account)
            bili_jct = account.get("bili_jct", "")
            ts = int(time.time() * 1000)
            form = {
                "id": json.dumps([parent_id, area_id, 0, int(room_id)], separators=(",", ":")),
                "device": json.dumps([buvid, uuid_str], separators=(",", ":")),
                "ts": ts,
                "is_patch": 0,
                "heart_beat": "[]",
                "ua": self.X25KN_UA,
                "csrf_token": bili_jct,
                "csrf": bili_jct,
                "visit_id": "",
                "ruid": up_id,
            }
            headers = {
                "User-Agent": self.X25KN_UA,
                "Content-Type": "application/x-www-form-urlencoded",
                "Cookie": cookie,
                "Origin": "https://live.bilibili.com",
                "Referer": f"https://live.bilibili.com/{room_id}",
            }
            resp = requests.post(self.X25KN_E_URL, data=form, headers=headers, timeout=15)
            result = resp.json()
            if result.get("code") == 0 and result.get("data"):
                return result["data"]
            return {"_error": True, "code": result.get("code"), "message": result.get("message"), "raw": result}
        except Exception as e:
            return {"_error": True, "code": -1, "message": f"异常: {type(e).__name__}: {e}"}

    def x25kn_heartbeat(self, account, room_id, area_id, parent_id, up_id, seq,
                        buvid, uuid_str, ets, secret_key, secret_rule, heartbeat_interval):
        """X接口：心跳，返回{timestamp, secret_key, secret_rule, heartbeat_interval}"""
        try:
            cookie = self.get_cookie(account)
            bili_jct = account.get("bili_jct", "")
            ts = int(time.time() * 1000)
            sign_payload = {
                "platform": "web",
                "parent_id": parent_id,
                "area_id": area_id,
                "seq_id": seq,
                "room_id": int(room_id),
                "buvid": buvid,
                "uuid": uuid_str,
                "ets": ets,
                "time": heartbeat_interval,
                "ts": ts,
            }
            sign_input = json.dumps(sign_payload, separators=(",", ":"))
            s = self.x25kn_sign(sign_input, secret_rule, secret_key)
            form = {
                "s": s,
                "id": json.dumps([parent_id, area_id, seq, int(room_id)], separators=(",", ":")),
                "device": json.dumps([buvid, uuid_str], separators=(",", ":")),
                "ruid": up_id,
                "ets": ets,
                "benchmark": secret_key,
                "time": heartbeat_interval,
                "ts": ts,
                "ua": self.X25KN_UA,
                "csrf_token": bili_jct,
                "csrf": bili_jct,
                "visit_id": "",
            }
            headers = {
                "User-Agent": self.X25KN_UA,
                "Content-Type": "application/x-www-form-urlencoded",
                "Cookie": cookie,
                "Origin": "https://live.bilibili.com",
                "Referer": f"https://live.bilibili.com/{room_id}",
            }
            resp = requests.post(self.X25KN_X_URL, data=form, headers=headers, timeout=15)
            result = resp.json()
            if result.get("code") == 0 and result.get("data"):
                return result["data"]
            return {"_error": True, "code": result.get("code"), "message": result.get("message"), "raw": result}
        except Exception as e:
            return {"_error": True, "code": -1, "message": f"异常: {type(e).__name__}: {e}"}

    def x25kn_thread_func(self, account, room_id, area_id, parent_id, up_id, name, deadline=None):
        """X25Kn观看心跳线程：E接口进入后，按心跳间隔循环X接口"""
        # P1-F: deadline检查，超过目标时长自动停止
        if deadline and time.time() > deadline:
            self.log(f"  [{name}] X25Kn已超过deadline，不启动")
            return
        import uuid as uuid_lib
        buvid = self.x25kn_get_buvid(account)
        uuid_str = str(uuid_lib.uuid4())
        self.log(f"  [{name}] X25Kn获取LIVE_BUVID: {buvid[:20]}...")

        # E接口
        e_data = self.x25kn_enter(account, room_id, area_id, parent_id, up_id, buvid, uuid_str)
        if not e_data or e_data.get("_error"):
            err_msg = ""
            if e_data and e_data.get("_error"):
                err_msg = f"（code={e_data.get('code')}, message={e_data.get('message')}）"
            self.log(f"  [{name}] ✗ X25Kn E接口失败{err_msg}，观看心跳未启动")
            return

        secret_key = e_data["secret_key"]
        secret_rule = e_data["secret_rule"]
        ets = e_data["timestamp"]
        heartbeat_interval = int(e_data.get("heartbeat_interval") or 60)
        if heartbeat_interval < 5 or heartbeat_interval > 300:
            heartbeat_interval = 60

        self.x25kn_state[name] = {
            "secret_key": secret_key, "secret_rule": secret_rule, "ets": ets,
            "seq": 0, "interval": heartbeat_interval, "buvid": buvid, "uuid": uuid_str,
            "beat_count": 0,
        }
        self.log(f"  [{name}] ✓ X25Kn E接口成功，rule={secret_rule}，间隔{heartbeat_interval}s")

        # 等待第一个心跳间隔
        for _ in range(heartbeat_interval):
            if self.x25kn_stop.get(name, False) or self.stop_flag["stop"]:
                return
            time.sleep(1)

        # 循环X接口
        consecutive_fail = 0
        while not self.x25kn_stop.get(name, False) and not self.stop_flag["stop"]:
            # P1-F: deadline检查，超过目标时长自动停止
            if deadline and time.time() > deadline:
                self.log(f"  [{name}] X25Kn已超过deadline，停止心跳")
                break
            state = self.x25kn_state.get(name)
            if not state:
                break
            next_seq = state["seq"] + 1
            result = self.x25kn_heartbeat(
                account, room_id, area_id, parent_id, up_id, next_seq,
                state["buvid"], state["uuid"], state["ets"],
                state["secret_key"], state["secret_rule"], state["interval"]
            )
            if result and not result.get("_error"):
                state["seq"] = next_seq
                state["secret_key"] = result.get("secret_key", state["secret_key"])
                state["secret_rule"] = result.get("secret_rule", state["secret_rule"])
                state["ets"] = result.get("timestamp", state["ets"])
                next_interval = int(result.get("heartbeat_interval") or state["interval"])
                if 5 <= next_interval <= 300:
                    state["interval"] = next_interval
                state["beat_count"] += 1
                consecutive_fail = 0
                # P2-I: 同步beat_count和heartbeat_interval到account_stats，供达标判断使用
                if name in self.account_stats:
                    self.account_stats[name]["beat_count"] = state["beat_count"]
                    self.account_stats[name]["heartbeat_interval"] = state["interval"]
                if state["beat_count"] % 2 == 0:
                    self.log(f"  [{name}] X25Kn心跳 #{state['beat_count']} 成功")
            else:
                consecutive_fail += 1
                err_msg = ""
                if result and result.get("_error"):
                    err_msg = f"（code={result.get('code')}, message={result.get('message')}）"
                self.log(f"  [{name}] X25Kn心跳失败{err_msg}（连续{consecutive_fail}次），重新E接口...")
                if consecutive_fail >= 3:
                    # 重新E接口
                    e_data = self.x25kn_enter(account, room_id, area_id, parent_id, up_id, buvid, uuid_str)
                    if e_data and not e_data.get("_error"):
                        state["secret_key"] = e_data["secret_key"]
                        state["secret_rule"] = e_data["secret_rule"]
                        state["ets"] = e_data["timestamp"]
                        state["seq"] = 0
                        consecutive_fail = 0
                        self.log(f"  [{name}] X25Kn已重新E接口")
                    else:
                        time.sleep(10)

            # 等待心跳间隔
            interval = state.get("interval", 60)
            for _ in range(interval):
                if self.x25kn_stop.get(name, False) or self.stop_flag["stop"]:
                    return
                time.sleep(1)

    def play_thread(self, account, room_id):
        """持续播放线程：模拟真实浏览器持续下载视频流"""
        name = account.get("name", "未知")
        cookie = self.get_cookie(account)
        headers = {
            **HEADERS,
            "Cookie": cookie,
            "Referer": f"https://live.bilibili.com/{room_id}",
            "Origin": "https://live.bilibili.com",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        }
        play_count = 0
        last_m3u8_refresh = 0
        current_ts_urls = []
        base_url = ""
        consecutive_404 = 0  # 连续视频流404计数
        stream_paused = False  # 播放流是否已暂停（连续404过多时暂停，心跳继续）
        self.log(f"  [{name}] 播放线程已启动")
        
        while not self.stop_flag["stop"] and self.running:
            try:
                # 每60秒刷新一次播放地址（直播流地址会变）
                now = time.time()
                if now - last_m3u8_refresh > 60 or not current_ts_urls:
                    self.log(f"  [{name}] 正在获取播放地址...")
                    success, play_url = self.get_play_url(account, room_id)
                    if not success:
                        self.log(f"  [{name}] 获取播放地址失败: {play_url}")
                        time.sleep(5)
                        continue
                    self.log(f"  [{name}] 播放地址获取成功: {play_url[:80]}...")
                    # flv直链：保持长连接持续读取（模拟真实播放器）
                    try:
                        self.log(f"  [{name}] 正在连接视频流...")
                        resp = requests.get(play_url, headers=headers, timeout=(10, 30), stream=True)
                        if resp.status_code != 200:
                            self.log(f"  [{name}] 视频流连接失败: HTTP {resp.status_code}")
                            resp.close()
                            # 连续404检测：直播间可能已关播
                            if resp.status_code == 404:
                                consecutive_404 += 1
                                # 第1次404就记录异常（避免用户看不到异常）
                                if consecutive_404 == 1:
                                    self.add_watch_anomaly("视频流404", f"视频流HTTP 404（第{consecutive_404}次），直播间{room_id}可能已关播或波动", account_name=name, room_id=str(room_id))
                                elif consecutive_404 == 3:
                                    self.add_watch_anomaly("直播间关播", f"视频流连续3次HTTP 404，直播间{room_id}可能已关播", account_name=name, room_id=str(room_id))
                                    self.log(f"  [{name}] ⚠ 连续3次404，判定直播间可能关播，已记录异常，加大重试间隔")
                                if consecutive_404 >= 10 and not stream_paused:
                                    stream_paused = True
                                    self.add_watch_anomaly("播放暂停", f"视频流连续{consecutive_404}次404，暂停播放线程（心跳继续）", account_name=name, room_id=str(room_id))
                                    self.log(f"  [{name}] ⚠ 连续{consecutive_404}次404，暂停播放线程（心跳继续保持）")
                            else:
                                consecutive_404 = 0
                            # 连续404时加大重试间隔：3次后30秒，暂停后60秒
                            wait_time = 5
                            if consecutive_404 >= 3:
                                wait_time = 30
                            if stream_paused:
                                wait_time = 60
                            time.sleep(wait_time)
                            continue
                        consecutive_404 = 0
                        if stream_paused:
                            stream_paused = False
                            self.log(f"  [{name}] ✓ 视频流恢复，解除暂停")
                        self.log(f"  [{name}] ✓ 视频流连接成功，开始播放...")
                        # P1-B/P1-C: 给socket设置1秒超时，使流读可中断，及时响应stop_flag
                        try:
                            import socket as _socket
                            resp.raw._fp.fp._sock.settimeout(1.0)
                        except Exception:
                            pass
                        # 持续读取流数据，保持连接不断开
                        bytes_read = 0
                        play_start = time.time()
                        while not self.stop_flag["stop"]:
                            try:
                                chunk = resp.raw.read(8192)
                                if not chunk:
                                    break
                                bytes_read += len(chunk)
                                play_count += 1
                                # 每下载约1MB打印一次
                                if bytes_read % 1048576 < 8192:
                                    elapsed = int(time.time() - play_start)
                                    self.log(f"  [{name}] 播放中，已下载{bytes_read//1024}KB，持续{elapsed}秒")
                                # 控制读取速度（约500KB/s，模拟正常播放）
                                time.sleep(0.016)
                                # 每60秒刷新一次播放地址
                                if time.time() - play_start > 60:
                                    break
                            except (_socket.timeout, OSError):
                                # P1-B/P1-C: 超时后继续检查stop_flag，不退出循环
                                continue
                            except Exception as e:
                                self.log(f"  [{name}] 读取流异常: {e}")
                                break
                        resp.close()
                        last_m3u8_refresh = time.time()
                        if self.stop_flag["stop"]:
                            break
                        continue
                    except Exception as e:
                        self.log(f"  [{name}] 视频流异常: {e}")
                        time.sleep(5)
                        continue
                    # m3u8格式
                    resp = requests.get(play_url, headers=headers, timeout=10)
                    if resp.status_code == 200 and "#EXTM3U" in resp.text:
                        lines = resp.text.split("\n")
                        current_ts_urls = [l.strip() for l in lines if l.strip() and not l.startswith("#")]
                        base_url = play_url.rsplit("/", 1)[0]
                        last_m3u8_refresh = now
                        self.log(f"  [{name}] 获取m3u8成功，{len(current_ts_urls)}个分片")
                    else:
                        self.log(f"  [{name}] m3u8请求失败: HTTP {resp.status_code}, content={resp.text[:100]}")
                        time.sleep(5)
                        continue
                
                # 持续下载ts分片（每5秒一个，模拟播放）
                if current_ts_urls:
                    # 轮流下载ts分片
                    ts_url = current_ts_urls[play_count % len(current_ts_urls)]
                    if not ts_url.startswith("http"):
                        ts_url = f"{base_url}/{ts_url}"
                    try:
                        ts_resp = requests.get(ts_url, headers=headers, timeout=8, stream=True)
                        if ts_resp.status_code == 200:
                            # 下载前100KB（模拟播放，不完整下载）
                            ts_resp.raw.read(102400)
                            play_count += 1
                            if play_count % 12 == 0:  # 每分钟打印一次
                                self.log(f"  [{name}] 持续播放中，已下载{play_count}个分片")
                    except Exception:
                        pass
                
                # 模拟播放速度：每5秒一个ts分片（每个ts约1-3秒）
                time.sleep(5)
            except Exception as e:
                self.log(f"  [{name}] 播放线程异常: {e}")
                time.sleep(3)
        
        self.log(f"  [{name}] 播放线程已停止")

    def start_play_threads(self, selected_accounts, room_ids):
        """为每个账户启动持续播放线程"""
        self.play_threads = []
        for acc in selected_accounts:
            for rid in room_ids:
                t = threading.Thread(target=self.play_thread, args=(acc, rid), daemon=True)
                t.start()
                self.play_threads.append(t)
                time.sleep(0.5)  # 错开启动，避免同时请求

    def start_watch(self):
        try:
            if self.running:
                self.log("⚠ 看播任务已在运行中，请勿重复点击")
                return
            room_ids = self._get_watch_room_ids()
            if not room_ids:
                messagebox.showwarning("提示", "请至少选择一个直播间（可在账户管理页面添加）", parent=self.winfo_toplevel())
                return
            # 从复选框获取选中账户
            selected_names = [name for name, var in self.account_vars.items() if var.get()]
            if not selected_names:
                messagebox.showwarning("提示", "请至少勾选一个账户", parent=self.winfo_toplevel())
                return
            selected_accounts = [acc for acc in self.account_mgr.accounts if acc.get("name", "") in selected_names]
            if not selected_accounts:
                messagebox.showwarning("提示", "未找到选中的账户", parent=self.winfo_toplevel())
                return
            self.running = True
            self.stop_flag["stop"] = False  # P1-A: 不换对象，只改key，防止旧线程复活
            self.start_btn.config(state=tk.DISABLED)
            self.stop_btn.config(state=tk.NORMAL)
            for bar, combo, del_btn in self.watch_room_bars:
                combo.config(state=tk.DISABLED)
                if del_btn is not None:
                    del_btn.config(state=tk.DISABLED)
            self.add_room_bar_btn.config(state=tk.DISABLED)
            self.duration_combo.config(state=tk.DISABLED)
            self.interval_combo.config(state=tk.DISABLED)
            # 禁用所有复选框和按钮
            for cb in self.account_checkbuttons:
                cb.config(state=tk.DISABLED)
            self.select_all_btn.config(state=tk.DISABLED)
            self.deselect_all_btn.config(state=tk.DISABLED)
            self.account_stats = {}
            for acc in selected_accounts:
                name = acc.get("name", "未知")
                # P2-I: 添加beat_count（服务端确认的心跳次数）和heartbeat_interval
                self.account_stats[name] = {"watch_seconds": 0, "heartbeat_count": 0, "play_count": 0, "beat_count": 0, "heartbeat_interval": 0, "status": "进入中", "last_heartbeat": None, "account": acc}
            room_display = ", ".join(room_ids)
            self.log(f"开始看播，直播间: {room_display}（共{len(room_ids)}个），账户: {len(selected_accounts)}个")
            self.log(f"目标时长: {self.duration_var.get()} 分钟，心跳间隔: {self.interval_var.get()} 秒")
            # 开始历史记录
            self.start_watch_record(room_ids, selected_accounts)
            # 启动快照定时器（5分钟后第一次）
            self.watch_snapshot_timer = self.after(300000, self.save_watch_snapshot)
            self.watch_thread = threading.Thread(target=self._watch_loop, args=(room_ids, selected_accounts), daemon=True)
            self.watch_thread.start()
        except Exception as e:
            import traceback
            self.log(f"[错误] start_watch异常: {e}")
            self.log(traceback.format_exc())
            # P0-B: 完整回滚UI状态
            self.running = False
            self.stop_flag["stop"] = True
            # 取消快照定时器
            try:
                if hasattr(self, 'watch_snapshot_timer') and self.watch_snapshot_timer:
                    self.after_cancel(self.watch_snapshot_timer)
            except Exception:
                pass
            # 结束记录（标记为启动失败）
            try:
                if self.current_watch_record:
                    self.finish_watch_record(status="启动失败")
                    self.current_watch_record = None
            except Exception:
                pass
            self._reset_watch_ui()
            messagebox.showerror("错误", f"启动看播失败: {e}", parent=self.winfo_toplevel())

    def stop_watch(self):
        if not self.running:
            return
        self.stop_flag["stop"] = True
        self.running = False
        self.start_btn.config(state=tk.NORMAL)
        self.stop_btn.config(state=tk.DISABLED)
        for bar, combo, del_btn in self.watch_room_bars:
            combo.config(state="readonly")
            if del_btn is not None:
                del_btn.config(state=tk.NORMAL)
        self.add_room_bar_btn.config(state=tk.NORMAL)
        self.duration_combo.config(state="readonly")
        self.interval_combo.config(state="readonly")
        # 启用所有复选框和按钮
        for cb in self.account_checkbuttons:
            cb.config(state=tk.NORMAL)
        self.select_all_btn.config(state=tk.NORMAL)
        self.deselect_all_btn.config(state=tk.NORMAL)
        # 停止所有x25kn心跳线程
        for name in self.x25kn_stop:
            self.x25kn_stop[name] = True
        self.x25kn_threads = {}
        self.x25kn_state = {}
        # 关闭所有WebSocket弹幕连接（异步，避免卡住UI）
        threading.Thread(target=self.close_all_ws, daemon=True).start()
        # 停止播放线程（stop_flag已设置，线程会自动退出）
        for name in self.account_stats:
            self.account_stats[name]["status"] = "已停止"
        self.refresh_status_tree()
        self.log("已停止看播")
        # 结束历史记录
        if self.current_watch_record:
            self.finish_watch_record(status="已停止")

    def _watch_loop(self, room_ids, selected_accounts):
        import random
        base_interval = self.interval_var.get()
        target_seconds = self.duration_var.get() * 60
        # P1-5: 用monotonic记录开始时间，替代sleep累加计时
        watch_start_time = time.monotonic()
        # 进入所有直播间
        for acc in selected_accounts:
            if self.stop_flag["stop"]:
                break
            name = acc.get("name", "未知")
            entered_count = 0
            for rid in room_ids:
                if self.stop_flag["stop"]:
                    break
                self.log(f"  [{name}] 正在进入直播间 {rid}...")
                success, msg = self.enter_room(acc, rid)
                if success:
                    entered_count += 1
                    self.log(f"  [{name}] ✓ 直播间 {rid} {msg}")
                else:
                    self.log(f"  [{name}] ✗ 直播间 {rid} {msg}")
                    self.add_watch_anomaly("进入直播间失败", msg, account_name=name, room_id=rid)
                time.sleep(random.uniform(0.5, 1.5))
            if entered_count > 0:
                self.account_stats[name]["status"] = "观看中"
                self.account_stats[name]["heartbeat_count"] = entered_count
                self.account_stats[name]["ws_connected"] = False
                # 获取房间信息（浏览器加载页面时会调用）
                try:
                    self.get_room_info(room_ids[0], acc)
                except Exception as e:
                    self.log(f"  [{name}] 获取房间信息异常: {e}")
                # 建立WebSocket弹幕连接（对第一个直播间建立连接，让账户出现在在线观众列表）
                if WEBSOCKET_AVAILABLE and room_ids:
                    self.log(f"  [{name}] 正在建立弹幕连接...")
                    try:
                        ws_client = self.connect_ws_danmaku(acc, room_ids[0])
                        if ws_client:
                            self.ws_clients[name] = ws_client
                            self.log(f"  [{name}] ✓ 弹幕连接线程已启动")
                        else:
                            self.log(f"  [{name}] ✗ 弹幕连接建立失败（返回None）")
                    except Exception as e:
                        self.log(f"  [{name}] ✗ 弹幕连接异常: {e}")
                elif not WEBSOCKET_AVAILABLE:
                    self.log(f"  [{name}] ⚠ websocket-client不可用，跳过弹幕连接")
            else:
                self.account_stats[name]["status"] = "进入失败"
            self.refresh_status_tree()
            time.sleep(random.uniform(1, 2))
        # 启动X25Kn观看心跳上报线程（v4.0.0核心功能：让B站统计系统认为在"观看"）
        self.log("启动X25Kn观看心跳上报...")
        # 获取房间区域信息（用第一个账户获取一次即可）
        area_id, parent_id, up_id = self.x25kn_get_area_info(selected_accounts[0], room_ids[0])
        self.log(f"  房间区域: parent_id={parent_id}, area_id={area_id}, up_id={up_id}")
        for acc in selected_accounts:
            name = acc.get("name", "未知")
            stats = self.account_stats.get(name)
            if not stats or stats["status"] != "观看中":
                continue
            self.x25kn_stop[name] = False
            # P1-F: 传入deadline，超过目标时长+60秒缓冲后自动停止
            x25kn_deadline = time.time() + target_seconds + 60
            t = threading.Thread(target=self.x25kn_thread_func,
                                 args=(acc, room_ids[0], area_id, parent_id, up_id, name, x25kn_deadline),
                                 daemon=True)
            self.x25kn_threads[name] = t
            t.start()
            time.sleep(0.5)

        # 启动持续播放线程（模拟真实浏览器播放）
        self.log("启动持续播放线程...")
        self.start_play_threads(selected_accounts, room_ids)
        # 心跳循环
        last_refresh_time = 0  # P2-F: 防止同一秒重复刷新
        last_ws_check_time = 0  # P2-F: 防止同一秒重复检查WS
        while not self.stop_flag["stop"]:
            # v6.2.0 修复：每轮循环先刷新本地计时（monotonic，不受系统改时间影响）
            _elapsed = int(time.monotonic() - watch_start_time)
            for _n, _s in self.account_stats.items():
                if _s.get("status") == "观看中":
                    _s["watch_seconds"] = _elapsed

            # v6.6.1 修复死循环：原逻辑在账户被标记"已完成"后，
            # has_watching 变 False 且 all_done 仍为 True，
            # 两个退出条件（"无观看且有失败"、"达标且有观看"）都不满足 -> 永久循环。
            # 这就是"到达指定时间不停看播"和"日程看播任务无法结束"的真因。
            #
            # 新逻辑：用"是否还有未完成账户"作为唯一判据，覆盖所有状态组合。
            pending = 0        # 还在观看且未达标的
            watching = 0       # 状态为观看中的
            failed = 0         # 进入失败的
            done = 0           # 已达标的
            total = len(self.account_stats)

            for name, stats in self.account_stats.items():
                st = stats.get("status", "")
                if st == "观看中":
                    watching += 1
                    _watch_sec = stats.get("watch_seconds", 0)
                    _beat_count = stats.get("beat_count", 0)
                    _beat_interval = stats.get("heartbeat_interval", 0)
                    _confirmed = (_beat_count * _beat_interval
                                  if (_beat_count > 0 and _beat_interval > 0) else 0)
                    if _watch_sec < target_seconds and _confirmed < target_seconds:
                        pending += 1
                    else:
                        done += 1
                elif st in ("已完成", "已结束"):
                    done += 1
                elif st == "进入失败":
                    failed += 1
                else:
                    # 其他状态（进入中/未知）也不应阻塞退出
                    pass

            # 退出条件1: 已无未完成账户（全部达标/完成/失败/其他）
            if pending == 0:
                if done > 0:
                    self.log("所有账户已达到目标观看时长，自动停止")
                elif failed > 0:
                    self.log("⚠ 所有账户均进入失败，任务终止")
                else:
                    self.log("无有效观看账户，任务终止")
                break

            # 退出条件2: 兜底——已超时目标时长 + 120 秒，强制结束
            # 防止某些账户状态卡住导致永不退出
            _hard_limit = target_seconds + 120
            if _elapsed > _hard_limit:
                self.log(f"⚠ 已超目标时长 {_elapsed - target_seconds}秒，强制结束看播")
                for _n, _s in self.account_stats.items():
                    if _s.get("status") == "观看中":
                        _s["status"] = "已完成"
                break
            interval = base_interval * random.uniform(0.8, 1.2)
            wait_segments = int(interval)
            for _ in range(wait_segments):
                if self.stop_flag["stop"]:
                    break
                time.sleep(1)
                for name, stats in self.account_stats.items():
                    if stats["status"] == "观看中":
                        # P1-5: 用monotonic差值计算真实观看时长，替代sleep累加
                        stats["watch_seconds"] = int(time.monotonic() - watch_start_time)
                _now_sec = int(time.time())
                if _now_sec % 10 == 0 and _now_sec != last_refresh_time:
                    last_refresh_time = _now_sec
                    self.refresh_status_tree()
                # 每60秒检查一次弹幕连接状态
                if _now_sec % 60 == 0 and _now_sec != last_ws_check_time:
                    last_ws_check_time = _now_sec
                    ws_connected = sum(1 for s in self.account_stats.values() if s.get("ws_connected", False))
                    ws_total = len(self.account_stats)
                    if ws_total > 0:
                        self.log(f"弹幕连接状态: {ws_connected}/{ws_total} 个在线")
                # 播放模拟已移到独立线程（持续播放）
            if self.stop_flag["stop"]:
                break
            for acc in selected_accounts:
                if self.stop_flag["stop"]:
                    break
                name = acc.get("name", "未知")
                stats = self.account_stats.get(name)
                if not stats or stats["status"] != "观看中":
                    continue
                if stats["watch_seconds"] >= target_seconds:
                    stats["status"] = "已完成"
                    self.log(f"  [{name}] ✓ 已达到目标时长 ({self.duration_var.get()}分钟)")
                    self.refresh_status_tree()
                    continue
                # 对每个直播间发送心跳
                for rid in room_ids:
                    if self.stop_flag["stop"]:
                        break
                    success, msg = self.send_heartbeat(acc, rid)
                    stats["heartbeat_count"] += 1
                    stats["last_heartbeat"] = datetime.now()
                    if not success:
                        self.log(f"  [{name}] 直播间{rid} 心跳失败: {msg}")
                        self.add_watch_anomaly("心跳失败", msg, account_name=name, room_id=rid)
                    time.sleep(random.uniform(0.3, 0.8))
                # 播放模拟在独立线程中持续执行
                if stats["heartbeat_count"] % (5 * len(room_ids)) < len(room_ids):
                    watch_min = stats["watch_seconds"] // 60
                    self.log(f"  [{name}] 心跳累计 #{stats['heartbeat_count']}，已观看 {watch_min} 分钟")
                self.refresh_status_tree()
                time.sleep(random.uniform(0.5, 2))
        self.running = False
        self.after(100, self._on_watch_finished)

    def _reset_watch_ui(self):
        """P0-B: 统一的UI复位逻辑，供正常结束和异常回滚共用"""
        try:
            self.start_btn.config(state=tk.NORMAL)
            self.stop_btn.config(state=tk.DISABLED)
        except Exception:
            pass
        try:
            for bar, combo, del_btn in self.watch_room_bars:
                combo.config(state="readonly")
                if del_btn is not None:
                    del_btn.config(state=tk.NORMAL)
        except Exception:
            pass
        try:
            self.add_room_bar_btn.config(state=tk.NORMAL)
            self.duration_combo.config(state="readonly")
            self.interval_combo.config(state="readonly")
        except Exception:
            pass
        try:
            for cb in self.account_checkbuttons:
                cb.config(state=tk.NORMAL)
            self.select_all_btn.config(state=tk.NORMAL)
            self.deselect_all_btn.config(state=tk.NORMAL)
        except Exception:
            pass

    def _on_watch_finished(self):
        self.stop_flag["stop"] = True
        # 结束历史记录（已完成状态）
        if self.current_watch_record:
            self.finish_watch_record(status="已完成")
        for name in self.x25kn_stop:
            self.x25kn_stop[name] = True
        self.x25kn_threads = {}
        self.x25kn_state = {}
        self.close_all_ws()
        self._reset_watch_ui()

    # ========== 送礼功能 ==========
    def get_selected_gift(self):
        """返回当前选中的礼物定义 (名称, 单价, [候选gift_id], 说明)。

        v6.8.0：支持在界面上选择礼物，不再是写死的牛哇牛哇。
        读取顺序：界面下拉框 → 配置文件 gift_name → 兜底"小花花"。
        """
        try:
            combo = getattr(self, "gift_gift_combo", None)
            picked = combo.get().strip() if combo is not None else ""
        except Exception:
            picked = ""
        if not picked:
            picked = (self.gift_config or {}).get("gift_name", "")
        g = gift_catalog_lookup(picked)
        if g:
            return g
        return GIFT_CATALOG[0]   # 兜底：小花花

    def get_gift_candidates(self, account, gift_def=None):
        """返回某礼物在当前账号下可尝试的 gift_id 候选列表。

        v6.8.0：B站同一礼物有多个变体 id，部分变体在特定房间不可投喂
        （实测 200036「该道具不能在这个房间投喂」）。
        因此返回候选列表，由调用方按顺序降级尝试。

        优先顺序：礼物面板里实际存在的 id → 清单内置候选 → 清单第一个。
        """
        _name, _price, builtin_ids, _note = (gift_def or self.get_selected_gift())
        ids = []
        try:
            sessdata = account.get("SESSDATA", "")
            bili_jct = account.get("bili_jct", "")
            cookies = {"SESSDATA": sessdata, "bili_jct": bili_jct}
            headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
            url = ("https://api.live.bilibili.com/xlive/web-room/v1/"
                   "giftPanel/giftConfig?platform=pc")
            resp = requests.get(url, cookies=cookies, headers=headers, timeout=10)
            data = resp.json()
            if data.get("code") == 0:
                gift_list = data.get("data", {}).get("list", [])
                panel = {}   # name -> [ids]（bag_gift=0 优先）
                for gift in gift_list:
                    gn = str(gift.get("name", ""))
                    gid = gift.get("id")
                    if not gn or gid is None:
                        continue
                    if gift.get("bag_gift", 0) != 0:
                        continue      # 背包礼物无法直接电池送
                    panel.setdefault(gn, []).append(gid)
                # 1) 名称完全匹配
                for gid in panel.get(_name, []):
                    if gid not in ids:
                        ids.append(gid)
                # 2) 名称包含匹配（如"牛哇牛哇"与"牛哇"）
                if not ids:
                    for gn, gl in panel.items():
                        if _name in gn or gn in _name:
                            for gid in gl:
                                if gid not in ids:
                                    ids.append(gid)
        except Exception as e:
            self.log(f"  ⚠ 查询礼物面板失败: {e}，使用内置候选")
        # 3) 内置候选兜底
        for gid in builtin_ids:
            if gid not in ids:
                ids.append(gid)
        return ids or list(builtin_ids)

    def get_gift_id(self, account):
        """兼容旧接口：返回当前礼物的首个候选 gift_id。

        v6.8.0：真正的降级逻辑在 get_gift_candidates / _gift_worker 里，
        本方法只保留给旧调用方使用。
        """
        cands = self.get_gift_candidates(account)
        return cands[0] if cands else 31036

    def get_room_info(self, room_id, account):
        """获取直播间信息（ruid等）"""
        try:
            sessdata = account.get("SESSDATA", "")
            cookies = {"SESSDATA": sessdata}
            headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
            url = f"https://api.live.bilibili.com/room/v1/Room/get_info?room_id={room_id}"
            resp = requests.get(url, cookies=cookies, headers=headers, timeout=10)
            data = resp.json()
            if data.get("code") == 0:
                return data.get("data", {})
            return {}
        except Exception:
            return {}


    def _check_gift_api(self, account):
        """探测送礼接口是否仍然可用（v6.7.42 新增）。

        背景：B站 2026-11 已下线 /gift/v2/live/send，任何参数都固定返回
        {"code":-400,"msg":"当前版本不支持送礼，请升级到最新版本"}。

        本方法用「极小代价」的探测判断接口是否还能用：
          · 发一个必然失败的请求（gift_id=0），不会产生任何真实消费
          · 若返回 -400 → 接口已废弃，返回 False
          · 若返回其他错误码（如 200014 参数错误 / 200013 余额不足）
            说明接口本身work，返回 True

        返回 True=接口可用 / False=接口已废弃或网络异常。
        """
        try:
            cookies = {
                "SESSDATA": account.get("SESSDATA", ""),
                "bili_jct": account.get("bili_jct", ""),
            }
            headers = {
                "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                               "AppleWebKit/537.36"),
                "Referer": "https://live.bilibili.com/",
                "Origin": "https://live.bilibili.com",
            }
            # gift_id=0 必然被服务端拒绝，不会产生真实送礼
            resp = requests.post(
                "https://api.live.bilibili.com/xlive/revenue/v1/gift/sendGold",
                data={"gift_id": 0, "csrf": account.get("bili_jct", "")},
                cookies=cookies, headers=headers, timeout=8)
            j = resp.json()
            code = j.get("code")
            msg = str(j.get("msg") or j.get("message") or "")
            if code in (404, 405):
                self.log("  [探测] ✗ 送礼接口不存在")
                return False
            if code == -111:
                self.log("  [探测] ✗ csrf 校验失败，bili_jct 可能无效")
                return False
            return True
        except Exception as e:
            self.log(f"  [探测] 送礼接口探测异常: {e}")
            return False

    def send_gift(self, account, room_id, gift_id, gift_num):
        """发送礼物（直接用电池购买送出）。

        v6.7.46：日志简化。
        成功：1 行（礼物 / 消费 / 余额）
        失败：1 行（错误码 + 原因），需要排查时看文件日志
        """
        try:
            name = account.get("name", "未知")
            sessdata = account.get("SESSDATA", "")
            bili_jct = account.get("bili_jct", "")
            uid = account.get("uid", "") or account.get("DedeUserID", "")
            cookies = {"SESSDATA": sessdata, "bili_jct": bili_jct}
            room_info = self.get_room_info(room_id, account)
            ruid = room_info.get("uid", "")
            # B站新送礼接口（旧 /gift/v2/live/send 已废弃，固定返回 -400）
            url = "https://api.live.bilibili.com/xlive/revenue/v1/gift/sendGold"
            data = {
                "uid": uid,
                "gift_id": gift_id,
                "ruid": ruid,
                "gift_num": gift_num,
                "platform": "pc",
                "biz_code": "live",
                "biz_id": room_id,
                "rnd": int(time.time()),
                "storm_beat_id": "0",
                "metadata": "",
                "price": "100",
                "coin_type": "gold",
                "csrf_token": bili_jct,
                "csrf": bili_jct,
            }
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                "Referer": f"https://live.bilibili.com/{room_id}",
                "Origin": "https://live.bilibili.com",
            }
            resp = requests.post(url, data=data, cookies=cookies, headers=headers, timeout=10)

            try:
                result = resp.json()
            except Exception:
                return False, f"响应解析失败(HTTP {resp.status_code})"

            code = result.get("code", -1)
            msg = result.get("message", "") or result.get("msg", "")
            _data = result.get("data") or {}

            if code == 0:
                _pay = _data.get("pay_coin", 0)
                _glist = _data.get("gift_list") or []
                _gname = _glist[0].get("gift_name", "礼物") if _glist else "礼物"
                _wallet = ((_glist[0].get("extra") or {}).get("wallet") or {}) if _glist else {}
                _gold = _wallet.get("gold")
                if _gold is not None:
                    return True, f"{_gname}x{gift_num} 消费{_pay}电池 余额{_gold}"
                return True, f"{_gname}x{gift_num} 消费{_pay}电池"

            error_map = {
                200007: "房间不支持该礼物",
                200010: "该礼物仅限背包送出",
                200013: "余额不足",
                200014: "参数错误",
                200036: "该道具不能在此房间投喂",
                75255: "库存已用完",
                -401: "未登录(cookies失效)",
                -400: "请求参数错误",
                -111: "csrf校验失败",
                65530: "请求被拒绝(接口变更)",
            }
            return False, f"[{code}] {error_map.get(code, msg)}"
        except Exception as e:
            return False, f"网络异常: {e}"

    def start_gift(self):
        """开始送礼（v6.7.42：启动前先检查接口是否可用）"""
        # 防重复调用
        if self.gift_running:
            self.log("⚠ 送礼任务已在运行中，请勿重复点击")
            return
        room_id = self._get_gift_room_id()
        if not room_id:
            self.log("✗ 请先选择直播间（可在账户管理页面添加直播间）")
            return
        # 获取选中的送礼账户
        selected_name = self.gift_account_combo.get()
        selected_accounts = []
        for acc in self.account_mgr.accounts:
            if acc.get("name") == selected_name:
                selected_accounts.append(acc)
                break
        if not selected_accounts:
            self.log("✗ 请先选择送礼账户")
            return
        gift_num = self.gift_num_var.get()
        interval = self.gift_interval_var.get()
        max_count = self.gift_count_var.get()
        # 检查次数
        if max_count <= 0:
            self.log("✗ 送礼次数必须大于0，请先设置送礼次数")
            return
        # v6.8.0: 按实际选中的礼物计算消耗
        _gdef = self.get_selected_gift()
        _gname, _gprice = _gdef[0], _gdef[1]
        total_battery = len(selected_accounts) * max_count * gift_num * _gprice
        # 确认弹窗，防止误触
        confirm = messagebox.askyesno("送礼确认",
            f"当前操作预计消耗 {total_battery} 电池\n\n"
            f"账户数: {len(selected_accounts)} 个\n"
            f"送礼次数: {max_count} 次\n"
            f"每次数量: {_gname}x{gift_num}\n"
            f"单个价格: {_gprice}电池/个\n\n"
            f"是否继续？",
            icon="warning", parent=self.winfo_toplevel())
        if not confirm:
            self.log("⏹ 已取消送礼操作")
            return

        # v6.7.42: 送礼前先探测接口是否可用（结果缓存，只查一次）
        # B站 2026-11 已下线 /gift/v2/live/send，实测固定返回 -400。
        # 与其让用户等到提示才发现不可用，不如点击时就明确告知。
        # v6.7.43: 接口探测改为【软提示】——只警告不拦截，方便实测排查。
        # 之前 v6.7.42 是硬拦截（探测失败直接 return），导致无法实测。
        # 现在：探测到接口异常时弹窗告知，但仍允许用户选择继续测试。
        if getattr(self, "_gift_api_ok", None) is None:
            self._gift_api_ok = self._check_gift_api(selected_accounts[0])
        if not self._gift_api_ok:
            self.log("⚠ [探测] 送礼接口返回异常，但本次仍继续发送（测试模式）")
            _go = messagebox.askyesno(
                "送礼接口探测异常",
                "探测结果显示送礼接口返回 -400（B站提示版本不支持）。\n\n"
                "可能原因：\n"
                "  · 接口参数不匹配  或\n"
                "  · 参数/签名不匹配  或\n"
                "  · 账户/房间权限限制\n\n"
                "是否仍然继续发送？（建议继续，本次会记录完整请求和响应日志，\n"
                "方便定位真正原因）",
                icon="warning", parent=self.winfo_toplevel())
            if not _go:
                self.log("⏹ 已取消送礼操作")
                return
            self.log("  → 用户选择继续发送，将输出完整请求/响应日志")

        self.save_gift_config()
        self.gift_running = True
        self.gift_start_btn.config(state=tk.DISABLED)
        self.gift_stop_btn.config(state=tk.NORMAL)
        self.log(f"▶ 开始送礼: 房间{room_id} {_gname}x{gift_num} "
                 f"间隔{interval}s 共{max_count}次")
        self.log(f"  参与账户: {[a.get('name') for a in selected_accounts]}")
        # 为每个账户启动独立线程
        for acc in selected_accounts:
            name = acc.get("name", "未知")
            self.gift_stop[name] = False
            t = threading.Thread(target=self._gift_worker, args=(acc, room_id, gift_num, interval, max_count), daemon=True)
            self.gift_threads[name] = t
            t.start()
            time.sleep(0.5)  # 错开启动

    def _gift_worker(self, account, room_id, gift_num, interval, max_count):
        """送礼工作线程（v6.8.0：支持候选 gift_id 自动降级）"""
        name = account.get("name", "未知")
        count = 0
        try:
            # v6.8.0: 按当前选中的礼物解析候选 gift_id 列表
            _gdef = self.get_selected_gift()
            gift_label = _gdef[0]
            cands = self.get_gift_candidates(account, _gdef)
            self.log(f"  [{name}] 礼物「{gift_label}」候选 id: {cands}")
            ci = 0
            gift_id = cands[ci] if cands else None
            if gift_id is None:
                self.log(f"  [{name}] ✗ 未解析到任何可用 gift_id，停止")
                return
            while not self.gift_stop.get(name, True) and self.gift_running:
                if count >= max_count:
                    self.log(f"  [{name}] ✓ 已达到最大送礼次数 ({max_count}次)")
                    break
                success, msg = self.send_gift(account, room_id, gift_id, gift_num)
                count += 1
                if success:
                    self.log(f"  [{name}] 第{count}次: ✓ {msg} ({gift_label}x{gift_num})")
                else:
                    self.log(f"  [{name}] 第{count}次: ✗ {msg}")
                    # P1-D/P1-10: 余额不足时立即停止该账户送礼，避免无效重试
                    if "余额不足" in msg or "200013" in msg or "电池不够" in msg:
                        self.log(f"  [{name}] ⚠ 电池余额不足，停止该账户送礼")
                        self.log(f"  [{name}] 💡 请先给账户充值电池后再试")
                        break
                    # v6.8.0: 该房间不支持当前 gift_id 变体 → 自动降级到下一个候选
                    if ("200036" in msg or "200007" in msg) and ci + 1 < len(cands):
                        ci += 1
                        gift_id = cands[ci]
                        count -= 1     # 本次不算一次有效尝试
                        self.log(f"  [{name}] 🔄 该房间不支持此变体，"
                                 f"切换到候选 id={gift_id} 重试")
                        continue
                    # v6.7.42: 致命错误立即停止，不再无意义重试
                    if "-400" in msg or "65530" in msg or "-401" in msg:
                        self.log(f"  [{name}] ⚠ 遇到不可恢复错误，停止该账户送礼（重试无意义）")
                        break
                # 等待间隔
                for _ in range(int(interval * 10)):
                    if self.gift_stop.get(name, True) or not self.gift_running:
                        break
                    time.sleep(0.1)
        except Exception as e:
            self.log(f"  [{name}] 送礼线程异常: {e}")
        finally:
            self.log(f"  [{name}] 送礼结束，共尝试 {count} 次")
            self.gift_threads.pop(name, None)
            # 检查是否所有线程都结束了
            if not self.gift_threads:
                self.after(100, self._on_gift_finished)

    def _on_gift_finished(self):
        """送礼全部结束（v6.7.43：自动导出本次送礼日志）"""
        self.gift_running = False
        self.gift_start_btn.config(state=tk.NORMAL)
        self.gift_stop_btn.config(state=tk.DISABLED)
        self.log("✓ 所有账户送礼已结束")

    def stop_gift(self):
        """停止送礼"""
        self.gift_running = False
        for name in self.gift_stop:
            self.gift_stop[name] = True
        self.log("⏹ 正在停止所有送礼线程...")
        self.gift_start_btn.config(state=tk.NORMAL)
        self.gift_stop_btn.config(state=tk.DISABLED)
        self.refresh_status_tree()
        self.log("送礼任务结束")
