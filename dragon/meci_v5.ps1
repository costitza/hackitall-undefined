# Meci în condiții de concurs pe serverul Java local: N copii Dragon v5 contra M copii Cockson v4.
# Implicit 10 Dragon v5 + 10 Cockson v4 = 20 de echipe, harta de concurs, 500 de tick-uri, runde de 10 s.
# Boții lui Cockson doar sunt porniți ca adversari; fișierele lor nu se modifică.
#
# Folosire (serverul Java trebuie să ruleze):
#   powershell -ExecutionPolicy Bypass -File .\meci_v5.ps1
#   powershell -ExecutionPolicy Bypass -File .\meci_v5.ps1 -Seed 2
#   powershell -ExecutionPolicy Bypass -File .\meci_v5.ps1 -Dragoni 2 -Cocksoni 12      # restul: boți simpli
#   powershell -ExecutionPolicy Bypass -File .\meci_v5.ps1 -Versiune v4                 # altă versiune Dragon
param(
    [int]$Seed = 1,
    [int]$Ticks = 500,
    [int]$RoundS = 10,
    [string]$Map = "contest",
    [int]$Dragoni = 10,
    [int]$Cocksoni = 10,
    [string]$Versiune = "v5"
)

Set-Location $PSScriptRoot

$teams = 20
$cmds = @()
for ($i = 2; $i -le $Dragoni; $i++) {
    $cmds += ("Dragon-{0}-{1:D2}::python versiuni/{0}/bot.py --api-key {{key}} --playing-ticks {{ticks}} --memory ''" -f $Versiune, $i)
}
for ($i = 1; $i -le $Cocksoni; $i++) {
    $cmds += ("Cockson-v4-{0:D2}::python ../Cockson/v4/pybot/bot.py --api-key {{key}} --playing-ticks {{ticks}}" -f $i)
}
$rest = $teams - 1 - $cmds.Count
if ($rest -lt 0) { Write-Host "Prea mulți boți: maxim 20 de echipe." -ForegroundColor Red; exit 1 }

$argList = @("-3", "-m", "trainer.arena",
    "--teams", "$teams", "--map", $Map, "--seed", "$Seed",
    "--ticks", "$Ticks", "--tick-ms", "500", "--round-s", "$RoundS",
    "--me-script", "versiuni/$Versiune/bot.py",
    "--opponents", "naive:$rest")
foreach ($c in $cmds) { $argList += @("--opponent-cmd", $c) }

$min = [math]::Round((40 * $RoundS + $Ticks * 0.5) / 60 + 1)
Write-Host "Meci: $Dragoni x Dragon $Versiune, $Cocksoni x Cockson v4, $rest boți simpli | $Map, seed $Seed, $Ticks tick-uri. ~$min minute." -ForegroundColor Cyan
Write-Host "Live: http://localhost:8080/player/index.html (cheia spectator00000000000000000000000)" -ForegroundColor Cyan

& py @argList
