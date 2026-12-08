# 修复旧版本下载文件名：旧版把 MP4(512k) / MP4HV(1000k) 误标为 360P
# 这些文件实际是 480P（852x480 或 720x480），统一改名为 [MV 480P]
param(
    [string]$Dir = (Join-Path $HOME 'Music')
)

$files = Get-ChildItem -LiteralPath $Dir -Recurse -File -Filter '*[MV 360P]*.mp4' -ErrorAction SilentlyContinue
$count = 0
foreach ($f in $files) {
    $newName = $f.Name -replace '\[MV 360P\]', '[MV 480P]'
    if ($newName -eq $f.Name) { continue }
    $target = Join-Path $f.DirectoryName $newName
    if (Test-Path -LiteralPath $target) {
        Write-Warning "目标已存在，跳过：$target"
        continue
    }
    Rename-Item -LiteralPath $f.FullName -NewName $newName
    $count++
}

Write-Host "已重命名 $count 个文件：$Dir"
