# End-to-end cases for install.ps1, run against a throwaway prefix.
#
# The point is to stop asking a human to re-run installs and read the output:
# every case below drives the real installer in a child process, with HOME
# redirected so the tree, the deployment and the marker all live under
# -Root, and asserts on the exit code and the shape of the output.
#
# Isolation: install.ps1 reads $env:USERPROFILE and homeant.py resolves
# HA_ROOT = Path.home()/".homeant", which on Windows is USERPROFILE too.  Both
# are redirected per case, so the tree, the deployment and the marker all stay
# under -Root.
#
# One thing a prefix CANNOT own: the Windows service and port 8123 are global
# (one `homeant` service for the whole machine), so `homeant stop` inside a
# sandboxed child still stops the REAL home.  Each such case therefore hands the
# real home back afterwards (Restore-RealHome), and the state is captured once
# up front so a home that was already stopped stays stopped.
#
#   .\tests\e2e_install.ps1                     # the unprivileged cases
#   .\tests\e2e_install.ps1 -Elevated           # adds the elevated case (UAC)
#
# Cases:
#   fresh      - an unstamped source tree, no --upgrade: it must name the tree
#                and hand over, writing nothing.
#   refresh    - --upgrade on a healthy deployment: the gate may refuse, but
#                nothing may be deleted and the output stays one line per fact.
#   upgrade    - --upgrade over an OLD deployment (stale bytes, stale marker):
#                same refusal, and the old files must still be there.
#   elevated   - --upgrade from an elevated child against the real profile: the
#                gate lets it through, the prune and the deploy both run, and
#                Home Assistant answers again at the end.
#
# This file is ASCII only on purpose: Windows PowerShell 5.1 decodes a BOM-less
# script with the ANSI code page, and one non-ASCII byte is enough to break
# parsing in a way the error message does not explain.
param(
    [string]$Root = 'D:\homeant-test',
    [switch]$Elevated,
    # Skip Restore-RealHome.  For a run whose whole point is to leave the box
    # quiet afterwards (the sandbox cases stop the global service on the way
    # through), and for measuring what a case leaves behind without the harness
    # changing it first.
    [switch]$LeaveStopped
)

$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$installer = Join-Path $repo 'scripts\install.ps1'
$domains = @('homeant_dlna', 'homeant_mdns', 'homeant_voice', 'xiaomi_home')
$NL = [Environment]::NewLine

$script:failures = 0
function Check([bool]$ok, [string]$what) {
    if ($ok) { "  PASS  $what" } else { "  FAIL  $what"; $script:failures++ }
}

function New-Prefix([string]$name) {
    $p = Join-Path $Root $name
    if (Test-Path $p) { Remove-Item $p -Recurse -Force }
    New-Item -ItemType Directory -Path $p -Force | Out-Null
    return $p
}

# Captured before the first case: a sandboxed `homeant stop` stops the global
# service, so the real home is handed back after every case - but only if it was
# running when the run started.
function Get-ServiceState {
    $out = (sc.exe query homeant 2>$null) -join ' '
    if ($out -match 'RUNNING') { return 'RUNNING' }
    if ($out -match 'STOPPED') { return 'STOPPED' }
    return 'ABSENT'
}
$script:svcAtStart = Get-ServiceState

function Restore-RealHome {
    if ($LeaveStopped) { return }
    if ($script:svcAtStart -ne 'RUNNING') { return }
    if ((Get-ServiceState) -eq 'RUNNING') { return }
    sc.exe start homeant > $null 2>&1
    "    (the sandboxed case stopped the global service - real home restarted)"
}

# A deployment the installer would call current: all four domains present, and a
# marker.  -Stale writes different bytes, which is what "an older release is
# installed here" looks like from the outside.
function Set-Deployment([string]$prefix, [switch]$Stale) {
    $haHome = Join-Path $prefix '.homeant'
    $cc = Join-Path $haHome 'custom_components'
    foreach ($d in $domains) {
        $dir = Join-Path $cc $d
        New-Item -ItemType Directory -Path $dir -Force | Out-Null
        $body = if ($Stale) { "# built by an older release" } else { "# current" }
        Set-Content -Path (Join-Path $dir '__init__.py') -Value $body -NoNewline
    }
    Set-Content -Path (Join-Path $haHome 'configuration.yaml') -Value 'default_config:' -NoNewline
    $marker = if ($Stale) { '{"seed": "older"}' } else { '{"seed": "current"}' }
    Set-Content -Path (Join-Path $haHome '.seed-state') -Value $marker -NoNewline
}

function Invoke-Installer([string]$prefix, [switch]$Upgrade) {
    $saved = $env:USERPROFILE
    try {
        $env:USERPROFILE = $prefix
        $argv = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $installer)
        if ($Upgrade) { $argv += '--upgrade' }
        $out = & powershell @argv 2>&1 | Out-String
        return [pscustomobject]@{ Rc = $LASTEXITCODE; Out = $out }
    } finally {
        $env:USERPROFILE = $saved
    }
}

# Elevated children are NOT sandboxed: Windows services are global (one
# `homeant` service, one 8123), so a prefix cannot own a second home while the
# real one runs.  That is why this path installs against the real profile - it
# is the same command a user would run, and it stops and restarts the real home
# on the way through.  `homeant stop` inside an elevated child would stop that
# same global service, which is exactly why the sandboxed cases never go there.
function Invoke-InstallerElevated([string]$outFile) {
    if (Test-Path $outFile) { Remove-Item $outFile -Force }
    # Elevated children start in system32 regardless of the parent's cwd, and
    # -WorkingDirectory is not honoured through the RunAs shell-execute path
    # (measured: "upgrade target is not a HomeAnt tree: C:\WINDOWS\system32"),
    # so the child sets its own location.
    $inner = "Set-Location '$repo'; & '$installer' --upgrade *> '$outFile'; exit `$LASTEXITCODE"
    $p = Start-Process -FilePath 'powershell' `
        -ArgumentList @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-Command', $inner) `
        -Verb RunAs -PassThru -WindowStyle Hidden
    if (-not $p.WaitForExit(300000)) {
        try { $p.Kill() } catch { }
        return [pscustomobject]@{ Rc = -1; Out = ''; Skipped = $true }
    }
    $text = if (Test-Path $outFile) { Get-Content $outFile -Raw } else { '' }
    return [pscustomobject]@{ Rc = $p.ExitCode; Out = $text; Skipped = $false }
}

function Get-Domains([string]$prefix) {
    $cc = Join-Path $prefix '.homeant\custom_components'
    if (-not (Test-Path $cc)) { return @() }
    Get-ChildItem $cc -Directory | ForEach-Object { $_.Name } | Sort-Object
}

# One hash for "is this prefix the same tree as before": relative path, length
# and bytes, in a stable order.  Timestamps are left out on purpose - a deploy
# that rewrites a file with identical content, or merely touches it, would
# otherwise look like a change or hide one behind mtime noise.
function Get-TreeHash([string]$prefix) {
    $sb = New-Object System.Text.StringBuilder
    Get-ChildItem $prefix -Recurse -File | Sort-Object FullName | ForEach-Object {
        $rel = $_.FullName.Substring($prefix.Length)
        $h = (Get-FileHash $_.FullName -Algorithm SHA256).Hash
        [void]$sb.Append($rel).Append('|').Append($_.Length).Append('|').Append($h).Append("`n")
    }
    $bytes = [System.Text.Encoding]::UTF8.GetBytes($sb.ToString())
    $sha = [System.Security.Cryptography.SHA256]::Create()
    ([BitConverter]::ToString($sha.ComputeHash($bytes)) -replace '-', '').Substring(0, 16).ToLower()
}

"== HomeAnt installer e2e - prefix $Root =="
New-Item -ItemType Directory -Path $Root -Force | Out-Null

# -- fresh ------------------------------------------------------------------
"$NL-- fresh: source tree, no --upgrade"
$prefix = New-Prefix 'fresh'
$r = Invoke-Installer $prefix
Check ($r.Rc -eq 0) "rc 0 (got $($r.Rc))"
Check ($r.Out -match 'HomeAnt source found') "names the tree"
Check (-not (Test-Path (Join-Path $prefix '.homeant'))) "wrote nothing"

# -- refresh ----------------------------------------------------------------
"$NL-- refresh: --upgrade over a current deployment"
$prefix = New-Prefix 'refresh'
Set-Deployment $prefix
$before = (Get-Domains $prefix) -join ','
$r = Invoke-Installer $prefix -Upgrade
$facts = ($r.Out -split "[`r`n]+" | Where-Object { $_ -match '^\[(install|homeant)\]' })
$tail = ($facts | Select-Object -Last 3) -join ' | '
"    rc=$($r.Rc)"
"    tail: $tail"
Check (((Get-Domains $prefix) -join ',') -eq $before) "deployment intact: $((Get-Domains $prefix) -join ',')"
Check ($r.Out -notmatch 'Exception:|CategoryInfo|RuntimeException') "no PowerShell exception block"
Check ($r.Out -notmatch 'nothing was deleted') "no extra second line"
Check ($r.Out -notmatch 'start refused') "no repeated diagnosis"
if ($r.Rc -ne 0) {
    Check ($r.Out -match 'FAIL:') "a FAIL line explains the refusal"
}
Restore-RealHome

# -- upgrade ----------------------------------------------------------------
"$NL-- upgrade: --upgrade over an OLD deployment"
$prefix = New-Prefix 'upgrade'
Set-Deployment $prefix -Stale
$stale = Get-Content (Join-Path $prefix '.homeant\custom_components\homeant_dlna\__init__.py') -Raw
$r = Invoke-Installer $prefix -Upgrade
"    rc=$($r.Rc)"
Check (((Get-Domains $prefix) -join ',') -eq (($domains | Sort-Object) -join ',')) "all four domains still there"
$after = Get-Content (Join-Path $prefix '.homeant\custom_components\homeant_dlna\__init__.py') -Raw
if ($r.Rc -ne 0) {
    Check ($after -eq $stale) "old bytes untouched when the gate refuses"
}
Check ($r.Out -notmatch 'Exception:|CategoryInfo') "no exception block"
Restore-RealHome

# -- twice ------------------------------------------------------------------
# A second identical run must be a no-op.  The risk this exists for is a deploy
# that rewrites what it just wrote: every rerun would bump mtimes, churn the
# component tree, and (on a real install) make HA reload for nothing.  Both runs
# take the same refusal here, so what is being compared is the tree the harness
# built - the point is that run two moves not one byte of it.
"$NL-- twice: the same --upgrade again, nothing may change"
$prefix = New-Prefix 'twice'
Set-Deployment $prefix
$r1 = Invoke-Installer $prefix -Upgrade
$hash1 = Get-TreeHash $prefix
$r2 = Invoke-Installer $prefix -Upgrade
$hash2 = Get-TreeHash $prefix
"    rc: $($r1.Rc) then $($r2.Rc)"
Check ($hash1 -eq $hash2) "the second run changed nothing ($hash1)"
Check ($r1.Rc -eq $r2.Rc) "the same verdict both times"
Check ($r2.Out -notmatch 'Exception:|CategoryInfo') "still no exception block"
Check (((Get-Domains $prefix) -join ',') -eq (($domains | Sort-Object) -join ',')) "the four domains survive a rerun"
Restore-RealHome

# -- elevated ---------------------------------------------------------------
if (-not $Elevated) {
    "$NL-- elevated: SKIP (needs a UAC prompt; re-run with -Elevated)"
} else {
    "$NL-- elevated: --upgrade against the REAL profile"
    "    (this stops and restarts the real home - Windows services are global)"
    $markerBefore = Get-Content (Join-Path $env:USERPROFILE '.homeant\.seed-state') -Raw -ErrorAction SilentlyContinue
    $r = Invoke-InstallerElevated (Join-Path $Root 'elevated-real.out')
    "    rc=$($r.Rc)"
    if ($r.Skipped) {
        "  SKIP  the UAC prompt was not answered in 5 min"
    } else {
        Check ($r.Rc -eq 0) "rc 0 (got $($r.Rc))"
        Check ($r.Out -notmatch 'administrator prompt') "the gate let an elevated prompt through"
        Check ($r.Out -match 'deleting custom_components/homeant_dlna') "the prune ran after the gates"
        Check ($r.Out -match 'installed custom_components/homeant_dlna') "the deployment was replaced"
        Check ($r.Out -notmatch 'Exception:|CategoryInfo') "no PowerShell exception block"
        # The marker is a digest of what was deployed, so re-deploying the same
        # tree keeps it identical - only its presence is asserted here; the
        # prune/install lines above are the proof that a deploy happened.
        $markerAfter = Get-Content (Join-Path $env:USERPROFILE '.homeant\.seed-state') -Raw -ErrorAction SilentlyContinue
        Check ($markerAfter -and $markerAfter.Trim().Length -gt 2) "the marker is written"
        $api = 0
        for ($i = 0; $i -lt 20 -and $api -eq 0; $i++) {
            $api = try {
                $tok = (Get-Content (Join-Path $env:USERPROFILE '.homeant\.mcp-token') -Raw).Trim()
                (Invoke-RestMethod 'http://127.0.0.1:8123/api/states' -Headers @{ Authorization = "Bearer $tok" } -TimeoutSec 5).Count
            } catch { Start-Sleep -Seconds 3; 0 }
        }
        Check ($api -gt 0) "Home Assistant answers again ($api entities)"
    }
}

# Safety net for an aborted run of the cases above.
Restore-RealHome

"$NL== $($script:failures) failure(s) =="
if ($script:failures -gt 0) { exit 1 }
exit 0
