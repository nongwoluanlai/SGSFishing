# -*- coding: utf-8 -*-
"""配置：默认值、参数元数据、读取与保存。纯 Python，不依赖任何界面库。

FIELDS 是界面设置表单的唯一数据源：(分组, 键, 标题, 默认值, 最小值, 最大值, 步长, 说明)。
"""
import copy
import os

import yaml

CONFIG_FILE_NAME = 'multi_fishing_config.yaml'

GROUPS = [
    ('connect', '连接'),
    ('tension', '张力控制'),
    ('timing', '节奏'),
    ('vision', '识别'),
    ('bamboo', '竹筹每日'),
    ('misc', '其它'),
    ('advanced', '高级参数'),
]

FIELDS = [
    ('connect', 'port', '模拟器端口 (ADB)', 7555, 1, 65535, 1,
     'MuMu 一般是 7555 或 16384/16416；雷电默认 5555，多开按 5555+2×序号（5557/5559…）'),
    ('connect', 'capture_mode', '采集方式', 'auto', None, None, None,
     '自动择优（推荐）：优先 MuMu 原生直采，其次雷电模拟器直采（支持多开），再次通用窗口直采，最后 scrcpy 兜底'),
    ('tension', 'progress_tracking', '张力上限', 0.85, 0.55, 0.95, 0.01,
     '开启自动调参时从 0.84 起步逐竿微调（封顶 0.88）；关闭自动调参时严格围绕该目标值居中波动（最高 0.95）'),
    ('tension', 'burst_any_tension', '爆发无需等张力', True, None, None, None,
     '推荐开启：爆发能量条满（≥97%）立即上滑触发爆发，不等待张力条到达竖针位置，避免漏爆发'),
    ('tension', 'burst_force', '爆发张力', 0.80, 0.0, 1.0, 0.01,
     '仅在关闭「爆发无需等张力」且未识别到竖针时生效，作为触发爆发的最低张力'),
    ('tension', 'auto_tune', '自动调参', True, None, None, None,
     '开启时按每竿结果自动微调张力上限；关闭时严格锁定上方「张力上限」目标值不再下漂'),
    ('timing', 'hook_offset_ms', '提竿微调 (毫秒)', 0, -120, 120, 5,
     '默认 0 自动按采集方式匹配；感觉提竿偏早填负值（如 -20），偏晚填正值（如 +20）'),
    ('timing', 'delay_s', '提竿备用延时 (秒)', 6, 1, 15, 0.1,
     '没识别到提竿量条时，抛竿后等待这么多秒再提竿（正常情况下用不到）'),
    ('timing', 'esc_ms', 'ESC 检测间隔 (秒)', 0.05, 0.01, 1.0, 0.01,
     '每隔多久检测一次 ESC，0.05 即每秒 20 次，运行中按 ESC 立即停止'),
    ('timing', 'fish_wait', '两竿间隔 (秒)', 2, 0.5, 10, 0.1, '钓完一竿到开始下一竿之间的等待'),
    ('timing', 'cap_fps', '检测帧率 (fps)', 30, 10, 120, 1, '默认 30；MuMu 原生/窗口直采开销极低，老旧电脑 scrcpy 可降到 15~20'),
    ('vision', 'detect_conf', '斩杀检测置信度', 0.65, 0.0, 1.0, 0.05,
     '斩杀界面方向按钮的模板匹配阈值，按错按钮可以 0.05 为步进调高'),
    ('bamboo', 'bamboo_cake', '执行节节糕升', True, None, None, None, '自动进入节节糕升普通模式，达到 300 分后快速结算'),
    ('bamboo', 'bamboo_match3', '执行主公爱消除', True, None, None, None, '自动翻回第 1 关并稳定通关 1 局'),
    ('bamboo', 'bamboo_claim_reward', '自动领取每日竹筹奖励', True, None, None, None, '自动打开领奖弹窗并领取全部可领奖励（与钓鱼银币兑换完全独立）'),
    ('misc', 'conversion', '自动兑换竹筹', False, None, None, None,
     '钓完鱼饵自动兑换竹筹；自己兑换过的账号不要开，会花银币'),
    ('misc', 'auto_switch_bait', '鱼饵用完自动切换', True, None, None, None,
     '鱼饵用完时自动改用鱼饵列表里的第一种；关闭则停止并提示'),
    ('misc', 'perf_mode', '老旧设备省电模式', False, None, None, None,
     '钓鱼运行期间暂停界面实时预览图编码，进一步降低老旧电脑 CPU 占用'),
    ('misc', 'debug', '调试窗口', False, None, None, None, '弹出 OpenCV 实时画面并标出张力识别区域，用于排查识别问题'),
    ('misc', 'load_save', '启动时自动加载配置', True, None, None, None, '启动时自动读取上一次保存的参数（默认开启，记住上次模拟器与设置）'),
    ('advanced', 'clear_cache', '清除缓存：每几竿重进', 30, 5, 100, 1, '配合「启用清除缓存」：每钓这么多竿退出钓鱼界面再重新进入'),
    ('advanced', 'clear_cache_switch', '启用清除缓存', False, None, None, None, ''),
    ('advanced', 'fish', '抛竿 / 开始钓鱼', [0.8083, 0.8375], 0, 1, 0.0001, '画面上的相对位置 (x, y)，仅适配 16:9 的 800x450'),
    ('advanced', 'click', '收线 / 提竿', [0.8483, 0.8075], 0, 1, 0.0001, ''),
    ('advanced', 'back', '返回', [0.95, 0.1], 0, 1, 0.0001, ''),
    ('advanced', 'bai_shi', '百市闲趣', [0.1625, 0.5], 0, 1, 0.0001, ''),
    ('advanced', 'cy_tl', '爆发进度 左上', [0.29, 0.14], 0, 1, 0.0001, ''),
    ('advanced', 'cy_br', '爆发进度 右下', [0.71, 0.1667], 0, 1, 0.0001, ''),
    ('advanced', 'process_tl', '张力条 左上', [0.31, 0.06], 0, 1, 0.0001, ''),
    ('advanced', 'process_br', '张力条 右下', [0.695, 0.133], 0, 1, 0.0001, ''),
    ('advanced', 'kill_tl', '斩杀区 左上', [0.1625, 0.1111], 0, 1, 0.0001, ''),
    ('advanced', 'kill_br', '斩杀区 右下', [0.8375, 0.2889], 0, 1, 0.0001, ''),
    ('advanced', 'up', '斩杀按钮 上', [0.1854, 0.6111], 0, 1, 0.0001, ''),
    ('advanced', 'down', '斩杀按钮 下', [0.1854, 0.8479], 0, 1, 0.0001, ''),
    ('advanced', 'left', '斩杀按钮 左', [0.1124, 0.7347], 0, 1, 0.0001, ''),
    ('advanced', 'right', '斩杀按钮 右', [0.2584, 0.7347], 0, 1, 0.0001, ''),
    ('advanced', 'wind', '斩杀按钮 风', [0.809, 0.6121], 0, 1, 0.0001, ''),
    ('advanced', 'fire', '斩杀按钮 火', [0.7416, 0.7347], 0, 1, 0.0001, ''),
    ('advanced', 'thunder', '斩杀按钮 雷', [0.809, 0.8479], 0, 1, 0.0001, ''),
    ('advanced', 'electricity', '斩杀按钮 电', [0.8764, 0.7347], 0, 1, 0.0001, ''),
    ('advanced', 'cm', '兑换 竹筹', [0.75, 0.2667], 0, 1, 0.0001, ''),
    ('advanced', 'cm_good', '兑换 好物', [0.375, 0.1778], 0, 1, 0.0001, ''),
    ('advanced', 'cm_bamboo', '兑换 竹筹商品', [0.2688, 0.5111], 0, 1, 0.0001, ''),
    ('advanced', 'cm_bamboo_add', '兑换 加号', [0.65, 0.5111], 0, 1, 0.0001, ''),
    ('advanced', 'cm_bamboo_purchase', '兑换 购买', [0.5063, 0.6556], 0, 1, 0.0001, ''),
    ('advanced', 'cm_bamboo_purchase_confirm', '兑换 确认', [0.5875, 0.6222], 0, 1, 0.0001, ''),
]

# 不在界面上展示、但运行需要的固定项
HIDDEN_DEFAULTS = {'ip': '127.0.0.1'}

# 下拉单选项元数据
SELECT_OPTIONS = {
    'capture_mode': [
        ('auto', '自动择优（推荐）'),
        ('mumu_ipc', 'MuMu 原生直采（极速）'),
        ('ldplayer', '雷电模拟器直采（支持多开）'),
        ('window', '窗口直采（通用多模拟器）'),
        ('scrcpy', 'scrcpy 视频流（真机/后台）'),
    ],
}

FIELD_KEYS = [f[1] for f in FIELDS]
FIELD_TYPES = {
    f[1]: ('select' if f[1] in SELECT_OPTIONS else 'bool' if isinstance(f[3], bool) else 'point' if isinstance(f[3], list) else 'number')
    for f in FIELDS
}


def default_settings():
    """返回一份默认配置（深拷贝）"""
    data = dict(HIDDEN_DEFAULTS)
    for f in FIELDS:
        data[f[1]] = copy.deepcopy(f[3])
    return data


def field_meta():
    """给界面用的参数元数据"""
    return {'groups': GROUPS, 'fields': [
        {'group': g, 'key': k, 'label': label, 'default': default, 'min': lo, 'max': hi, 'step': step, 'help': help_,
         'type': FIELD_TYPES[k],
         **({'options': [{'value': v, 'label': t} for v, t in SELECT_OPTIONS[k]]} if k in SELECT_OPTIONS else {})}
        for g, k, label, default, lo, hi, step, help_ in FIELDS]}


def _coerce(key, value):
    """把配置文件/界面传来的值转成正确类型，类型不对时返回 None"""
    kind = FIELD_TYPES.get(key)
    try:
        if kind == 'select':
            val = str(value).strip()
            valid = {v for v, _ in SELECT_OPTIONS[key]}
            return val if val in valid else None
        if kind == 'number':
            v = float(value)
            if int(float(value)) == v:
                default = default_settings()[key]
                v = int(v) if isinstance(default, int) else v
            return v
        if kind == 'bool':
            if isinstance(value, str):
                return value.strip().lower() in ('1', 'true', 'yes', 'on')
            return bool(value)
        if kind == 'point':
            if not isinstance(value, (list, tuple)) or len(value) != 2:
                return None
            return [float(value[0]), float(value[1])]
    except (TypeError, ValueError):
        return None
    return None


def sanitize(settings):
    """只保留认识的字段并修正类型；adaptive 单独处理"""
    out = default_settings()
    adaptive = None
    for key, value in (settings or {}).items():
        if key == 'adaptive':
            if isinstance(value, dict):
                adaptive = {k: float(v) for k, v in value.items() if k in ('ceiling', 'g', 'd', 'L', 'L_mean')}
            continue
        if key not in FIELD_TYPES:
            continue
        v = _coerce(key, value)
        if v is not None:
            out[key] = v
    if adaptive:
        out['adaptive'] = adaptive
    return out


def config_path():
    return os.environ.get('FISHING_CONFIG') or os.path.join(os.path.expanduser('~'), 'Documents', CONFIG_FILE_NAME)


def read(path=None):
    """读取配置文件，返回 (settings 或 None, 错误信息或 None)"""
    path = path or config_path()
    try:
        if not os.path.exists(path):
            return None, None
        with open(path, 'r', encoding='utf-8') as f:
            data = yaml.safe_load(f)
        if not data:
            return None, None
        if not isinstance(data, dict):
            return None, '配置文件格式不正确'
        return sanitize(data), None
    except Exception as e:  # noqa: BLE001
        return None, str(e)


def write(settings, path=None):
    path = path or config_path()
    data = sanitize(settings)
    ordered = dict(HIDDEN_DEFAULTS)
    for f in FIELDS:
        ordered[f[1]] = data[f[1]]
    if 'adaptive' in data:
        ordered['adaptive'] = data['adaptive']
    with open(path, 'w', encoding='utf-8') as f:
        yaml.dump(ordered, f, allow_unicode=True, sort_keys=False)
    return path
