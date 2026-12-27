"""Version, author and project links (sidebar, update check, docs, release packaging)."""
VERSION = '2.4.0'
RELEASE_TITLE = '鸣潮 4.0 增强版'
RELEASE_HIGHLIGHTS = [
    '左右扳机独立协同，原生优先，空闲侧增强',
    '原生触感直连时，自动调低声音触感',
    '默认开启技能识别、协奏、Boss 和灯条提示',
    '新增 RenoDX HDR 与 DLSS 5 设置指南',
    '影之刃零取消事件 Mod 适配，保留原生透传支持',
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
