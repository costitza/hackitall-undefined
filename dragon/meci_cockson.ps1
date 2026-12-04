# Meci în condiții de concurs (20 de echipe, 40 de magazine, 500 de tick-uri, runde de 10 s):
# Dragon (ultima versiune + v1 ca reper) contra tuturor versiunilor lui Cockson, cu multe copii din v4.
# Boții lui Cockson doar sunt porniți ca adversari; fișierele lor nu se modifică.
#
# Folosire (serverul trebuie să ruleze):
#   powershell -ExecutionPolicy Bypass -File .\meci_cockson.ps1
#   powershell -ExecutionPolicy Bypass -File .\meci_cockson.ps1 -Seed 2
#   powershell -ExecutionPolicy Bypass -File .\meci_cockson.ps1 -V4 9      # 9 copii v4, restul împărțit pe v1-v3
param(
    [int]$Seed = 1,
    [int]$Ticks = 500,
    [int]$RoundS = 10,
    [string]$Map = "contest",
    [int]$V4 = 12
)

Set-Location $PSScriptRoot

$C = "../Cockson"
$cockson = @{
    "v1" = "$C/v1/pybot/bot.py"
    "v2" = "$C/v2/pybot/bot.py"
    "v3" = "$C/v3/cockson_v1/bot.py"
    "v4" = "$C/v4/pybot/bot.py"
}

# 20 de echipe = DRAGON (v1, botul din rădăcina dragon, pornit automat) + Dragon-v2 + 18 Cockson
$older = 18 - $V4
$cmds = @("Dragon-v2::python versiuni/v2/bot.py --api-key {key} --playing-ticks {ticks}")
for ($i = 1; $i -le $V4; $i++) {
    $cmds += ("Cockson-v4-{0:D2}::python {1} --api-key {{key}} --playing-ticks {{ticks}}" -f $i, $cockson["v4"])
}
$vers = @("v3", "v2", "v1")
for ($i = 0; $i -lt $older; $i++) {
    $v = $vers[$i % 3]
    $n = [math]::Floor($i / 3) + 1
    $cmds += ("Cockson-{0}-{1:D2}::python {2} --api-key {{key}} --playing-ticks {{ticks}}" -f $v, $n, $cockson[$v])
}

$argList = @("-3", "-m", "trainer.arena",
    "--teams", "20", "--map", $Map, "--seed", "$Seed",
    "--ticks", "$Ticks", "--tick-ms", "500", "--round-s", "$RoundS",
    "--opponents", "naive:0")
foreach ($c in $cmds) { $argList += @("--opponent-cmd", $c) }

$min = [math]::Round((40 * $RoundS + $Ticks * 0.5) / 60 + 1)
Write-Host "Meci: $Map, seed $Seed, $Ticks tick-uri, runde de $RoundS s. Cockson v4 x$V4, v1-v3 x$older. Durează ~$min minute." -ForegroundColor Cyan
Write-Host "Live: http://localhost:8080/player/index.html (cheia spectator00000000000000000000000)" -ForegroundColor Cyan

& py @argList
