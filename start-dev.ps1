$ErrorActionPreference = "Stop"
$Root    = $PSScriptRoot
$Backend = Join-Path $Root "backend"
$Docs    = Join-Path $Root "docs"
$Py      = Join-Path $Backend "venv\Scripts\python.exe"

# 1. Database
Set-Location $Root
docker compose --env-file backend\.env up -d db
Write-Host "Waiting for the database to be healthy..."
$dbId = (docker compose --env-file backend\.env ps -q db | Select-Object -First 1)
do {
    Start-Sleep -Seconds 2
    $status = docker inspect --format "{{.State.Health.Status}}" $dbId
} while ($status -ne "healthy")

# 2. Free the ports
foreach ($port in 8001, 5500) {
    Get-NetTCPConnection -LocalPort $port -ErrorAction SilentlyContinue |
        ForEach-Object { Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue }
}

# 3. Migrations
Set-Location $Backend
& $Py -m alembic upgrade head
if ($LASTEXITCODE -ne 0) { throw "Alembic migration failed" }

# 4. Servers
$be = Start-Process $Py -ArgumentList "-m","uvicorn","app.main:app","--host","0.0.0.0","--port","8001","--reload" `
        -WorkingDirectory $Backend -PassThru -NoNewWindow
$fe = Start-Process $Py -ArgumentList "-m","http.server","5500","--bind","0.0.0.0" `
        -WorkingDirectory $Docs -PassThru -NoNewWindow

Write-Host ""
Write-Host "Storefront:  http://127.0.0.1:5500"
Write-Host "Admin Panel: http://127.0.0.1:5500/admin.html"
Write-Host "API Docs:    http://127.0.0.1:8001/docs"
Write-Host "Press Ctrl+C to stop both servers."

try   { Wait-Process -Id $be.Id, $fe.Id }
finally {
    taskkill /PID $be.Id /T /F 2>$null | Out-Null
    taskkill /PID $fe.Id /T /F 2>$null | Out-Null
    Write-Host "Servers stopped. The database container is still running."
}