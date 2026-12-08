$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

python -m PyInstaller `
  --noconfirm `
  --clean `
  --windowed `
  --onefile `
  --name "酷我控制器" `
  main.py

Write-Host ""
Write-Host "构建完成：$PSScriptRoot\dist\酷我控制器.exe"
