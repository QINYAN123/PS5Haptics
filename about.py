"""Version, author and project links (sidebar, update check, docs, release packaging)."""
VERSION = '2.7.0'
RELEASE_TITLE = '鸣潮 4.0 真体感大改 · 机甲实震 · 技能必响版'
RELEASE_HIGHLIGHTS = [
    '自动取消 DualSense 音频端点静音并恢复音量，不改主音箱',
    '原生手柄声音优先，直连不再关闭技能提示音或砍半触感',
    '隧铠战斗稳定识别，攻击、推进与飞行引擎带来实时震动',
    '共鸣技能、强化 E 与 R1 特殊技能加入独立触感与音效',
    '大招、声骸与共鸣回路释放时播放专属手柄提示音',
    '普通攻击命中、极限闪避与弹刀按音频瞬态增强反馈',
]
AUTHOR = '轻言black'
GITHUB_USER = 'QINYAN123'
GITHUB_REPO = 'QINYAN123/PS5Haptics'
GITHUB_URL = 'https://github.com/' + GITHUB_REPO
RELEASES_URL = GITHUB_URL + '/releases'
RELEASES_API = 'https://api.github.com/repos/' + GITHUB_REPO + '/releases/latest'
BILIBILI_URL = 'https://space.bilibili.com/65980286'
UPDATE_ASSET_HINT = '更新包'          # local file name of the update package
# release asset names on GitHub (ASCII: GitHub strips other characters from asset names)
FULL_ASSET = 'PS5Haptics-v{}.zip'
UPDATE_ASSET = 'PS5Haptics-update-v{}.zip'
