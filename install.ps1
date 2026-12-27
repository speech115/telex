# Telex for Windows 10 and 11, in PowerShell:
#   irm https://raw.githubusercontent.com/speech115/telex/main/install.ps1 | iex
# The same line updates it. Nothing here needs an administrator.

function Install-Telex {
    $ErrorActionPreference = 'Stop'
    [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)  # uv names folders in UTF-8
    $repo = 'https://github.com/speech115/telex'
    $before = $env:Path
    $env:Path = "$HOME\.local\bin;$env:Path"

    if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
        Write-Host 'Installing uv, which brings the Python that Telex needs...'
        powershell -NoProfile -ExecutionPolicy Bypass -Command 'irm https://astral.sh/uv/install.ps1 | iex'
        if ($LASTEXITCODE) { throw 'uv was not installed.' }
    }

    $source = $env:TELEX_SOURCE
    if (-not $source) {
        $headers = @{ Accept = 'application/json' }
        $tag = (Invoke-RestMethod "$repo/releases/latest" -Headers $headers).tag_name
        $source = "$repo/archive/refs/tags/$tag.zip"
    }

    $telex = Join-Path (uv tool dir --bin) 'telex.exe'
    $config = if ($env:TELEX_CONFIG) { $env:TELEX_CONFIG } else { "$HOME\.config\telex.toml" }
    # Windows does not replace a program that runs.
    if ((Test-Path $telex) -and (Test-Path $config)) { & $telex stop }

    Write-Host 'Installing Telex...'
    uv tool install --quiet --force --python 3.12 "telex @ $source"
    if ($LASTEXITCODE) { throw 'Telex was not installed.' }
    $ErrorActionPreference = 'Continue'
    # With the Path of the person: uv adds its folder for good only when it is not there already.
    $uv, $with = (Get-Command uv).Source, $env:Path
    $env:Path = $before
    & $uv tool update-shell 2>&1 | Out-Null
    $env:Path = $with
    $ErrorActionPreference = 'Stop'
    & $telex --version

    if ($env:TELEX_NO_SETUP) { return }
    if (Test-Path $config) {
        & $telex skill
        & $telex start
    } else {
        & $telex setup
    }
}

Install-Telex
