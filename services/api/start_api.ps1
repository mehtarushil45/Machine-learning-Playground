Write-Host "Starting ML Platform FastAPI Backend..." -ForegroundColor Cyan
$pythonBin = if (Test-Path ".venv\Scripts\python.exe") { ".venv\Scripts\python.exe" } else { "python" }
$bindHost = if ($env:HOST) { $env:HOST } else { "127.0.0.1" }
& $pythonBin -m uvicorn app.main:app --reload --host $bindHost --port 8000
