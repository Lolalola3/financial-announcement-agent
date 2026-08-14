param(
    [int]$ApiPort = 8765,
    [int]$UiPort = 8766,
    [string]$DataDir = "data/demo-streamlit"
)

$ErrorActionPreference = "Stop"
$projectRoot = Split-Path -Parent $PSScriptRoot
$resolvedDataDir = Join-Path $projectRoot $DataDir
$env:ANNOUNCEMENT_AGENT_DATA_DIR = $resolvedDataDir
$env:ANNOUNCEMENT_AGENT_DB = Join-Path $resolvedDataDir "announcement_agent.db"
$env:ANNOUNCEMENT_AGENT_RETRIEVAL_DB = Join-Path $resolvedDataDir "retrieval.db"
$env:ANNOUNCEMENT_AGENT_LLM_MODE = "replay"
$env:ANNOUNCEMENT_AGENT_SOURCE_ENABLED = "0"
$env:ANNOUNCEMENT_AGENT_API_URL = "http://127.0.0.1:$ApiPort"

Push-Location $projectRoot
try {
    uv sync --frozen --extra ui --inexact | Out-Host
    uv run announcement-agent demo --offline | Out-Host
    uv run announcement-agent retrieval-build `
        --core-database $env:ANNOUNCEMENT_AGENT_DB `
        --index-database $env:ANNOUNCEMENT_AGENT_RETRIEVAL_DB `
        --tokenizer bigram | Out-Host

    $apiExecutable = Join-Path $projectRoot ".venv/Scripts/uvicorn.exe"
    $streamlitExecutable = Join-Path $projectRoot ".venv/Scripts/streamlit.exe"
    $apiServer = Start-Process -FilePath $apiExecutable -ArgumentList @(
        "app.api.main:app", "--host", "127.0.0.1", "--port", $ApiPort.ToString(),
        "--log-level", "warning"
    ) -PassThru -WindowStyle Hidden
    $uiServer = $null
    try {
        $apiReady = $false
        foreach ($attempt in 1..60) {
            try {
                $health = Invoke-RestMethod -Uri "$env:ANNOUNCEMENT_AGENT_API_URL/health" `
                    -TimeoutSec 2
                $apiReady = $true
                break
            } catch {
                Start-Sleep -Milliseconds 250
            }
        }
        if (-not $apiReady) {
            throw "FastAPI demo did not become ready"
        }

        $uiServer = Start-Process -FilePath $streamlitExecutable -ArgumentList @(
            "run", "app/ui/streamlit_app.py",
            "--server.address", "127.0.0.1", "--server.port", $UiPort.ToString(),
            "--server.headless", "true", "--browser.gatherUsageStats", "false"
        ) -PassThru -WindowStyle Hidden
        $uiReady = $false
        foreach ($attempt in 1..80) {
            try {
                $response = Invoke-WebRequest -Uri "http://127.0.0.1:$UiPort/_stcore/health" `
                    -TimeoutSec 2 -UseBasicParsing
                if ($response.StatusCode -eq 200) {
                    $uiReady = $true
                    break
                }
            } catch {
                Start-Sleep -Milliseconds 250
            }
        }
        if (-not $uiReady) {
            throw "Streamlit demo did not become ready"
        }
        Write-Host "API health:" ($health | ConvertTo-Json -Compress)
        Write-Host "Streamlit health: OK"
        Write-Host "Open UI: http://127.0.0.1:$UiPort"
    } finally {
        if ($null -ne $uiServer -and -not $uiServer.HasExited) {
            Stop-Process -Id $uiServer.Id
            $uiServer.WaitForExit()
        }
        if ($null -ne $apiServer -and -not $apiServer.HasExited) {
            Stop-Process -Id $apiServer.Id
            $apiServer.WaitForExit()
        }
    }
} finally {
    Pop-Location
}
