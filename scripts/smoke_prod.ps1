<#
.SYNOPSIS
    Smoke test of the prod + observability profiles (L-04).
.DESCRIPTION
    Runs in its own Compose project (investai-prod-smoke) with throwaway secrets and two web
    processes, then removes that project and its volumes. It never touches the dev project.
    Secret values are never printed. Exits 1 on the first failed assertion.
#>

[CmdletBinding()]
param(
    [switch]$Metrics
)

# Native tools write progress to stderr; failures are detected through exit codes instead.
$ErrorActionPreference = "Continue"

$Project = "investai-prod-smoke"
$ComposeBase = @("compose", "-p", $Project, "--profile", "prod", "--profile", "observability")
$ResidentServices = @(
    "db", "redis", "backend", "taskiq-worker", "frontend", "prometheus", "grafana"
)

function Invoke-Compose {
    & docker @ComposeBase @args
}

function Assert-That([bool]$Condition, [string]$Message) {
    if (-not $Condition) { throw "FAIL: $Message" }
    Write-Host "ok: $Message" -ForegroundColor Green
}

function New-RandomHex([int]$Bytes) {
    $buffer = New-Object byte[] $Bytes
    $generator = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    $generator.GetBytes($buffer)
    $generator.Dispose()
    return -join ($buffer | ForEach-Object { $_.ToString("x2") })
}

function Wait-Until([scriptblock]$Probe, [int]$TimeoutSeconds = 60) {
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    do {
        if (& $Probe) { return $true }
        Start-Sleep -Seconds 5
    } while ((Get-Date) -lt $deadline)
    return $false
}

function Get-HttpStatus([string]$Url) {
    try {
        return [int](Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 10).StatusCode
    } catch {
        if ($_.Exception.Response) { return [int]$_.Exception.Response.StatusCode }
        return 0
    }
}

function Get-ServiceStates {
    $states = @{}
    foreach ($line in (Invoke-Compose ps -a --format "{{.Service}}|{{.State}}|{{.Health}}|{{.ExitCode}}")) {
        $parts = $line -split "\|"
        $states[$parts[0]] = @{ State = $parts[1]; Health = $parts[2]; ExitCode = $parts[3] }
    }
    return $states
}

function Invoke-PromQuery([string]$Query) {
    $escaped = [uri]::EscapeDataString($Query)
    $raw = (Invoke-Compose exec -T prometheus wget -qO- "http://127.0.0.1:9090/api/v1/query?query=$escaped" 2>$null) -join ""
    if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($raw)) { return $null }
    return ($raw | ConvertFrom-Json)
}

if ([string]::IsNullOrWhiteSpace($env:GRAFANA_ADMIN_PASSWORD) -or $env:GRAFANA_ADMIN_PASSWORD -eq "admin") {
    Write-Host "FAIL: GRAFANA_ADMIN_PASSWORD must be set (and not 'admin') for prod." -ForegroundColor Red
    exit 1
}

# Ephemeral values. The database password carries URI reserved characters on purpose (R17).
$Ephemeral = @{
    POSTGRES_PASSWORD          = "p@ss:w/rd#%" + (New-RandomHex 12)
    JWT_SECRET_KEY             = New-RandomHex 32
    SECRET_VAULT_KEKS          = "smoke:" + [Convert]::ToBase64String([Text.Encoding]::ASCII.GetBytes((New-RandomHex 16)))
    SECRET_VAULT_ACTIVE_KEK_ID = "smoke"
    METRICS_SCRAPE_TOKEN       = New-RandomHex 24
    WEB_CONCURRENCY            = "2"
}
$Previous = @{}
$ExitCode = 0

Push-Location (Split-Path -Parent $PSScriptRoot)
try {
    foreach ($name in $Ephemeral.Keys) {
        $Previous[$name] = [Environment]::GetEnvironmentVariable($name, "Process")
        [Environment]::SetEnvironmentVariable($name, $Ephemeral[$name], "Process")
    }

    # 1. Build and start; every resident service healthy, migrator completed.
    Invoke-Compose build
    Assert-That ($LASTEXITCODE -eq 0) "images build"
    Invoke-Compose up -d --wait --wait-timeout 360
    Assert-That ($LASTEXITCODE -eq 0) "stack starts and becomes healthy"
    $states = Get-ServiceStates
    Assert-That ($states["migrator"].State -eq "exited" -and $states["migrator"].ExitCode -eq "0") "migrator exited with code 0"
    foreach ($service in $ResidentServices) {
        Assert-That ($states[$service].Health -eq "healthy") "$service is healthy"
    }

    $published = Invoke-Compose port frontend 8080
    $frontendUrl = "http://127.0.0.1:" + ($published -split ":")[-1]
    Assert-That ((Get-HttpStatus "$frontendUrl/") -eq 200) "nginx serves the SPA"
    Assert-That ((Get-HttpStatus "$frontendUrl/metrics") -eq 403) "nginx blocks /metrics"

    # 2. Nginx resolves the backend again after it is recreated (R12).
    $nginxConfig = (Invoke-Compose exec -T frontend nginx -T 2>$null) -join "`n"
    Assert-That ($nginxConfig -match "resolver 127\.0\.0\.11") "nginx declares the Docker resolver"
    $frontendId = Invoke-Compose ps -q frontend
    $startedBefore = & docker inspect --format "{{.State.StartedAt}}" $frontendId
    Invoke-Compose up -d --wait --wait-timeout 360 --force-recreate --no-deps backend
    Assert-That ($LASTEXITCODE -eq 0) "backend recreated"
    Assert-That (Wait-Until { (Get-HttpStatus "$frontendUrl/health/liveness") -eq 200 }) "proxy reaches the recreated backend"
    $startedAfter = & docker inspect --format "{{.State.StartedAt}}" $frontendId
    Assert-That ($startedBefore -eq $startedAfter) "frontend was not restarted"

    # 3. The data layer has no route out (I9). A literal address avoids depending on DNS.
    $watch = [System.Diagnostics.Stopwatch]::StartNew()
    Invoke-Compose exec -T db wget -q -T 5 -O /dev/null http://1.1.1.1/ 2>$null
    $egressExit = $LASTEXITCODE
    $watch.Stop()
    Assert-That ($egressExit -ne 0 -and $watch.Elapsed.TotalSeconds -lt 10) "db cannot reach the internet"

    # 4. Production fails closed on the development database password (D15).
    $output = (Invoke-Compose run --rm --no-deps -e POSTGRES_PASSWORD=postgres backend python -c "import app.core.config" 2>&1 | Out-String)
    Assert-That ($LASTEXITCODE -ne 0 -and $output -match "not allowed in production") "default password is rejected in production"

    if ($Metrics) {
        # 5. Multiprocess RED monotonicity (I6), market freshness gauges, and Grafana provisioning (T-1.2.4).
        for ($i = 0; $i -lt 10; $i++) {
            $reqParams = @{
                Uri             = "$frontendUrl/api/v1/market/freshness"
                UseBasicParsing = $true
                TimeoutSec      = 10
            }
            if ($PSVersionTable.PSVersion.Major -lt 6) {
                $reqParams["DisableKeepAlive"] = $true
            } else {
                $reqParams["Headers"] = @{ Connection = "close" }
            }
            $resp = Invoke-WebRequest @reqParams
            Assert-That ([int]$resp.StatusCode -eq 200) "freshness endpoint request $($i + 1)/10 returns 200"
        }

        $promFreshnessOk = Wait-Until {
            $countRes = Invoke-PromQuery 'sum(http_requests_total{path="/api/v1/market/freshness"})'
            if (-not $countRes -or $countRes.data.result.Count -eq 0) { return $false }
            if ([double]$countRes.data.result[0].value[1] -lt 10) { return $false }

            $resetsRes = Invoke-PromQuery 'sum(resets(http_requests_total{path="/api/v1/market/freshness"}[5m]))'
            if (-not $resetsRes -or $resetsRes.data.result.Count -eq 0) { return $false }

            $freshRes = Invoke-PromQuery 'market_data_freshness_state'
            if (-not $freshRes) { return $false }
            $feeds = @($freshRes.data.result | ForEach-Object { $_.metric.feed })
            return ($feeds -contains "quotes") -and ($feeds -contains "fx")
        } 75
        Assert-That $promFreshnessOk "Prometheus scraped >= 10 freshness requests, monotonic series, and quotes/fx freshness"

        $resetsFinal = Invoke-PromQuery 'sum(resets(http_requests_total{path="/api/v1/market/freshness"}[5m]))'
        Assert-That ($resetsFinal -and $resetsFinal.data.result.Count -gt 0 -and [double]$resetsFinal.data.result[0].value[1] -eq 0) "http_requests_total counter resets == 0 across multiprocess scrapes (I6)"

        $grafanaPublished = Invoke-Compose port grafana 3000
        $grafanaUrl = "http://127.0.0.1:" + ($grafanaPublished -split ":")[-1]
        $basicRaw = [Text.Encoding]::ASCII.GetBytes("admin:" + $env:GRAFANA_ADMIN_PASSWORD)
        $grafanaHeaders = @{ Authorization = "Basic " + [Convert]::ToBase64String($basicRaw) }

        $dashResp = Invoke-WebRequest -Uri "$grafanaUrl/api/dashboards/uid/investai-red-v1" -Headers $grafanaHeaders -UseBasicParsing -TimeoutSec 10
        Assert-That ([int]$dashResp.StatusCode -eq 200) "Grafana provisioned dashboard investai-red-v1 returns 200"
        $dsResp = Invoke-WebRequest -Uri "$grafanaUrl/api/datasources/uid/investai-prometheus" -Headers $grafanaHeaders -UseBasicParsing -TimeoutSec 10
        Assert-That ([int]$dsResp.StatusCode -eq 200) "Grafana provisioned datasource investai-prometheus returns 200"
    }

    Write-Host "Smoke test passed." -ForegroundColor Green
} catch {
    Write-Host $_.Exception.Message -ForegroundColor Red
    $ExitCode = 1
    Invoke-Compose ps -a --format "table {{.Service}}\t{{.Status}}"
} finally {
    Invoke-Compose down --remove-orphans
    $volumes = & docker volume ls -q --filter "label=com.docker.compose.project=$Project"
    foreach ($volume in $volumes) { & docker volume rm $volume | Out-Null }
    foreach ($name in $Previous.Keys) {
        [Environment]::SetEnvironmentVariable($name, $Previous[$name], "Process")
    }
    Pop-Location
}

exit $ExitCode
