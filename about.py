"""Version, author and project links (sidebar, update check, docs, release packaging)."""
VERSION = '2.7.1'
RELEASE_TITLE = '扬声器精简与扳机保活热修'
RELEASE_HIGHLIGHTS = [
    '特殊事件优先播放原生手柄声音；未放自定义 WAV 时保持静音',
    '自定义 WAV 只受扬声器音量控制，不叠加游戏声音增益',
    '游戏直连真手柄时提示重启，并定期补发有效扳机效果',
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
