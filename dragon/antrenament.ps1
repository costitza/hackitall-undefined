# Antrenamentul complet al botului Dragon, pe CONDIȚIILE DE CONCURS:
#   ~500 de tick-uri, runde de licitație de 10 s, 40 de magazine, maxim 2 / echipă, ~20 de echipe.
# Fiecare etapă pornește din rezultatul celei dinainte.
#
#   Etapa 1  licitația   simulatorul de licitație (40 magazine, 20 echipe, 4 tipuri de rivali)   ~35-45 min   fără server
#   Etapa 2  jocul       simulatorul offline, meciuri de 500 de tick-uri                       ~40-50 min   fără server
#   Etapa 3  arena       meciuri reale (Cockson + Benjamin + variante), 500 tick-uri          ~45-60 min   cu serverul pornit
#   Etapa 4  validarea   best_params vs. valorile implicite, în aceleași meciuri, runde 10 s   ~45 min      cu serverul pornit
#
# Rulare (din folderul dragon):
#   powershell -ExecutionPolicy Bypass -File .\antrenament.ps1 -Etape 1,2      # simulatoarele (fără server)
#   powershell -ExecutionPolicy Bypass -File .\antrenament.ps1 -Etape 3,4      # pe serverul local
# Rezultatul final: best_params.json  ->  py -3 bot.py ... --playing-ticks 500 --params best_params.json
param(
    [string]$Etape = "1,2,3,4",
    [int]$TrialsLicitatie = 100,
    [int]$TrialsJoc = 40,
    [int]$TrialsArena = 6,
    [int]$Ticks = 500,             # durata jocului la concurs
    [int]$RundaAntrenament = 3,    # secunde / rundă de licitație în arena de antrenament (mai rapid)
    [int]$RundaConcurs = 10,       # secunde / rundă la validare (ca la concurs)
    [string]$Py = "py -3"
)
$ErrorActionPreference = "Continue"
# cu „powershell -File” lista 1,2 ajunge ca text: o despărțim noi
$EtapeList = @($Etape -split "[,; ]+" | Where-Object { $_ -ne "" } | ForEach-Object { [int]$_ })
Write-Host "Etape de rulat: $($EtapeList -join ', ')" -ForegroundColor Cyan
Set-Location $PSScriptRoot
# pornește Python cu argumentele date (fără „splatting” pe interpretor: în PowerShell 5.1 pierde argumentele)
function Invoke-Py([string[]]$a) {
    if ($Py -eq "py -3") { & py -3 @a }
    elseif ($Py -eq "python") { & python @a }
    else { $p = $Py.Split(" "); & $p[0] ($p[1..($p.Length - 1)] + $a) }
}
# cele mai noi versiuni ale colegilor (doar pornite ca adversari, nu sunt modificate)
$colegi = @()
if (Test-Path ..\Cockson\v2\pybot\bot.py) {
    $colegi += @("--opponent-cmd", "Cockson-v2::python ../Cockson/v2/pybot/bot.py --api-key {key} --playing-ticks {ticks}")
} elseif (Test-Path ..\Cockson\pybot\bot.py) {
    $colegi += @("--opponent-cmd", "python ../Cockson/pybot/bot.py --api-key {key} --playing-ticks {ticks}")
}
if (Test-Path ..\benjamin\version4\main.py) {
    $colegi += @("--opponent-cmd", "Benjamin-v4::python ../benjamin/version4/main.py --api-key {key}")
} elseif (Test-Path ..\benjamin\version1\main.py) {
    $colegi += @("--opponent-cmd", "python ../benjamin/version1/main.py --api-key {key}")
}
Write-Host "Colegi în arenă: $(($colegi | Where-Object { $_ -ne '--opponent-cmd' }) -join ' | ')" -ForegroundColor DarkGray
function Run([string[]]$argv) {
    Write-Host ">> $Py $($argv -join ' ')" -ForegroundColor DarkGray
    Invoke-Py $argv
    if ($LASTEXITCODE -ne 0) { throw "comanda a eșuat" }
}

# Optuna (opțional): caută mai inteligent decât căutarea aleatoare
Invoke-Py @("-c", "import optuna") 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "Instalez optuna (opțional)..." -ForegroundColor Yellow
    Invoke-Py @("-m", "pip", "install", "--quiet", "optuna")
}

if ($EtapeList -contains 1) {
    Write-Host "`n=== ETAPA 1: licitația (simulator, format concurs) ===" -ForegroundColor Cyan
    Run @("-m", "trainer.optimize", "--mode", "auction", "--trials", "$TrialsLicitatie", "--seeds", "16",
          "--ticks", "$Ticks", "--out", "etapa1_licitatie.json")
}
if ($EtapeList -contains 2) {
    Write-Host "`n=== ETAPA 2: jocul (simulator offline) ===" -ForegroundColor Cyan
    $start = if (Test-Path etapa1_licitatie.json) { @("--start", "etapa1_licitatie.json") } else { @() }
    Run (@("-m", "trainer.optimize", "--mode", "offline", "--trials", "$TrialsJoc", "--seeds", "4",
           "--ticks", "$Ticks", "--out", "etapa2_joc.json") + $start)
}
if ($EtapeList -contains 3) {
    Write-Host "`n=== ETAPA 3: arena (server real, colegii + variante, hărți variate) ===" -ForegroundColor Cyan
    $start = if (Test-Path etapa2_joc.json) { @("--start", "etapa2_joc.json") }
             elseif (Test-Path etapa1_licitatie.json) { @("--start", "etapa1_licitatie.json") } else { @() }
    Run (@("-m", "trainer.optimize", "--mode", "arena", "--trials", "$TrialsArena", "--seeds", "1",
           "--teams", "20", "--ticks", "$Ticks", "--tick-ms", "500", "--round-s", "$RundaAntrenament",
           "--map", "contest", "--out", "best_params.json") + $start + $colegi)
}
if ($EtapeList -contains 4) {
    Write-Host "`n=== ETAPA 4: validare — DRAGON (tu) cu best_params vs Dragon-implicit, în aceleași meciuri ===" -ForegroundColor Cyan
    $best = if (Test-Path best_params.json) { "best_params.json" } elseif (Test-Path etapa2_joc.json) { "etapa2_joc.json" } else { "etapa1_licitatie.json" }
    Run @("-c", "from config import Params; Params().save('implicit.json')")
    foreach ($seed in 11, 12, 13, 14) {
        $map = @("contest", "contest", "contest", "random")[$seed - 11]
        Write-Host "--- validare: harta $map, seed $seed ---" -ForegroundColor Cyan
        Run (@("-m", "trainer.arena", "--teams", "20", "--ticks", "$Ticks", "--tick-ms", "500",
               "--round-s", "$RundaConcurs", "--map", $map, "--seed", "$seed",
               "--params", $best, "--compare", "implicit.json", "--opponents", "dragon:3,naive:7,greedy:6") + $colegi)
        Get-Content trainer\logs\roster.txt -Encoding UTF8 | Out-File -Append -Encoding UTF8 validare.txt
    }
    Write-Host "`nToate clasamentele de validare sunt în validare.txt" -ForegroundColor Green
    Write-Host "Dacă 'DRAGON (tu)' (cu $best) iese constant peste 'Dragon-implicit', folosește:" -ForegroundColor Green
    Write-Host "   py -3 bot.py --server ... --api-key ... --playing-ticks $Ticks --params $best" -ForegroundColor Green
}
