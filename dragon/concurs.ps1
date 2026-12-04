# Pornește botul Dragon PE CONCURS, cu repornire automată dacă se oprește din orice motiv
# (eroare, rețea căzută, proces închis). La repornire botul își reface starea din server
# (magazine, contracte, prețuri) și continuă jocul. Cu --loop așteaptă singur rundele următoare.
#
#   powershell -ExecutionPolicy Bypass -File .\concurs.ps1 -Server https://SERVER -ApiKey CHEIA
#   powershell -ExecutionPolicy Bypass -File .\concurs.ps1 -Server https://SERVER -ApiKey CHEIA -PlayingTicks 500 -Params best_params.json
#   powershell -ExecutionPolicy Bypass -File .\concurs.ps1 -Server https://SERVER -ApiKey CHEIA -Versiune v5   # o versiune din versiuni\
#
# Oprire: Ctrl+C (de două ori dacă e nevoie).
param(
    [Parameter(Mandatory = $true)][string]$Server,
    [Parameter(Mandatory = $true)][string]$ApiKey,
    [int]$PlayingTicks = 500,
    [string]$Params = "",
    [string]$Py = "py -3",
    [string]$Versiune = ""
)
Set-Location $PSScriptRoot
$script = if ($Versiune -ne "") { "versiuni/$Versiune/bot.py" } else { "bot.py" }
$argv = @($script, "--server", $Server, "--api-key", $ApiKey, "--playing-ticks", "$PlayingTicks",
          "--loop", "--log-file", "dragon.log", "--csv", "dragon_ticks.csv")
if ($Params -ne "") { $argv += @("--params", $Params) }

$restarts = 0
while ($true) {
    $start = Get-Date
    Write-Host "[$(Get-Date -Format HH:mm:ss)] pornesc botul (reporniri: $restarts)" -ForegroundColor Cyan
    if ($Py -eq "py -3") { & py -3 @argv } else { & $Py @argv }
    $code = $LASTEXITCODE
    $ran = ((Get-Date) - $start).TotalSeconds
    Write-Host "[$(Get-Date -Format HH:mm:ss)] botul s-a oprit (cod $code, a rulat $([int]$ran) s)" -ForegroundColor Yellow
    $restarts++
    # dacă a căzut imediat de mai multe ori la rând, așteptăm mai mult (ex. serverul nu răspunde)
    $wait = if ($ran -lt 10) { [math]::Min(30, 2 * $restarts) } else { 2 }
    Start-Sleep -Seconds $wait
}
