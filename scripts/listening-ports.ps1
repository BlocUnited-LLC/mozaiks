<#
.SYNOPSIS
  Find the processes listening on a local TCP port.

.DESCRIPTION
  Get-NetTCPConnection reports a free port as a "not found" error, so a free
  port must not be read as a missing cmdlet. netstat is only the fallback
  where Get-NetTCPConnection does not exist, and it is called by its full path
  because the PATH of the shell that launched Studio may not include System32.

  Dot-source this file; it defines functions only.
#>

function Get-ListeningProcessIds {
  param([int]$LocalPort)

  if (Get-Command Get-NetTCPConnection -ErrorAction SilentlyContinue) {
    # A free port returns nothing, with a non-terminating "not found" error.
    $procIds = Get-NetTCPConnection -State Listen -LocalPort $LocalPort -ErrorAction SilentlyContinue |
      Select-Object -ExpandProperty OwningProcess -Unique
  } else {
    $netstat = Join-Path $env:SystemRoot "System32\netstat.exe"
    $procIds = & $netstat -ano | Select-String ":$LocalPort\s+.*LISTENING" |
      ForEach-Object { ($_ -split '\s+')[-1] } | Sort-Object -Unique
  }

  return $procIds | Where-Object { $_ -and $_ -ne 0 } | ForEach-Object { [int]$_ }
}
