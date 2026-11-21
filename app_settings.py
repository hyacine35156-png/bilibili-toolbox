# -*- coding: utf-8 -*-
"""全局设置模块（v6.7.0 新增）。

用途：集中存放「⚙ 设置」页底部全局设置区的配置项。
设计：JSON 文件持久化，读写都做异常兜底，任何设置项缺失时用默认值。
"""

import json
from config import BASE_DIR
from storage import atomic_write_json, safe_load_json

SETTINGS_FILE = BASE_DIR / "app_settings.json"

# 所有全局设置项的默认值
# 注意：新增设置项时同时在这里加默认值，并在设置页 UI 里加控件
DEFAULTS = {
    # 抢码前自动同步时间（只测量 NTP 偏差，不修改系统时间）
    "auto_ntp_before_rush": True,
    # 提前多少秒开始同步（默认 120 秒 = 2 分钟）
    "auto_ntp_lead_seconds": 120,
    # 同步结果弹窗自动关闭秒数（0 = 不自动关闭）
    "auto_ntp_popup_autoclose": 15,
    # 抢码页默认显示哪个模式（v6.7.4）
    #   False = 旧模式显示在第一页（默认）
    #   True  = 新模式·精准抢码显示在第一页
    "rush_new_mode_first": False,
    # 新模式是否显示仪表盘/查询中心按钮（v6.7.14）
    "rush_new_mode_show_tools": True,
    # v6.7.51：异常抢码模式（替换 activity_id 绕过 202101）
    #   关闭(False) = 正常模式，用任务自身的 activity_id 提交领取
    #   开启(True)  = 异常模式，对 rush_abnormal_versions 里列出的版本，
    #                 改用【替补 activity_id】提交领取请求
    #
    # 背景（2026-11-22 实测确认，非推测）：
    #   · 202101 是「账号 × activity_id」维度的服务端门禁锁存，不是账号被封
    #   · 业务层只按 task_id 定位任务，activity_id 仅用于过门禁
    #   · 用其他活动的 activity_id 提交鸣潮3.8 的 task_id → code=0 领奖成功
    #   · 奖励正确记在鸣潮3.8 名下（business_type 仍是 6ERAvwloghvuu300）
    #   · 对照：换 act_id 但任务未完时返回 202032；假 act_id 返回 202030
    "rush_abnormal_mode": False,
    # 启用异常模式的版本列表，例如 ["鸣潮3.8"]
    #   空列表 = 所有版本都启用（不推荐）
    "rush_abnormal_versions": [],
    # 版本 -> 指定替补 activity_id，例如 {"鸣潮3.8": "1ERAzwloghv32n00"}
    #   留空则由程序自动从其他活动的 activity_id 里挑一个
    "rush_abnormal_act_map": {},
}


def load_settings():
    """读取全部设置，缺失项用默认值补齐。"""
    data = safe_load_json(SETTINGS_FILE, {})
    if not isinstance(data, dict):
        data = {}
    out = dict(DEFAULTS)
    for k, v in data.items():
        if k in DEFAULTS:
            out[k] = v
    return out


def save_settings(settings):
    """保存全部设置。"""
    try:
        atomic_write_json(SETTINGS_FILE, dict(settings or {}))
        return True
    except Exception:
        return False


def get_setting(key, default=None):
    """读单个设置项。"""
    s = load_settings()
    if default is None:
        return s.get(key, DEFAULTS.get(key))
    return s.get(key, default)


def set_setting(key, value):
    """改单个设置项并保存。"""
    s = load_settings()
    s[key] = value
    return save_settings(s)


def should_auto_ntp():
    """是否开启「抢码前自动同步时间」。"""
    try:
        return bool(get_setting("auto_ntp_before_rush"))
    except Exception:
        return True


def auto_ntp_lead():
    """提前多少秒开始同步（下限 30，上限 600）。"""
    try:
        v = int(get_setting("auto_ntp_lead_seconds") or 120)
    except Exception:
        v = 120
    return max(30, min(600, v))


def auto_ntp_autoclose():
    """弹窗自动关闭秒数（0 表示不自动关闭，上限 120）。"""
    try:
        v = int(get_setting("auto_ntp_popup_autoclose") or 0)
    except Exception:
        v = 0
    return max(0, min(120, v))


def rush_new_mode_first():
    """抢码页是否默认显示「新模式·精准抢码」（v6.7.4）。"""
    try:
        return bool(get_setting("rush_new_mode_first"))
    except Exception:
        return False


def rush_new_mode_show_tools():
    """新模式是否显示「📈 详细仪表盘」与「🔍 任务查询中心」按钮（v6.7.14）。

    这两个原本只有旧模式才有。用户要求新模式也能用，做成全局开关。
    默认 True（开启），保持功能可用。
    """
    try:
        return bool(get_setting("rush_new_mode_show_tools"))
    except Exception:
        return True


def rush_abnormal_mode():
    """是否启用【异常抢码模式】（v6.7.51 改版）。

    返回值：
      True  = 异常模式 —— 对启用的版本，改用【替补 activity_id】提交领取
      False = 正常模式 —— 用任务自身的 activity_id

    v6.7.50 的旧语义（请求不带 buvid3 绕过 -351）已废弃：
    -351 与 202101 是两回事。

    新语义依据（2026-11-22 实测确认）：
      202101 是「账号 × activity_id」维度的服务端门禁锁存，
      业务层只按 task_id 定位任务，activity_id 仅用于过门禁。
      用别的活动的 activity_id 提交本活动的 task_id，
      即可绕过门禁并正常发奖（奖励仍记在本活动名下）。
    """
    try:
        return bool(get_setting("rush_abnormal_mode"))
    except Exception:
        return False


def rush_abnormal_versions():
    """返回启用了异常抢码模式的版本名列表（v6.7.51 新增）。

    例如 ["鸣潮3.8"]。空列表的含义见 rush_abnormal_enabled_for()。
    """
    try:
        v = get_setting("rush_abnormal_versions") or []
        if isinstance(v, str):
            v = [v]
        return [str(x) for x in v if str(x).strip()]
    except Exception:
        return []


def rush_abnormal_act_map():
    """返回「版本 -> 指定替补 activity_id」映射（v6.7.51 新增）。"""
    try:
        m = get_setting("rush_abnormal_act_map") or {}
        return dict(m) if isinstance(m, dict) else {}
    except Exception:
        return {}


def rush_abnormal_enabled_for(version):
    """判断指定版本是否启用异常抢码模式（v6.7.51 新增，v6.7.52 修正）。

    规则（v6.7.52：未勾选 = 不启用，不再「未勾选视为全部启用」）：
      · 总开关关闭      → False
      · version 为空    → False（无法判断版本，走正常逻辑）
      · 版本列表为空    → False（一个都没勾 = 一个都不启用）
      · 版本在列表中    → True
      · 否则            → False
    """
    try:
        if not rush_abnormal_mode():
            return False
        if not version:
            return False
        vers = rush_abnormal_versions()
        if not vers:
            return False
        return str(version) in vers
    except Exception:
        return False