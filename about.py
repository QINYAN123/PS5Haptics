"""Version, author and project links (sidebar, update check, docs, release packaging)."""
VERSION = '2.7.2'
RELEASE_TITLE = '战斗音圈恢复 · 切人/长按扳机预挂与性能优化'
RELEASE_HIGHLIGHTS = [
    '修复战斗中声音门限把软件音圈震动锁死的问题，与游戏原生震动完整叠加共存',
    '新增手柄音频端点每声道自动修复与单声道告警，避免握把音圈声道静默丢失',
    '切人瞬间双侧预挂声骸/大招自适应扳机，长按蓄力同步预判条件大招并防误触',
    '重构 HUD 视觉、隧铠/OCR 热点与虚拟手柄缓冲通信，显著降低帧耗时与系统调用',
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
