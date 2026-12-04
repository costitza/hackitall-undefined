# Serie automată de 3 runde, ca la concurs (500 de tick-uri, runde de 10 s, harta de concurs, 20 de echipe):
# Dragon contra ultimelor modele ale colegilor; la final arată TOTALUL averii nete pe cele 3 runde.
# Boții colegilor doar sunt porniți ca adversari; fișierele lor nu se modifică.
#
# Serverul Java trebuie să ruleze. Folosire (din folderul dragon):
#   powershell -ExecutionPolicy Bypass -File .\serie_3runde.ps1                    # v8 + v6 împreună, seed 1,2,3 (~36 min)
#   powershell -ExecutionPolicy Bypass -File .\serie_3runde.ps1 -Mod separat       # v8 singur, apoi v6 singur (~72 min)
#   powershell -ExecutionPolicy Bypass -File .\serie_3runde.ps1 -Mod toate         # ambele setup-uri (~1 h 50 min)
#   powershell -ExecutionPolicy Bypass -File .\serie_3runde.ps1 -Seeds "4,5,6"     # alte hărți
#   powershell -ExecutionPolicy Bypass -File .\serie_3runde.ps1 -Ticks 50 -RoundS 2  # test rapid al scriptului
# Rezultatele: trainer\logs\serie_<data>\rezumat.txt (+ log-urile fiecărei runde).
param(
    [string]$Versiune = "v8",
    [string]$Comparatie = "v6",
    [ValidateSet("impreuna", "separat", "toate")][string]$Mod = "impreuna",
    [string]$Seeds = "1,2,3",
    [int]$Benjamini = 9,
    [int]$Cocksoni = 9,
    [string]$BenjaminVer = "version6",
    [string]$CocksonVer = "v4",
    [int]$Ticks = 500,
    [int]$RoundS = 10,
    [string]$Map = "contest"
)
Set-Location $PSScriptRoot
$argList = @("-3", "-m", "trainer.serie", "--versiune", $Versiune, "--comparatie", $Comparatie,
    "--mod", $Mod, "--seeds", $Seeds, "--benjamini", "$Benjamini", "--cocksoni", "$Cocksoni",
    "--benjamin-ver", $BenjaminVer, "--cockson-ver", $CocksonVer,
    "--ticks", "$Ticks", "--round-s", "$RoundS", "--map", $Map)
& py @argList
