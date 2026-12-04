# Meci în condiții de concurs pe serverul Java local: ultimul Dragon contra ultimelor modele ale colegilor.
# Implicit: 4 x Dragon v8 + 8 x Benjamin version6 + 8 x Cockson v4 = 20 de echipe, harta de concurs,
# 500 de tick-uri, runde de 10 s. Boții colegilor doar sunt porniți ca adversari; fișierele lor nu se modifică.
#
# Folosire (serverul Java trebuie să ruleze):
#   powershell -ExecutionPolicy Bypass -File .\meci_ultimele.ps1
#   powershell -ExecutionPolicy Bypass -File .\meci_ultimele.ps1 -Seed 2
#   powershell -ExecutionPolicy Bypass -File .\meci_ultimele.ps1 -Dragoni 1 -Benjamini 9 -Cocksoni 10
#   powershell -ExecutionPolicy Bypass -File .\meci_ultimele.ps1 -Ticks 50 -RoundS 2      # test rapid
#   powershell -ExecutionPolicy Bypass -File .\meci_ultimele.ps1 -Dragoni 1 -Comparatie v6 -Benjamini 9 -Cocksoni 9
#       (v8 ca DRAGON + un Dragon v6 ca adversar, ca să le compari în același meci)
param(
    [int]$Seed = 1,
    [int]$Ticks = 500,
    [int]$RoundS = 10,
    [string]$Map = "contest",
    [int]$Dragoni = 4,
    [int]$Benjamini = 8,
    [int]$Cocksoni = 8,
    [string]$Versiune = "v8",
    [string]$BenjaminVer = "version6",
    [string]$CocksonVer = "v4",
    [string]$Comparatie = ""      # ex. "v6": adaugă câte un Dragon din versiunile date (separate prin virgulă)
)

Set-Location $PSScriptRoot

$teams = 20
$cmds = @()
for ($i = 2; $i -le $Dragoni; $i++) {
    $cmds += ("Dragon-{0}-{1:D2}::python versiuni/{0}/bot.py --api-key {{key}} --playing-ticks {{ticks}} --memory ''" -f $Versiune, $i)
}
foreach ($v in ($Comparatie -split "," | Where-Object { $_.Trim() -ne "" })) {
    $v = $v.Trim()
    $cmds += ("Dragon-{0}::python versiuni/{0}/bot.py --api-key {{key}} --playing-ticks {{ticks}} --memory ''" -f $v)
}
for ($i = 1; $i -le $Benjamini; $i++) {
    # --name '' : Benjamin nu-și mai schimbă singur numele (altfel copiile s-ar încurca între ele)
    $cmds += ("Benjamin-{0}-{1:D2}::python ../benjamin/{0}/main.py --api-key {{key}} --playing-ticks {{ticks}} --name ''" -f $BenjaminVer, $i)
}
for ($i = 1; $i -le $Cocksoni; $i++) {
    $cmds += ("Cockson-{0}-{1:D2}::python ../Cockson/{0}/pybot/bot.py --api-key {{key}} --playing-ticks {{ticks}}" -f $CocksonVer, $i)
}
$rest = $teams - 1 - $cmds.Count
if ($rest -lt 0) { Write-Host "Prea mulți boți: maxim 20 de echipe în total." -ForegroundColor Red; exit 1 }

$argList = @("-3", "-m", "trainer.arena",
    "--teams", "$teams", "--map", $Map, "--seed", "$Seed",
    "--ticks", "$Ticks", "--tick-ms", "500", "--round-s", "$RoundS",
    "--me-script", "versiuni/$Versiune/bot.py",
    "--opponents", "naive:$rest")
foreach ($c in $cmds) { $argList += @("--opponent-cmd", $c) }

$min = [math]::Round((40 * $RoundS + $Ticks * 0.5) / 60 + 1)
if ($Comparatie -ne "") { Write-Host "Comparație: + Dragon $Comparatie" -ForegroundColor Cyan }
Write-Host "Meci: $Dragoni x Dragon $Versiune, $Benjamini x Benjamin $BenjaminVer, $Cocksoni x Cockson $CocksonVer, $rest boți simpli" -ForegroundColor Cyan
Write-Host "Harta $Map, seed $Seed, $Ticks tick-uri, runde de $RoundS s. Durează ~$min minute." -ForegroundColor Cyan
Write-Host "Live: http://localhost:8080/player/index.html (cheia spectator00000000000000000000000)" -ForegroundColor Cyan

& py @argList
