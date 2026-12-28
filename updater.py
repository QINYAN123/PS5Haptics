"""Update check + online update.

check()     -> newest GitHub release if it is newer than this build (else None)
download()  -> the release zip, with progress
prepare()   -> unpacks it and writes a small updater script; run it, then exit the app.
               The script waits for the app to exit, copies the new program over the old one
               (keeps config.json, traces, covers, the hide receipt) and starts the new version.
If anything fails, the UI points to the GitHub releases page for a manual update.
"""
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile

import about

UA = 'PS5Haptics-updater'
KEEP = ['config.json', 'event_fx.json', 'game_caps.json', 'isolation-restore.json', 'traces', 'covers', 'mods', 'diagnostics']   # never overwritten


def _note_lines(notes):
    """提取发布说明正文，忽略标题、分隔线和纯格式标记。"""
    lines = (notes or '').splitlines()
    for i, raw in enumerate(lines):
        line = raw.strip().lstrip('> ').strip()
        if not line or line.startswith('#') or re.fullmatch(r'[-=*_\s]+', line):
            continue
        if i + 1 < len(lines) and re.fullmatch(r'={3,}', lines[i + 1].strip()):
            continue
        line = re.sub(r'^(?:[-+•]|\*(?!\*)|\d+[.)、])\s*', '', line)
        line = re.sub(r'\[([^]]+)\]\([^)]+\)', r'\1', line)
        line = line.replace('**', '').replace('__', '').replace('`', '').strip()
        if line and line.rstrip('：:').casefold() not in ('更新亮点', '更新内容', "what's new", 'what’s new'):
            yield line


def summarize_notes(notes, max_len=64):
    first = next(_note_lines(notes), '')
    if max_len <= 0:
        return ''
    return first if len(first) <= max_len else first[:max_len - 1].rstrip() + '…'


def preview_notes(notes, max_lines=6):
    from itertools import islice
    return '\n'.join(islice(_note_lines(notes), max(0, max_lines)))


def vtuple(v):
    nums = re.findall(r'\d+', str(v))
    return tuple(int(n) for n in nums[:4]) or (0,)


def newer(remote, local=about.VERSION):
    return vtuple(remote) > vtuple(local)


def _get(url, timeout=8):
    req = urllib.request.Request(url, headers={'User-Agent': UA, 'Accept': 'application/vnd.github+json'})
    return urllib.request.urlopen(req, timeout=timeout)


def _pick(names, version):
    """The update package if present, else the full zip (prepare() finds the program inside either)."""
    want = about.UPDATE_ASSET.format(version)
    for n in names:
        if n == want:
            return n
    for n in names:
        if 'update' in n.lower() or about.UPDATE_ASSET_HINT in n:
            return n
    return names[0] if names else None


def _check_web(timeout):
    """No API (rate limit / blocked): the github.com page that redirects to the newest release tag."""
    req = urllib.request.Request(about.RELEASES_URL + '/latest', headers={'User-Agent': UA}, method='HEAD')
    with urllib.request.urlopen(req, timeout=timeout) as r:
        final = r.geturl()                                   # .../releases/tag/v2.1.0
    tag = final.rstrip('/').rsplit('/', 1)[-1]
    if '/tag/' not in final or not tag:
        raise RuntimeError('没有找到发布版本')
    ver = tag.lstrip('vV')
    base = f'{about.GITHUB_URL}/releases/download/{tag}/'
    return {'version': ver, 'notes': '', 'page': final, 'url': base + about.UPDATE_ASSET.format(ver),
            'name': about.UPDATE_ASSET.format(ver), 'size': 0}


def notes_url(page, lang='zh'):
    """Release page to read the changelog; other interface languages get it through Google's page translation."""
    import urllib.parse
    page = page or about.RELEASES_URL
    tl = {'en': 'en', 'ja': 'ja', 'ko': 'ko'}.get(lang)
    if not tl:
        return page
    u = urllib.parse.urlparse(page)
    if u.netloc != 'github.com':
        return page
    return f'https://github-com.translate.goog{u.path}?' + urllib.parse.urlencode({'_x_tr_sl': 'auto', '_x_tr_tl': tl, '_x_tr_hl': tl})


def check(api=None, local=about.VERSION, timeout=8):
    """{'version', 'notes', 'page', 'url', 'name', 'size'} of a newer release, or None."""
    try:
        with _get(api or about.RELEASES_API, timeout) as r:
            rel = json.loads(r.read().decode('utf8'))
    except urllib.error.HTTPError as exc:
        if exc.code in (403, 429) and api is None:          # anonymous API limit (60 / hour / IP)
            info = _check_web(timeout)
            return info if newer(info['version'], local) else None
        raise
    tag = rel.get('tag_name') or rel.get('name') or ''
    if not newer(tag, local):
        return None
    zips = {a['name']: a for a in rel.get('assets', []) if a.get('name', '').lower().endswith('.zip')}
    name = _pick(list(zips), tag.lstrip('vV'))
    pick = zips.get(name)
    return {'version': tag.lstrip('vV'), 'notes': (rel.get('body') or '').strip(), 'page': rel.get('html_url') or about.RELEASES_URL,
            'url': pick and pick.get('browser_download_url'), 'name': pick and pick.get('name'), 'size': pick and pick.get('size', 0),
            'digest': pick and pick.get('digest')}


def download(url, dest, progress=None, cancel=None, timeout=20, *, expected_size=0, digest=None):
    """Replace dest only after checking the completed ZIP and available release metadata."""
    dest = pathlib.Path(dest)
    partial = None
    try:
        with _get(url, timeout) as response, tempfile.NamedTemporaryFile(
                dir=dest.parent, prefix=dest.name + '.', suffix='.part', delete=False) as out:
            partial = pathlib.Path(out.name)
            length = int(response.headers.get('Content-Length') or 0)
            total = expected_size or length
            checksum = hashlib.sha256() if digest else None
            done = 0
            while True:
                if cancel is not None and cancel.is_set():
                    raise RuntimeError('已取消')
                block = response.read(1 << 16)
                if not block:
                    break
                out.write(block)
                done += len(block)
                if checksum is not None:
                    checksum.update(block)
                if progress:
                    progress(done, total)
        if (expected_size and done != expected_size) or (length and done != length):
            raise RuntimeError('更新包下载不完整，请重试')
        if checksum is not None and 'sha256:' + checksum.hexdigest() != digest.lower():
            raise RuntimeError('更新包与 GitHub 的文件校验值不一致，请重新下载')
        if not zipfile.is_zipfile(partial):
            raise RuntimeError('下载的文件不是有效的压缩包')
        partial.replace(dest)
        return dest
    finally:
        if partial is not None:
            partial.unlink(missing_ok=True)


def app_dir():
    """Folder of the running program (the frozen exe's folder)."""
    return pathlib.Path(sys.executable).resolve().parent


def prepare(zip_path, target=None, pid=None):
    """Unpack the update next to the app and write the updater script. Returns the script path."""
    target = pathlib.Path(target or app_dir())
    stage = pathlib.Path(tempfile.mkdtemp(prefix='PS5Haptics-update-')).resolve()
    try:
        return _prepare_stage(stage, pathlib.Path(zip_path).resolve(), target.resolve(), pid or os.getpid())
    except Exception:
        shutil.rmtree(stage)
        raise


def _prepare_stage(stage, zip_path, target, pid):
    payload = stage / 'payload'
    with zipfile.ZipFile(zip_path) as z:
        for m in z.namelist():                         # no paths escaping the stage folder
            p = (payload / m).resolve()
            if not p.is_relative_to(payload):
                raise RuntimeError('更新包里有非法路径')
        z.extractall(payload)
    exe = next(iter(sorted(payload.rglob('PS5Haptics.exe'), key=lambda p: len(p.parts))), None)
    if exe is None:
        raise RuntimeError('更新包里没有 PS5Haptics.exe')
    new = exe.parent
    internal = new / '_internal'
    if not internal.is_dir():
        raise RuntimeError('更新包不完整（缺少 _internal）')
    if exe.stat().st_size <= 0 or not any(p.is_file() for p in internal.rglob('*')):
        raise RuntimeError('更新包不完整（核心程序文件为空）')
    keep_lower = {k.lower() for k in KEEP}
    manifest_entries = []
    for p in sorted(new.rglob('*')):
        if not p.is_file():
            continue
        rel = p.relative_to(new)
        if rel.parts and rel.parts[0].lower() in keep_lower:
            continue
        manifest_entries.append(rel.as_posix())
    if not manifest_entries:
        raise RuntimeError('更新包程序文件清单为空')
    manifest = stage / 'update-manifest.txt'
    manifest.write_text('\n'.join(manifest_entries) + '\n', 'utf-8')
    log = target / 'traces' / 'update-log.txt'
    q = lambda x: "'" + str(x).replace("'", "''") + "'"           # PowerShell single-quoted literal
    xd = ','.join(q(k) for k in KEEP if '.' not in k)
    xf = ','.join(q(k) for k in KEEP if '.' in k)
    script = stage / 'apply-update.ps1'
    body = f"""$ErrorActionPreference = 'Stop'
$log = {q(log)}
$new = {q(new)}
$target = {q(target)}
$manifest = {q(manifest)}
$stage = {q(stage)}
$zip = {q(zip_path)}
$releases = {q(about.RELEASES_URL)}
$appPid = {int(pid)}
$xd = @({xd}); $xf = @({xf})
""" + r"""
$targetFull = [IO.Path]::GetFullPath($target).TrimEnd('\') + '\'
$backupPrefix = [IO.Path]::GetFileName($target) + '_update_backup'
$backup = Join-Path ([IO.Path]::GetDirectoryName($target)) ($backupPrefix + '_' + (Get-Date -Format 'yyyyMMdd_HHmmssfff') + '_' + [guid]::NewGuid().ToString('N'))
$oldManifestPath = Join-Path $target 'update-manifest.txt'
$keepSet = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
foreach ($k in ($xd + $xf)) { [void]$keepSet.Add($k) }
function L($m) { try { Add-Content -LiteralPath $log -Value ((Get-Date -Format 'yyyy-MM-dd HH:mm:ss') + '  ' + $m) -Encoding UTF8 -ErrorAction SilentlyContinue } catch {} }
function Safe-Child($dir,$rel) {
    $rel = $rel.Replace('/','\')
    if ([IO.Path]::IsPathRooted($rel) -or $rel -match '[:\x00-\x1f]' -or $rel.Split('\') -match '^(\.|\.\.|)$') { throw "非法相对路径：$rel" }
    $prefix = [IO.Path]::GetFullPath($dir).TrimEnd('\') + '\'
    $cand = [IO.Path]::GetFullPath([IO.Path]::Combine($dir,$rel))
    if (-not $cand.StartsWith($prefix,[StringComparison]::OrdinalIgnoreCase)) { throw "路径越界：$rel" }
    $part = $dir
    foreach ($seg in $rel.Split('\')) {
        $part = [IO.Path]::Combine($part,$seg)
        if ([IO.File]::Exists($part) -or [IO.Directory]::Exists($part)) {
            if ([IO.File]::GetAttributes($part) -band [IO.FileAttributes]::ReparsePoint) { throw "拒绝重解析点：$part" }
        }
    }
    return $cand
}
function Test-AppTree($dir,$refDir=$null,$manifestList=@()) {
    $exe = Safe-Child $dir 'PS5Haptics.exe'
    $internal = Safe-Child $dir '_internal'
    if (-not [IO.File]::Exists($exe) -or ([IO.FileInfo]$exe).Length -lt 4096 -or -not [IO.Directory]::Exists($internal)) { return $false }
    if (-not (Get-ChildItem -LiteralPath $internal -Force -File -Recurse | Select-Object -First 1)) { return $false }
    if ($refDir -and ([IO.FileInfo]$exe).Length -ne ([IO.FileInfo](Safe-Child $refDir 'PS5Haptics.exe')).Length) { return $false }
    foreach ($rel in $manifestList) {
        $p = Safe-Child $dir $rel
        if (-not [IO.File]::Exists($p)) { return $false }
        if ($refDir -and ([IO.FileInfo]$p).Length -ne ([IO.FileInfo](Safe-Child $refDir $rel)).Length) { return $false }
    }
    return $true
}
function Copy-Tree($source,$dest) {
    $rc = @($source,$dest,'/E','/XJ','/IS','/IT','/R:2','/W:1','/NP','/NJH','/NJS','/XD') + $xd + @('/XF') + $xf
    & robocopy.exe @rc | Out-Null
    $code = $LASTEXITCODE
    if ($code -ge 8) { throw "robocopy $code : $source -> $dest" }
}
$changed = $false
$status = 1
try {
    try { [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($log)) } catch {}
    L '开始更新到新版本'
    $app = Get-Process -Id $appPid -ErrorAction SilentlyContinue
    if ($app) { $app | Wait-Process -Timeout 60 -ErrorAction SilentlyContinue }
    if ($app -and -not $app.HasExited) { throw '原程序仍在运行，已取消复制' }
    $hadManifest = [IO.File]::Exists($oldManifestPath)
    $oldList = @()
    if ($hadManifest) { $oldList = @(Get-Content -LiteralPath $oldManifestPath -Encoding UTF8 | Where-Object { $_ }) }
    $oldFiles = @($oldList | Where-Object { -not $keepSet.Contains($_.Replace('/','\').Split('\')[0]) })
    if (-not (Test-AppTree $target $null $oldFiles)) { throw '现役目录不完整，已中止；历史备份原样保留' }
    $newList = @(Get-Content -LiteralPath $manifest -Encoding UTF8 | Where-Object { $_ })
    if (-not $newList.Count -or -not (Test-AppTree $new $null $newList)) { throw '新包校验失败' }
    $newSet = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    $createdDirs = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    foreach ($rel in $newList) {
        $winRel = $rel.Replace('/','\')
        if ($keepSet.Contains($winRel.Split('\')[0])) { throw "更新清单包含保留项目：$rel" }
        [void](Safe-Child $target $rel)
        [void]$newSet.Add($winRel)
    }
    foreach ($d in (Get-ChildItem -LiteralPath $new -Directory -Force -Recurse)) {
        $rel = $d.FullName.Substring($new.Length + 1)
        if ($keepSet.Contains($rel.Split('\')[0])) { continue }
        $dst = Safe-Child $target $rel
        if (-not [IO.Directory]::Exists($dst)) { [void]$createdDirs.Add($rel) }
    }
    New-Item -Path $backup -ItemType Directory -ErrorAction Stop | Out-Null
    Copy-Tree $target $backup
    if (-not (Test-AppTree $backup $target $oldFiles)) { throw "备份校验失败，未开始覆盖：$backup" }
    $changed = $true
    Copy-Tree $new $target
    if (-not (Test-AppTree $target $new $newList)) { throw '新树清单或文件大小不符' }
    foreach ($rel in $oldFiles) {
        if ($newSet.Contains($rel.Replace('/','\'))) { continue }
        $cand = Safe-Child $target $rel
        if ([IO.File]::Exists($cand)) { [IO.File]::Delete($cand) }
    }
    [IO.File]::Copy($manifest,$oldManifestPath,$true)
    $proc = Start-Process -FilePath (Join-Path $target 'PS5Haptics.exe') -WorkingDirectory $target -PassThru -ErrorAction Stop
    if (-not $proc) { throw '未获得新版进程句柄' }
    if ($proc.WaitForExit(1500) -and $proc.ExitCode -ne 0) { throw "新版启动后异常退出：$($proc.ExitCode)" }
    $changed = $false
    $status = 0
    L '更新完成，新版已通过启动检查'
    Remove-Item -LiteralPath $backup -Recurse -Force -ErrorAction SilentlyContinue
} catch {
    L ("更新中止：" + $_.Exception.Message)
    if ($changed) {
        try {
            foreach ($rel in $newList) {
                $r = $rel.Replace('/','\')
                if ($keepSet.Contains($r.Split('\')[0])) { continue }
                $cand = Safe-Child $target $r
                if ($cand.StartsWith($targetFull,[StringComparison]::OrdinalIgnoreCase) -and -not [IO.File]::Exists((Safe-Child $backup $r)) -and [IO.File]::Exists($cand)) { [IO.File]::Delete($cand) }
            }
            foreach ($r in ($createdDirs | Sort-Object Length -Descending)) {
                $cand = Safe-Child $target $r
                if ([IO.Directory]::Exists($cand) -and -not [IO.Directory]::GetFileSystemEntries($cand).Count) { [IO.Directory]::Delete($cand,$false) }
            }
            if (-not $hadManifest -and [IO.File]::Exists($oldManifestPath)) { [IO.File]::Delete($oldManifestPath) }
            Copy-Tree $backup $target
            if (-not (Test-AppTree $target $backup $oldFiles)) { throw '还原后的程序树不完整' }
            L ("已完整回滚原版本，保留救援备份：" + $backup)
        } catch { L ("回滚未完成，备份保留在：" + $backup + "；" + $_.Exception.Message) }
    }
    if ($changed) { try { Start-Process $releases } catch { L ("请手动访问：" + $releases) } }
} finally {
    Set-Location $env:TEMP
    Remove-Item -LiteralPath $stage -Recurse -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $zip -Force -ErrorAction SilentlyContinue
}
exit $status
"""
    script.write_text(body, 'utf-8-sig')
    return script


def run_script(script):
    """Start the updater detached and hidden (it outlives this process)."""
    subprocess.Popen(['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-WindowStyle', 'Hidden', '-File', str(script)],
                     creationflags=0x00000200 | 0x08000000, close_fds=True, cwd=tempfile.gettempdir())   # NEW_PROCESS_GROUP, NO_WINDOW (a hidden console: PowerShell needs one); cwd outside the stage so it can be deleted


def start_update(zip_path):
    """Transfer ownership of the prepared files only when the helper starts."""
    script = prepare(zip_path)
    try:
        run_script(script)
    except OSError:
        shutil.rmtree(script.parent)
        raise
