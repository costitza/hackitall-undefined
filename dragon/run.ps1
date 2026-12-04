# Pornește botul Dragon.  Exemplu: .\run.ps1 -ApiKey alpha-key-0000000100000000000000 -PlayingTicks 500
param(
    [Parameter(Mandatory = $true)][string]$ApiKey,
    [string]$Server = "http://localhost:8080",
    [int]$PlayingTicks = 500,
    [string]$Params = "",
    [switch]$Loop
)
Set-Location $PSScriptRoot
$extra = @()
if ($Params -ne "") { $extra += @("--params", $Params) }
if ($Loop) { $extra += "--loop" }
python bot.py --server $Server --api-key $ApiKey --playing-ticks $PlayingTicks --log-file dragon.log @extra
