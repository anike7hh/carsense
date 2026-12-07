# CarSense - connect this laptop to the Raspberry Pi (no internet needed).
# 1) sets the Pi's clock from this laptop (the Pi 4 has no clock battery)  2) restarts CarSense with the right date
# 3) opens a secure tunnel so the browser allows the microphone           4) opens CarSense in the browser
param([string]$User = "pi", [string]$PiHost = "carsense.local")
$now = (Get-Date).ToUniversalTime().ToString("yyyy-MM-dd HH:mm:ss")
Write-Host "Connecting to $User@$PiHost - setting clock to $now UTC ..."
Start-Job -ScriptBlock { Start-Sleep -Seconds 12; Start-Process "http://localhost:8000" } | Out-Null
ssh -t -L 8000:localhost:8000 "$User@$PiHost" "sudo date -u -s '$now' >/dev/null && sudo systemctl restart pitwall.service pitwall-sim.service && echo 'CarSense is running - keep this window open. Close it to disconnect.' && exec bash"
