"""鸣潮画面事件与技能就绪扳机规则。原生效果优先，空闲侧由技能状态或释放事件接管。"""
from ds_hid import effect_weapon

R_HAND = [0.5, 1.0]
L_HAND = [1.0, 0.55]

# side -> (skill, effect while the skill is ready, gate threshold: game sees the press past here)
STATE_TRIGGERS = {
    'R': ('liberation', effect_weapon(3, 6, 7), 170),
    'L': ('echo', effect_weapon(2, 5, 5), 145),
}

MECH_RULE_NAMES = ('mech_enter', 'mech_exit', 'mech_flight', 'mech_overclock')

HINT_RULES = {
    'concerto_ready': {
        'kind': 'ww', 'name': 'concerto_ready', 'fn_has': ['concerto_ready'],
        'cooldown': 1500, 'group': 'ww_hint', 'priority': 20,
        'grip': [dict(freq=185, dur=24, amp=.34, decay=10, pan=L_HAND),
                 dict(freq=235, dur=16, delay=74, amp=.30, decay=7, pan=R_HAND)]},
    'boss_enter': {
        'kind': 'ww', 'name': 'boss_enter', 'fn_has': ['boss_enter'],
        'cooldown': 10000, 'group': 'ww_hint', 'priority': 10,
        'grip': [dict(freq=70, dur=90, amp=.30, attack=5, decay=36)]},
    'mech_enter': {
        'kind': 'ww', 'name': 'mech_enter', 'fn_has': ['mech_enter'],
        'cooldown': 600, 'group': 'ww_mech', 'priority': 40,
        'grip': [dict(freq=135, dur=32, amp=.58, attack=2, decay=14, pan=[1.0, 1.0]),
                 dict(freq=68, dur=115, delay=58, amp=.68, attack=3, decay=48, pan=[1.0, 1.0])]},
    'mech_exit': {
        'kind': 'ww', 'name': 'mech_exit', 'fn_has': ['mech_exit'],
        'cooldown': 400, 'group': 'ww_mech', 'priority': 30,
        'grip': [dict(freq=150, freq_to=92, dur=55, amp=.34, attack=2, decay=24, pan=[1.0, 1.0])]},
    'mech_flight': {
        'kind': 'ww', 'name': 'mech_flight', 'fn_has': ['mech_flight'],
        'cooldown': 800, 'group': 'ww_mech', 'priority': 45,
        'grip': [dict(freq=58, freq_to=118, dur=240, amp=.22, amp_to=.64, attack=20, decay=90, pan=[1.0, 1.0])]},
    'mech_overclock': {
        'kind': 'ww', 'name': 'mech_overclock', 'fn_has': ['mech_overclock'],
        'cooldown': 1000, 'group': 'ww_mech', 'priority': 50,
        'grip': [dict(freq=195, dur=28, amp=.56, attack=1, decay=11, pan=L_HAND),
                 dict(freq=235, dur=34, delay=66, amp=.66, attack=1, decay=14, pan=R_HAND)]},
}


def mech_enabled(cfg, name):
    return name in MECH_RULE_NAMES and bool(cfg.get('ww_mech_fx', True))


def hint_enabled(cfg, name):
    if name in MECH_RULE_NAMES:
        return mech_enabled(cfg, name)
    if name == 'concerto_ready':
        return bool(cfg.get('ww_concerto_fx'))
    return name == 'boss_enter' and bool(cfg.get('ww_combat_detection') and cfg.get('ww_boss_fx'))


RULES = [
    {"name": "大招释放", "kind": "ww", "fn_has": ["liberation"], "detail_has": ["cast"], "cooldown": 0,
     "group": "ww_liberation", "priority": 90,
     "grip": [{"freq": 200, "amp": 0.9, "dur": 30, "attack": 1, "decay": 12, "pan": [1, 1]},
              {"freq": 70, "freq_to": 40, "amp": 1.0, "dur": 520, "attack": 8, "decay": 260, "pan": [1, 1]}],
     "native_gain": 0.6, "native_ms": 600,
     "trigger": {"side": "R", "effect": "vibration", "amp": 8, "freq": 30, "ms": 420}},
    {"name": "共鸣回路释放", "kind": "ww", "fn_has": ["forte"], "detail_has": ["release"], "cooldown": 1000,
     "group": "ww_skill", "priority": 80,
     "grip": [{"freq": 180, "amp": 0.8, "dur": 30, "attack": 1, "decay": 12, "pan": [1, 1]},
              {"freq": 90, "freq_to": 55, "amp": 0.85, "dur": 380, "attack": 6, "decay": 170,
               "pan_from": [0.6, 1.0], "pan_to": [1.0, 1.0]}],
     "native_gain": 0.7, "native_ms": 400},
    {"name": "大招就绪", "kind": "ww", "fn_has": ["liberation"], "detail_has": ["ready"], "cooldown": 1500,
     "grip": [{"freq": 230, "amp": 0.45, "dur": 18, "attack": 1, "decay": 7, "pan": R_HAND},
              {"freq": 230, "amp": 0.45, "dur": 18, "attack": 1, "decay": 7, "delay": 70, "pan": R_HAND}]},
    {"name": "声骸释放", "kind": "ww", "fn_has": ["echo"], "detail_has": ["cast"], "cooldown": 0,
     "group": "ww_echo", "priority": 70,
     "grip": [{"freq": 160, "amp": 0.7, "dur": 25, "attack": 1, "decay": 10, "pan": L_HAND},
              {"freq": 60, "amp": 0.7, "dur": 180, "attack": 4, "decay": 80, "pan": L_HAND}],
     "trigger": {"side": "L", "effect": "vibration", "amp": 7, "freq": 45, "ms": 160}},
    {"name": "声骸就绪", "kind": "ww", "fn_has": ["echo"], "detail_has": ["ready"], "cooldown": 1500,
     "grip": [{"freq": 230, "amp": 0.35, "dur": 16, "attack": 1, "decay": 6, "pan": L_HAND}]},
]
