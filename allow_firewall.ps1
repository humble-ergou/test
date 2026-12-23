$ErrorActionPreference = "Stop"
$ruleName = "12306 Ticket Desk (TCP 8765-8784)"
try {
    $existing = Get-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue
    if ($existing) {
        Write-Host "Firewall rule already exists."
        Start-Sleep -Seconds 2
        exit 0
    }
    New-NetFirewallRule `
        -DisplayName $ruleName `
        -Direction Inbound `
        -Action Allow `
        -Protocol TCP `
        -LocalPort "8765-8784" `
        -Profile Any | Out-Null
    Write-Host "Firewall rule created: TCP 8765-8784 inbound allowed."
    Start-Sleep -Seconds 2
    exit 0
} catch {
    Write-Host ("Failed: " + $_.Exception.Message)
    Start-Sleep -Seconds 4
    exit 1
}
