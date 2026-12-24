$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
python -m PyInstaller --noconfirm --clean --onefile --windowed `
  --name MuzLead `
  --icon "assets\app.ico" `
  --add-data "assets\app.ico;assets" `
  --add-data "muzlead_data\cities_ru.json;muzlead_data" `
  --hidden-import websockets.sync.client `
  --collect-submodules websockets `
  --collect-all httpx `
  --paths . `
  main.py
Write-Host "Готово: dist\MuzLead.exe"

