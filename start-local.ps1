$projectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$pythonPath = Join-Path $projectRoot '.venv\Scripts\python.exe'
$dataDirectory = Join-Path $projectRoot 'data'
$apiLog = Join-Path $projectRoot 'data\api.log'
$apiErrorLog = Join-Path $projectRoot 'data\api.err.log'
$frontendLog = Join-Path $projectRoot 'data\frontend.log'
$frontendErrorLog = Join-Path $projectRoot 'data\frontend.err.log'

if (-not (Test-Path $pythonPath)) {
  Write-Error 'Python virtual environment not found. Install backend/requirements.txt first.'
  exit 1
}

New-Item -ItemType Directory -Force -Path $dataDirectory | Out-Null

# Long model reviews must not remain attached to the browser request. Preserve
# an explicit operator override, but make the supported local launch durable.
if ([string]::IsNullOrWhiteSpace($env:CATTI_TASK_MODE)) {
  $env:CATTI_TASK_MODE = 'embedded'
}
if ([string]::IsNullOrWhiteSpace($env:CATTI_EMBEDDED_WORKER)) {
  $env:CATTI_EMBEDDED_WORKER = '1'
}

function Test-LocalPort([int]$Port) {
  return $null -ne (Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue | Select-Object -First 1)
}

if (-not (Test-LocalPort 8000)) {
  Start-Process -FilePath $pythonPath -ArgumentList '-m','uvicorn','backend.app:app','--host','127.0.0.1','--port','8000' -WorkingDirectory $projectRoot -WindowStyle Hidden -RedirectStandardOutput $apiLog -RedirectStandardError $apiErrorLog
}

if (-not (Test-LocalPort 3000)) {
  $npmPath = (Get-Command npm.cmd -ErrorAction Stop).Source
  Start-Process -FilePath $npmPath -ArgumentList 'run','dev','--','--host','127.0.0.1','--port','3000' -WorkingDirectory $projectRoot -WindowStyle Hidden -RedirectStandardOutput $frontendLog -RedirectStandardError $frontendErrorLog
}

$deadline = (Get-Date).AddSeconds(25)
while ((Get-Date) -lt $deadline -and (-not (Test-LocalPort 3000) -or -not (Test-LocalPort 8000))) {
  Start-Sleep -Milliseconds 250
}

if (-not (Test-LocalPort 8000)) {
  Write-Error "Backend failed to start. See $apiErrorLog"
  exit 1
}
if (-not (Test-LocalPort 3000)) {
  Write-Error "Frontend failed to start. See $frontendErrorLog"
  exit 1
}

Write-Host 'CATTI platform is running:' -ForegroundColor Green
Write-Host '  Web: http://localhost:3000/'
Write-Host '  API: http://localhost:8000/'
