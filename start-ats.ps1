# One-time setup, then start ATS with a single double-click.
# Store local secrets in the git-ignored .env file, never in source control.
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

function Fail([string]$message) {
    Write-Host "ATS startup failed: $message" -ForegroundColor Red
    exit 1
}

function Read-Config([string]$file) {
    $settings = @{}
    if (Test-Path $file) {
        foreach ($line in (Get-Content -LiteralPath $file)) {
            if ($line -match '^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)\s*$') {
                $settings[$matches[1]] = $matches[2].Trim().Trim('"', "'")
            }
        }
    }
    return $settings
}

function Set-Config([string]$file, [string]$key, [string]$value) {
    $lines = @()
    if (Test-Path $file) {
        $lines = @(Get-Content -LiteralPath $file)
    }
    $updated = $false
    $result = @()
    foreach ($line in $lines) {
        if ($line -match ('^\s*' + [regex]::Escape($key) + '\s*=')) {
            if (-not $updated) {
                $result += "$key=$value"
                $updated = $true
            }
        } else {
            $result += $line
        }
    }
    if (-not $updated) { $result += "$key=$value" }
    [System.IO.File]::WriteAllLines($file, [string[]]$result)
}

function Stop-LegacyWorker([string]$dataDirectory) {
    $target = [regex]::Escape([IO.Path]::GetFullPath($dataDirectory))
    $pattern = '(?:^|\s)-m\s+job_hire_ai\.workers\.pipeline_worker\s+--data-dir\s+' +
        '(?:"' + $target + '"|' + $target + ')\s*$'
    try {
        $processes = Get-CimInstance Win32_Process -Filter "Name = 'python.exe'"
    } catch {
        Write-Warning "Could not inspect legacy ATS workers. The worker lock still prevents duplicates."
        return
    }
    foreach ($process in $processes) {
        if ($process.CommandLine -and $process.CommandLine -match $pattern) {
            Write-Host "Replacing the detached worker for this ATS data directory."
            Stop-Process -Id $process.ProcessId -Force -ErrorAction SilentlyContinue
        }
    }
}

try {
    if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
        Fail "uv is not installed or not in PATH."
    }
    $envPath = Join-Path $PSScriptRoot ".env"
    if (-not (Test-Path $envPath)) {
        Copy-Item (Join-Path $PSScriptRoot ".env.example") $envPath
    }
    $config = Read-Config $envPath
    if (-not (Test-Path ".venv")) {
        Write-Host "Installing ATS dependencies (first launch only)..."
        uv sync --frozen --python 3.12
        if ($LASTEXITCODE -ne 0) { Fail "Dependency installation failed." }
    }
    uv run --no-sync python -c "import psycopg" 2>$null
    if ($LASTEXITCODE -ne 0) {
        Write-Host "Installing PostgreSQL driver (first launch only)..."
        uv pip install --python .venv -r requirements-postgres.txt
        if ($LASTEXITCODE -ne 0) { Fail "PostgreSQL driver installation failed." }
    }

    if ($env:ATS_DATABASE_URL_OVERRIDE) {
        if ($env:ATS_DATABASE_URL_OVERRIDE -notmatch '^postgresql[+]psycopg://') {
            Fail "The database override must identify a PostgreSQL psycopg connection."
        }
        Write-Host "Using the configured PostgreSQL connection."
    } else {
        if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
            Fail "Docker Desktop is missing. Install/start Docker Desktop first."
        }
        docker info --format '{{.ServerVersion}}' 2>$null | Out-Null
        if ($LASTEXITCODE -ne 0) {
            Fail "Docker Desktop is not running. Start it, then open Start ATS.cmd again."
        }

        # Existing PostgreSQL volumes retain the original password even when the
        # container environment changes. Always authenticate before saving secrets.
        $password = $config["ATS_POSTGRES_PASSWORD"]
        if ([string]::IsNullOrWhiteSpace($password) -and $config["ATS_DATABASE_URL_OVERRIDE"]) {
            try {
                $savedUri = [uri]($config["ATS_DATABASE_URL_OVERRIDE"] -replace '^postgresql\+psycopg:', 'postgresql:')
                if ($savedUri.UserInfo -match '^ats:(.*)$') {
                    $password = [uri]::UnescapeDataString($matches[1])
                }
            } catch { }
        }
        $connected = $false
        for ($attempt = 1; $attempt -le 4; $attempt++) {
            if ([string]::IsNullOrWhiteSpace($password) -or $attempt -gt 1) {
                Write-Host "Enter the ORIGINAL password for the existing ats PostgreSQL database." -ForegroundColor Yellow
                $secure = Read-Host "PostgreSQL password (not displayed)" -AsSecureString
                $ptr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
                try { $password = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($ptr) }
                finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($ptr) }
            }
            if ([string]::IsNullOrWhiteSpace($password)) { Fail "Password cannot be empty." }
            if ($password -match '[#$"\x60]' -or $password.Contains([char]10) -or $password.Contains([char]13)) {
                Fail "Password contains characters requiring manual .env escaping. Existing settings were not changed."
            }
            $encoded = [uri]::EscapeDataString($password)
            $dbUrl = "postgresql+psycopg://ats:${encoded}@127.0.0.1:5433/job_hire_ai"
            $env:ATS_POSTGRES_PASSWORD = $password
            $env:ATS_DATABASE_URL_OVERRIDE = $dbUrl
            Write-Host "Starting local PostgreSQL..." -ForegroundColor Cyan
            docker compose -f "compose.postgres.yml" up -d
            if ($LASTEXITCODE -ne 0) { Fail "PostgreSQL could not start. Existing data was not reset." }

            # A new Postgres volume needs time to initialize; a connection refusal
            # is not the same as an incorrect password.
            $oldPreference = $ErrorActionPreference
            try {
                $ErrorActionPreference = "Continue"
                uv run --no-sync python scripts/check_postgres.py 2>&1 | Out-Null
                $checkExit = $LASTEXITCODE
            } finally {
                $ErrorActionPreference = $oldPreference
            }
            if ($checkExit -eq 0) {
                $connected = $true
                break
            }
            if ($checkExit -ne 2) {
                Fail "PostgreSQL did not become reachable. Check Docker Desktop/container logs; do not change the password."
            }
            Write-Host "PostgreSQL rejected the stored password. Enter the database's actual password." -ForegroundColor Yellow
        }
        if (-not $connected) { Fail "Unable to authenticate to the existing PostgreSQL database. Nothing was overwritten." }

        # Only persist verified credentials. Subsequent launches require no password input.
        Set-Config $envPath "ATS_POSTGRES_PASSWORD" $password
        Set-Config $envPath "ATS_DATABASE_URL_OVERRIDE" $dbUrl
    }

    # Enable the automatic evidence pipeline for the one-click launcher.
    $env:ATS_EMBEDDINGS_ENABLED = "true"
    $env:ATS_PROFILE_EXTRACTION_ENABLED = "true"
    $env:ATS_EVIDENCE_VALIDATION_ENABLED = "true"
    $env:ATS_MATCHING_ENABLED = "true"
    $env:ATS_SCORING_ENABLED = "true"
    $env:ATS_LLAMA_SCORING_ENABLED = "false"
    if (-not $env:OLLAMA_MODEL -and $config["OLLAMA_MODEL"] -eq "qwen2.5:0.5b") {
        $env:OLLAMA_MODEL = "llama3.2:1b"
    }

    Write-Host "Checking database schema..." -ForegroundColor Cyan
    uv run --no-sync alembic upgrade head
    if ($LASTEXITCODE -ne 0) {
        Fail "Database migration/connection failed. Existing database was not reset."
    }

    $dataDirectory = $env:ATS_DATA_DIR
    if (-not $dataDirectory) { $dataDirectory = $config["ATS_DATA_DIR"] }
    if (-not $dataDirectory) { $dataDirectory = Join-Path $PSScriptRoot "data" }
    Stop-LegacyWorker $dataDirectory

    Write-Host "Starting ATS and the automatic pipeline worker." -ForegroundColor Green
    uv run --no-sync python -m job_hire_ai.launcher
    if ($LASTEXITCODE -ne 0) { Fail "Streamlit exited with an error." }
} catch {
    Fail $_.Exception.Message
}
