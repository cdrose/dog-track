# Install or update the "Dog Tracking" Cockpit page for one account on the server (no sudo needed).
#
#   .\cockpit\install.ps1 -Server user@192.168.1.10
#
# Copies dogtrack/ over SSH to ~/.local/share/cockpit/dogtrack of that account. Cockpit picks it up
# from there for that user only: log out and back in to Cockpit (or reload the page) to see the menu entry.
#
# To show it for every account instead, run this on the server afterwards:
#   sudo cp -r ~/.local/share/cockpit/dogtrack /usr/share/cockpit/
param(
    [Parameter(Mandatory = $true, HelpMessage = "SSH destination, e.g. user@192.168.1.10")]
    [string]$Server
)

$ErrorActionPreference = "Stop"
$src = Join-Path $PSScriptRoot "dogtrack"
$dest = ".local/share/cockpit/dogtrack"
ssh -o BatchMode=yes $Server "mkdir -p $dest"
if ($LASTEXITCODE) { throw "ssh to $Server failed" }
scp -o BatchMode=yes -q "$src\manifest.json" "$src\index.html" "$src\dogtrack.js" "$src\dogtrack.css" "${Server}:$dest/"
if ($LASTEXITCODE) { throw "copying the page to $Server failed" }
ssh -o BatchMode=yes $Server "chmod 755 $dest && chmod 644 $dest/* && ls -l $dest"
