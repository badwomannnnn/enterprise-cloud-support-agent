param(
    [string]$BaseUrl = 'http://127.0.0.1:8010'
)

$ErrorActionPreference = 'Stop'
$BaseUrl = $BaseUrl.TrimEnd('/')

function Invoke-Day2Api {
    param(
        [string]$Method,
        [string]$Path,
        [int]$ExpectedStatus,
        [hashtable]$Body
    )

    $request = @{
        Uri = $BaseUrl + $Path
        Method = $Method
        UseBasicParsing = $true
        TimeoutSec = 10
    }
    if ($null -ne $Body) {
        $request.ContentType = 'application/json; charset=utf-8'
        $request.Body = [System.Text.Encoding]::UTF8.GetBytes(($Body | ConvertTo-Json -Depth 8 -Compress))
    }

    $response = $null
    try {
        $response = Invoke-WebRequest @request
        $status = [int]$response.StatusCode
    }
    catch {
        if ($null -eq $_.Exception.Response) {
            throw "Cannot reach $BaseUrl. Start the Day 2 API first. $($_.Exception.Message)"
        }
        $status = [int]$_.Exception.Response.StatusCode
    }
    if ($status -ne $ExpectedStatus) {
        throw "$Method $Path returned HTTP $status. Expected HTTP $ExpectedStatus."
    }

    $data = $null
    if ($null -ne $response) {
        $data = $response.Content | ConvertFrom-Json
    }
    return @{ Status = $status; Data = $data }
}

function Assert-Day2 {
    param([bool]$Passed, [string]$Message)
    if (-not $Passed) {
        throw "FAIL: $Message"
    }
    Write-Host "PASS: $Message"
}

$catalog = (Invoke-Day2Api GET '/api/v1/intake/catalog' 200).Data
$department = @($catalog.departments | Where-Object { $_.id -eq 'dept-dev' })
$person = @($catalog.users | Where-Object { $_.id -eq 'user-dev' })
$asset = @($catalog.archives | Where-Object { $_.id -eq 'asset-chat-api' })
Assert-Day2 ($department.Count -eq 1 -and $person.Count -eq 1 -and $asset.Count -eq 1 -and
    $department[0].id -in $person[0].department_ids -and
    $asset[0].id -in $person[0].archive_ids -and
    $asset[0].department_id -eq $department[0].id) 'Master data: user, department and archive are linked by ID.'

$directory = (Invoke-Day2Api GET '/api/v1/intake/options' 200).Data
Assert-Day2 ('user-dev' -in @($directory.users.user_id)) 'Demo directory contains user-dev.'

$auto = (Invoke-Day2Api GET '/api/v1/intake/options?user_id=user-dev' 200).Data
Assert-Day2 ($auto.department_id -eq 'dept-dev' -and $auto.department_source -eq 'AUTO' -and
    @($auto.archives.id).Count -eq 1 -and $auto.archives[0].id -eq 'asset-chat-api') 'AUTO: user-dev -> dept-dev -> asset-chat-api.'

$unknown = (Invoke-Day2Api GET '/api/v1/intake/options?user_id=user-unknown' 200).Data
Assert-Day2 ($null -eq $unknown.department_id -and $unknown.department_source -eq 'UNRESOLVED' -and
    @($unknown.archives).Count -eq 0) 'UNRESOLVED: no department and no selectable archive.'

$manual = (Invoke-Day2Api GET '/api/v1/intake/options?user_id=user-unknown&department_id=dept-ops' 200).Data
Assert-Day2 ($manual.department_id -eq 'dept-ops' -and $manual.department_source -eq 'MANUAL' -and
    $manual.archives[0].id -eq 'asset-prod-gateway') 'MANUAL: dept-ops -> asset-prod-gateway.'

$key = 'day2-check-' + [guid]::NewGuid().ToString('N')
$body = @{
    request_key = $key
    user_id = 'user-dev'
    archive_id = 'asset-chat-api'
    severity = 'MEDIUM'
    occurred_at = (Get-Date).ToUniversalTime().ToString('o')
    description = 'Demo: intermittent HTTP 429. Contact demo@example.test.'
}
Write-Host "Request key: $key"

$created = (Invoke-Day2Api POST '/api/v1/reports' 201 -Body $body).Data
Assert-Day2 (-not [string]::IsNullOrWhiteSpace($created.report_id) -and
    $created.archive_status -eq 'PENDING' -and
    $created.description -notlike '*demo@example.test*') "HTTP 201: created $($created.report_id), PENDING, contact masked."

$replay = (Invoke-Day2Api POST '/api/v1/reports' 200 -Body $body).Data
Assert-Day2 ($created.report_id -eq $replay.report_id -and
    $created.created_at -eq $replay.created_at) "HTTP 200: original report $($replay.report_id) returned."

$lookupPath = "/api/v1/reports?user_id=user-dev&request_key=$key"
$listed = (Invoke-Day2Api GET $lookupPath 200).Data
Assert-Day2 ($listed.total -eq 1 -and @($listed.items).Count -eq 1 -and
    $listed.items[0].report_id -eq $created.report_id) "GET reports: total=$($listed.total), same report ID."

$conflict = $body.Clone()
$conflict.severity = 'HIGH'
Invoke-Day2Api POST '/api/v1/reports' 409 -Body $conflict | Out-Null
$after = (Invoke-Day2Api GET $lookupPath 200).Data
Assert-Day2 ($after.total -eq 1 -and $after.items[0].severity -eq 'MEDIUM') 'HTTP 409: same key with changed severity; original still MEDIUM.'

$invalid = $body.Clone()
$invalid.request_key = "$key-invalid"
$invalid.archive_id = 'asset-prod-gateway'
Invoke-Day2Api POST '/api/v1/reports' 422 -Body $invalid | Out-Null
$invalidLookup = "/api/v1/reports?user_id=user-dev&request_key=$($invalid.request_key)"
$invalidList = (Invoke-Day2Api GET $invalidLookup 200).Data
Assert-Day2 ($invalidList.total -eq 0) 'HTTP 422: archive outside this user department; no record saved.'

Write-Host ''
Write-Host 'Day 2 acceptance passed. This run created exactly one demo report.'
