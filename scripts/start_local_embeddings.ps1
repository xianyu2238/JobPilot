param(
    [ValidateRange(1024, 65535)][int]$Port = 11435,
    [string]$OllamaExecutable = '',
    [switch]$Foreground
)

$ErrorActionPreference = 'Stop'
$projectRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).ProviderPath
$portable = Join-Path $projectRoot '.tools\ollama-v0.40.15\ollama.exe'
if ($OllamaExecutable) {
    $executable = (Resolve-Path -LiteralPath $OllamaExecutable).ProviderPath
} elseif (Test-Path -LiteralPath $portable -PathType Leaf) {
    $executable = $portable
} else {
    $executable = (Get-Command ollama.exe -ErrorAction Stop).Source
}
$models = Join-Path $projectRoot 'data\ollama\models'
$logs = Join-Path $projectRoot 'data\ollama\logs'
$state = Join-Path $projectRoot 'data\ollama\runtime.json'
if (-not (Test-Path -LiteralPath $executable -PathType Leaf)) {
    throw 'Ollama runtime missing. Install Ollama or supply -OllamaExecutable.'
}
New-Item -ItemType Directory -Path $models, $logs -Force | Out-Null
$address = "http://127.0.0.1:$Port"
try {
    $running = Invoke-RestMethod -Uri "$address/api/version" -TimeoutSec 3
} catch {
    $running = $null
}
if ($running) {
    if (-not (Test-Path -LiteralPath $state)) {
        throw 'Port already serves another runtime; refusing to replace it.'
    }
    $saved = Get-Content -LiteralPath $state -Raw | ConvertFrom-Json
    $existing = Get-Process -Id $saved.pid -ErrorAction SilentlyContinue
    if (-not $existing -or $existing.Path -ne $executable -or $saved.port -ne $Port) {
        throw 'Existing server is not owned by this project startup script.'
    }
    Write-Output "LOCAL_EMBEDDINGS_RUNNING: $address, version $($running.version)"
    exit 0
}

# Process-local settings are inherited by this child only, not saved globally.
$env:OLLAMA_HOST = $address
$env:OLLAMA_MODELS = $models
$env:OLLAMA_NUM_PARALLEL = '1'
$env:OLLAMA_MAX_LOADED_MODELS = '1'
$env:OLLAMA_CONTEXT_LENGTH = '8192'
if ($Foreground) {
    & $executable serve
    exit $LASTEXITCODE
}
$process = Start-Process -FilePath $executable -ArgumentList 'serve' -WorkingDirectory (Split-Path -Parent $executable) -WindowStyle Hidden -PassThru `
    -RedirectStandardOutput (Join-Path $logs 'server.stdout.log') -RedirectStandardError (Join-Path $logs 'server.stderr.log')
@{ pid = $process.Id; port = $Port; executable = $executable; model_directory = $models } |
    ConvertTo-Json | Set-Content -LiteralPath $state -Encoding UTF8
for ($attempt = 0; $attempt -lt 30; $attempt++) {
    Start-Sleep -Seconds 1
    if ($process.HasExited) {
        throw 'Local Ollama exited. Check data/ollama/logs/server.stderr.log.'
    }
    try {
        $ready = Invoke-RestMethod -Uri "$address/api/version" -TimeoutSec 2
    } catch {
        continue
    }
    Write-Output "LOCAL_EMBEDDINGS_STARTED: $address, version $($ready.version)"
    Write-Output "MODELS_DIRECTORY: $models"
    exit 0
}
throw 'Local server startup timed out. Check the project logs before restarting.'
