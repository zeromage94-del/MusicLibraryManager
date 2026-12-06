#Requires -Version 5.1
param([switch]$SkipInstaller, [switch]$SkipTests)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
Set-StrictMode -Version Latest
$root = (Resolve-Path $PSScriptRoot).Path
Set-Location $root
New-Item -ItemType Directory -Force -Path (Join-Path $root 'release') | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $root 'build') | Out-Null
$env:PYTHONUTF8 = '1'

function RunPython {
    & python @args
    if ($LASTEXITCODE -ne 0) { throw "Falha Python exit=${LASTEXITCODE}: $($args -join ' ')" }
}

$ver = (& python -c 'import sys; print(str(sys.version_info[0]) + chr(46) + str(sys.version_info[1]))')
if ($LASTEXITCODE -ne 0 -or [version]$ver.Trim() -lt [version]'3.11') { throw 'Execute com Python 3.11 ou superior no Windows.' }

if ($SkipTests) {
  Write-Host '1/5 - Testes unitarios: pulados (ja rodaram no CI)'
} else {
  Write-Host '1/5 - Testes unitarios'
  RunPython -m unittest discover -s . -p "test_*.py" -q
}

Write-Host '2/5 - Compilando ZeroMusic.exe (motor TIDAL + Web 100% embutido)'
$tiddlExtra = @('--collect-all', 'click', '--collect-all', 'rich')
& python -c "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec('typer') else 1)"
if ($LASTEXITCODE -eq 0) { $tiddlExtra += @('--collect-all', 'typer') }

RunPython -m PyInstaller --noconfirm --clean --onedir --windowed --name ZeroMusic `
  --collect-all keyring --collect-submodules keyring.backends `
  --collect-all tiddl @tiddlExtra `
  --collect-all yt_dlp --collect-data yt_dlp `
  --collect-all mutagen --collect-all soundfile --collect-all certifi --collect-all pykakasi `
  --distpath dist --workpath build/gui --specpath build/specs app.py

$bin = Join-Path $root 'dist/ZeroMusic'
$internal = Join-Path $bin '_internal'
if (-not (Test-Path (Join-Path $bin 'ZeroMusic.exe'))) { throw 'Ausente: ZeroMusic.exe' }

Write-Host '3/5 - Embutindo FFmpeg/FFprobe dentro de _internal (raiz limpa com apenas ZeroMusic.exe)'
$ffExe   = Get-Command ffmpeg.exe  -ErrorAction SilentlyContinue
$ffProbe = Get-Command ffprobe.exe -ErrorAction SilentlyContinue
if ($null -eq $ffExe) { throw 'ffmpeg.exe nao encontrado no PATH; instale antes de empacotar (choco install ffmpeg).' }
Copy-Item $ffExe.Source $internal -Force
if ($ffProbe) { Copy-Item $ffProbe.Source $internal -Force }

if (Test-Path 'README_WINDOWS.md') { Copy-Item 'README_WINDOWS.md' (Join-Path $bin 'LEIA-ME.txt') -Force }
if (Test-Path 'TERCEIROS.md') { Copy-Item 'TERCEIROS.md' (Join-Path $bin 'TERCEIROS.md') -Force }
RunPython collect_licenses.py

Write-Host '4/5 - Verificacao do executavel congelado'
# ZeroMusic.exe e --windowed: o operador & nao espera o processo terminar (e $LASTEXITCODE fica velho).
# Sem esperar, o ZIP portatil era montado com o EXE ainda aberto -> arquivos travados e build quebrado.
$chk = Start-Process -FilePath (Join-Path $bin 'ZeroMusic.exe') -ArgumentList '--build-check' -Wait -PassThru -WindowStyle Hidden
if ($chk.ExitCode -ne 0) { throw "ZeroMusic.exe --build-check falhou (exit=$($chk.ExitCode))" }
Get-Process -Name ZeroMusic -ErrorAction SilentlyContinue | Wait-Process -Timeout 30 -ErrorAction SilentlyContinue
Write-Host 'Build-check OK'

Write-Host '5/5 - Gerando ZIP Portatil + Instalador Setup v1.5.1'
Get-ChildItem release/MusicLibraryManager_* -ErrorAction SilentlyContinue | Remove-Item -Force
$portable = Join-Path $root 'release/ZeroMusic_Portatil_v1.5.1_Windows_x64.zip'
if (Test-Path $portable) { Remove-Item $portable -Force }
Compress-Archive -Path $bin -DestinationPath $portable -CompressionLevel Optimal

if (-not $SkipInstaller) {
   $iscc = Get-Command ISCC.exe -ErrorAction SilentlyContinue
   if ($null -eq $iscc) {
     $inno = @(
       (Join-Path ${env:ProgramFiles(x86)} 'Inno Setup 6/ISCC.exe'),
       (Join-Path $env:ProgramFiles 'Inno Setup 6/ISCC.exe')
     ) | Where-Object { Test-Path $_ } | Select-Object -First 1
     if (-not $inno) { throw 'Inno Setup nao encontrado. Execute: choco install innosetup -y' }
     $isccPath = $inno
   } else { $isccPath = $iscc.Source }
   & $isccPath 'packaging/ZeroMusic.iss'
   if ($LASTEXITCODE -ne 0) { throw 'Falha Inno Setup' }
   $setup = Join-Path $root 'release/ZeroMusic_Setup_v1.5.1_Windows_x64.exe'
   if (-not (Test-Path $setup)) { throw 'Setup.exe nao gerado' }
}
Get-ChildItem release/* | ForEach-Object { Write-Host ($_.Name + ': ' + $_.Length + ' bytes') }
