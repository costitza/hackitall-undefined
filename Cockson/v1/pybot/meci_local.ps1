# Meci de test pe serverul local: 4 copii ale botului (echipele 1-4) joacă una contra alteia.
# Rulare (din folderul pybot):  powershell -ExecutionPolicy Bypass -File .\meci_local.ps1
param(
    [int]$RoundSeconds = 6,     # durata unei runde de licitație
    [int]$PlayingTicks = 50,    # câte ticks durează jocul
    [int]$TickMs = 1000,        # durata unui tick
    [switch]$FaraAlpha          # nu porni alpha: îl rulezi tu din PyCharm
)
$ErrorActionPreference = "Stop"
$S = "http://127.0.0.1:8080"
$Admin = @{ "X-Admin-Secret" = "changeme-local" }
$Keys = [ordered]@{
    alpha = "alpha-key-0000000100000000000000"
    beta  = "beta-key-00000000200000000000000"
    gamma = "gamma-key-0000000300000000000000"
    delta = "delta-key-0000000400000000000000"
}

# 1. Creăm jocul și îl publicăm (echipele pot intra în lobby)
$body = @{ name = "meci local"; tickIntervalMs = $TickMs; playingTicks = $PlayingTicks
           auctionRoundDurationSeconds = $RoundSeconds; startingBalance = 100000
           participatingTeamIds = @(1, 2, 3, 4); mapId = $null } | ConvertTo-Json
$game = Invoke-RestMethod -Method Post "$S/admin/game/init" -Headers $Admin -ContentType "application/json" -Body $body
Invoke-RestMethod -Method Post "$S/admin/game/$($game.gameId)/publish" -Headers $Admin | Out-Null
Write-Host "Joc creat: id $($game.gameId)"

# 2. Pornim cei 4 boti în fundal; log-urile ajung în logs\<nume>.log
New-Item -ItemType Directory -Force "$PSScriptRoot\logs" | Out-Null
$names = @($Keys.Keys | Where-Object { -not ($FaraAlpha -and $_ -eq "alpha") })
if ($FaraAlpha) { Write-Host "Pornește acum botul alpha din PyCharm; aștept să se conecteze toate cele 4 echipe..." }
$procs = foreach ($name in $names) {
    Start-Process python -WorkingDirectory $PSScriptRoot -NoNewWindow -PassThru `
        -ArgumentList "-u", "bot.py", "--api-key", $Keys[$name], "--playing-ticks", $PlayingTicks `
        -RedirectStandardError "$PSScriptRoot\logs\$name.log" -RedirectStandardOutput "$PSScriptRoot\logs\$name.out"
}

# 3. Așteptăm să se conecteze toți, apoi pornim licitația
do {
    Start-Sleep -Seconds 1
    $connected = @((Invoke-RestMethod "$S/admin/lobby" -Headers $Admin).teams | Where-Object { $_.connected }).Count
} until ($connected -ge 4)
Invoke-RestMethod -Method Post "$S/admin/game/$($game.gameId)/start-auction" -Headers $Admin | Out-Null
Write-Host "Licitația a pornit. Urmărește un bot cu:  Get-Content .\logs\alpha.log -Wait"

# 4. Așteptăm finalul și afișăm clasamentul (din log-ul lui alpha)
$procs | Wait-Process
Get-Content "$PSScriptRoot\logs\$($names[0]).log" | Select-String "JOC TERMINAT|scor" | Select-Object -Last 5
