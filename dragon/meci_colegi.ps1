# Meci în condiții de concurs (20 de echipe, 40 de magazine, 500 de tick-uri, runde de 10 s)
# între versiunile Dragon și toate versiunile colegilor, cu mai multe copii ale ultimelor lor modele.
# Boții colegilor doar sunt porniți ca adversari; fișierele lor nu se modifică.
#
# Folosire (serverul trebuie să ruleze):
#   powershell -ExecutionPolicy Bypass -File .\meci_colegi.ps1
#   powershell -ExecutionPolicy Bypass -File .\meci_colegi.ps1 -Seed 2
#   powershell -ExecutionPolicy Bypass -File .\meci_colegi.ps1 -Ticks 50 -RoundS 2     # test rapid
param(
    [int]$Seed = 1,
    [int]$Ticks = 500,
    [int]$RoundS = 10,
    [string]$Map = "contest"
)

Set-Location $PSScriptRoot

$B = "../benjamin"
$C = "../Cockson"
$cmds = @(
    # versiunea nouă Dragon (botul din rădăcina dragon joacă automat ca DRAGON = v1)
    "Dragon-v2::python versiuni/v2/bot.py --api-key {key} --playing-ticks {ticks}",
    # ultimele modele ale colegilor, câte 3 copii (presiune ca la concurs)
    "Benjamin-v4::python $B/version4/main.py --api-key {key} --name ''",
    "Benjamin-v4-b::python $B/version4/main.py --api-key {key} --name ''",
    "Benjamin-v4-c::python $B/version4/main.py --api-key {key} --name ''",
    "Cockson-v2::python $C/v2/pybot/bot.py --api-key {key} --playing-ticks {ticks}",
    "Cockson-v2-b::python $C/v2/pybot/bot.py --api-key {key} --playing-ticks {ticks}",
    "Cockson-v2-c::python $C/v2/pybot/bot.py --api-key {key} --playing-ticks {ticks}",
    # versiunile mai vechi ale colegilor, câte una
    "Benjamin-v3::python $B/version3/main.py --api-key {key}",
    "Benjamin-v2::python $B/version2/main.py --api-key {key}",
    "Benjamin-v1::python $B/version1/main.py --api-key {key}",
    "Cockson-v1::python $C/v1/pybot/bot.py --api-key {key} --playing-ticks {ticks}"
)

# 1 DRAGON + 11 de mai sus + 8 boți simpli = 20 de echipe
$argList = @("-3", "-m", "trainer.arena",
    "--teams", "20", "--map", $Map, "--seed", "$Seed",
    "--ticks", "$Ticks", "--tick-ms", "500", "--round-s", "$RoundS",
    "--opponents", "naive:4,greedy:4")
foreach ($c in $cmds) { $argList += @("--opponent-cmd", $c) }

$min = [math]::Round((40 * $RoundS + $Ticks * 0.5) / 60 + 1)
Write-Host "Meci: $Map, seed $Seed, $Ticks tick-uri, runde de $RoundS s. Durează ~$min minute." -ForegroundColor Cyan
Write-Host "Live: http://localhost:8080/player/index.html (cheia spectator00000000000000000000000)" -ForegroundColor Cyan

& py @argList
