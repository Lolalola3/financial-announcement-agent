param(
    [int]$Port = 8765,
    [string]$DataDir = "data/demo-api"
)

$ErrorActionPreference = "Stop"
$projectRoot = Split-Path -Parent $PSScriptRoot
$resolvedDataDir = Join-Path $projectRoot $DataDir
$env:ANNOUNCEMENT_AGENT_DATA_DIR = $resolvedDataDir
$env:ANNOUNCEMENT_AGENT_DB = Join-Path $resolvedDataDir "announcement_agent.db"
$env:ANNOUNCEMENT_AGENT_LLM_MODE = "replay"
$env:ANNOUNCEMENT_AGENT_SOURCE_ENABLED = "0"

Push-Location $projectRoot
try {
    uv run announcement-agent demo --offline | Out-Host
    $server = Start-Process -FilePath "uv" -ArgumentList @(
        "run", "uvicorn", "app.api.main:app", "--host", "127.0.0.1",
        "--port", $Port.ToString(), "--log-level", "warning"
    ) -PassThru -WindowStyle Hidden
    try {
        $baseUrl = "http://127.0.0.1:$Port"
        $ready = $false
        foreach ($attempt in 1..40) {
            try {
                $health = Invoke-RestMethod -Uri "$baseUrl/health" -TimeoutSec 2
                $ready = $true
                break
            } catch {
                Start-Sleep -Milliseconds 250
            }
        }
        if (-not $ready) {
            throw "FastAPI demo did not become ready"
        }
        Write-Host "Health:" ($health | ConvertTo-Json -Compress)
        Write-Host "Announcements:" ((Invoke-RestMethod -Uri "$baseUrl/announcements?limit=5") | ConvertTo-Json -Depth 5)
        Write-Host "OpenAPI: $baseUrl/docs"
    } finally {
        if ($null -ne $server -and -not $server.HasExited) {
            Stop-Process -Id $server.Id
            $server.WaitForExit()
        }
    }
} finally {
    Pop-Location
}
