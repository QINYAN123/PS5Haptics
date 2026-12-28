"""Version, author and project links (sidebar, update check, docs, release packaging)."""
VERSION = '2.5.0'
RELEASE_TITLE = '鸣潮 4.0 隧铠与定向扬声器版'
RELEASE_HIGHLIGHTS = [
    '新增鸣潮 4.0 隧铠（先锋者）识别、三态扳机与握把灯条反馈',
    '新增手柄定向扬声器：平时静音，支持技能提示音与释放台词窗口',
    '修复短时掉帧截断技能、菜单切人解除静音与演出跨线程闪断',
    '兼容 22/R 等实机角标误差，校验通过后才更新 HUD 布局',
    '修正繁中错字与港台系统语言识别，补齐五国语言状态文案',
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
