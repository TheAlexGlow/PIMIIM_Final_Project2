param(
    [string] $ModelPath = (Join-Path $env:USERPROFILE 'Downloads\Telegram Desktop\sciaudit-work\local-model\qwen2.5-3b-instruct-q4_k_m.gguf'),
    [string] $LlamaServer = (Join-Path $env:USERPROFILE 'Downloads\Telegram Desktop\sciaudit-work\local-model\llama-b12864\llama-server.exe'),
    [int] $ModelPort = 8088,
    [int] $WebPort = 8501
)

$ErrorActionPreference = 'Stop'
$env:PHARMREF_MODEL_URL = "http://127.0.0.1:$ModelPort"
$env:PHARMREF_MODEL_ID = 'qwen2.5-3b-instruct'
$env:PYTHONUTF8 = '1'
$modelProcess = $null

function Test-ModelServer {
    try {
        $status = Invoke-RestMethod -Uri "$env:PHARMREF_MODEL_URL/health" -TimeoutSec 2
        return $status.status -eq 'ok'
    } catch {
        return $false
    }
}

if (!(Test-ModelServer)) {
    if (!(Test-Path -LiteralPath $ModelPath -PathType Leaf) -or !(Test-Path -LiteralPath $LlamaServer -PathType Leaf)) {
        throw 'Specify an existing GGUF file and llama-server.exe with -ModelPath and -LlamaServer.'
    }
    $resolvedModel = (Resolve-Path -LiteralPath $ModelPath).Path
    $resolvedServer = (Resolve-Path -LiteralPath $LlamaServer).Path
    $env:PHARMREF_MODEL_KEY = [Guid]::NewGuid().ToString('N')
    $modelArgs = @(
        '-m', ('"{0}"' -f $resolvedModel), '--host', '127.0.0.1', '--port', $ModelPort,
        '--alias', $env:PHARMREF_MODEL_ID, '--ctx-size', '2048', '--n-gpu-layers', '0',
        '--api-key', $env:PHARMREF_MODEL_KEY
    )
    $modelProcess = Start-Process -FilePath $resolvedServer -ArgumentList $modelArgs -WindowStyle Hidden -PassThru
}

Push-Location -LiteralPath $PSScriptRoot
try {
    $deadline = (Get-Date).AddSeconds(90)
    while (!(Test-ModelServer)) {
        if (($modelProcess -and $modelProcess.HasExited) -or (Get-Date) -ge $deadline) {
            throw 'The local model did not start. Check the LLama.cpp executable, model path, and port.'
        }
        Start-Sleep -Milliseconds 400
    }
    Write-Host "Open http://127.0.0.1:$WebPort in your browser."
    & python app.py --port $WebPort
} finally {
    Pop-Location
    if ($modelProcess -and !$modelProcess.HasExited) {
        Stop-Process -Id $modelProcess.Id
    }
}
