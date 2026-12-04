# Meci de test pe serverul LOCAL (Java, profil local): botul nostru + adversari, 20 de echipe.
# Rulare (din folderul dragon):  powershell -ExecutionPolicy Bypass -File .\meci_local.ps1
param(
    [int]$Teams = 20,
    [int]$Ticks = 50,
    [int]$TickMs = 500,
    [int]$RoundSeconds = 2,
    [string]$Map = "default",          # default | scarcity | crowded | sparse | rich | random
    [int]$Seed = 0,
    [string]$Params = "",
    [string]$Opponents = "dragon:5,naive:7,greedy:7"
)
Set-Location $PSScriptRoot
$extra = @()
if ($Params -ne "") { $extra += @("--params", $Params) }
python -m trainer.arena --teams $Teams --ticks $Ticks --tick-ms $TickMs --round-s $RoundSeconds `
    --map $Map --seed $Seed --opponents $Opponents @extra
Write-Host "Log-ul botului nostru: trainer\logs\me.log"
