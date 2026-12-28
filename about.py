"""Version, author and project links (sidebar, update check, docs, release packaging)."""
VERSION = '2.6.0'
RELEASE_TITLE = '鸣潮 4.0 隧铠 · 定向扬声器 · 全仓稳健版'
RELEASE_HIGHLIGHTS = [
    '鸣潮 4.0 隧铠增强适配，自动识别地面/超频/飞行态且绝不与摩托撞车',
    '定向手柄扬声器引擎：原生优先、提示音与施法台词窗，平时彻底静音',
    '修复视觉/OCR 掉帧闪断与菜单误关，严格校验《鸣潮》进程防其他 UE 游戏误触',
    '纯原生模式尊重游戏显式释放指令，R2/L2 单行程门控防抖指二次触发',
    '新增安全可回滚在线更新、逐键容错校验与原子配置备份（.bak）恢复',
    '升级扬声器分路安全限幅统计与手柄退出释放确认，杜绝假释放与爆音',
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
