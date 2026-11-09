param()

$ErrorActionPreference = 'Stop'
$projectRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).ProviderPath
$state = Join-Path $projectRoot 'data\ollama\runtime.json'
if (-not (Test-Path -LiteralPath $state)) {
    Write-Output 'LOCAL_EMBEDDINGS_NOT_RUNNING'
    exit 0
}
$saved = Get-Content -LiteralPath $state -Raw | ConvertFrom-Json
$expected = (Resolve-Path -LiteralPath $saved.executable).ProviderPath
if ([IO.Path]::GetFileName($expected) -ne 'ollama.exe') {
    throw 'Saved executable is not an Ollama runtime.'
}
$process = Get-Process -Id $saved.pid -ErrorAction SilentlyContinue
if ($process) {
    if ($process.Path -ne $expected -or $saved.executable -ne $expected) {
        throw 'Process identity changed; refusing to stop another program.'
    }
    Stop-Process -Id $process.Id
}
Remove-Item -LiteralPath $state
Write-Output 'LOCAL_EMBEDDINGS_STOPPED'
